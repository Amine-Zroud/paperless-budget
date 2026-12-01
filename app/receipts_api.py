"""API: supermarket e-receipts – Lidl Plus connector and the Colruyt/Delhaize receipts that arrive by e-mail.

Lidl: the user signs in once (POST /api/receipts/lidl/connect, then paste the callback address into .../complete).
New tickets are stored locally, turned into a PDF, uploaded to Paperless and given amount, tags and correspondent.

Colruyt / Delhaize: a Paperless mail rule ingests the e-receipt; the app finds those documents, reads the articles and sets
amount and tags on the existing document.

Either way the receipt is an ordinary Paperless document afterwards, so budget and reconciliation work unchanged; the article
lines are kept in the tables below. Processing states of a receipt:
  pending_upload -> uploaded (waiting for Paperless to consume it) -> pending_update (amount/tags) -> linked
  unrecognised (total or date could not be read) | duplicate (same purchase already linked) | error (Paperless refused it)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Body, HTTPException

from . import lidlplus as lp
from . import main as core
from . import receipts as rc
from .i18n import _t
from .re_api import _ensure_tag

router = APIRouter()
log = logging.getLogger("receipts_api")

SYNC_HOURS = float(os.environ.get("RECEIPT_SYNC_HOURS", "6") or 6)      # 0 = no automatic sync
TRANSPORT = None                       # tests inject an httpx transport (Lidl) here
BACKGROUND = True                      # upload to Paperless in the background (tests call process() themselves)
DEFAULT_HISTORY_DAYS = 90              # first Lidl import without an explicit start date
MAX_PAGES = 200
SETTLE_ROUNDS, SETTLE_WAIT = 30, 10    # wait this long for Paperless to consume uploads

def init_tables() -> None:
    with core.db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS receipt_accounts (
                chain TEXT PRIMARY KEY,
                refresh_token TEXT,                          -- secret: never sent to the browser
                status TEXT NOT NULL DEFAULT 'pending',      -- pending | active | login_required
                state TEXT, verifier TEXT,                   -- running sign-in
                last_sync TEXT, last_error TEXT, next_allowed REAL,
                synced_from TEXT                             -- start date covered by the last complete sync
            );
            CREATE TABLE IF NOT EXISTS receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chain TEXT NOT NULL,
                external_id TEXT NOT NULL,                   -- Lidl ticket id, or doc-<Paperless id>
                doc_id INTEGER UNIQUE,
                paperless_task TEXT,
                date TEXT, time TEXT, store TEXT, total REAL,
                verified INTEGER NOT NULL DEFAULT 0,         -- the articles add up to the total
                status TEXT NOT NULL,
                error TEXT, warnings TEXT,
                raw TEXT,                                    -- Lidl ticket as received
                imported_at TEXT,
                UNIQUE(chain, external_id)
            );
            CREATE INDEX IF NOT EXISTS receipts_date ON receipts(date);
            CREATE TABLE IF NOT EXISTS receipt_items (
                receipt_id INTEGER NOT NULL, pos INTEGER NOT NULL,
                name TEXT NOT NULL, qty REAL, unit_price REAL, amount REAL NOT NULL,
                discount REAL NOT NULL DEFAULT 0, is_weight INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (receipt_id, pos)
            );
            """
        )
        have = {r[1] for r in con.execute("PRAGMA table_info(receipt_accounts)")}
        for column in ("access_token TEXT", "access_expires REAL"):        # added after the first version
            if column.split()[0] not in have:
                con.execute(f"ALTER TABLE receipt_accounts ADD COLUMN {column}")


init_tables()

_lidl_lock = asyncio.Lock()
_process_lock = asyncio.Lock()
_TASKS: set = set()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _keep(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


# ---------------------------------------------------------------- storage
def account() -> Optional[dict]:
    with core.db() as con:
        r = con.execute("SELECT * FROM receipt_accounts WHERE chain = 'lidl'").fetchone()
    return dict(r) if r else None


def _set_account(**values) -> None:
    cols = ", ".join(f"{k} = ?" for k in values)
    with core.db() as con:
        con.execute("INSERT OR IGNORE INTO receipt_accounts(chain) VALUES ('lidl')")
        con.execute(f"UPDATE receipt_accounts SET {cols} WHERE chain = 'lidl'", tuple(values.values()))


def _row(rid: int) -> dict:
    with core.db() as con:
        return dict(con.execute("SELECT * FROM receipts WHERE id = ?", (rid,)).fetchone())


def _update(rid: int, **values) -> None:
    cols = ", ".join(f"{k} = ?" for k in values)
    with core.db() as con:
        con.execute(f"UPDATE receipts SET {cols} WHERE id = ?", (*values.values(), rid))


def save_receipt(r: rc.Receipt, status: str, doc_id: Optional[int] = None, raw: Optional[dict] = None) -> int:
    """Insert or update (same chain and external id) a receipt and replace its article lines."""
    values = {"date": r.date, "time": r.time, "store": r.store, "total": r.total, "verified": int(r.ok), "status": status,
              "error": None, "warnings": json.dumps(r.warnings), "raw": json.dumps(raw, ensure_ascii=False) if raw else None,
              "imported_at": _now()}
    with core.db() as con:
        con.execute("INSERT OR IGNORE INTO receipts(chain, external_id, status) VALUES (?, ?, ?)", (r.chain, r.external_id, status))
        rid = con.execute("SELECT id FROM receipts WHERE chain = ? AND external_id = ?", (r.chain, r.external_id)).fetchone()[0]
        if doc_id is not None:
            values["doc_id"] = doc_id
        cols = ", ".join(f"{k} = ?" for k in values)
        con.execute(f"UPDATE receipts SET {cols} WHERE id = ?", (*values.values(), rid))
        con.execute("DELETE FROM receipt_items WHERE receipt_id = ?", (rid,))
        con.executemany("INSERT INTO receipt_items(receipt_id, pos, name, qty, unit_price, amount, discount, is_weight) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [(rid, n, i.name, i.qty, i.unit_price, i.amount, i.discount, int(i.is_weight)) for n, i in enumerate(r.items)])
    return rid


def _usable(r: rc.Receipt) -> bool:
    """Enough to count in the budget: the articles may be unverified, total and date may not be missing."""
    return r.total is not None and r.total > 0 and bool(r.date)


# ---------------------------------------------------------------- Lidl Plus: sign-in and sync
def lidl_client(tokens: Optional[dict] = None) -> lp.LidlPlus:
    """Every new set of tokens is stored at once: the old refresh token stops working with the renewal."""
    st = core.get_settings()
    return lp.LidlPlus(st.get("lidl_country") or "BE", st.get("lidl_language") or "fr", transport=TRANSPORT, tokens=tokens,
                       on_tokens=lambda t: _set_account(**t))


@router.post("/api/receipts/lidl/connect")
def lidl_connect():
    st = core.get_settings()
    verifier, challenge = lp.new_pkce()
    state = secrets.token_urlsafe(24)
    _set_account(state=state, verifier=verifier)
    return {"url": lp.authorize_url(st.get("lidl_country") or "BE", st.get("lidl_language") or "fr", challenge, state)}


@router.post("/api/receipts/lidl/complete")
async def lidl_complete(body: dict = Body(...)):
    code, state = lp.parse_callback(body.get("redirect_url") or "")
    if not code:
        raise HTTPException(400, _t("The address must start with com.lidlplus.app://callback and contain a code."))
    acc = account()
    if not acc or not acc["state"] or (state and state != acc["state"]):
        raise HTTPException(400, _t("Unknown or expired sign-in – click “Connect” again."))
    try:
        await lidl_client().exchange(code, acc["verifier"])          # stores the tokens
    except lp.LidlError as e:
        raise HTTPException(502, _t("Lidl Plus error: {err}", err=e))
    _set_account(status="active", state=None, verifier=None, last_error=None, next_allowed=None, synced_from=None)
    if not core.get_settings().get("lidl_from_date"):
        start = (date.today() - timedelta(days=DEFAULT_HISTORY_DAYS)).isoformat()
        with core.db() as con:
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('lidl_from_date', ?)", (json.dumps(start),))
    if BACKGROUND:
        _keep(_safe_run())
    return {"connected": True}


@router.delete("/api/receipts/lidl")
def lidl_disconnect():
    with core.db() as con:
        con.execute("DELETE FROM receipt_accounts WHERE chain = 'lidl'")
    return {"ok": True}


async def _new_ticket_ids(api: lp.LidlPlus, since: str, full: bool) -> list[str]:
    """Ids not imported yet, newest first. Stops at the start date or at a page without anything new."""
    with core.db() as con:
        known = {r[0] for r in con.execute("SELECT external_id FROM receipts WHERE chain = 'lidl'")}
    new: list[str] = []
    seen = 0
    for page in range(1, MAX_PAGES + 1):
        res = await api.tickets(page)
        entries = res.get("tickets") or []
        seen += len(entries)
        fresh, older = 0, 0
        for t in entries:
            day = str(t.get("date") or "")[:10]
            if since and day and day < since:
                older += 1
            elif t.get("id") and str(t["id"]) not in known and str(t["id"]) not in new:
                new.append(str(t["id"]))
                fresh += 1
        if not entries or older or seen >= int(res.get("totalCount") or 0) or (not fresh and not full):
            break
    return new


async def lidl_sync() -> dict:
    """Fetch new tickets and store them locally (the upload to Paperless happens in `process`)."""
    async with _lidl_lock:
        acc = account()
        if not acc or not acc["refresh_token"] or acc["status"] != "active":
            raise HTTPException(409, _t("Lidl Plus is not connected"))
        if acc["next_allowed"] and acc["next_allowed"] > time.time():
            raise HTTPException(429, _t("Lidl Plus limits the requests – try again later."))
        since = core.get_settings().get("lidl_from_date") or ""
        api = lidl_client({k: acc[k] for k in ("access_token", "refresh_token", "access_expires")})
        added = 0
        try:
            ids = await _new_ticket_ids(api, since, full=since != (acc["synced_from"] or ""))
            for tid in reversed(ids):                    # oldest first: after an interruption the newest ones are missing
                js = await api.ticket(tid)
                r = rc.from_lidl_ticket(js)
                r.external_id = tid
                if since and r.date and r.date < since:
                    continue
                save_receipt(r, "pending_upload" if _usable(r) else "unrecognised", raw=js)
                added += 1
        except lp.LoginRequired as e:
            _set_account(status="login_required", last_error=str(e), access_token=None, access_expires=None)
            raise HTTPException(502, _t("Lidl Plus asks you to sign in again."))
        except lp.RateLimited as e:
            _set_account(last_error=str(e), next_allowed=time.time() + 3600)
            raise HTTPException(429, _t("Lidl Plus limits the requests – try again later."))
        except lp.LidlError as e:
            _set_account(last_error=str(e))
            raise HTTPException(502, _t("Lidl Plus error: {err}", err=e))
        _set_account(last_sync=_now(), last_error=None, next_allowed=None, synced_from=since)
        _retry_lidl()
        return {"added": added}


def _retry_lidl() -> None:
    """Try failed uploads again, and read unrecognised tickets again from the stored answer (after the reader was improved)."""
    with core.db() as con:
        con.execute("UPDATE receipts SET status = 'pending_upload', error = NULL WHERE chain = 'lidl' AND status = 'error' AND doc_id IS NULL")
        rows = con.execute("SELECT external_id, raw FROM receipts WHERE chain = 'lidl' AND status = 'unrecognised' "
                           "AND doc_id IS NULL AND raw IS NOT NULL").fetchall()
    for row in rows:
        js = json.loads(row["raw"])
        r = rc.from_lidl_ticket(js)
        r.external_id = row["external_id"]
        if _usable(r):
            save_receipt(r, "pending_upload", raw=js)


# ---------------------------------------------------------------- Paperless
async def _correspondent(chain: str) -> int:
    st = core.get_settings()
    configured = st.get("lidl_correspondent_id") if chain == "lidl" else (st.get(f"{chain}_correspondent_ids") or [None])[0]
    meta = await core.get_meta()
    if configured and any(c["id"] == configured for c in meta["correspondents"]):
        return configured
    name = rc.CHAINS[chain]
    for fresh in (False, True):
        meta = await core.get_meta(force=fresh)
        hit = next((c for c in meta["correspondents"] if c["name"].strip().lower() == name.lower()), None)
        if hit:
            return hit["id"]
    res = await core.pl_request("POST", "/api/correspondents/", json={"name": name, "matching_algorithm": 0})
    await core.get_meta(force=True)
    return res["id"]


async def _receipt_tags() -> tuple[list[int], Optional[int]]:
    """([e-receipt tag], category tag or None)"""
    st = core.get_settings()
    name = (st.get("receipt_tag_name") or "").strip()
    category = st.get("receipt_category_tag_id") or None
    if not name:
        return [], category
    hit = next((t["id"] for t in (await core.get_meta())["tags"] if t["name"].lower() == name.lower()), None)
    return [hit or await _ensure_tag(name)], category


async def make_pdf(r: rc.Receipt, folder: Path) -> Path:
    docx = folder / "receipt.docx"
    rc.render_docx(str(docx), r)
    await asyncio.to_thread(subprocess.run, ["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(folder), str(docx)],
                            check=True, capture_output=True, timeout=120)
    return docx.with_suffix(".pdf")


async def _upload(row: dict) -> None:
    core.require_amount_field(await core.get_meta())          # fail before creating a document that cannot be completed
    r = rc.from_lidl_ticket(json.loads(row["raw"]))
    r.external_id = row["external_id"]
    tags, category = await _receipt_tags()
    shop = re.sub(r"^lidl\b\s*", "", r.store, flags=re.I)
    data = {"title": " ".join(filter(None, ("Lidl", shop, r.date))), "created": r.date,
            "correspondent": str(await _correspondent("lidl")),
            "tags": [str(t) for t in tags + ([category] if category else [])]}
    with tempfile.TemporaryDirectory() as tmp:
        pdf = await make_pdf(r, Path(tmp))
        content = pdf.read_bytes()
    filename = f"lidl-{r.date}-{re.sub(r'[^A-Za-z0-9-]', '', r.external_id)[:40]}.pdf"
    res = await core.client().post("/api/documents/post_document/", data=data,
                                   files={"document": (filename, content, "application/pdf")})
    if res.status_code >= 400:
        raise HTTPException(502, _t("Upload to Paperless failed ({err}).", err=res.status_code))
    _update(row["id"], paperless_task=res.text.strip().strip('"'), status="uploaded", error=None)


async def _resolve(row: dict) -> None:
    """Has Paperless consumed the upload? Then the document id is known (a duplicate yields the existing document)."""
    task = await core.paperless_task(row["paperless_task"])
    if task["doc_id"]:
        with core.db() as con:
            taken = con.execute("SELECT 1 FROM receipts WHERE doc_id = ? AND id != ?", (task["doc_id"], row["id"])).fetchone()
        if taken:
            _update(row["id"], status="duplicate", error=None)
        else:
            _update(row["id"], doc_id=task["doc_id"], status="pending_update", error=None)
    elif task["error"]:
        _update(row["id"], status="error", error=task["error"])


def _mail_delay(bought: Optional[str], created: str) -> bool:
    """The document is dated a few days after the purchase. Larger differences may be a misread date: leave those alone."""
    try:
        return 0 < (date.fromisoformat(created) - date.fromisoformat(bought)).days <= 7
    except (TypeError, ValueError):
        return False


async def _update_document(row: dict) -> None:
    """Amount, tags, correspondent and date of the Paperless document; values set by the user are kept."""
    meta = await core.get_meta()
    fid = core.require_amount_field(meta)
    tags, category = await _receipt_tags()
    doc = await core.pl_request("GET", f"/api/documents/{row['doc_id']}/")
    payload: dict = {}
    fields = doc.get("custom_fields") or []
    if all(core.parse_amount(cf.get("value")) is None for cf in fields if cf["field"] == fid):
        payload["custom_fields"] = [{"field": cf["field"], "value": cf.get("value")} for cf in fields if cf["field"] != fid] + \
                                   [{"field": fid, "value": f"{core.CURRENCY}{row['total']:.2f}"}]
    have = doc.get("tags") or []
    if category and not set(have) & set(core.get_settings()["category_tag_ids"] + [category]):
        tags = tags + [category]
    if any(t not in have for t in tags):
        payload["tags"] = have + [t for t in tags if t not in have]
    if not doc.get("correspondent"):
        payload["correspondent"] = await _correspondent(row["chain"])
    if _mail_delay(row["date"], str(doc.get("created") or "")[:10]):
        payload["created"] = row["date"]                      # the purchase date, not the day the e-mail arrived
    if payload:
        await core.pl_request("PATCH", f"/api/documents/{row['doc_id']}/", json=payload)
    _update(row["id"], status="linked", error=None)


_STEPS = {"pending_upload": _upload, "uploaded": _resolve, "pending_update": _update_document}


async def process() -> dict:
    """Move every receipt one or more steps forward. Failures are recorded and retried the next time."""
    async with _process_lock:
        with core.db() as con:
            ids = [r[0] for r in con.execute(f"SELECT id FROM receipts WHERE status IN ({','.join('?' * len(_STEPS))}) ORDER BY date",
                                             tuple(_STEPS))]
        for rid in ids:
            row = _row(rid)
            try:
                while row["status"] in _STEPS:
                    before = row["status"]
                    await _STEPS[before](row)
                    row = _row(rid)
                    if row["status"] == before:
                        break
            except Exception as e:                            # one receipt must not stop the others
                msg = str(getattr(e, "detail", "") or e) or type(e).__name__
                log.warning("Receipt %s (%s): %s", rid, row["status"], msg)
                _update(rid, error=msg[:300])
        with core.db() as con:
            return {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM receipts GROUP BY status")}


async def _settle() -> None:
    """Process until Paperless has consumed all uploads (or give up until the next run)."""
    for _ in range(SETTLE_ROUNDS):
        counts = await process()
        if not counts.get("uploaded"):
            return
        await asyncio.sleep(SETTLE_WAIT)


@router.post("/api/receipts/lidl/sync")
async def lidl_sync_now():
    res = await lidl_sync()
    if BACKGROUND:
        _keep(_settle())
    return res


# ---------------------------------------------------------------- Colruyt / Delhaize: documents that came by e-mail
async def receipt_docs_found(chain: str) -> tuple[list[dict], bool]:
    """(documents that may be a receipt of this chain, were all searches successful?)"""
    st = core.get_settings()
    meta = await core.get_meta()
    base = {"fields": "id,title,created,correspondent,document_type,tags", "ordering": "-created"}
    corr = set(st.get(f"{chain}_correspondent_ids") or []) | {c["id"] for c in meta["correspondents"] if chain in c["name"].lower()}
    queries = [{"title__icontains": chain}]
    if corr:
        queries.append({"correspondent__id__in": ",".join(map(str, sorted(corr)))})
    if st.get(f"{chain}_tag_ids"):
        queries.append({"tags__id__in": ",".join(map(str, st[f"{chain}_tag_ids"]))})
    found: dict[int, dict] = {}
    complete = True
    for q in queries:
        try:
            for d in await core.pl_all("/api/documents/", {**base, **q}):
                if d.get("document_type") in (st.get("statement_document_type_ids") or []) or \
                        set(d.get("tags") or []) & set(st.get("statement_tag_ids") or []) or d["id"] in core.payslip_ids() \
                        or str(d.get("title") or "").lower().startswith("lidl "):      # our own Lidl uploads
                    continue
                found[d["id"]] = d
        except HTTPException:
            complete = False
    return list(found.values()), complete


async def parse_receipt_doc(doc_id: int, chain: str) -> dict:
    doc = await core.pl_request("GET", f"/api/documents/{doc_id}/")
    created = str(doc.get("created") or "")[:10] or None

    def read(text: str) -> rc.Receipt:
        r = rc.parse_text(text, chain)
        r.date = r.date or created
        return rc.verify(r)

    r = read(doc.get("content") or "")
    if not r.ok:                     # the PDF layout keeps article and price on one line
        alt = read(await core.pdf_layout_text(doc_id))
        if alt.ok or (not r.items and alt.items):
            r = alt
    r.external_id = f"doc-{doc_id}"
    status = "unrecognised"
    if r.ok:                         # an e-mail receipt is only taken over when the articles add up to the total
        with core.db() as con:
            twin = r.time and con.execute("SELECT 1 FROM receipts WHERE chain = ? AND date = ? AND time = ? AND ABS(total - ?) < 0.005 "
                                          "AND external_id != ? AND status IN ('pending_update', 'linked')",
                                          (chain, r.date, r.time, r.total, r.external_id)).fetchone()
        status = "duplicate" if twin else "pending_update"
    save_receipt(r, status, doc_id=doc_id)
    return {"doc_id": doc_id, "title": doc.get("title"), "chain": chain, "ok": r.ok, "status": status, "total": r.total,
            "warnings": r.warnings}


async def scan_email_receipts(retry: bool = False) -> dict:
    """Read new documents (with `retry` also the ones that were not recognised before)."""
    results = []
    for chain in rc.EMAIL_CHAINS:
        docs, complete = await receipt_docs_found(chain)
        with core.db() as con:
            if complete:             # forget documents that were deleted or no longer belong to the chain
                valid = {d["id"] for d in docs}
                stale = [r["id"] for r in con.execute("SELECT id, doc_id FROM receipts WHERE chain = ?", (chain,)) if r["doc_id"] not in valid]
                for rid in stale:
                    con.execute("DELETE FROM receipt_items WHERE receipt_id = ?", (rid,))
                    con.execute("DELETE FROM receipts WHERE id = ?", (rid,))
            seen = {r["doc_id"]: r["status"] for r in con.execute("SELECT doc_id, status FROM receipts WHERE doc_id IS NOT NULL")}
        for d in sorted(docs, key=lambda d: d["id"]):
            if d["id"] in seen and not (retry and seen[d["id"]] == "unrecognised"):
                continue
            try:
                results.append(await parse_receipt_doc(d["id"], chain))
                seen[d["id"]] = results[-1]["status"]
            except HTTPException as e:
                log.warning("Receipt document %s: %s", d["id"], e.detail)
    return {"parsed": len(results), "ok": sum(1 for r in results if r["ok"]), "results": results}


@router.post("/api/receipts/scan")
async def scan_now():
    res = await scan_email_receipts(retry=True)
    await process()
    return res


# ---------------------------------------------------------------- reading
def _warning(text: str) -> str:
    """The reader's findings (English, without a request language) in the language of the user."""
    diff = re.match(r"items differ from the total by (.+)", text)
    if diff:
        return _t("items differ from the total by {diff}", diff=diff[1])
    return {"no total": _t("no total"), "no date": _t("no date"), "no items": _t("no items")}.get(text, text)


def _public(r: dict) -> dict:
    return {**{k: r[k] for k in ("id", "chain", "doc_id", "date", "time", "store", "total", "status", "error")},
            "verified": bool(r["verified"]), "warnings": [_warning(w) for w in json.loads(r["warnings"] or "[]")],
            "url": f"{core.PAPERLESS_PUBLIC_URL}/documents/{r['doc_id']}/details" if r["doc_id"] else None}


@router.get("/api/receipts/status")
def receipts_status():
    acc = account() or {}
    with core.db() as con:
        counts: dict = {c: {} for c in rc.CHAINS}
        for r in con.execute("SELECT chain, status, COUNT(*) AS n FROM receipts GROUP BY chain, status"):
            counts.setdefault(r["chain"], {})[r["status"]] = r["n"]
        problems = [_public(dict(r)) for r in con.execute(
            "SELECT * FROM receipts WHERE status IN ('unrecognised', 'error') OR error IS NOT NULL ORDER BY date DESC LIMIT 30")]
    return {"lidl": {"connected": acc.get("status") == "active", "login_required": acc.get("status") == "login_required",
                     "last_sync": acc.get("last_sync"), "error": acc.get("last_error")},
            "counts": counts, "problems": problems, "sync_hours": SYNC_HOURS, "pdf_available": bool(shutil.which("soffice"))}


@router.get("/api/receipts")
def list_receipts(month: str):
    start, end = core.month_range(month)
    with core.db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM receipts WHERE date >= ? AND date < ? ORDER BY date DESC, time DESC, id DESC",
                                             (start.isoformat(), end.isoformat()))]
        out = []
        for r in rows:
            items = [dict(i) for i in con.execute("SELECT name, qty, unit_price, amount, discount, is_weight FROM receipt_items "
                                                  "WHERE receipt_id = ? ORDER BY pos", (r["id"],))]
            out.append({**_public(r), "items": items})
    chains = {c: {"count": 0, "total": 0.0, "discount": 0.0} for c in rc.CHAINS}
    articles: dict[str, dict] = {}
    for r in out:
        if r["status"] in ("unrecognised", "duplicate", "error"):
            continue
        c = chains[r["chain"]]
        c["count"] += 1
        c["total"] = round(c["total"] + (r["total"] or 0), 2)
        for i in r["items"]:
            c["discount"] = round(c["discount"] + i["discount"] - min(i["amount"], 0), 2)
            if i["amount"] <= 0:
                continue
            a = articles.setdefault(i["name"].lower(), {"name": i["name"], "times": 0, "amount": 0.0})
            a["times"] += 1
            a["amount"] = round(a["amount"] + i["amount"] - i["discount"], 2)
    return {"month": month, "receipts": out, "chains": chains,
            "articles": sorted(articles.values(), key=lambda a: -a["amount"])[:20]}


@router.post("/api/receipts/{doc_id}/parse")
async def parse_one_receipt(doc_id: int):
    doc = await core.pl_request("GET", f"/api/documents/{doc_id}/")
    with core.db() as con:
        row = con.execute("SELECT chain FROM receipts WHERE doc_id = ?", (doc_id,)).fetchone()
    meta = await core.get_meta()
    corr = next((c["name"] for c in meta["correspondents"] if c["id"] == doc.get("correspondent")), "")
    chain = row["chain"] if row else rc.detect_chain(f"{corr}\n{doc.get('title') or ''}\n{doc.get('content') or ''}")
    if chain not in rc.EMAIL_CHAINS:
        raise HTTPException(400, _t("This is not a Colruyt or Delhaize receipt."))
    res = await parse_receipt_doc(doc_id, chain)
    await process()
    return res


# ---------------------------------------------------------------- schedule
async def _safe_run() -> None:
    """One background run: Lidl, then the e-mail receipts, then the Paperless updates. Never raises."""
    acc = account()
    steps = [lidl_sync] if acc and acc["status"] == "active" and not (acc["next_allowed"] or 0) > time.time() else []
    for step in steps + [scan_email_receipts, _settle]:
        try:
            await step()
        except Exception as e:
            log.warning("Receipt sync (%s): %s", step.__name__, getattr(e, "detail", e))


def _wanted() -> bool:
    """The poller only touches Paperless once the user set something up here."""
    st = core.get_settings()
    keys = ("receipt_category_tag_id", "colruyt_correspondent_ids", "colruyt_tag_ids", "delhaize_correspondent_ids", "delhaize_tag_ids")
    with core.db() as con:
        have = con.execute("SELECT 1 FROM receipts LIMIT 1").fetchone()
    return bool(have or account() or any(st.get(k) for k in keys))


async def _poller():
    await asyncio.sleep(75)
    while True:
        try:
            if _wanted():
                await _safe_run()
        except Exception as e:
            log.warning("Receipt poller: %s", e)
        await asyncio.sleep(max(SYNC_HOURS, 0.25) * 3600)


def start_poller():
    if SYNC_HOURS > 0:
        _keep(_poller())

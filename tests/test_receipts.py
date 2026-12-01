"""Supermarket receipts: readers, the Lidl Plus client and the import into (a fake) Paperless. All data is synthetic."""
import asyncio
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app            # import main first: it registers the API modules (circular by design)
from app import auth, lidlplus as lp, main, receipts as rc, receipts_api as api

LINES = [{"name": "Lait demi-écrémé", "quantity": "2", "currentUnitPrice": "1,09", "originalAmount": "2,18", "isWeight": False,
          "discounts": []},
         {"name": "Bananes", "quantity": "0,512", "currentUnitPrice": "1,99", "originalAmount": "1,02", "isWeight": True, "discounts": []},
         {"name": "Fromage", "quantity": "1", "currentUnitPrice": "3,50", "originalAmount": "3,50",
          "discounts": [{"description": "Lidl Plus", "amount": "0,50"}]}]


def ticket(tid="T1", day="2026-11-12", total="6,20"):
    return {"id": tid, "date": f"{day}T18:04:11+00:00", "store": {"name": "Lidl Namur", "locality": "Namur"},
            "totalAmount": total, "currency": {"code": "EUR"}, "itemsLine": LINES}


DELHAIZE_FR = """
Delhaize Wavre
Votre ticket électronique
Date : 14/11/2026 17:32
LAIT DEMI ECREME 1L            1,09 B
BANANES
0,512 kg x 1,99 €/kg           1,02 B
2 x YAOURT NATURE              2,40 B
Remise fidélité               -0,40
SOUS-TOTAL                     4,11
TOTAL A PAYER                € 4,11
Bancontact                     4,11
TVA 6% 0,23
"""

COLRUYT_NL = """
Colruyt Laagste Prijzen
Halle
Datum 3 november 2026 om 09u15
MELK 6X1L                      6,54
APPELS JONAGOLD
2 x 2,49                       4,98
BROOD                          2,10
Korting                       -0,10
TOTAAL                        13,52
Betaald met Bancontact        13,52
"""


# ---------------------------------------------------------------- readers
@pytest.mark.parametrize("raw,value", [("2,19", 2.19), ("1.234,56", 1234.56), ("-0,50", -0.5), ("0,50-", -0.5), ("€ 3.00", 3.0),
                                       (4, 4.0), ("", None), (None, None)])
def test_money(raw, value):
    assert rc.money(raw) == value


def test_lidl_ticket_is_read_and_verified():
    r = rc.from_lidl_ticket(ticket())
    assert r.ok, r.warnings
    assert (r.date, r.time, r.total, r.store) == ("2026-11-12", "18:04", 6.20, "Lidl Namur")
    assert [i.name for i in r.items] == ["Lait demi-écrémé", "Bananes", "Fromage"]
    assert r.items[1].is_weight and r.items[1].qty == 0.512 and r.items[2].discount == 0.5 and r.discount_total == 0.5


def test_lidl_ticket_with_wrong_total_or_unknown_shape_is_not_verified():
    r = rc.from_lidl_ticket(ticket(total="9,99"))
    assert not r.ok and "differ" in r.warnings[0]
    r = rc.from_lidl_ticket({"id": "x", "somethingElse": 1})
    assert not r.ok and r.total is None and r.items == []


def test_delhaize_french():
    r = rc.parse_text(DELHAIZE_FR, "delhaize")
    assert r.ok, r.warnings
    assert (r.date, r.time, r.total, r.store) == ("2026-11-14", "17:32", 4.11, "Delhaize Wavre")
    assert [(i.name, i.amount) for i in r.items] == [("LAIT DEMI ECREME 1L", 1.09), ("BANANES", 1.02), ("YAOURT NATURE", 2.40)]
    assert r.items[1].is_weight and r.items[2].qty == 2 and r.items[2].discount == 0.40


def test_colruyt_dutch():
    r = rc.parse_text(COLRUYT_NL, "colruyt")
    assert r.ok, r.warnings
    assert (r.date, r.time, r.total) == ("2026-11-03", "09:15", 13.52)
    assert [i.name for i in r.items] == ["MELK 6X1L", "APPELS JONAGOLD", "BROOD"]
    assert r.items[1].qty == 2 and r.items[1].unit_price == 2.49 and r.items[2].discount == 0.10


def test_other_text_is_not_guessed():
    for text in ("", "Newsletter Delhaize: nos promos de la semaine", "Facture\nAbonnement 12,00\nTotal 99,00\n01/01/2026"):
        assert not rc.parse_text(text, "delhaize").ok
    assert rc.detect_chain(COLRUYT_NL) == "colruyt" and rc.detect_chain("Lidl") is None


def test_docx_contains_the_total(tmp_path):
    from docx import Document
    path = tmp_path / "r.docx"
    rc.render_docx(str(path), rc.from_lidl_ticket(ticket()))
    d = Document(str(path))
    assert "Total EUR: 6,20" in "\n".join(p.text for p in d.paragraphs)
    assert "Bananes" in [row.cells[0].text for row in d.tables[0].rows]


# ---------------------------------------------------------------- Lidl Plus client
def test_authorize_url_and_callback():
    verifier, challenge = lp.new_pkce()
    q = parse_qs(urlparse(lp.authorize_url("be", "NL", challenge, "s1")).query)
    assert q["client_id"] == ["LidlPlusNativeClient"] and q["code_challenge_method"] == ["S256"] and q["state"] == ["s1"]
    assert q["Country"] == ["BE"] and q["language"] == ["nl-BE"] and "offline_access" in q["scope"][0] and len(verifier) >= 43
    assert lp.parse_callback("com.lidlplus.app://callback?code=abc&scope=openid&state=s1") == ("abc", "s1")
    assert lp.parse_callback("Location: com.lidlplus.app://callback?code=abc&state=s1\n") == ("abc", "s1")
    assert lp.parse_callback("https://accounts.lidl.com/login")[0] == ""


@pytest.mark.parametrize("status,body,exc", [(400, {"error": "invalid_grant"}, lp.LoginRequired), (401, {}, lp.LoginRequired),
                                             (429, {}, lp.RateLimited), (500, {}, lp.LidlError)])
def test_lidl_errors(status, body, exc):
    c = lp.LidlPlus(transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body)))
    with pytest.raises(exc):
        asyncio.run(c.refresh("x"))


# ---------------------------------------------------------------- import through the app
class Lidl:
    def __init__(self):
        self.tickets, self.issued, self.used = [ticket()], 0, []
        self.detail_paths, self.only_v2, self.expires_in = [], False, 1200

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/connect/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            # like Lidl: a token that was only just issued cannot be renewed while the access token is still valid
            if form["grant_type"] == "refresh_token" and self.expires_in > 60:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.used.append(form)
            self.issued += 1
            return httpx.Response(200, json={"access_token": f"access-{self.issued}", "refresh_token": f"refresh-{self.issued}",
                                             "expires_in": self.expires_in})
        assert req.headers["authorization"] == f"Bearer access-{self.issued}" and req.headers["app"] == "com.lidl.eci.lidl.plus"
        if req.url.path.endswith("/tickets"):
            newest = sorted(self.tickets, key=lambda t: t["date"], reverse=True)
            return httpx.Response(200, json={"tickets": [{"id": t["id"], "date": t["date"]} for t in newest],
                                             "totalCount": len(newest), "size": 25})
        tid = req.url.path.rsplit("/", 1)[1]
        self.detail_paths.append(req.url.path)
        if "/v3/" in req.url.path and self.only_v2:
            return httpx.Response(404, json={})
        return httpx.Response(200, json=next(t for t in self.tickets if t["id"] == tid))


class Paperless:
    """The few endpoints the import uses."""

    def __init__(self):
        self.docs, self.tags, self.corr, self.uploads, self.patches = {}, [], [], [], []
        self.fields = [{"id": 1, "name": "Total", "data_type": "monetary"}]

    def add(self, doc_id, **kw):
        self.docs[doc_id] = {"id": doc_id, "title": "", "content": "", "created": "2026-11-20", "tags": [], "correspondent": None,
                             "document_type": None, "custom_fields": [], **kw}

    async def all(self, path, params=None):
        if path == "/api/documents/":
            p = params or {}
            out = []
            for d in self.docs.values():
                if "title__icontains" in p and p["title__icontains"] not in d["title"].lower():
                    continue
                if "correspondent__id__in" in p and str(d["correspondent"]) not in p["correspondent__id__in"].split(","):
                    continue
                out.append(d)
            return out
        return {"/api/tags/": self.tags, "/api/correspondents/": self.corr, "/api/custom_fields/": self.fields}.get(path, [])

    async def request(self, method, path, **kw):
        if method == "POST" and path in ("/api/tags/", "/api/correspondents/"):
            items = self.tags if "tags" in path else self.corr
            items.append({"id": 100 + len(items), "name": kw["json"]["name"]})
            return items[-1]
        if path == "/api/tasks/":
            return [{"status": "SUCCESS", "related_document": "500"}]
        doc_id = int(path.strip("/").split("/")[-1])
        if method == "PATCH":
            self.patches.append((doc_id, kw["json"]))
            self.docs[doc_id].update(kw["json"])
        return dict(self.docs[doc_id])

    async def post(self, path, data=None, files=None):
        self.uploads.append((data, files))
        self.add(500, title=data["title"], created=data["created"], correspondent=int(data["correspondent"]),
                 tags=[int(t) for t in data["tags"]])
        return httpx.Response(200, json="task-1")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    lidl, pl = Lidl(), Paperless()

    async def pdf(r, folder):
        path = folder / "receipt.pdf"
        path.write_bytes(b"%PDF-test")
        return path

    async def no_layout(doc_id):
        return ""

    monkeypatch.setattr(api, "TRANSPORT", httpx.MockTransport(lidl))
    monkeypatch.setattr(api, "BACKGROUND", False)
    monkeypatch.setattr(api, "make_pdf", pdf)
    monkeypatch.setattr(api, "SYNC_HOURS", 0)
    monkeypatch.setattr(main, "pl_all", pl.all)
    monkeypatch.setattr(main, "pl_request", pl.request)
    monkeypatch.setattr(main, "client", lambda: pl)
    monkeypatch.setattr(main, "pdf_layout_text", no_layout)
    with main.db() as con:
        for t in ("receipts", "receipt_items", "receipt_accounts"):
            con.execute(f"DELETE FROM {t}")
        con.execute("DELETE FROM settings WHERE key LIKE 'lidl_%' OR key LIKE 'receipt_%' OR key = 'category_tag_ids'")
    main._meta_cache.update(t=0, data=None)
    pl.tags.append({"id": 7, "name": "Groceries"})
    with TestClient(app) as c:
        c.put("/api/settings", json={"receipt_category_tag_id": 7, "category_tag_ids": [7], "lidl_from_date": "2026-11-01"})
        yield c, lidl, pl
    main._meta_cache.update(t=0, data=None)
    with main.db() as con:
        con.execute("DELETE FROM settings WHERE key LIKE 'lidl_%' OR key LIKE 'receipt_%' OR key = 'category_tag_ids'")


def connect(c):
    url = c.post("/api/receipts/lidl/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = c.post("/api/receipts/lidl/complete", json={"redirect_url": f"com.lidlplus.app://callback?code=C1&state={state}"})
    assert r.status_code == 200, r.text


def test_sign_in_rejects_a_foreign_state_and_hides_the_token(env):
    c, lidl, _ = env
    c.post("/api/receipts/lidl/connect")
    r = c.post("/api/receipts/lidl/complete", json={"redirect_url": "com.lidlplus.app://callback?code=C1&state=wrong"})
    assert r.status_code == 400 and not lidl.used
    assert c.post("/api/receipts/lidl/complete", json={"redirect_url": "nonsense"}).status_code == 400
    connect(c)
    assert lidl.used[0]["grant_type"] == "authorization_code" and lidl.used[0]["code_verifier"]
    status = c.get("/api/receipts/status")
    assert status.json()["lidl"]["connected"] and "refresh-1" not in status.text and "access-1" not in status.text
    assert "refresh-1" not in c.get("/api/settings").text


def test_lidl_receipt_reaches_paperless_once(env):
    c, lidl, pl = env
    connect(c)
    lidl.tickets.append(ticket("OLD", "2026-10-01"))          # before the start date
    assert c.post("/api/receipts/lidl/sync").json() == {"added": 1}
    assert [f["grant_type"] for f in lidl.used] == ["authorization_code"]            # the sign-in token is used as it is
    assert lidl.detail_paths == ["/api/v3/BE/tickets/T1"]
    assert asyncio.run(api.process()) == {"linked": 1}
    (data, files), = pl.uploads
    assert data["created"] == "2026-11-12" and "7" in data["tags"] and files["document"][2] == "application/pdf"
    assert pl.docs[500]["custom_fields"] == [{"field": 1, "value": "EUR6.20"}]
    assert c.post("/api/receipts/lidl/sync").json() == {"added": 0}
    asyncio.run(api.process())
    assert len(pl.uploads) == 1
    month = c.get("/api/receipts", params={"month": "2026-11"}).json()
    assert month["chains"]["lidl"] == {"count": 1, "total": 6.20, "discount": 0.5}
    assert month["receipts"][0]["items"][0]["name"] == "Lait demi-écrémé" and month["receipts"][0]["url"].endswith("/documents/500/details")


def test_an_expired_access_token_is_renewed_once_and_the_new_tokens_are_kept(env):
    c, lidl, _ = env
    lidl.expires_in = 30                          # expires within the safety margin
    connect(c)
    lidl.tickets = []
    assert c.post("/api/receipts/lidl/sync").status_code == 200
    assert lidl.used[-1] == {"grant_type": "refresh_token", "refresh_token": "refresh-1"}
    assert api.account()["refresh_token"] == "refresh-2" and api.account()["access_token"] == "access-2"


def test_a_refused_renewal_asks_to_sign_in_again_and_names_the_step(env):
    c, lidl, _ = env
    connect(c)
    api._set_account(access_expires=0)
    assert c.post("/api/receipts/lidl/sync").status_code == 502
    lidl_state = c.get("/api/receipts/status").json()["lidl"]
    assert lidl_state["login_required"] and lidl_state["error"] == "token renewal: HTTP 400 invalid_grant"


def test_the_older_ticket_service_is_the_fallback(env):
    c, lidl, _ = env
    lidl.only_v2 = True
    connect(c)
    assert c.post("/api/receipts/lidl/sync").json() == {"added": 1}
    assert lidl.detail_paths == ["/api/v3/BE/tickets/T1", "/api/v2/BE/tickets/T1"]


def test_a_table_of_the_first_version_gets_the_new_columns():
    with main.db() as con:
        con.execute("DROP TABLE receipt_accounts")
        con.execute("CREATE TABLE receipt_accounts (chain TEXT PRIMARY KEY, refresh_token TEXT, status TEXT NOT NULL DEFAULT 'pending', "
                    "state TEXT, verifier TEXT, last_sync TEXT, last_error TEXT, next_allowed REAL, synced_from TEXT)")
    api.init_tables()
    api._set_account(access_token="x", access_expires=1.0)
    assert api.account()["access_token"] == "x"
    with main.db() as con:
        con.execute("DELETE FROM receipt_accounts")


HTML_RECEIPT = """<span id="purchase_list_line_1" class="currency">ARTICLE EUR</span>
<span id="purchase_list_line_2" class="article" data-art-id="008" data-art-quantity="0,792" data-unit-price="1,39" data-art-description="Bananes">Bananes</span>
<span id="purchase_list_line_2" class="article" data-art-id="008"><span class="css_bold">   1,10 B</span></span>
<span id="purchase_list_line_3" class="article" data-art-id="008">0,792 kg x 1,39 EUR/kg</span>
<span id="purchase_list_line_4" class="article" data-art-id="050" data-art-description="Ponceuse-050">Ponceuse 49,99 A</span>
<span id="purchase_list_line_5" class="discount">Remise Lidl Plus   -20,00</span>
<span id="purchase_list_line_6" class="article">Vidange   -3,90</span>
<span id="other">Total 27,19</span>"""


def test_lidl_html_receipt():
    r = rc.from_lidl_ticket({"id": "H1", "date": "2026-11-12T10:00:00+01:00", "totalAmount": 27.19, "htmlPrintedReceipt": HTML_RECEIPT})
    assert r.ok, r.warnings
    assert [(i.name, i.amount, i.discount) for i in r.items] == [("Bananes", 1.10, 0), ("Ponceuse", 49.99, 20.0), ("Vidange", -3.90, 0)]
    assert r.items[0].is_weight and r.items[0].qty == 0.792


def test_an_earlier_start_date_imports_the_older_receipts(env):
    c, lidl, _ = env
    connect(c)
    lidl.tickets.append(ticket("OLD", "2026-10-01"))
    c.post("/api/receipts/lidl/sync")
    c.put("/api/settings", json={"lidl_from_date": "2026-09-01"})
    assert c.post("/api/receipts/lidl/sync").json() == {"added": 1}


def test_email_receipt_gets_amount_and_tags_but_keeps_a_manual_amount(env):
    c, _, pl = env
    pl.add(10, title="Votre ticket Delhaize", content=DELHAIZE_FR)
    pl.add(11, title="Colruyt kasticket", content=COLRUYT_NL, custom_fields=[{"field": 1, "value": "EUR13.00"}])
    pl.add(12, title="Delhaize newsletter", content="Nos promos")
    r = c.post("/api/receipts/scan").json()
    assert (r["parsed"], r["ok"]) == (3, 2)
    assert pl.docs[10]["custom_fields"] == [{"field": 1, "value": "EUR4.11"}] and 7 in pl.docs[10]["tags"]
    assert pl.docs[10]["created"] == "2026-11-14" and pl.docs[10]["correspondent"]
    assert pl.docs[11]["custom_fields"] == [{"field": 1, "value": "EUR13.00"}]                 # set by the user
    assert not any(doc_id == 12 for doc_id, _ in pl.patches)
    status = c.get("/api/receipts/status").json()
    assert status["counts"]["delhaize"] == {"linked": 1, "unrecognised": 1} and status["problems"][0]["doc_id"] == 12


def test_the_same_purchase_twice_counts_once_and_deleted_documents_are_forgotten(env):
    c, _, pl = env
    pl.add(10, title="Delhaize mail", content=DELHAIZE_FR)
    pl.add(11, title="Delhaize attachment", content=DELHAIZE_FR)
    c.post("/api/receipts/scan")
    assert c.get("/api/receipts/status").json()["counts"]["delhaize"] == {"linked": 1, "duplicate": 1}
    assert pl.docs[11]["custom_fields"] == []
    del pl.docs[11]
    c.post("/api/receipts/scan")
    assert c.get("/api/receipts/status").json()["counts"]["delhaize"] == {"linked": 1}


def test_a_date_far_from_the_document_date_is_not_written_back(env):
    c, _, pl = env
    pl.add(10, title="Delhaize", content=DELHAIZE_FR, created="2026-12-30")
    c.post("/api/receipts/scan")
    assert pl.docs[10]["created"] == "2026-12-30" and pl.docs[10]["custom_fields"]


def test_a_failed_upload_is_kept_and_retried(env, monkeypatch):
    c, _, pl = env

    async def broken(r, folder):
        raise FileNotFoundError("soffice")

    working = api.make_pdf
    monkeypatch.setattr(api, "make_pdf", broken)
    connect(c)
    c.post("/api/receipts/lidl/sync")
    assert asyncio.run(api.process()) == {"pending_upload": 1} and not pl.uploads
    assert "soffice" in c.get("/api/receipts/status").json()["problems"][0]["error"]
    monkeypatch.setattr(api, "make_pdf", working)
    assert asyncio.run(api.process()) == {"linked": 1}


def test_permissions():
    viewer = {"perms": {"budget": "view"}}
    assert auth.allowed(viewer, "/api/receipts", "GET") and not auth.allowed(viewer, "/api/receipts/scan", "POST")
    assert not auth.allowed({"perms": {"budget": "edit"}}, "/api/receipts/lidl/connect", "POST")

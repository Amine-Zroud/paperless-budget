"""API: upload bank statement PDFs from the app – they are stored in Paperless and imported at once."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from . import bank, bank_belfius
from . import main as core
from .i18n import _t

router = APIRouter()

TYPE_NAME = "Bank statement"           # Paperless document type of uploaded statements
MAX_SIZE = 15 * 1024 * 1024
WAIT_SECONDS, POLL_SECONDS = 90, 2     # how long to wait for Paperless to consume an upload


async def pdf_text(data: bytes) -> str:
    """Layout text of the uploaded file, to check it before anything is stored in Paperless."""
    if not shutil.which("pdftotext"):
        raise HTTPException(500, _t("pdftotext (poppler-utils) is missing on the server."))
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        try:
            res = await asyncio.to_thread(subprocess.run, ["pdftotext", "-layout", f.name, "-"], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            return ""
    return res.stdout.decode("utf-8", "replace")


async def _ensure(kind: str, meta_key: str, name: str) -> int:
    """Id of the document type / correspondent with this name; created in Paperless if missing."""
    meta = await core.get_meta(force=True)
    hit = next((x for x in meta[meta_key] if x["name"].strip().lower() == name.lower()), None)
    if hit:
        return hit["id"]
    res = await core.pl_request("POST", f"/api/{kind}/", json={"name": name, "matching_algorithm": 0})
    await core.get_meta(force=True)
    return res["id"]


async def _statement_type() -> int:
    """The document type for uploads – also entered in the settings, so these documents never count as an expense."""
    type_id = await _ensure("document_types", "document_types", TYPE_NAME)
    configured = core.get_settings()["statement_document_type_ids"]
    if type_id not in configured:
        with core.db() as con:
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('statement_document_type_ids', ?)",
                        (json.dumps(configured + [type_id]),))
    return type_id


async def _wait_for(task_id: str) -> dict:
    for _ in range(max(1, int(WAIT_SECONDS / max(POLL_SECONDS, 0.01)))):
        task = await core.paperless_task(task_id)
        if task["doc_id"] or task["error"]:
            return task
        await asyncio.sleep(POLL_SECONDS)
    return {"doc_id": None, "error": None, "duplicate": False}


@router.post("/api/statements/upload")
async def upload_statement(request: Request, filename: str = "statement.pdf"):
    """Body = the PDF file. Result: status "imported" (with the numbers of `parse_one`) or "processing"."""
    data = await request.body()
    if not data.startswith(b"%PDF"):
        raise HTTPException(400, _t("Only PDF files can be uploaded."))
    if len(data) > MAX_SIZE:
        raise HTTPException(413, _t("The file is too large (at most {mb} MB).", mb=MAX_SIZE // 1024 // 1024))
    text = await pdf_text(data)
    if not bank.parse_any(text):
        raise HTTPException(422, _t("No transactions found – this is not a supported bank statement. Nothing was uploaded."))

    name = re.sub(r"[^\w.\- ]", "_", Path(filename).name).strip() or "statement.pdf"
    name = name if name.lower().endswith(".pdf") else f"{name}.pdf"
    type_id = await _statement_type()
    form = {"title": Path(name).stem[:120], "document_type": str(type_id)}
    if bank_belfius.looks_like(text):
        info = bank_belfius.meta(text)
        iban, day, number = info.get("iban", ""), info.get("date"), info.get("number")
        form["correspondent"] = str(await _ensure("correspondents", "correspondents", "Belfius"))
        if iban and day:
            form["title"] = f"Belfius statement {iban[:4]}…{iban[-4:]} {day}" + (f" ({number:05d})" if number else "")
            form["created"] = day
    res = await core.client().post("/api/documents/post_document/", data=form, files={"document": (name, data, "application/pdf")})
    if res.status_code >= 400:
        raise HTTPException(502, _t("Upload to Paperless failed ({err}).", err=res.status_code))

    task = await _wait_for(res.text.strip().strip('"'))
    if task["error"]:
        raise HTTPException(502, _t("Paperless could not process the file: {err}", err=task["error"]))
    if not task["doc_id"]:
        return {"status": "processing", "title": form["title"]}
    if task["duplicate"]:                                       # already there: import that document
        doc = await core.pl_request("GET", f"/api/documents/{task['doc_id']}/")
        if not doc.get("document_type"):
            await core.pl_request("PATCH", f"/api/documents/{task['doc_id']}/", json={"document_type": type_id})
    return {"status": "imported", "duplicate": task["duplicate"], **await core.parse_one(task["doc_id"])}

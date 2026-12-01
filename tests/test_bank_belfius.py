"""Belfius statements: reader and upload. The statement below is synthetic (invented names, accounts and amounts).

Real statements can be kept as `pdftotext -layout` text in tests/private_fixtures/belfius/ (git-ignored).
"""
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app            # import main first: it registers the API modules (circular by design)
from app import bank, bank_belfius as bb, main, statements_api as api

OWN, OTHER = "BE00 1111 2222 3333", "BE00444455556666"

HEADER = """Belfius Banque SA                                                     0123456789abcdef
Place Charles Rogier 11 - 1210 Bruxelles
IBAN: BE23 0529 0064 6991 - BIC: GKCCBEBB
Belfius Contact 02 222 12 01
"""
SEPARATOR = f"-------------------------                        {OWN}   -------------------------"

STATEMENT = f"""{HEADER}
                                                                                COMPTE TEST
Jean Exemple                                                  DATE :               28-05-2026
1000 BRUXELLES                                                PAGE :                           5/1

-----------------                       {OWN}   BIC: GKCCBEBB     ------------------

SOLDE AU               28-04-2026                              EUR                             +1.000,00

0177 30-04-2026 (VAL. 29-04-2026)                                                              +2.500,50
  VERSEMENT DE BE99 0000 0000 0001 ACME SA
  0123456789 /A/ 300426 SALAIRE REF. :
  00000000000000000000000000000000001 VERS
  BE00 1111 2222 3333 JEAN EXEMPLE

0178 02-05-2026 (VAL. 01-05-2026)                                                              -     76,99
  BANCONTACT - ACHAT - SHOP. ONE - 3000 LEUVEN BE -
  01/05/26 11:38 - VIA INTERNET - CARTE 1111 11XX XXXX
  4321 - Jean Exemple
{HEADER}
                                                     28-05-2026                                           5/2

{SEPARATOR}

0179 02-05-2026 (VAL. 02-05-2026)                                                              -    423,00
  VIREMENT INSTANTANE BELFIUS MOBILE - VOIR ANNEXE

0180 03-05-2026 (VAL. 03-05-2026)                                                              -    100,00
  VIREMENT BELFIUS MOBILE VERS BE00 4444 5555 6666 Jean
  Epargne +++000/0000/00097+++

0181 04-05-2026 (VAL. 04-05-2026)                                                              -     30,00
  ORDRE PERMANENT 10000001 POUR BE00 7777 8888 9999 Good
  Cause asbl

0182 05-05-2026 (VAL. 05-05-2026)                                                              -     50,00
  RETRAIT D'ESPECES AVEC CARTE N° 1111 2222 3333 4321 -
  Jean Exemple AU SSB LE 05/05 11:26
SOLDE AU   28-05-2026 20:38              EUR                    +2.820,51
CE PRODUIT ENTRE EN LIGNE DE COMPTE POUR LA PROTECTION DES DEPOTS.
{HEADER}
                                                     28-05-2026                                           5/3

ANNEXE AU MOUVEMENT 179
{SEPARATOR}
      EXPLICATION DU RETRAIT DE               423,00 EUR      02-05-2026
      DONNEUR D'ORDRE : {OWN}
      Jean Exemple
      BENEFICIAIRE    : BE00 6666 5555 4444
      Notaire Dupont

      COMMUNICATION                     : Dossier 12
{HEADER}
COMMUNICATION PRODUIT
{SEPARATOR}
      0001 02-05-2026 (VAL. 02-05-2026)                                                       -      9,99
"""


def collapsed(text):
    return re.sub(r"[^\S\n]+", " ", text)                     # as Paperless stores it


def test_transactions_are_read_and_verified():
    b = bank.parse_any(STATEMENT)
    assert [(x.date, x.amount) for x in b] == [("2026-04-30", 2500.50), ("2026-05-02", -76.99), ("2026-05-02", -423.0),
                                               ("2026-05-03", -100.0), ("2026-05-04", -30.0), ("2026-05-05", -50.0)]
    assert all(x.sign_source == "saldo" for x in b)
    assert [x.merchant for x in b] == ["ACME SA", "SHOP. ONE", "Notaire Dupont", "Jean Epargne", "Good Cause asbl", "Retrait d'espèces"]
    assert b[1].card == "4321" and b[5].card == "4321" and b[0].card == ""


def test_text_keeps_the_counterparty_but_not_the_own_account():
    b = bank.parse_any(STATEMENT)
    assert not any(OWN.replace(" ", "") in x.text.replace(" ", "") for x in b)
    assert "BE99 0000 0000 0001 ACME SA" in b[0].text and " VERS " not in b[0].text
    assert "BE00 4444 5555 6666" in b[3].text
    assert "Notaire Dupont" in b[2].text and "Dossier 12" in b[2].text
    assert not any("Belfius Banque" in x.text or "SOLDE" in x.text or "PROTECTION" in x.text for x in b)


def test_account_balances_and_number():
    assert bb.meta(STATEMENT) == {"iban": "BE00111122223333", "date": "2026-05-28", "number": 5, "opening": 1000.0, "closing": 2820.51}


def test_collapsed_whitespace_gives_the_same_transactions():
    assert [(x.hash, x.text) for x in bb.parse(collapsed(STATEMENT))] == [(x.hash, x.text) for x in bb.parse(STATEMENT)]
    assert len({x.hash for x in bb.parse(STATEMENT)}) == 6


def test_a_missing_amount_is_marked_unverified():
    b = bb.parse(STATEMENT.replace("-     76,99", "-     76,98"))
    assert len(b) == 6 and all(x.sign_source == "stichwort" for x in b)


def test_other_documents_are_ignored():
    assert bb.parse("Belfius\nOffre de crédit\nTotal 10,00") == [] and bb.parse("") == []


PRIVATE = sorted((Path(__file__).parent / "private_fixtures" / "belfius").glob("*.txt"))


@pytest.mark.skipif(not PRIVATE, reason="no local real statements")
def test_real_statements_all_verify():
    for f in PRIVATE:
        b = bb.parse(f.read_text(encoding="utf-8"))
        assert b and all(x.sign_source == "saldo" for x in b), f.name


# ---------------------------------------------------------------- upload
class Paperless:
    def __init__(self):
        self.docs, self.types, self.corr, self.uploads, self.patches = {}, [{"id": 2, "name": "Credit card statement"}], [], [], []
        self.task = [{"status": "SUCCESS", "related_document": "700"}]
        self.content = STATEMENT

    async def all(self, path, params=None):
        return {"/api/document_types/": self.types, "/api/correspondents/": self.corr}.get(path, [])

    async def request(self, method, path, **kw):
        if method == "POST":
            items = self.types if "document_types" in path else self.corr
            items.append({"id": 100 + len(items), "name": kw["json"]["name"]})
            return items[-1]
        if path == "/api/tasks/":
            return self.task
        doc_id = int(path.strip("/").split("/")[-1])
        if method == "PATCH":
            self.patches.append((doc_id, kw["json"]))
        return {"id": doc_id, "title": "doc", "content": self.content, "document_type": None}

    async def post(self, path, data=None, files=None):
        self.uploads.append((data, files))
        return httpx.Response(200, json="task-1")


@pytest.fixture()
def env(monkeypatch):
    pl = Paperless()

    async def text(data):
        return pl.content

    async def no_layout(doc_id):
        return ""

    monkeypatch.setattr(main, "pl_all", pl.all)
    monkeypatch.setattr(main, "pl_request", pl.request)
    monkeypatch.setattr(main, "client", lambda: pl)
    monkeypatch.setattr(main, "pdf_layout_text", no_layout)
    monkeypatch.setattr(api, "pdf_text", text)
    monkeypatch.setattr(api, "WAIT_SECONDS", 0)

    def clean():
        with main.db() as con:
            for t in ("transactions", "statements", "own_accounts", "rules"):
                con.execute(f"DELETE FROM {t}")
            con.execute("DELETE FROM settings WHERE key LIKE 'statement_%'")
        main._meta_cache.update(t=0, data=None)

    clean()
    with TestClient(app) as c:
        c.put("/api/settings", json={"statement_document_type_ids": [2]})
        yield c, pl
    clean()


def upload(c, body=b"%PDF-test", name="BE00_20260528_00005.pdf"):
    return c.post(f"/api/statements/upload?filename={name}", content=body, headers={"Content-Type": "application/pdf"})


def old_transfer(status="open"):
    with main.db() as con:
        con.execute("INSERT INTO transactions(statement_doc_id, hash, date, text, amount, status) VALUES (-1, ?, '2026-05-03', ?, 100, ?)",
                    (f"old-{status}", "From Jean · IBAN BE00111122223333", status))


def statuses():
    with main.db() as con:
        return {r["hash"]: r["status"] for r in con.execute("SELECT hash, status FROM transactions WHERE statement_doc_id = -1")}


def test_upload_stores_the_file_and_imports_it(env):
    c, pl = env
    r = upload(c)
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["found"], r.json()["added"], r.json()["unchecked"]) == ("imported", 6, 6, 0)
    (data, files), = pl.uploads
    type_id = next(t["id"] for t in pl.types if t["name"] == "Bank statement")
    assert data == {"title": "Belfius statement BE00…3333 2026-05-28 (00005)", "created": "2026-05-28", "document_type": str(type_id),
                    "correspondent": str(pl.corr[0]["id"])}
    assert pl.corr[0]["name"] == "Belfius" and files["document"][0] == "BE00_20260528_00005.pdf"
    assert c.get("/api/settings").json()["statement_document_type_ids"] == [2, type_id]
    with main.db() as con:
        assert [x["iban"] for x in con.execute("SELECT iban FROM own_accounts")] == ["BE00111122223333"]
        assert con.execute("SELECT COUNT(*) FROM transactions WHERE status = 'ignored'").fetchone()[0] == 0   # salary etc. stay
    again = upload(c).json()
    assert again["added"] == 0 and len(pl.types) == 2 and c.get("/api/settings").json()["statement_document_type_ids"] == [2, type_id]


def test_earlier_transfers_to_the_account_are_ignored_only_the_first_time(env):
    c, _ = env
    old_transfer()
    upload(c)
    assert statuses() == {"old-open": "ignored"}
    with main.db() as con:
        con.execute("UPDATE transactions SET status = 'open' WHERE hash = 'old-open'")      # the user reopens it
    upload(c)
    assert statuses() == {"old-open": "open"}


def test_other_files_are_rejected_before_anything_is_stored(env):
    c, pl = env
    assert upload(c, body=b"hello").status_code == 400
    pl.content = "A letter"
    assert upload(c).status_code == 422
    assert not pl.uploads and len(pl.types) == 1


def test_a_duplicate_imports_the_existing_document(env):
    c, pl = env
    pl.task = [{"status": "FAILURE", "result": "x.pdf: Not consuming x.pdf: It is a duplicate of Statement (#42)."}]
    r = upload(c).json()
    assert r["duplicate"] and r["doc_id"] == 42 and r["added"] == 6 and pl.patches[0][0] == 42


def test_slow_or_failing_processing_is_reported(env):
    c, pl = env
    pl.task = [{"status": "STARTED"}]
    assert upload(c).json()["status"] == "processing"
    pl.task = [{"status": "FAILURE", "result": "OCR failed"}]
    r = upload(c)
    assert r.status_code == 502 and "OCR failed" in r.json()["detail"]

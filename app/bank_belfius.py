"""Belfius account statements ("extrait de compte", French): PDF text -> transactions.

Without dependency on FastAPI/Paperless so that it can be tested in isolation.

Layout:
    SOLDE AU               01-01-2030                  EUR        +       0,00      <- opening balance
    0001 03-01-2030 (VAL. 02-01-2030)                              +     10,00      <- number, date, value date, amount
      VERSEMENT INSTANTANE DE BE.. NAME VERS BE.. (own account)                    <- description, one or more lines
    SOLDE AU   31-01-2030 12:00              EUR                   +     10,00      <- closing balance
Every page starts with the bank's header down to a dashed line with the account number. Pages after the closing balance
("COMMUNICATION PRODUIT") are ignored. The sum of the transactions must equal closing − opening balance.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Optional

from .bank import Booking

AMOUNT = r"([+-])\s*(\d{1,3}(?:[. ]?\d{3})*,\d{2})"
BOOKING_RE = re.compile(rf"^(\d{{4}})\s+(\d\d-\d\d-\d{{4}})\s*\(VAL\.?\s*\d\d-\d\d-\d{{4}}\)\s*{AMOUNT}$")
BALANCE_RE = re.compile(rf"^SOLDE AU\s+\d\d-\d\d-\d{{4}}(?:\s+\d\d:\d\d)?\s+EUR\s*{AMOUNT}")
ACCOUNT_RE = re.compile(r"-{5,}\s*([A-Z]{2}\d{2}(?: ?\d{4}){3})\b.*-{3,}")
HEADER_RE = re.compile(r"^Belfius Banque SA\b")
IBAN = r"[A-Z]{2}\d{2}(?: ?\d{4}){3,5}(?: ?\d{1,3}\b)?"
CARD_RE = re.compile(r"\bCARTE(?: N°)? (?:[\dX]{4} ){3}(\d{4})\b")
# where the counterparty's name ends and references or messages begin
NAME_END_RE = re.compile(r"\s+(?:\+\+\+|REF\.|Payconiq\b|Wero\b|/[A-Z]/|INSZ\b|COMMUNICATION\b|\d{6,}\b|(?=[A-Za-z]*\d)[A-Za-z\d]{16,}\b).*")


def _num(sign: str, value: str) -> float:
    return (-1 if sign == "-" else 1) * float(re.sub(r"[. ]", "", value).replace(",", "."))


def _iso(d: str) -> Optional[str]:
    try:
        dd, mm, yy = (int(x) for x in d.split("-"))
        return date(yy, mm, dd).isoformat()
    except ValueError:
        return None


def _lines(text: str) -> list[str]:
    return [l for l in (re.sub(r"\s+", " ", x).strip() for x in (text or "").splitlines()) if l]


def looks_like(text: str) -> bool:
    return "belfius" in (text or "").lower() and any(BOOKING_RE.match(l) or BALANCE_RE.match(l) for l in _lines(text))


def meta(text: str) -> dict:
    """Account (IBAN without spaces), statement date and number, opening and closing balance – as far as found."""
    out: dict = {}
    for line in _lines(text):
        if "iban" not in out and (m := ACCOUNT_RE.search(line)):
            out["iban"] = m[1].replace(" ", "")
        if "date" not in out and (m := re.search(r"\bDATE ?: ?(\d\d-\d\d-\d{4})", line)):
            out["date"] = _iso(m[1])
        if "number" not in out and (m := re.search(r"\bPAGE ?: ?(\d+) ?/ ?\d+", line)):
            out["number"] = int(m[1])
        if m := BALANCE_RE.match(line):
            key = "closing" if "opening" in out else "opening"
            out.setdefault(key, _num(m[1], m[2]))
    return out


def _without_own_account(text: str, iban: str) -> str:
    """The own account number must not stay in the text: the app treats texts naming an own account as internal transfers."""
    if not iban:
        return text
    own = r"\s?".join(iban)
    text = re.sub(rf"\bVERS {own}\b.*$", "", text)                       # "… VERS <own account> <own name>" of credits
    text = re.sub(rf"\b(?:AVEC|SUR) VOTRE COMPTE DE PAIEMENT {own}", "", text)
    return re.sub(r"\s+", " ", re.sub(own, "", text)).strip()


def merchant(text: str) -> str:
    """The shop or counterparty, for category rules."""
    if re.match(r"(?:BANCONTACT -? ?)?RETRAIT D'ESPECES", text):
        return "Retrait d'espèces"
    if text.startswith("DEPOT ESPECES"):
        return "Dépôt d'espèces"
    patterns = (
        r"^BANCONTACT -? ?ACHAT(?: ESSENCE| CARBURANT)? ?- (.+?)(?: - |$)",
        r"^PAIEMENT DEBITMASTERCARD \d\d/\d\d (.+?)(?: [A-Z]{2})? [\d.]+,\d\d [A-Z]{3}\b",
        r"^VOTRE DOMICILIATION .*? POUR (.+?)(?: COMMUNICATION| REFERENCE|$)",
        r"^PAIEMENT VIA .*? A (.+?) LE \d\d/",
        r"^APP BANCONTACT .*? - (.+?)(?:P2P MOBILE)?(?: - |$)",
        r"^ARGENT RECU .*? LE \d\d/\d\d/\d{4} (.+)$",
        rf"\b(?:VERS|DE|DU|POUR) {IBAN} (.+)$",
        r"^ACHAT VIA WERO (.+)$",
    )
    for p in patterns:
        if m := re.search(p, text):
            name = NAME_END_RE.sub("", m[1]).strip(" -")
            if name:
                return name[:60]
    return text[:60]


def annex(lines: list[str], number: str, own: str) -> tuple[str, str]:
    """"VOIR ANNEXE": the counterparty and message are on a separate page ("ANNEXE AU MOUVEMENT 16").
    Returns (counterparty name, text to add to the transaction)."""
    start = next((i for i, l in enumerate(lines) if re.match(rf"ANNEXE AU MOUVEMENT 0*{int(number)}\b", l)), None)
    if start is None:
        return "", ""
    party = account = message = ""
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.startswith("ANNEXE AU MOUVEMENT") or HEADER_RE.match(line) or BALANCE_RE.match(line):
            break
        m = re.match(rf"(?:BENEFICIAIRE|DONNEUR D'ORDRE) ?: ?({IBAN})", line)
        if m and m[1].replace(" ", "") != own and i + 1 < len(lines):
            account, party = m[1], lines[i + 1]
        elif m := re.match(r"COMMUNICATION ?: ?(.+)", line):
            message = m[1]
    return party, " · ".join(x for x in (f"{account} {party}".strip(), message) if x)


def parse(text: str, doc_id: int = 0) -> list[Booking]:
    if not looks_like(text):
        return []
    info, lines = meta(text), _lines(text)
    raws: list[dict] = []
    opened = header = False
    for line in lines:
        if m := BOOKING_RE.match(line):
            header = False
            if day := _iso(m[2]):
                raws.append({"number": m[1], "date": day, "amount": _num(m[3], m[4]), "lines": []})
        elif BALANCE_RE.match(line):
            if opened:                      # closing balance: what follows is information from the bank
                break
            opened, header = True, False
        elif HEADER_RE.match(line):
            header = True
        elif header:
            header = not ACCOUNT_RE.search(line)
        elif raws and not ACCOUNT_RE.search(line):
            raws[-1]["lines"].append(line)

    verified = "opening" in info and "closing" in info and \
        abs(info["opening"] + sum(r["amount"] for r in raws) - info["closing"]) < 0.005
    bookings = []
    for r in raws:
        full = " ".join(r["lines"])
        shown = _without_own_account(full, info.get("iban", ""))
        card = CARD_RE.search(full)
        name = merchant(shown)
        if "VOIR ANNEXE" in shown:
            party, detail = annex(lines, r["number"], info.get("iban", ""))
            if detail:
                shown, name = f"{shown} · {detail}", party[:60] or name
        b = Booking(date=r["date"], text=shown[:600], amount=round(r["amount"], 2), sign_source="saldo" if verified else "stichwort",
                    merchant=name, card=card[1] if card else "")
        # account, year (in the date) and running number identify a transaction, independent of how the text was read
        b.hash = hashlib.sha1(f"belfius|{info.get('iban', '')}|{b.date}|{r['number']}|{b.amount:.2f}".encode()).hexdigest()
        bookings.append(b)
    return bookings

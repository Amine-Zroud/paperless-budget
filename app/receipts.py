"""Supermarket e-receipts (Lidl Plus tickets, Colruyt and Delhaize e-mails): read them into one common shape.

Without dependency on FastAPI/Paperless so that it can be tested in isolation. A receipt is only `ok` when the line
amounts add up to the printed total – otherwise it is reported as "not verified" instead of guessing.

The Lidl ticket fields and the e-mail layouts are based on public information and may need adjusting to real samples.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date
from html.parser import HTMLParser
from typing import Any, Optional

CHAINS = {"lidl": "Lidl", "colruyt": "Colruyt", "delhaize": "Delhaize"}
EMAIL_CHAINS = ("colruyt", "delhaize")
TOLERANCE = 0.02


@dataclass
class Item:
    name: str
    amount: float                      # line amount before the discount
    qty: Optional[float] = None
    unit_price: Optional[float] = None
    discount: float = 0.0              # positive number, subtracted from `amount`
    is_weight: bool = False


@dataclass
class Receipt:
    chain: str
    external_id: str = ""
    date: Optional[str] = None         # ISO
    time: Optional[str] = None
    store: str = ""
    total: Optional[float] = None
    currency: str = "EUR"
    items: list[Item] = field(default_factory=list)
    ok: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def discount_total(self) -> float:
        return round(sum(i.discount for i in self.items) - sum(i.amount for i in self.items if i.amount < 0), 2)

    def as_dict(self) -> dict:
        return {**asdict(self), "discount_total": self.discount_total}


def money(value: Any) -> Optional[float]:
    """'2,19' / '2.19' / '1.234,56' / 2.19 / '-0,50' / '0,50-' / '€ 3,00' -> float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d,.\-]", "", str(value))
    neg = s.startswith("-") or s.endswith("-")
    s = s.strip("-")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def verify(r: Receipt) -> Receipt:
    """Set `ok`: date, total and items are present and the items add up to the total."""
    r.warnings = []
    if r.total is None:
        r.warnings.append("no total")
    if not r.date:
        r.warnings.append("no date")
    if not r.items:
        r.warnings.append("no items")
    if r.total is not None and r.items:
        diff = round(sum(i.amount - i.discount for i in r.items) - r.total, 2)
        if abs(diff) > TOLERANCE:
            r.warnings.append(f"items differ from the total by {diff:+.2f}")
    r.ok = not r.warnings
    return r


# ---------------------------------------------------------------- Lidl Plus (JSON)
def _first(d: dict, *keys: str) -> Any:
    return next((d[k] for k in keys if d.get(k) not in (None, "")), None)


def from_lidl_ticket(js: dict) -> Receipt:
    """Ticket detail of the Lidl Plus API. Numbers come as strings with a comma as decimal separator."""
    store = js.get("store")
    if isinstance(store, dict):
        name, town = str(_first(store, "name") or ""), str(_first(store, "locality", "city") or "")
        store = name if town.lower() in name.lower() else f"{name} {town}".strip()
    when = str(_first(js, "date", "ticketDate", "purchaseDate", "issueDate", "dateTime") or "")
    total = money(_first(js, "totalAmountNumeric", "totalAmount", "total", "amountTotal", "totalPrice"))
    r = Receipt(chain="lidl", external_id=str(js.get("id") or ""), date=_iso_date(when[:10]),
                time=when[11:16] or None, store=str(store or "").strip(), total=total)
    currency = js.get("currency")
    if isinstance(currency, dict):
        currency = currency.get("code")
    r.currency = str(currency or "EUR")
    lines = _first(js, "itemsLine", "itemLines", "items", "lines") or _html_lines(str(js.get("htmlPrintedReceipt") or ""))
    for raw in lines:
        if not isinstance(raw, dict):
            continue
        qty = money(raw.get("quantity"))
        unit = money(_first(raw, "currentUnitPrice", "unitPrice"))
        amount = money(_first(raw, "originalAmount", "extendedAmount", "amount"))
        if amount is None and unit is not None:
            amount = round(unit * (qty if qty is not None else 1), 2)
        if amount is None:
            continue
        discount = sum(abs(money(x.get("amount")) or 0) for x in raw.get("discounts") or [] if isinstance(x, dict))
        r.items.append(Item(name=str(_first(raw, "name", "description") or "?").strip(), amount=amount, qty=qty,
                            unit_price=unit, discount=round(discount, 2), is_weight=bool(raw.get("isWeight"))))
        deposit = raw.get("deposit")
        if isinstance(deposit, dict) and money(deposit.get("amount")):
            r.items.append(Item(name=str(deposit.get("description") or "Deposit"), amount=money(deposit.get("amount")),
                                qty=money(deposit.get("quantity")), unit_price=money(deposit.get("unitPrice"))))
    return verify(r)


class _PrintedLines(HTMLParser):
    """The printed receipt: spans with id="purchase_list_line_<n>" belong to one line; data-* attributes describe it."""

    def __init__(self):
        super().__init__()
        self.lines: dict[str, dict] = {}
        self._open: list[Optional[str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "span":
            return
        a = {k: v or "" for k, v in attrs}
        m = re.match(r"purchase_list_line_(\d+)$", a.get("id", ""))
        key = m[1] if m else (self._open[-1] if self._open else None)       # nested spans belong to the line around them
        self._open.append(key)
        if m:
            line = self.lines.setdefault(key, {"text": "", "class": set(), "data": {}})
            line["class"] |= set(a.get("class", "").split())
            line["data"].update({k: v for k, v in a.items() if k.startswith("data-")})

    def handle_endtag(self, tag):
        if tag == "span" and self._open:
            self._open.pop()

    def handle_data(self, data):
        if self._open and self._open[-1] is not None:
            self.lines[self._open[-1]]["text"] += data


def _html_lines(html: str) -> list[dict]:
    """Article lines of an HTML receipt in the shape of the JSON `itemsLine`."""
    parser = _PrintedLines()
    parser.feed(html)
    out: list[dict] = []
    current: Optional[dict] = None
    for line in parser.lines.values():
        text, data = re.sub(r"\s+", " ", line["text"]).strip(), line["data"]
        if "currency" in line["class"]:                    # column header
            continue
        article = data.get("data-art-id")
        amount = re.search(r"(-?\d[\d.,]*[.,]\d{2})\s*([A-Z])?$", text)
        if article and amount:
            name = data.get("data-art-description") or text[:amount.start()].strip()
            current = {"name": name.removesuffix(f"-{article}"), "originalAmount": amount[1], "quantity": data.get("data-art-quantity") or "1",
                       "currentUnitPrice": data.get("data-unit-price"), "article": article, "discounts": []}
            out.append(current)
        elif article:                                      # second line of a weighed article
            if current and current["article"] == article and "kg" in text.lower():
                current["isWeight"] = True
        elif amount:
            label = text[:amount.start()].strip()
            discount = "discount" in line["class"] or "data-promotion-id" in data or not line["class"]
            if discount and current and money(amount[1]) < 0:
                current["discounts"].append({"description": label, "amount": amount[1]})
            elif not discount:                             # e.g. returned deposit
                out.append({"name": label, "originalAmount": amount[1], "quantity": "1"})
                current = None
    return out


# ---------------------------------------------------------------- e-mail receipts (Colruyt, Delhaize; French and Dutch)
MONTHS = {"janvier": 1, "januari": 1, "fevrier": 2, "februari": 2, "mars": 3, "maart": 3, "avril": 4, "april": 4, "mai": 5,
          "mei": 5, "juin": 6, "juni": 6, "juillet": 7, "juli": 7, "aout": 8, "augustus": 8, "septembre": 9, "september": 9,
          "octobre": 10, "oktober": 10, "novembre": 11, "november": 11, "decembre": 12, "december": 12}
_AMOUNT = r"-?\d{1,3}(?:[ .]?\d{3})*[,.]\d{2}-?"
_TAIL = re.compile(rf"^(?P<name>.*?)\s*(?:€|EUR)?\s*(?P<amount>{_AMOUNT})\s*(?:€|EUR)?(?:\s+[A-D])?$")
_QTY = re.compile(rf"^(?P<qty>\d+(?:[,.]\d+)?)\s*(?P<unit>kg|st|pc|pcs)?\s*[x×*@]\s*(?:€\s*)?(?P<price>\d+[,.]\d{{2,3}})"
                  r"(?:\s*(?:€|EUR))?(?:\s*/\s*(?:kg|st|pc))?", re.I)
# matched against the line without accents and in lower case
_TOTAL = re.compile(r"^(?:totaa?l(?:\s+(?:a payer|te betalen|ticket|general|algemeen))?|a payer|te betalen|"
                    r"montant (?:a payer|total)|totaalbedrag|totaal bedrag)\b[^0-9%-]*$")
_STOP = re.compile(r"^(?:sous[- ]?total|subtotaal|tussentotaal)\b")
_SKIP = re.compile(r"\b(?:tva|btw|bancontact|visa|mastercard|maestro|paiement|betaling|betaald|paye|rendu|wisselgeld|terug|"
                   r"cash|especes|contant|total des (?:remises|avantages)|totaal (?:korting|voordeel)|vous avez economise|"
                   r"u bespaarde|points?|punten|solde|saldo)\b")
_DISCOUNT = re.compile(r"\b(?:remise|reduction|promo(?:tion)?|korting|voordeel|avantage|bon de reduction|kortingsbon)\b")


def _plain(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()


def _iso_date(s: str) -> Optional[str]:
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def find_date(text: str) -> Optional[str]:
    """First purchase date in the text: 2026-03-01, 01/03/2026, 01-03-26, 1 mars 2026."""
    plain = _plain(text)
    month_names = "|".join(MONTHS)
    pattern = re.compile(rf"\b(?:(\d{{4}})-(\d{{2}})-(\d{{2}})|(\d{{1,2}})([/.-])(\d{{1,2}})\5(\d{{4}}|\d{{2}})|"
                         rf"(\d{{1,2}})(?:er)?\s+({month_names})\s+(\d{{4}}))\b")
    for m in pattern.finditer(plain):
        if m[1]:
            y, mo, d = int(m[1]), int(m[2]), int(m[3])
        elif m[4]:
            d, mo, y = int(m[4]), int(m[6]), int(m[7])
            y += 2000 if y < 100 else 0
        else:
            d, mo, y = int(m[8]), MONTHS[m[9]], int(m[10])
        try:
            if 2000 <= y <= 2100:
                return date(y, mo, d).isoformat()
        except ValueError:
            continue
    return None


def parse_text(text: str, chain: str) -> Receipt:
    """Line based: item lines end with an amount and precede the first total line."""
    r = Receipt(chain=chain, date=find_date(text))
    t = re.search(r"\b([01]\d|2[0-3])[:hu]([0-5]\d)\b", text)
    r.time = f"{t[1]}:{t[2]}" if t else None
    lines = [re.sub(r"\s+", " ", l.replace("\xa0", " ")).strip(" |*") for l in text.splitlines()]
    store = re.compile(rf"\b{chain}\b", re.I)
    r.store = next((l for l in lines if store.search(l) and len(l) <= 60 and "@" not in l and "www." not in l.lower()
                    and ":" not in l), CHAINS[chain])
    pending = ""                       # an article name whose price follows on the next line
    closed = False                     # after the subtotal no more articles
    for line in lines:
        if not line:
            continue
        plain = _plain(line)
        m = _TAIL.match(line)
        label = _plain(m["name"]).strip(" :.=") if m else plain.strip(" :.=")
        if _TOTAL.match(label) and not _SKIP.search(label):
            if m:
                r.total = money(m["amount"])
                break
            pending = "\0total"
            continue
        if pending == "\0total":
            if m and not m["name"].strip():
                r.total = money(m["amount"])
                break
            pending = ""
        if _STOP.match(label):
            closed, pending = True, ""
            continue
        if _SKIP.search(label):
            pending = ""
            continue
        q = _QTY.match(line)
        if q:
            _quantity_line(r, q, line, pending)
            pending = ""
            continue
        if not m:
            pending = line if re.search(r"[A-Za-zÀ-ÿ]{3}", line) else ""
            continue
        name, amount = m["name"].strip(" :"), money(m["amount"])
        if not re.search(r"[A-Za-zÀ-ÿ]{2}", name):
            name, pending = pending, ""
        if not name or amount is None:
            continue
        pending = ""
        if _DISCOUNT.search(_plain(name)):
            if r.items:
                r.items[-1].discount = round(r.items[-1].discount + abs(amount), 2)
        elif not closed:
            qty = re.match(r"^(\d{1,2})\s*[x×]?\s+(?=[A-Za-zÀ-ÿ])", name)
            r.items.append(Item(name=name[qty.end():] if qty else name, amount=amount, qty=float(qty[1]) if qty else None))
    return verify(r)


def _quantity_line(r: Receipt, q: re.Match, line: str, pending: str) -> None:
    """'2 x 1,09 2,18' – either belongs to the name on the line before or details the previous article."""
    qty, price = money(q["qty"]), money(q["price"])
    rest = line[q.end():]
    found = re.search(_AMOUNT, rest)
    amount = money(found[0]) if found else round(qty * price, 2)
    weight = (q["unit"] or "").lower() == "kg"
    if pending and pending != "\0total":
        r.items.append(Item(name=pending, amount=amount, qty=qty, unit_price=price, is_weight=weight))
    elif r.items and abs(r.items[-1].amount - amount) <= TOLERANCE:
        r.items[-1].qty, r.items[-1].unit_price, r.items[-1].is_weight = qty, price, weight


def detect_chain(text: str) -> Optional[str]:
    plain = _plain(text or "")
    hits = [(plain.find(c), c) for c in EMAIL_CHAINS if c in plain]
    return min(hits)[1] if hits else None


# ---------------------------------------------------------------- document for Paperless (Lidl has no document of its own)
def render_docx(path: str, r: Receipt) -> None:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    eur = lambda v: f"{v:.2f}".replace(".", ",")
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name, style.font.size = "DejaVu Sans", Pt(9)
    chain = CHAINS[r.chain]
    doc.add_heading(r.store if r.store.lower().startswith(chain.lower()) else f"{chain} – {r.store}".rstrip(" –"), level=1)
    shown = date.fromisoformat(r.date).strftime("%d/%m/%Y") if r.date else "?"
    doc.add_paragraph(f"Ticket {r.external_id}\nDate: {shown} {r.time or ''}".strip())
    table = doc.add_table(rows=0, cols=3)

    def row(name: str, detail: str, amount: str) -> None:
        cells = table.add_row().cells
        for cell, value in zip(cells, (name, detail, amount)):
            cell.text = value
        cells[2].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT

    for i in r.items:
        detail = f"{i.qty:g}{' kg' if i.is_weight else ''} x {eur(i.unit_price)}" if i.qty and i.unit_price is not None else ""
        row(i.name, detail, eur(i.amount))
        if i.discount:
            row("   Remise / Korting", "", "-" + eur(i.discount))
    total = doc.add_paragraph()
    total.add_run(f"Total {r.currency}: {eur(r.total or 0)}").bold = True
    doc.save(path)

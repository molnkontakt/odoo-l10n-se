"""Wizard to import deposit details — Bankgirot Insättningsuppgifter (XLSX) or the bank's
ISO 20022 camt.054 notification — and enrich existing bank statement lines with payer
details + invoice matches.

The Swedbank CSV import creates one bank line per Bankgiro deposit (a daily
sum). Bankgirot's "Insättningsuppgifter" XLSX has the detailed breakdown
(sender, payment reference, amount per invoice). This wizard correlates the
two so each bank line gets:
  - partner_id set if a single sender / unique partner can be resolved
  - chatter message with the per-invoice breakdown and matched invoice IDs
"""

import base64
import codecs
import datetime
import io
import logging
import math
import re

from lxml import etree

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain

logger = logging.getLogger(__name__)


# ── Bankgirot file parser ───────────────────────────────────────────────

def parse_bankgirot_xlsx(file_bytes):
    """Parse a single Bankgirot Insättningsuppgift .xlsx file.
    Returns: {"date": "YYYY-MM-DD", "total": float, "details": [
        {"sender": str, "ref": str, "bg": str, "amount": float}, ...
    ]}
    """
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))

    date = None
    total = None
    receiver_bg = None
    details = []
    in_details = False

    for row in rows:
        if not row:
            continue
        cells = [c if c is not None else "" for c in row]
        if isinstance(cells[0], (datetime.date, datetime.datetime)):  # a real Excel date cell
            cells[0] = cells[0].strftime("%Y-%m-%d")
        # Date row: first cell is an ISO date (raden under "Datum, Bankkontonummer, Bankgironummer, Mottagare")
        if isinstance(cells[0], str) and re.match(r"^\d{4}-\d{2}-\d{2}", cells[0]):
            if date is None:
                date = cells[0][:10]
            if len(cells) > 2 and re.match(r"^\d{3,4}-\d{4}$", str(cells[2]).strip()):
                receiver_bg = str(cells[2]).strip()
        # Total row: "TOTALT" står i kolumn 2 och beloppet i kolumn 1 – som TEXT i svenskt format
        # ("2\xa0000,00") i Bankgirots export via internet, så float() rakt av gav None och
        # "Saknar datum eller totalbelopp" (2026-09-14).
        if any(str(c).strip() == "TOTALT" for c in cells):
            for c in cells:
                val = _to_number(c)
                if val is not None and str(c).strip() != "TOTALT" and not _looks_like_count(c):
                    total = val
                    break
        # Details start after Avsändare header
        if cells[0] == "Avsändare":
            in_details = True
            continue
        if in_details and isinstance(cells[0], str) and cells[0].strip() and not cells[0].startswith("©"):
            sender = cells[0].strip()
            ref = _cell_text(cells[2]) if len(cells) > 2 else ""
            bg = _cell_text(cells[3]) if len(cells) > 3 else ""
            amount = _to_number(cells[4]) if len(cells) > 4 else None
            message = str(cells[7]).strip() if len(cells) > 7 else ""
            if amount and amount > 0:
                details.append({"sender": sender, "ref": ref, "bg": bg, "amount": amount, "message": message})

    if total is None and details:
        total = round(sum(d["amount"] for d in details), 2)
    return {"date": date, "total": total, "details": details, "receiver_bg": receiver_bg}


def _cell_text(value):
    """A cell as text; a whole number stored as a number (an OCR reference) without ".0"."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _to_number(value):
    """1234.5 | '1 234,50' | '2\xa0000,00' → float, annars None."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    txt = str(value).replace("\xa0", "").replace(" ", "").replace("\u202f", "")
    if "," in txt and "." not in txt:
        txt = txt.replace(",", ".")
    elif "," in txt and "." in txt:
        txt = txt.replace(".", "").replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        return None


def _looks_like_count(value):
    """'2' på TOTALT-raden är antalet insättningar, inte beloppet."""
    return isinstance(value, str) and value.strip().isdigit() and len(value.strip()) <= 3


# ── camt.054 (ISO 20022 Bank-to-Customer Debit/Credit Notification) ──────

def _ln(el):
    return etree.QName(el).localname


def _child(el, *path):
    """Namnrymdsoberoende sökväg: _child(tx, "RltdPties", "Dbtr", "Nm")."""
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if isinstance(c.tag, str) and _ln(c) == name), None)
    return el


def _children(el, name):
    return [c for c in (el if el is not None else []) if isinstance(c.tag, str) and _ln(c) == name]


def _text(el, *path):
    found = _child(el, *path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _bgnr(acct):
    """Bankgironummer ur ett <...Acct>-block med SchmeNm/Prtry = BGNR, formaterat 123-4567/1234-5678."""
    other = _child(acct, "Id", "Othr")
    if other is None or _text(other, "SchmeNm", "Prtry") != "BGNR":
        return ""
    digits = re.sub(r"\D", "", _text(other, "Id"))
    return f"{digits[:-4]}-{digits[-4:]}" if len(digits) >= 7 else digits


def parse_camt054(file_bytes):
    """Tolkar en camt.054 (.001.02 eller senare) till samma struktur som XLSX-tolken, en post per
    kreditnotering (Ntry) med detaljer per betalare (TxDtls). En TxDtls med flera strukturerade
    referenser (CINV/SCOR med eget belopp) blir en detaljrad per referens."""
    if file_bytes.startswith(codecs.BOM_UTF8):
        file_bytes = file_bytes[len(codecs.BOM_UTF8):]
    root = etree.fromstring(file_bytes.lstrip())  # whitespace before <?xml is not well-formed XML
    result = []
    for ntfctn in root.iter("{*}Ntfctn"):
        for ntry in _children(ntfctn, "Ntry"):
            # .001.02: <Sts>BOOK</Sts>; .001.08 and later: <Sts><Cd>BOOK</Cd></Sts>
            status = _text(ntry, "Sts", "Cd") or _text(ntry, "Sts")
            if _text(ntry, "CdtDbtInd") != "CRDT" or status not in ("BOOK", ""):
                continue
            date = _text(ntry, "BookgDt", "Dt") or _text(ntry, "BookgDt", "DtTm")[:10]
            amount = _to_number(_text(ntry, "Amt"))
            receiver_bg = ""
            details = []
            for tx in ntry.iter("{*}TxDtls"):
                receiver_bg = receiver_bg or _bgnr(_child(tx, "RltdPties", "CdtrAcct"))
                sender = _text(tx, "RltdPties", "Dbtr", "Nm") or _text(tx, "RltdPties", "Dbtr", "Pty", "Nm")
                sender_bg = _bgnr(_child(tx, "RltdPties", "DbtrAcct"))
                tx_amount = _to_number(_text(tx, "AmtDtls", "TxAmt", "Amt")) or _to_number(_text(tx, "Amt"))
                rmt = _child(tx, "RmtInf")
                # Free text: <Ustrd>, and <Strd><AddtlRmtInf> where Swedbank puts the payer's
                # message ("202600300", "Example road 6 uttaxering 2026") next to an empty CINV.
                texts = [u.text.strip() for u in _children(rmt, "Ustrd") if u.text]
                texts += [a.text.strip() for strd in _children(rmt, "Strd")
                          for a in _children(strd, "AddtlRmtInf") if a.text]
                message = " ".join(t for t in texts if t)
                refs = []
                for strd in _children(rmt, "Strd"):
                    ref = _text(strd, "CdtrRefInf", "Ref") or _text(strd, "RfrdDocInf", "Nb")
                    ref_amount = _to_number(_text(strd, "RfrdDocAmt", "RmtdAmt"))
                    if ref:
                        refs.append((ref, ref_amount))
                split = len(refs) > 1 and all(a for _r, a in refs) and \
                    abs(sum(a for _r, a in refs) - (tx_amount or 0)) < 0.01
                if split:
                    for ref, ref_amount in refs:
                        details.append({"sender": sender, "ref": ref, "bg": sender_bg,
                                        "amount": ref_amount, "message": message})
                elif tx_amount:
                    details.append({"sender": sender, "ref": " ".join(r for r, _a in refs), "bg": sender_bg,
                                    "amount": tx_amount, "message": message})
            if not receiver_bg:
                m = re.match(r"BG\s*(\d{7,8})", _text(ntry, "NtryRef"))
                if m:
                    receiver_bg = f"{m.group(1)[:-4]}-{m.group(1)[-4:]}"
            if date and amount:
                result.append({"date": date, "total": amount, "details": details,
                               "receiver_bg": receiver_bg or None})
    return result


# ── SEB internetkontoret: "Insättningar och fakturainbetalningar" (CSV) ────

SEB_CSV_COLUMNS = {"bokförd": "date", "avsändare": "sender", "referens": "ref",
                   "bankgiro": "receiver_bg", "belopp": "amount", "meddelande": "message"}


def _seb_csv_header(text):
    """Kolumnnamn → index ur SEB-exportens första rad, eller None om det inte är en sådan fil."""
    first = text.split("\n", 1)[0].strip().lower()
    if ";" not in first:
        return None
    names = [c.strip().strip('"') for c in first.split(";")]
    index = {SEB_CSV_COLUMNS[n]: i for i, n in enumerate(names) if n in SEB_CSV_COLUMNS}
    return index if {"date", "sender", "amount"} <= index.keys() else None


def _decode_csv(file_bytes):
    try:
        return file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return file_bytes.decode("cp1252")


def parse_seb_csv(file_bytes):
    """SEB:s export *Insättningar och fakturainbetalningar* (internetkontoret, semikolonseparerad):
    en rad per betalning med datum, avsändare, referens, mottagande bankgiro och belopp. SEB bokför
    bankgiroinbetalningarna som en klumpsumma per dag, så raderna grupperas per bokföringsdag och
    mottagande bankgiro till samma struktur som XLSX-tolken. Betalarens eget bankgiro finns inte
    i exporten.

    ``split_fallback``: SEB delar ibland en dags inbetalningar på flera bankrader; hittas ingen
    bankrad med dagssumman provas varje betalning för sig (se ``action_import``)."""
    import csv

    text = _decode_csv(file_bytes)
    index = _seb_csv_header(text)
    if index is None:
        # inget _(): tolken körs utan env, och felet visas ändå bara i importens resultattabell
        raise UserError("Okänt CSV-format: väntade SEB:s Insättningar och fakturainbetalningar "
                        "(Bokförd;Avsändare;Referens;Bankgiro;Belopp).")

    def col(row, name):
        i = index.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    groups = {}
    for row in list(csv.reader(io.StringIO(text), delimiter=";"))[1:]:
        if not any(c.strip() for c in row):
            continue
        date = col(row, "date")[:10]
        amount = _to_number(col(row, "amount"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or not amount or amount <= 0:
            continue
        receiver_bg = col(row, "receiver_bg") or None
        groups.setdefault((date, receiver_bg), []).append({
            "sender": col(row, "sender"), "ref": col(row, "ref"), "bg": "",
            "amount": amount, "message": col(row, "message"),
        })
    return [
        {"date": date, "total": round(sum(d["amount"] for d in details), 2), "details": details,
         "receiver_bg": receiver_bg, "split_fallback": True}
        for (date, receiver_bg), details in sorted(groups.items(), key=lambda kv: kv[0][0])
    ]


def parse_deposit_file(file_bytes):
    """XLSX (Bankgirot), camt.054 (XML) eller SEB-CSV → lista av insättningar."""
    head = file_bytes[:512].lstrip()
    if head.startswith(b"<") or b"camt.054" in head:
        return parse_camt054(file_bytes)
    # an .xlsx is a zip ("PK"); the first 512 bytes may end inside a character, hence errors="replace"
    if not head.startswith(b"PK") and any(
            _seb_csv_header(head.decode(enc, errors="replace")) is not None for enc in ("utf-8-sig", "cp1252")):
        return parse_seb_csv(file_bytes)
    return [parse_bankgirot_xlsx(file_bytes)]


def _mod10_ok(digits):
    """Luhn/modulus 10, as l10n_se_ocr builds the check digit."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


# ── Wizard ───────────────────────────────────────────────────────────────

class BankgirotImportWizard(models.TransientModel):
    _name = "account.bankgirot.import.wizard"
    _description = "Importera Bankgirot insättningsuppgifter"

    file_ids = fields.Many2many(
        "ir.attachment", string="Filer (XLSX, camt.054 eller SEB-CSV)", required=True,
        help="Bankgirots Insättningsuppgifter (.xlsx), bankens camt.054-avisering (.xml) eller SEB:s "
             "Insättningar och fakturainbetalningar (.csv).",
    )
    result_html = fields.Html(string="Resultat", readonly=True)

    # ── Helpers ─────────────────────────────────────────────────────────

    def _candidates_from_ref(self, ref):
        """Candidate invoice numbers from a Bankgirot reference, each as (number, year or None): the
        digits, without a check digit, without a length and check digit, and for a year-prefixed
        reference (l10n_se_ocr: year + sequence + check digit) the sequence of that year, with and
        without leading zeros. The sequence is never cut further: 203100425 is .../2031/0042, and
        "004" would be .../2031/0004, another customer's invoice."""
        if not ref:
            return
        digits = re.sub(r"[^0-9]", "", ref)
        if not digits:
            return
        yield digits, None
        if len(digits) > 1:
            yield digits[:-1], None
        if len(digits) > 2:
            yield digits[:-2], None
        if re.match(r"20\d\d", digits) and len(digits) > 5:
            year = digits[:4]
            # with a valid check digit the last digit is it; a typed invoice number has none
            seq = digits[4:-1] if _mod10_ok(digits) else digits[4:]
            yield seq, year
            short = seq.lstrip("0")
            if short and short != seq:
                yield short, year

    @api.model
    def _company_domain(self, company):
        """Only the bank line's company (and its branches). Companies in one database number their
        invoices each on their own, so the first invoice of a year - and its OCR number - exists
        once per company; a payment to one company's Bankgiro must never settle another's."""
        return [("company_id", "child_of", company.id)]

    def _build_invoice_index(self, company):
        """Pre-fetch open out_invoices and SIE-imported sales entries of ``company``."""
        Move = self.env["account.move"]
        out_invs = Move.search([
            *self._company_domain(company),
            ("move_type", "=", "out_invoice"),
            ("state", "=", "posted"),
            ("amount_residual", ">", 0),
        ])
        sie_invs = Move.search([
            *self._company_domain(company),
            ("state", "=", "posted"),
            ("ref", "=ilike", "%Kundfaktura%"),
        ])
        return list(out_invs) + list(sie_invs)

    @api.model
    def _open_invoice(self, inv):
        return inv.amount_residual > 0

    def _find_settled_invoice(self, company, ref, message=""):
        """The customer invoice of ``company`` the reference names exactly - OCR number, invoice
        number as printed, or the digits of the invoice number - when it is no longer open (paid,
        credited, a file imported again). None when it names an open invoice, or none."""
        text = " ".join(t for t in (ref, message) if t)
        # short OCR numbers too: invoice 1020 has OCR 10207; a year alone ("ÅRSAVGIFT 2026") is not a number
        numbers = re.findall(r"\d{4,}", text)
        names = re.findall(r"[A-ZÅÄÖ]{1,10}/\d{4}/\d{1,6}", text.upper())
        domains = []
        if numbers:
            domains.append([("payment_reference", "in", numbers)])
            plain = [t for t in numbers if not re.fullmatch(r"(19|20)\d\d", t)]
            if plain:
                domains.append([("name", "in", plain)])
        domains += [[("name", "=ilike", name)] for name in names]
        domains += [[("name", "=like", f"%/{t[:4]}/{t[4:]}")] for t in numbers if re.fullmatch(r"20\d{4,8}", t)]
        if not domains:
            return None
        found = self.env["account.move"].search(
            Domain.AND([
                self._company_domain(company),
                [("move_type", "=", "out_invoice"), ("state", "=", "posted")],
                Domain.OR(domains),
            ]),
            order="id desc",
        )
        if not found or any(self._open_invoice(inv) for inv in found):
            return None
        return found[0]

    @staticmethod
    def _letter_number_pairs(text):
        """("bokstäver", "nummer") ur texten: bokstavsord, ev. med mellanslag/punkt emellan, direkt följda
        av ett tal på högst tre siffror utan inledande nollor. Längre tal (år, OCR) räknas inte.
        Varje ordföljd ger också sina kortare svansar, så att ett ledord inte skymmer adressen:
        "Kundnr. HCV16" ger både "kundnrhcv" och "hcv"."""
        found = re.findall(r"([a-zåäöéü]+(?:[ .]+[a-zåäöéü]+)*)[ .]*0*(\d{1,3})(?!\d)", (text or "").lower())
        pairs = []
        for letters, number in found:
            words = re.split(r"[ .]+", letters)
            pairs += [("".join(words[i:]), number) for i in range(len(words))]
        return pairs

    @staticmethod
    def _address_key(name):
        """(initialer, hela bokstavsdelen, nummer) för ett namn som "Exempel Södra väg 07", annars None.
        Initialerna är None för enordsnamn ("Exempelgatan 4")."""
        m = re.fullmatch(r"\s*([^\d]+?)\s+0*(\d{1,3})\s*", name or "")
        if not m:
            return None
        words = re.findall(r"[a-zåäöéü]+", m.group(1).lower())
        if not words:
            return None
        # initialer bara för flerordsnamn – en ensam bokstav före ett tal är för vanlig
        initials = "".join(w[0] for w in words) if len(words) >= 2 else None
        return initials, "".join(words), m.group(2)

    @staticmethod
    def _address_key_matches(key, letters, number):
        initials, full, own_number = key
        if number != own_number:
            return False
        return ((initials and letters == initials) or letters.endswith(full)
                or (len(letters) >= 4 and full.startswith(letters)))

    def _find_invoice(self, company, ref, amount, all_invs, message=""):
        text = " ".join(t for t in (ref, message) if t)
        tokens = re.findall(r"\d{6,}", text)
        # 1) OCR-/betalningsreferens exakt (l10n_se_ocr sätter payment_reference på fakturan), eller
        #    fakturanumrets siffror ("20260019" för .../2026/0019)
        for token in tokens:
            for inv in all_invs:
                if (inv.payment_reference or "").strip() == token or re.sub(r"\D", "", inv.name or "") == token:
                    return inv
        # 1b) referensen pekar ut en faktura som inte längre är öppen (betald, krediterad, filen importerad
        #     igen): gissa aldrig på en annan (OCR för en betald .../0042 hamnade förr på en öppen .../0004)
        if self._find_settled_invoice(company, ref, message):
            return None
        # 2) kundens namn i referens eller meddelande ("ÅRSAVGIFT 2026 EXEMPELVÄGEN 11")
        def norm(t):
            return re.sub(r"[^a-z0-9åäö]", "", (t or "").lower())
        ntext = norm(text)
        if ntext:
            hits = [inv for inv in all_invs if inv.partner_id and len(norm(inv.partner_id.name)) >= 6
                    and norm(inv.partner_id.name) in ntext]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                same_amount = [inv for inv in hits if abs(inv.amount_residual - amount) < 0.01]
                if len(same_amount) == 1:
                    return same_amount[0]
        # 2b) kund som heter "<ord> <nummer>" (en adress) skriven kortare: initialer ("EV11" för
        #     "Exempelvägen 11", "ESV07" för "Exempel Södra väg 7"), utan nollutfyllnad
        #     ("Exempelvägen 7" för "… 07") eller avkortad ("Exempelv 7")
        pairs = self._letter_number_pairs(text)
        if pairs:
            hits = []
            for inv in all_invs:
                key = self._address_key(inv.partner_id.name if inv.partner_id else "")
                if key and any(self._address_key_matches(key, letters, number) for letters, number in pairs):
                    hits.append(inv)
            if len(hits) == 1:
                return hits[0]
            same_amount = [inv for inv in hits if abs(inv.amount_residual - amount) < 0.01]
            if len(same_amount) == 1:
                return same_amount[0]
        # 3) fakturanumret skrivet som det står på fakturan ("INV/2026/0011", "1010")
        utext = text.upper()
        for inv in all_invs:
            if inv.name and len(inv.name) >= 4 and re.search(r"(?<![\w/])" + re.escape(inv.name.upper()) + r"(?![\w/])", utext):
                return inv
        # 4) siffervarianter av referensen (OCR utan kontrollsiffra, årsprefix …), årsbundna varianter
        #    bara mot fakturor och SIE-verifikat från det året
        for c, year in self._candidates_from_ref(ref):
            if not c:
                continue
            for inv in all_invs:
                if year and year not in inv.name:
                    continue
                if inv.name == c or inv.name.endswith("/" + c) or (len(c) >= 3 and inv.name.endswith("/" + c.zfill(4))):
                    return inv
            for inv in all_invs:
                r = inv.ref or ""
                if year and year not in r:
                    continue
                if re.search(rf",\s*{c}\s*$", r):
                    return inv
        # Fallback: amount-based (only if exactly one match)
        matches = [inv for inv in all_invs if abs(inv.amount_residual - amount) < 0.01]
        if len(matches) == 1:
            return matches[0]
        return None

    @api.model
    def _settled_label(self, inv):
        return "krediterad" if inv.payment_state == "reversed" else "redan betald"

    def _find_partner_by_bg(self, bg, company):
        if not bg:
            return None
        bg_clean = bg.replace("-", "").replace(" ", "")
        bank = self.env["res.partner.bank"].search([
            *self.env["res.partner.bank"]._check_company_domain(company),
            ("sanitized_acc_number", "=", bg_clean),
        ], limit=1)
        return bank.partner_id.id if bank else None

    def _receiving_companies(self, receiver_bg):
        """Bolagen som har det mottagande bankgirot upplagt som bankkonto. Söks med sudo: ett bolag
        som inte är valt i bolagsväljaren syns annars inte för den som inte är ERP-administratör, och
        då söktes bankraden i de valda bolagen i stället (ett annat bolags rad, samma dag och belopp)."""
        digits = (receiver_bg or "").replace("-", "").replace(" ", "")
        if not digits:
            return self.env["res.company"]
        return self.env["res.company"].sudo().search([
            ("partner_id.bank_ids.sanitized_acc_number", "=", digits),
        ]).sudo(False)

    def _find_statement_line(self, date, total, receiver_bg=None):
        """Find a Swedbank 'Bankgiro inbetalning' line on the given date with matching amount.
        Swedbanks etikett är "<bankgironr utan bindestreck> — Bankgiro inbetalning"; matcha som
        delsträng (inte prefix) och föredra raden med rätt bankgironummer när flera bolag delar databas.
        Bankraden bestämmer bolaget som fakturorna söks i. Är det mottagande bankgirot upplagt som
        bankkonto på ett bolag söks bara det bolagets rader, och bara om bolaget är valt i
        bolagsväljaren: annars hittas ingen rad, aldrig ett annat bolags."""
        Line = self.env["account.bank.statement.line"]
        digits = (receiver_bg or "").replace("-", "").replace(" ", "")
        domain = [("date", "=", date), ("amount", "=", total)]
        owners = self._receiving_companies(receiver_bg)
        if owners:
            domain.append(("company_id", "in", (owners & self.env.companies).ids))
        lines = Line.search(domain + [("payment_ref", "ilike", "Bankgiro inbetalning")])
        if not lines:
            # Andra banker (t.ex. SEB via Enable Banking) märker inte raden "Bankgiro inbetalning":
            # samma dag och belopp, ännu oavstämd
            lines = Line.search(domain + [("is_reconciled", "=", False)])
        if digits and len(lines) > 1:
            lines = lines.filtered(lambda ln: digits in (ln.payment_ref or "")) or lines
        return lines[:1]

    def _split_if_unmatched(self, bg_data):
        """En dagsgrupp ur SEB-CSV:n (``split_fallback``) vars summa ingen bankrad har: varje betalning
        för sig, när var och en har en egen bankrad den dagen. Annars gruppen oförändrad, så att
        resultatet säger "Ingen matchande bankrad" för dagssumman."""
        details = bg_data.get("details") or []
        if not bg_data.get("split_fallback") or len(details) < 2 or not bg_data.get("date") or \
                self._find_statement_line(bg_data["date"], bg_data["total"], bg_data.get("receiver_bg")):
            return [bg_data]
        parts = [{**bg_data, "total": d["amount"], "details": [d], "split_fallback": False} for d in details]
        # två betalningar med samma belopp kräver två bankrader; _find_statement_line ger alltid den första
        amounts = [p["total"] for p in parts]
        if len(set(amounts)) != len(amounts) or not all(
                self._find_statement_line(p["date"], p["total"], p.get("receiver_bg")) for p in parts):
            return [bg_data]
        return parts

    def _auto_reconcile_issue(self, stl, allocations, proposal):
        """Check that the proposed entries match full invoice residuals row by row."""
        currency = stl.currency_id
        if stl.foreign_currency_id or currency != stl.company_id.currency_id:
            return _("valutan måste granskas manuellt")

        expected = {}
        for detail, receivable in allocations:
            invoice = detail["inv"]
            if invoice.currency_id != currency or receivable.currency_id != currency:
                return _("valutan måste granskas manuellt")
            paid = detail.get("amount")
            if (
                not isinstance(paid, (int, float))
                or not math.isfinite(paid)
                or currency.compare_amounts(paid, 0.0) <= 0
                or currency.compare_amounts(paid, invoice.amount_residual)
            ):
                return _("beloppet på detaljraden stämmer inte med fakturans restbelopp")
            expected[receivable.id] = paid

        if currency.compare_amounts(math.fsum(expected.values()), stl.amount):
            return _("detaljradernas summa stämmer inte med bankraden")

        for entry in proposal.get("data") or []:
            kind = entry.get("kind")
            if kind == "liquidity":
                continue
            counterpart_ids = entry.get("counterpart_line_ids") or []
            if kind != "other" or len(counterpart_ids) != 1:
                return _("förslaget innehåller en omatchad bokföringsrad")
            paid = expected.pop(counterpart_ids[0], None)
            amount = entry.get("amount")
            currency_amount = entry.get("currency_amount")
            if (
                paid is None
                or entry.get("line_currency_id") != currency.id
                or not isinstance(amount, (int, float))
                or not isinstance(currency_amount, (int, float))
                or not math.isfinite(amount)
                or not math.isfinite(currency_amount)
                or currency.compare_amounts(-amount, paid)
                or currency.compare_amounts(-currency_amount, paid)
            ):
                return _("förslagets belopp stämmer inte med detaljraden")
        if expected:
            return _("förslaget saknar en matchad fakturarad")
        return ""

    def _propose_reconcile(self, stl, enriched, auto):
        """Stage a proposal and confirm it only when every full payment is verified."""
        if not hasattr(stl, "_add_account_move_line"):
            return " · <i>inget förslag: account_reconcile_oca saknas</i>"
        matched, seen = [], set()
        for detail in enriched:
            inv = detail.get("inv")
            if inv and inv.id not in seen and inv.amount_residual > 0:
                matched.append(detail)
                seen.add(inv.id)
        if not matched:
            return " · <i>inget förslag: ingen faktura matchade</i>"
        complete = len(matched) == len(enriched)
        try:
            # Start with a clean proposal even if the reconciliation view was edited earlier.
            stl.clean_reconcile()
            allocations = []
            for detail in matched:
                inv = detail["inv"]
                receivable = inv.line_ids.filtered(
                    lambda ln: ln.account_id.account_type == "asset_receivable" and not ln.reconciled)
                if len(receivable) != 1:
                    stl.clean_reconcile()
                    return f" · <i>inget förslag: fakturarad tvetydig ({inv.name})</i>"
                stl._add_account_move_line(receivable)
                allocations.append((detail, receivable))
            names = ", ".join(detail["inv"].name for detail in matched)
            proposal = stl.reconcile_data_info
            balanced = bool(proposal.get("can_reconcile"))
            why = "" if balanced else ", summan avviker" if complete else ", alla rader matchade inte"
            if auto and complete and balanced:
                issue = self._auto_reconcile_issue(stl, allocations, proposal)
                if not issue:
                    try:
                        with self.env.cr.savepoint():
                            stl.reconcile_bank_line()
                    except Exception:
                        logger.exception("Bankgirot: automatisk avstämning misslyckades för %s", stl.payment_ref)
                        issue = _("automatisk avstämning misslyckades")
                    else:
                        logger.info("Bankgirot: %s avstämd mot %s", stl.payment_ref, names)
                        return f" · <b>avstämd mot {names}</b>"
                why = f", {issue}"
            return f" · <i>föreslagen i avstämningsvyn: {names}{why}</i>"
        except Exception:
            logger.exception("Bankgirot: avstämningsförslag misslyckades för %s", stl.payment_ref)
            stl.clean_reconcile()
            return " · <i>inget förslag: fel, se loggen</i>"

    def _import_deposit(self, att, bg_data, invoice_index, counters):
        """En insättning (datum, total, detaljer) → berikad bankrad. Returnerar en resultatrad (HTML).
        ``invoice_index``: fakturaindex per bolag, byggs när ett bolags första bankrad hittas."""
        if not bg_data.get("date") or not bg_data.get("total"):
            return (
                f"<tr><td>{att.name}</td><td colspan='4' style='color:orange'>"
                f"Saknar datum eller totalbelopp</td></tr>")

        stl = self._find_statement_line(bg_data["date"], bg_data["total"], bg_data.get("receiver_bg"))
        if not stl:
            reason = "Ingen matchande bankrad"
            owners = self._receiving_companies(bg_data.get("receiver_bg"))
            if owners and not owners & self.env.companies:
                reason = (f"Bankgirot {bg_data['receiver_bg']} tillhör "
                          f"{', '.join(owners.sudo().mapped('name'))} – välj bolaget i bolagsväljaren")
            return (
                f"<tr><td>{att.name}</td><td>{bg_data['date']}</td>"
                f"<td>{bg_data['total']:.2f} kr</td>"
                f"<td colspan='2' style='color:orange'>{reason}</td></tr>")

        # Fakturor och medlemmar söks bara i bankradens bolag (samma OCR-nummer finns i varje bolag)
        company = stl.company_id
        if company.id not in invoice_index:
            invoice_index[company.id] = self._build_invoice_index(company)
        all_invs = invoice_index[company.id]

        # Resolve each detail
        enriched = []
        for x in bg_data["details"]:
            counters["details"] += 1
            inv = self._find_invoice(company, x["ref"], x["amount"], all_invs, x.get("message", ""))
            # en faktura som inte längre är öppen: visa den och dess medlem, men föreslå den aldrig
            settled = None if inv else self._find_settled_invoice(company, x["ref"], x.get("message", ""))
            known = inv or settled
            pid = known.partner_id.id if known and known.partner_id else None
            if not pid:
                pid = self._find_partner_by_bg(x["bg"], company)
            pname = self.env["res.partner"].browse(pid).name if pid else None
            inv_name = inv.name if inv else f"{settled.name} ({self._settled_label(settled)})" if settled else None
            enriched.append({
                **x, "pid": pid, "pname": pname,
                "inv_name": inv_name, "inv": inv,
            })
            if pid:
                counters["matched"] += 1

        # Set partner on bank line if all details point to same partner
        distinct_pids = {x["pid"] for x in enriched if x["pid"]}
        if len(distinct_pids) == 1:
            stl.partner_id = list(distinct_pids)[0]
            counters["partner_set"] += 1

        # Remove any previous Bankgirot chatter on this move
        old_msgs = self.env["mail.message"].search([
            ("model", "=", "account.move"),
            ("res_id", "=", stl.move_id.id),
            ("body", "ilike", "%Bankgirot insättningsuppgifter%"),
        ])
        old_msgs.unlink()

        # Post fresh chatter with detail breakdown
        body_parts = ["<p><b>Bankgirot insättningsuppgifter</b></p><ul>"]
        for x in enriched:
            inv_str = f" → <code>{x['inv_name']}</code>" if x.get("inv_name") else ""
            pname_str = x["pname"] or "—"
            body_parts.append(
                f"<li><b>{x['amount']:.2f} kr</b> — {x['sender']} "
                f"— ref <code>{x['ref'] or x.get('message', '').strip() or '—'}</code>{inv_str}"
                f" → match: <i>{pname_str}</i></li>"
            )
        body_parts.append("</ul>")
        self.env["mail.message"].create({
            "model": "account.move",
            "res_id": stl.move_id.id,
            "body": "".join(body_parts),
            "subject": "Bankgirot detaljer",
            "message_type": "comment",
            "author_id": self.env.user.partner_id.id,
        })

        # Automatisk avstämning (journalval): alla detaljer → varsin öppen faktura, summan = bankraden
        auto_status = ""
        if not stl.is_reconciled:
            auto_status = self._propose_reconcile(stl, enriched, stl.journal_id.bankgirot_auto_reconcile)

        matched_count = sum(1 for x in enriched if x["pid"])
        partner_status = ""
        if len(distinct_pids) == 1:
            partner_status = f"<i>partner satt: {self.env['res.partner'].browse(list(distinct_pids)[0]).name}</i>"
        else:
            partner_status = "<i>flera avsändare</i>"
        return (
            f"<tr><td>{att.name}</td><td>{bg_data['date']}</td>"
            f"<td>{bg_data['total']:.2f} kr</td>"
            f"<td>{matched_count}/{len(enriched)}</td>"
            f"<td>{partner_status}{auto_status}</td></tr>")

    # ── Main action ─────────────────────────────────────────────────────

    def action_import(self):
        self.ensure_one()
        if not self.file_ids:
            raise UserError(_("Välj minst en fil (Bankgirot-XLSX, camt.054 eller SEB-CSV)."))

        invoice_index = {}
        result_rows = []
        counters = {"details": 0, "matched": 0, "partner_set": 0}
        total_files = 0

        for att in self.file_ids:
            total_files += 1
            try:
                deposits = parse_deposit_file(base64.b64decode(att.datas))
            except Exception as e:
                result_rows.append(
                    f"<tr><td>{att.name}</td><td colspan='4' style='color:red'>"
                    f"Kunde inte läsa fil: {e}</td></tr>")
                continue
            if not deposits:
                result_rows.append(
                    f"<tr><td>{att.name}</td><td colspan='4' style='color:orange'>"
                    f"Inga insättningar i filen</td></tr>")
            for bg_data in deposits:
                for part in self._split_if_unmatched(bg_data):
                    result_rows.append(self._import_deposit(att, part, invoice_index, counters))

        total_details, total_matched, total_partner_set = (
            counters["details"], counters["matched"], counters["partner_set"])

        # Build summary HTML
        html = (
            "<p><b>Bankgirot import klar</b></p>"
            f"<p>Filer: {total_files} | Detaljer: {total_details} | "
            f"Matchade: {total_matched} | Partner satt: {total_partner_set}</p>"
            "<table style='width:100%;border-collapse:collapse'>"
            "<thead><tr style='background:#2C3E50;color:white'>"
            "<th style='padding:6px;text-align:left'>Fil</th>"
            "<th style='padding:6px;text-align:left'>Datum</th>"
            "<th style='padding:6px;text-align:left'>Totalt</th>"
            "<th style='padding:6px;text-align:left'>Matchade</th>"
            "<th style='padding:6px;text-align:left'>Partner</th>"
            "</tr></thead><tbody>" + "".join(result_rows) + "</tbody></table>"
        )
        self.result_html = html

        # Reopen wizard with results displayed
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.bankgirot.import.wizard",
            "view_mode": "form",
            "res_id": self.id,
            "target": "new",
        }

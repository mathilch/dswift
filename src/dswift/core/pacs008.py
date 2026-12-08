"""ISO 20022 pacs.008 (FI-to-FI customer credit transfer): a subset, built and parsed.

This is the private payload of a dswift payment. The sending bank builds it, commits to its exact
bytes on-chain (salted hash), sends it encrypted to the receiving bank, which parses it.
Message version pacs.008.001.08.

Subset: one transaction per message; amount and currency; debtor and creditor (name, account,
bank); remittance text; identifiers MsgId, EndToEndId and UETR (the UETR is the dswift payment ID).
Accounts use the generic Othr/Id form (dswift account IDs are not IBANs) and banks use
FinInstnId/Othr/Id (dswift bank IDs are not BICs).
Not done: validation against the official XSD (needs the schema file and lxml).

Parsing uses defusedxml: payloads come from other banks, and the standard library parser is not
safe against malicious XML (entity expansion, external entities). Building uses the standard
library, which is fine for XML we generate ourselves.
"""
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring

NS = "urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08"
_NSMAP = {"p": NS}
MAX_PAYLOAD_BYTES = 64 * 1024  # refuse to parse anything bigger
_UETR = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")  # UUIDv4
_CURRENCY = re.compile(r"[A-Z]{3}")  # ISO 4217
_AMOUNT = re.compile(r"[0-9]+(\.[0-9]+)?")
# ISO 20022 text length limits
MAX35, MAX34, MAX140 = 35, 34, 140


class Pacs008Error(Exception):
    """The message is unsafe, malformed, or outside the supported subset."""


@dataclass(frozen=True)
class CreditTransfer:
    msg_id: str            # GrpHdr/MsgId: the sending bank's message reference
    created: datetime      # GrpHdr/CreDtTm: timezone-aware, second precision
    uetr: uuid.UUID        # PmtId/UETR: unique end-to-end transaction reference (= payment ID)
    end_to_end_id: str     # PmtId/EndToEndId: the customer's own reference
    amount: int            # IntrBkSttlmAmt, in minor units (cents)
    currency: str          # IntrBkSttlmAmt/@Ccy
    debtor_name: str       # Dbtr/Nm
    debtor_account: str    # DbtrAcct/Id/Othr/Id
    debtor_bank: str       # DbtrAgt/FinInstnId/Othr/Id
    creditor_name: str     # Cdtr/Nm
    creditor_account: str  # CdtrAcct/Id/Othr/Id
    creditor_bank: str     # CdtrAgt/FinInstnId/Othr/Id
    remittance_info: str = ""  # RmtInf/Ustrd: free text, e.g. an invoice number

    @property
    def payment_id(self) -> bytes:
        """The 16-byte ID used on-chain in PaymentCommit."""
        return self.uetr.bytes


def uetr_str(payment_id: bytes) -> str:
    """16 payment-ID bytes -> the UETR as text (for URLs, logs and reports)."""
    return str(uuid.UUID(bytes=payment_id))


def _check(ct: CreditTransfer) -> None:
    """Rules both build() and parse() enforce, so only valid messages exist on either side."""
    for name, value, max_len, required in (
        ("MsgId", ct.msg_id, MAX35, True),
        ("EndToEndId", ct.end_to_end_id, MAX35, True),
        ("Dbtr/Nm", ct.debtor_name, MAX140, True),
        ("DbtrAcct", ct.debtor_account, MAX34, True),
        ("DbtrAgt", ct.debtor_bank, MAX35, True),
        ("Cdtr/Nm", ct.creditor_name, MAX140, True),
        ("CdtrAcct", ct.creditor_account, MAX34, True),
        ("CdtrAgt", ct.creditor_bank, MAX35, True),
        ("RmtInf/Ustrd", ct.remittance_info, MAX140, False),
    ):
        if required and not value:
            raise Pacs008Error(f"{name} is required")
        if len(value) > max_len:
            raise Pacs008Error(f"{name} is longer than {max_len} characters")
    if ct.amount <= 0:
        raise Pacs008Error("amount must be positive")
    if not _CURRENCY.fullmatch(ct.currency):
        raise Pacs008Error(f"currency {ct.currency!r} is not an ISO 4217 code")
    if ct.uetr.version != 4:
        raise Pacs008Error("UETR must be a version 4 UUID")
    if ct.created.tzinfo is None:
        raise Pacs008Error("creation time must include a time zone")


def _format_amount(minor: int) -> str:
    """2500 -> '25.00'."""
    return f"{minor // 100}.{minor % 100:02d}"


def _parse_amount(text: str) -> int:
    """'25.5' -> 2550. Rejects more than two decimals rather than rounding money."""
    if not _AMOUNT.fullmatch(text):
        raise Pacs008Error(f"invalid amount {text!r}")
    try:
        minor = Decimal(text) * 100
    except InvalidOperation as e:
        raise Pacs008Error(f"invalid amount {text!r}") from e
    if minor != minor.to_integral_value():
        raise Pacs008Error(f"amount {text!r} has more than two decimals")
    return int(minor)


# ---------- building ----------

def _q(tag: str) -> str:
    """Namespace-qualified tag, as the parser reports it."""
    return f"{{{NS}}}{tag}"


def _sub(parent: ET.Element, *path: str, text: str | None = None) -> ET.Element:
    """Create a chain of nested child elements; set text on the last one. Plain tags: they
    inherit the default namespace declared on <Document>."""
    el = parent
    for tag in path:
        el = ET.SubElement(el, tag)
    if text is not None:
        el.text = text
    return el


def build(ct: CreditTransfer) -> bytes:
    """The message as UTF-8 XML. Same input -> same bytes (the commitment hashes these bytes)."""
    _check(ct)
    doc = ET.Element("Document", {"xmlns": NS})
    msg = _sub(doc, "FIToFICstmrCdtTrf")

    hdr = _sub(msg, "GrpHdr")
    _sub(hdr, "MsgId", text=ct.msg_id)
    _sub(hdr, "CreDtTm", text=ct.created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    _sub(hdr, "NbOfTxs", text="1")
    _sub(hdr, "SttlmInf", "SttlmMtd", text="CLRG")  # settled through a clearing system (dswift)

    tx = _sub(msg, "CdtTrfTxInf")  # element order follows the schema
    pmt = _sub(tx, "PmtId")
    _sub(pmt, "EndToEndId", text=ct.end_to_end_id)
    _sub(pmt, "UETR", text=str(ct.uetr))
    _sub(tx, "IntrBkSttlmAmt", text=_format_amount(ct.amount)).set("Ccy", ct.currency)
    _sub(tx, "ChrgBr", text="SLEV")  # charges follow the scheme's service level
    _sub(tx, "Dbtr", "Nm", text=ct.debtor_name)
    _sub(tx, "DbtrAcct", "Id", "Othr", "Id", text=ct.debtor_account)
    _sub(tx, "DbtrAgt", "FinInstnId", "Othr", "Id", text=ct.debtor_bank)
    _sub(tx, "CdtrAgt", "FinInstnId", "Othr", "Id", text=ct.creditor_bank)
    _sub(tx, "Cdtr", "Nm", text=ct.creditor_name)
    _sub(tx, "CdtrAcct", "Id", "Othr", "Id", text=ct.creditor_account)
    if ct.remittance_info:
        _sub(tx, "RmtInf", "Ustrd", text=ct.remittance_info)

    return ET.tostring(doc, encoding="utf-8", xml_declaration=True)


# ---------- parsing ----------

def _text(parent: ET.Element, path: str, name: str, required: bool = True) -> str:
    """Text of the element at `path` (namespace prefix p:), or an error if required and missing."""
    el = parent.find(path, _NSMAP)
    text = el.text if el is not None and el.text is not None else ""
    if required and not text:
        raise Pacs008Error(f"missing {name}")
    return text


def parse(data: bytes) -> CreditTransfer:
    """Parse and validate a message received from another bank. Raises Pacs008Error."""
    if len(data) > MAX_PAYLOAD_BYTES:
        raise Pacs008Error(f"payload larger than {MAX_PAYLOAD_BYTES} bytes")
    try:
        root = safe_fromstring(data, forbid_dtd=True)  # no DTDs at all: no entity tricks
    except (DefusedXmlException, ET.ParseError) as e:
        raise Pacs008Error(f"unsafe or malformed XML: {e}") from e
    if root.tag != _q("Document"):
        raise Pacs008Error("not a pacs.008.001.08 document")

    hdr = "p:FIToFICstmrCdtTrf/p:GrpHdr/"
    txs = root.findall("p:FIToFICstmrCdtTrf/p:CdtTrfTxInf", _NSMAP)
    if len(txs) != 1 or _text(root, hdr + "p:NbOfTxs", "NbOfTxs") != "1":
        raise Pacs008Error("exactly one transaction per message is supported")
    tx = txs[0]

    uetr = _text(tx, "p:PmtId/p:UETR", "UETR")
    if not _UETR.fullmatch(uetr):
        raise Pacs008Error("UETR must be a lowercase version 4 UUID")
    try:
        created = datetime.fromisoformat(_text(root, hdr + "p:CreDtTm", "CreDtTm"))
    except ValueError as e:
        raise Pacs008Error("CreDtTm is not an ISO 8601 date-time") from e
    amount = tx.find("p:IntrBkSttlmAmt", _NSMAP)
    if amount is None or amount.text is None:
        raise Pacs008Error("missing IntrBkSttlmAmt")

    ct = CreditTransfer(
        msg_id=_text(root, hdr + "p:MsgId", "MsgId"),
        created=created,
        uetr=uuid.UUID(uetr),
        end_to_end_id=_text(tx, "p:PmtId/p:EndToEndId", "EndToEndId"),
        amount=_parse_amount(amount.text.strip()),
        currency=amount.get("Ccy", ""),
        debtor_name=_text(tx, "p:Dbtr/p:Nm", "Dbtr/Nm"),
        debtor_account=_text(tx, "p:DbtrAcct/p:Id/p:Othr/p:Id", "DbtrAcct"),
        debtor_bank=_text(tx, "p:DbtrAgt/p:FinInstnId/p:Othr/p:Id", "DbtrAgt"),
        creditor_name=_text(tx, "p:Cdtr/p:Nm", "Cdtr/Nm"),
        creditor_account=_text(tx, "p:CdtrAcct/p:Id/p:Othr/p:Id", "CdtrAcct"),
        creditor_bank=_text(tx, "p:CdtrAgt/p:FinInstnId/p:Othr/p:Id", "CdtrAgt"),
        remittance_info=_text(tx, "p:RmtInf/p:Ustrd", "RmtInf/Ustrd", required=False),
    )
    _check(ct)
    return ct

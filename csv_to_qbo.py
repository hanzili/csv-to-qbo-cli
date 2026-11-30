#!/usr/bin/env python3
"""Zero-dependency CLI to convert bank/Stripe CSVs into QuickBooks Web Connect (.qbo)
OFX SGML files with deterministic deduplicated FITIDs, plus NACHA ACH 94-char validation.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Optional, Sequence


TWO_PLACES = Decimal("0.01")

DATE_ALIASES = (
    "posting date",
    "post date",
    "transaction date",
    "trans date",
    "date",
    "created (utc)",
    "created",
    "available on",
    "effective date",
    "settlement date",
)
NAME_ALIASES = (
    "description",
    "payee",
    "name",
    "merchant",
    "merchant name",
    "customer",
    "customer description",
    "counterparty",
    "original description",
)
MEMO_ALIASES = (
    "memo",
    "notes",
    "note",
    "details",
    "extended details",
    "category",
    "type",
)
AMOUNT_ALIASES = (
    "net",
    "amount",
    "transaction amount",
    "total",
    "amount (usd)",
    "value",
)
DEBIT_ALIASES = ("debit", "withdrawal", "outflow", "charge", "debits", "money out")
CREDIT_ALIASES = ("credit", "deposit", "inflow", "payment", "credits", "money in")
CHECK_ALIASES = ("check or slip #", "check number", "check #", "checknum", "check no")
ID_ALIASES = ("fitid", "transaction id", "trans id", "id", "reference", "ref #", "reference number")
TYPE_ALIASES = ("type", "transaction type", "trntype")

VALID_ACCOUNT_TYPES = ("CHECKING", "SAVINGS", "MONEYMRKT", "CREDITLINE", "CREDITCARD")

DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%Y/%m/%d",
    "%m-%d-%Y",
    "%d-%b-%Y",
    "%b %d, %Y",
    "%Y%m%d",
)

NACHA_SERVICE_CLASSES = {"200", "220", "225", "280"}
NACHA_SEC_CODES = {
    "ACK", "ADV", "ARC", "ATX", "BOC", "CCD", "CIE", "COR", "CTX", "DNE",
    "ENR", "IAT", "MTE", "POP", "POS", "PPD", "RCK", "SHR", "TEL", "TRC",
    "TRX", "WEB", "XCK",
}
NACHA_CREDIT_CODES = {"22", "23", "24", "32", "33", "34", "42", "43", "44", "52", "53", "54"}
NACHA_DEBIT_CODES = {"27", "28", "29", "37", "38", "39", "47", "48", "49", "55", "56"}
NACHA_VALID_TX_CODES = NACHA_CREDIT_CODES | NACHA_DEBIT_CODES
NACHA_PRENOTE_CODES = {"23", "28", "33", "38", "43", "48", "53"}


@dataclass
class QBOTransaction:
    posted_date: str  # YYYYMMDD
    amount: Decimal
    name: str
    memo: str
    trntype: str
    fitid: str
    checknum: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "posted_date": self.posted_date,
            "amount": f"{self.amount:.2f}",
            "name": self.name,
            "memo": self.memo,
            "trntype": self.trntype,
            "fitid": self.fitid,
            "checknum": self.checknum,
        }


@dataclass
class QBOConfig:
    bank_id: str = "121000248"
    account_id: str = "000012345678"
    account_type: str = "CHECKING"
    currency: str = "USD"
    intu_bid: str = "3000"
    org: str = "Wells Fargo"
    fid: str = "3000"
    ledger_balance: Optional[Decimal] = None
    invert_amounts: bool = False
    use_source_id: bool = False
    amount_column: Optional[str] = None
    date_column: Optional[str] = None
    name_column: Optional[str] = None
    memo_column: Optional[str] = None


@dataclass
class NachaValidationIssue:
    line: int
    record_type: str
    severity: str  # "error" or "warning"
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "record_type": self.record_type,
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
        }


@dataclass
class NachaValidationReport:
    path: str
    valid: bool
    total_lines: int
    data_lines: int
    padding_lines: int
    batch_count: int
    entry_addenda_count: int
    entry_hash: int
    total_debit_cents: int
    total_credit_cents: int
    issues: list[NachaValidationIssue] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "valid": self.valid,
            "total_lines": self.total_lines,
            "data_lines": self.data_lines,
            "padding_lines": self.padding_lines,
            "batch_count": self.batch_count,
            "entry_addenda_count": self.entry_addenda_count,
            "entry_hash": f"{self.entry_hash:010d}",
            "total_debit": f"{Decimal(self.total_debit_cents) / 100:.2f}",
            "total_credit": f"{Decimal(self.total_credit_cents) / 100:.2f}",
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "issues": [i.to_dict() for i in self.issues],
        }


def parse_money(raw: Any) -> Optional[Decimal]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in {"-", "--", "N/A", "n/a"}:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = text.replace("$", "").replace(",", "").replace(" ", "")
    if text.startswith("+"):
        text = text[1:]
    try:
        val = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary amount: {raw!r}") from exc
    if negative:
        val = -abs(val)
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def parse_date_yyyymmdd(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Empty date value")
    # Strip trailing time/timezone on ISO-like strings ("2026-11-01 09:14:22" or "2026-11-01T09:14:22Z")
    head = re.split(r"[T ]+", text)[0]
    for candidate in (head, text):
        for fmt in DATE_FORMATS:
            try:
                dt = datetime.strptime(candidate, fmt)
                return dt.strftime("%Y%m%d")
            except ValueError:
                continue
    raise ValueError(f"Unrecognized date format: {raw!r}")


def sanitize_ofx_text(text: str, max_len: int) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", (text or "")).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    # Strip non-ASCII chars to keep USASCII / Windows-1252 QBO imports safe
    cleaned = cleaned.encode("ascii", errors="ignore").decode("ascii")
    # Escape SGML special characters
    cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
        # Avoid cutting an entity in half
        if "&" in cleaned[-5:]:
            cleaned = cleaned[: cleaned.rfind("&")].rstrip()
    return cleaned


def _normalize_header(h: str) -> str:
    return re.sub(r"\s+", " ", (h or "").strip().lower().lstrip("\ufeff"))


def _match_column(headers: Sequence[str], aliases: Sequence[str], override: Optional[str] = None) -> Optional[str]:
    norm_map = {_normalize_header(h): h for h in headers}
    if override:
        key = _normalize_header(override)
        if key in norm_map:
            return norm_map[key]
        raise ValueError(f"Requested column {override!r} not found in CSV headers: {list(headers)}")
    for alias in aliases:
        if alias in norm_map:
            return norm_map[alias]
    return None


def infer_trntype(amount: Decimal, raw_type: str = "", checknum: str = "", name: str = "") -> str:
    if checknum:
        return "CHECK"
    t = (raw_type or "").upper()
    n = (name or "").upper()
    if "CHECK" in t or n.startswith("CHECK #"):
        return "CHECK"
    if "FEE" in t or "MAINTENANCE FEE" in n or "SERVICE CHARGE" in n:
        return "FEE"
    if "INT" in t or "INTEREST" in n:
        return "INT"
    if "DEP" in t or "DEPOSIT" in n:
        return "DEP"
    if "POS" in t or "DEBIT_CARD" in t:
        return "POS" if amount < 0 else "CREDIT"
    if "ATM" in t:
        return "ATM"
    if "XFER" in t or "TRANSFER" in t or "PAYOUT" in t:
        return "XFER"
    return "CREDIT" if amount >= 0 else "DEBIT"


def make_deterministic_fitid(
    account_id: str,
    posted_date: str,
    amount: Decimal,
    name: str,
    occurrence: int,
    source_id: str = "",
    use_source_id: bool = False,
) -> str:
    if use_source_id and source_id:
        safe = re.sub(r"[^A-Za-z0-9._-]", "", source_id.strip())
        if safe:
            suffix = "" if occurrence == 0 else f"-{occurrence}"
            return (safe[: 32 - len(suffix)] + suffix)
    cents = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    norm_name = re.sub(r"\s+", " ", (name or "").strip().upper())
    payload = f"{account_id}|{posted_date}|{cents}|{norm_name}|{occurrence}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16].upper()
    return f"{posted_date}{digest}"


def load_transactions_from_csv(csv_path: Path, config: QBOConfig) -> list[QBOTransaction]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"CSV file has no header row: {csv_path}")
        headers = list(reader.fieldnames)

        date_col = _match_column(headers, DATE_ALIASES, config.date_column)
        if not date_col:
            raise ValueError(f"Could not detect date column in {headers}")

        name_col = _match_column(headers, NAME_ALIASES, config.name_column)
        memo_col = _match_column(headers, MEMO_ALIASES, config.memo_column)
        check_col = _match_column(headers, CHECK_ALIASES)
        id_col = _match_column(headers, ID_ALIASES)
        type_col = _match_column(headers, TYPE_ALIASES)

        amount_col = _match_column(headers, AMOUNT_ALIASES, config.amount_column)
        debit_col = _match_column(headers, DEBIT_ALIASES)
        credit_col = _match_column(headers, CREDIT_ALIASES)

        if not amount_col and not (debit_col or credit_col):
            raise ValueError(f"Could not detect amount or debit/credit columns in {headers}")

        seen_keys: dict[tuple[str, int, str], int] = defaultdict(int)
        used_fitids: set[str] = set()
        transactions: list[QBOTransaction] = []

        for row_idx, row in enumerate(reader, start=2):
            raw_date = (row.get(date_col) or "").strip()
            if not raw_date:
                continue
            posted_date = parse_date_yyyymmdd(raw_date)

            amount: Optional[Decimal] = None
            if amount_col:
                amount = parse_money(row.get(amount_col))
            else:
                debit_val = parse_money(row.get(debit_col)) if debit_col else None
                credit_val = parse_money(row.get(credit_col)) if credit_col else None
                if debit_val is not None and debit_val != Decimal("0.00"):
                    amount = -abs(debit_val)
                elif credit_val is not None and credit_val != Decimal("0.00"):
                    amount = abs(credit_val)
                elif debit_val == Decimal("0.00") or credit_val == Decimal("0.00"):
                    amount = Decimal("0.00")

            if amount is None:
                continue

            if config.invert_amounts:
                amount = (-amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

            raw_name = (row.get(name_col) or "").strip() if name_col else ""
            raw_memo = (row.get(memo_col) or "").strip() if memo_col else ""
            if not raw_name and raw_memo:
                raw_name = raw_memo
            if not raw_name:
                raw_name = f"Transaction Row {row_idx}"

            raw_check = (row.get(check_col) or "").strip() if check_col else ""
            checknum = re.sub(r"[^0-9A-Za-z]", "", raw_check)[:12]
            raw_type = (row.get(type_col) or "").strip() if type_col else ""
            source_id = (row.get(id_col) or "").strip() if id_col else ""

            trntype = infer_trntype(amount, raw_type=raw_type, checknum=checknum, name=raw_name)
            cents = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
            dedup_key = (posted_date, cents, re.sub(r"\s+", " ", raw_name.strip().upper()))
            occurrence = seen_keys[dedup_key]
            seen_keys[dedup_key] += 1

            fitid = make_deterministic_fitid(
                account_id=config.account_id,
                posted_date=posted_date,
                amount=amount,
                name=raw_name,
                occurrence=occurrence,
                source_id=source_id,
                use_source_id=config.use_source_id,
            )
            # Guarantee strict uniqueness within the file even under unusual source IDs
            collision_idx = 1
            base_fitid = fitid
            while fitid in used_fitids:
                suffix = f"_{collision_idx}"
                fitid = base_fitid[: 32 - len(suffix)] + suffix
                collision_idx += 1
            used_fitids.add(fitid)

            transactions.append(
                QBOTransaction(
                    posted_date=posted_date,
                    amount=amount,
                    name=sanitize_ofx_text(raw_name, 32),
                    memo=sanitize_ofx_text(raw_memo, 255) if raw_memo and raw_memo != raw_name else "",
                    trntype=trntype,
                    fitid=fitid,
                    checknum=checknum,
                )
            )

    transactions.sort(key=lambda t: (t.posted_date, t.fitid))
    return transactions


def render_qbo(
    transactions: Sequence[QBOTransaction],
    config: QBOConfig,
    dtserver: Optional[str] = None,
) -> str:
    acct_type = config.account_type.upper()
    if acct_type not in VALID_ACCOUNT_TYPES:
        raise ValueError(f"Unsupported account_type {acct_type!r}. Choose from {VALID_ACCOUNT_TYPES}")

    if not re.fullmatch(r"\d+", str(config.intu_bid).strip()):
        raise ValueError(f"INTU.BID must be numeric, got {config.intu_bid!r}")

    now_stamp = dtserver or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    if transactions:
        dtstart = min(t.posted_date for t in transactions) + "000000"
        dtend = max(t.posted_date for t in transactions) + "235959"
        dtasof = max(t.posted_date for t in transactions) + "120000"
    else:
        today = now_stamp[:8]
        dtstart = today + "000000"
        dtend = today + "235959"
        dtasof = today + "120000"

    if config.ledger_balance is not None:
        ledger_bal = config.ledger_balance.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    else:
        ledger_bal = sum((t.amount for t in transactions), Decimal("0.00")).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

    lines = [
        "OFXHEADER:100",
        "DATA:OFXSGML",
        "VERSION:102",
        "SECURITY:NONE",
        "ENCODING:USASCII",
        "CHARSET:1252",
        "COMPRESSION:NONE",
        "OLDFILEUID:NONE",
        "NEWFILEUID:NONE",
        "",
        "<OFX>",
        "  <SIGNONMSGSRSV1>",
        "    <SONRS>",
        "      <STATUS>",
        "        <CODE>0",
        "        <SEVERITY>INFO",
        "      </STATUS>",
        f"      <DTSERVER>{now_stamp}",
        "      <LANGUAGE>ENG",
        "      <FI>",
        f"        <ORG>{sanitize_ofx_text(config.org, 32)}",
        f"        <FID>{sanitize_ofx_text(config.fid, 32)}",
        "      </FI>",
        f"      <INTU.BID>{config.intu_bid}",
        "    </SONRS>",
        "  </SIGNONMSGSRSV1>",
    ]

    is_cc = acct_type == "CREDITCARD"
    if is_cc:
        lines.extend(
            [
                "  <CREDITCARDMSGSRSV1>",
                "    <CCSTMTTRNRS>",
                "      <TRNUID>1",
                "      <STATUS>",
                "        <CODE>0",
                "        <SEVERITY>INFO",
                "      </STATUS>",
                "      <CCSTMTRS>",
                f"        <CURDEF>{config.currency.upper()}",
                "        <CCACCTFROM>",
                f"          <ACCTID>{sanitize_ofx_text(config.account_id, 22)}",
                "        </CCACCTFROM>",
            ]
        )
    else:
        lines.extend(
            [
                "  <BANKMSGSRSV1>",
                "    <STMTTRNRS>",
                "      <TRNUID>1",
                "      <STATUS>",
                "        <CODE>0",
                "        <SEVERITY>INFO",
                "      </STATUS>",
                "      <STMTRS>",
                f"        <CURDEF>{config.currency.upper()}",
                "        <BANKACCTFROM>",
                f"          <BANKID>{sanitize_ofx_text(config.bank_id, 9)}",
                f"          <ACCTID>{sanitize_ofx_text(config.account_id, 22)}",
                f"          <ACCTTYPE>{acct_type}",
                "        </BANKACCTFROM>",
            ]
        )

    lines.extend(
        [
            "        <BANKTRANLIST>",
            f"          <DTSTART>{dtstart}",
            f"          <DTEND>{dtend}",
        ]
    )

    for tx in transactions:
        lines.extend(
            [
                "          <STMTTRN>",
                f"            <TRNTYPE>{tx.trntype}",
                f"            <DTPOSTED>{tx.posted_date}120000",
                f"            <TRNAMT>{tx.amount:.2f}",
                f"            <FITID>{tx.fitid}",
            ]
        )
        if tx.checknum:
            lines.append(f"            <CHECKNUM>{tx.checknum}")
        lines.append(f"            <NAME>{tx.name}")
        if tx.memo:
            lines.append(f"            <MEMO>{tx.memo}")
        lines.append("          </STMTTRN>")

    lines.extend(
        [
            "        </BANKTRANLIST>",
            "        <LEDGERBAL>",
            f"          <BALAMT>{ledger_bal:.2f}",
            f"          <DTASOF>{dtasof}",
            "        </LEDGERBAL>",
        ]
    )

    if is_cc:
        lines.extend(
            [
                "      </CCSTMTRS>",
                "    </CCSTMTTRNRS>",
                "  </CREDITCARDMSGSRSV1>",
            ]
        )
    else:
        lines.extend(
            [
                "      </STMTRS>",
                "    </STMTTRNRS>",
                "  </BANKMSGSRSV1>",
            ]
        )

    lines.append("</OFX>")
    return "\n".join(lines) + "\n"


def validate_aba_routing(routing9: str) -> bool:
    if not re.fullmatch(r"\d{9}", routing9):
        return False
    digits = [int(ch) for ch in routing9]
    checksum = (
        3 * (digits[0] + digits[3] + digits[6])
        + 7 * (digits[1] + digits[4] + digits[7])
        + 1 * (digits[2] + digits[5] + digits[8])
    )
    return checksum % 10 == 0


def validate_nacha_file(path: Path) -> NachaValidationReport:
    raw_text = path.read_text(encoding="ascii", errors="replace")
    raw_lines = raw_text.splitlines()
    issues: list[NachaValidationIssue] = []

    def add_issue(line: int, rec: str, severity: str, code: str, msg: str) -> None:
        issues.append(NachaValidationIssue(line, rec, severity, code, msg))

    if not raw_lines:
        add_issue(0, "?", "error", "EMPTY_FILE", "NACHA file is empty.")
        return NachaValidationReport(str(path), False, 0, 0, 0, 0, 0, 0, 0, 0, issues)

    seen_header = False
    seen_file_control = False
    in_batch = False
    current_batch_num = ""
    current_batch_service = ""
    current_batch_company_id = ""
    current_batch_odfi = ""
    batch_entry_addenda = 0
    batch_entry_hash = 0
    batch_debit_cents = 0
    batch_credit_cents = 0
    last_entry_expects_addenda = False

    file_batches = 0
    file_entry_addenda = 0
    file_entry_hash = 0
    file_debit_cents = 0
    file_credit_cents = 0
    data_lines = 0
    padding_lines = 0

    for idx, line in enumerate(raw_lines, start=1):
        rec_type = line[0] if line else "?"

        if len(line) != 94:
            add_issue(
                idx,
                rec_type,
                "error",
                "LINE_LENGTH",
                f"Expected exactly 94 characters, got {len(line)}.",
            )
            if len(line) < 94:
                continue

        # Padding lines (all '9's) allowed only after File Control record
        if line == "9" * 94:
            if not seen_file_control:
                add_issue(
                    idx,
                    "9",
                    "error",
                    "PREMATURE_PADDING",
                    "999...9 blocking-factor padding appeared before File Control (Type 9) record.",
                )
            padding_lines += 1
            continue

        if seen_file_control:
            add_issue(
                idx,
                rec_type,
                "error",
                "DATA_AFTER_FILE_CONTROL",
                "Non-padding record encountered after File Control (Type 9) record.",
            )
            continue

        data_lines += 1

        if rec_type == "1":
            if idx != 1 or seen_header:
                add_issue(idx, "1", "error", "DUPLICATE_FILE_HEADER", "File Header (Type 1) must appear once on line 1.")
            seen_header = True
            if line[1:3] != "01":
                add_issue(idx, "1", "error", "BAD_PRIORITY", f"Priority Code must be '01', got {line[1:3]!r}.")
            imm_dest = line[3:13]
            if not re.fullmatch(r" \d{9}", imm_dest):
                add_issue(idx, "1", "error", "BAD_IMM_DEST", f"Immediate Destination must be space + 9 digits, got {imm_dest!r}.")
            elif not validate_aba_routing(imm_dest.strip()):
                add_issue(idx, "1", "error", "BAD_IMM_DEST_ABA", f"Immediate Destination routing {imm_dest.strip()} failed ABA MOD-10 check.")
            if line[34:37] != "094":
                add_issue(idx, "1", "error", "BAD_RECORD_SIZE", f"Record Size must be '094', got {line[34:37]!r}.")
            if line[37:39] != "10":
                add_issue(idx, "1", "error", "BAD_BLOCKING_FACTOR", f"Blocking Factor must be '10', got {line[37:39]!r}.")
            if line[39:40] != "1":
                add_issue(idx, "1", "error", "BAD_FORMAT_CODE", f"Format Code must be '1', got {line[39:40]!r}.")

        elif rec_type == "5":
            if not seen_header:
                add_issue(idx, "5", "error", "MISSING_FILE_HEADER", "Batch Header appeared before File Header (Type 1).")
            if in_batch:
                add_issue(idx, "5", "error", "UNCLOSED_BATCH", f"New Batch Header started before Batch {current_batch_num} closed with Type 8.")
            in_batch = True
            file_batches += 1
            current_batch_service = line[1:4]
            current_batch_company_id = line[40:50]
            sec_code = line[50:53]
            current_batch_odfi = line[79:87]
            current_batch_num = line[87:94]
            batch_entry_addenda = 0
            batch_entry_hash = 0
            batch_debit_cents = 0
            batch_credit_cents = 0
            last_entry_expects_addenda = False

            if current_batch_service not in NACHA_SERVICE_CLASSES:
                add_issue(idx, "5", "error", "BAD_SERVICE_CLASS", f"Invalid Service Class Code {current_batch_service!r}.")
            if sec_code not in NACHA_SEC_CODES:
                add_issue(idx, "5", "warning", "UNKNOWN_SEC_CODE", f"Uncommon/unknown SEC code {sec_code!r}.")
            if not re.fullmatch(r"\d{8}", current_batch_odfi):
                add_issue(idx, "5", "error", "BAD_ODFI", f"Originating DFI ID must be 8 digits, got {current_batch_odfi!r}.")
            if not re.fullmatch(r"\d{7}", current_batch_num):
                add_issue(idx, "5", "error", "BAD_BATCH_NUM", f"Batch Number must be 7 digits, got {current_batch_num!r}.")

        elif rec_type == "6":
            if not in_batch:
                add_issue(idx, "6", "error", "ORPHAN_ENTRY", "Entry Detail (Type 6) appeared outside a batch.")
                continue
            tx_code = line[1:3]
            rdfi_8 = line[3:11]
            check_digit = line[11:12]
            amount_str = line[29:39]
            addenda_ind = line[78:79]

            if tx_code not in NACHA_VALID_TX_CODES:
                add_issue(idx, "6", "error", "BAD_TX_CODE", f"Invalid ACH Transaction Code {tx_code!r}.")

            routing9 = rdfi_8 + check_digit
            if not validate_aba_routing(routing9):
                add_issue(idx, "6", "error", "BAD_RDFI_ABA", f"Receiving DFI routing {routing9!r} failed ABA MOD-10 checksum.")
            if re.fullmatch(r"\d{8}", rdfi_8):
                batch_entry_hash = (batch_entry_hash + int(rdfi_8)) % 10_000_000_000

            if not re.fullmatch(r"\d{10}", amount_str):
                add_issue(idx, "6", "error", "BAD_AMOUNT", f"Entry amount must be 10 numeric cents digits, got {amount_str!r}.")
            else:
                cents = int(amount_str)
                if tx_code in NACHA_PRENOTE_CODES and cents != 0:
                    add_issue(idx, "6", "error", "NONZERO_PRENOTE", f"Prenote transaction code {tx_code} must have $0.00 amount, got {cents} cents.")
                if tx_code in NACHA_CREDIT_CODES:
                    batch_credit_cents += cents
                elif tx_code in NACHA_DEBIT_CODES:
                    batch_debit_cents += cents

            if addenda_ind not in {"0", "1"}:
                add_issue(idx, "6", "error", "BAD_ADDENDA_IND", f"Addenda indicator must be '0' or '1', got {addenda_ind!r}.")
            last_entry_expects_addenda = addenda_ind == "1"
            batch_entry_addenda += 1

        elif rec_type == "7":
            if not in_batch:
                add_issue(idx, "7", "error", "ORPHAN_ADDENDA", "Addenda (Type 7) appeared outside a batch.")
                continue
            if not last_entry_expects_addenda:
                add_issue(idx, "7", "warning", "UNEXPECTED_ADDENDA", "Addenda (Type 7) followed an entry whose addenda indicator was '0'.")
            batch_entry_addenda += 1

        elif rec_type == "8":
            if not in_batch:
                add_issue(idx, "8", "error", "ORPHAN_BATCH_CONTROL", "Batch Control (Type 8) appeared without matching Batch Header (Type 5).")
                continue
            ctrl_service = line[1:4]
            ctrl_count = line[4:10]
            ctrl_hash = line[10:20]
            ctrl_debit = line[20:32]
            ctrl_credit = line[32:44]
            ctrl_company = line[44:54]
            ctrl_odfi = line[79:87]
            ctrl_batch_num = line[87:94]

            if ctrl_service != current_batch_service:
                add_issue(idx, "8", "error", "BATCH_SERVICE_MISMATCH", f"Batch Control service class {ctrl_service} != Batch Header {current_batch_service}.")
            if ctrl_company != current_batch_company_id:
                add_issue(idx, "8", "error", "BATCH_COMPANY_MISMATCH", "Batch Control Company ID does not match Batch Header.")
            if ctrl_odfi != current_batch_odfi:
                add_issue(idx, "8", "error", "BATCH_ODFI_MISMATCH", f"Batch Control ODFI {ctrl_odfi} != Batch Header {current_batch_odfi}.")
            if ctrl_batch_num != current_batch_num:
                add_issue(idx, "8", "error", "BATCH_NUM_MISMATCH", f"Batch Control number {ctrl_batch_num} != Batch Header {current_batch_num}.")

            if not ctrl_count.isdigit() or int(ctrl_count) != batch_entry_addenda:
                add_issue(idx, "8", "error", "BATCH_COUNT_MISMATCH", f"Batch Control entry/addenda count {ctrl_count!r} != computed {batch_entry_addenda:06d}.")
            if not ctrl_hash.isdigit() or int(ctrl_hash) != batch_entry_hash:
                add_issue(idx, "8", "error", "BATCH_HASH_MISMATCH", f"Batch Control entry hash {ctrl_hash!r} != computed {batch_entry_hash:010d}.")
            if not ctrl_debit.isdigit() or int(ctrl_debit) != batch_debit_cents:
                add_issue(idx, "8", "error", "BATCH_DEBIT_MISMATCH", f"Batch Control total debits {ctrl_debit!r} != computed {batch_debit_cents:012d}.")
            if not ctrl_credit.isdigit() or int(ctrl_credit) != batch_credit_cents:
                add_issue(idx, "8", "error", "BATCH_CREDIT_MISMATCH", f"Batch Control total credits {ctrl_credit!r} != computed {batch_credit_cents:012d}.")

            file_entry_addenda += batch_entry_addenda
            file_entry_hash = (file_entry_hash + batch_entry_hash) % 10_000_000_000
            file_debit_cents += batch_debit_cents
            file_credit_cents += batch_credit_cents
            in_batch = False

        elif rec_type == "9":
            if in_batch:
                add_issue(idx, "9", "error", "UNCLOSED_BATCH", f"File Control reached while Batch {current_batch_num} was still open.")
            seen_file_control = True
            fc_batches = line[1:7]
            fc_blocks = line[7:13]
            fc_entries = line[13:21]
            fc_hash = line[21:31]
            fc_debit = line[31:43]
            fc_credit = line[43:55]

            expected_blocks = math.ceil(data_lines / 10)
            if not fc_batches.isdigit() or int(fc_batches) != file_batches:
                add_issue(idx, "9", "error", "FILE_BATCH_MISMATCH", f"File Control batch count {fc_batches!r} != computed {file_batches:06d}.")
            if not fc_blocks.isdigit() or int(fc_blocks) != expected_blocks:
                add_issue(idx, "9", "error", "FILE_BLOCK_MISMATCH", f"File Control block count {fc_blocks!r} != computed {expected_blocks:06d}.")
            if not fc_entries.isdigit() or int(fc_entries) != file_entry_addenda:
                add_issue(idx, "9", "error", "FILE_ENTRY_MISMATCH", f"File Control entry/addenda count {fc_entries!r} != computed {file_entry_addenda:08d}.")
            if not fc_hash.isdigit() or int(fc_hash) != file_entry_hash:
                add_issue(idx, "9", "error", "FILE_HASH_MISMATCH", f"File Control entry hash {fc_hash!r} != computed {file_entry_hash:010d}.")
            if not fc_debit.isdigit() or int(fc_debit) != file_debit_cents:
                add_issue(idx, "9", "error", "FILE_DEBIT_MISMATCH", f"File Control total debits {fc_debit!r} != computed {file_debit_cents:012d}.")
            if not fc_credit.isdigit() or int(fc_credit) != file_credit_cents:
                add_issue(idx, "9", "error", "FILE_CREDIT_MISMATCH", f"File Control total credits {fc_credit!r} != computed {file_credit_cents:012d}.")

        else:
            add_issue(idx, rec_type, "error", "UNKNOWN_RECORD_TYPE", f"Unknown NACHA record type {rec_type!r}.")

    if not seen_header:
        add_issue(1, "1", "error", "MISSING_FILE_HEADER", "Missing File Header (Type 1) record.")
    if not seen_file_control:
        add_issue(len(raw_lines), "9", "error", "MISSING_FILE_CONTROL", "Missing File Control (Type 9) record.")
    if len(raw_lines) % 10 != 0:
        add_issue(
            len(raw_lines),
            "9",
            "error",
            "BLOCKING_FACTOR_PADDING",
            f"Total line count ({len(raw_lines)}) is not a multiple of blocking factor 10 (missing 999...9 padding lines).",
        )

    valid = all(i.severity != "error" for i in issues)
    return NachaValidationReport(
        path=str(path),
        valid=valid,
        total_lines=len(raw_lines),
        data_lines=data_lines,
        padding_lines=padding_lines,
        batch_count=file_batches,
        entry_addenda_count=file_entry_addenda,
        entry_hash=file_entry_hash,
        total_debit_cents=file_debit_cents,
        total_credit_cents=file_credit_cents,
        issues=issues,
    )


def render_nacha_markdown(report: NachaValidationReport) -> str:
    status = "PASS" if report.valid else "FAIL"
    lines = [
        f"# NACHA ACH Validation Report — {status}",
        "",
        f"- **File:** `{report.path}`",
        f"- **Lines:** {report.total_lines} total ({report.data_lines} data + {report.padding_lines} block-padding)",
        f"- **Batches:** {report.batch_count} | **Entries/Addenda:** {report.entry_addenda_count}",
        f"- **Entry Hash:** `{report.entry_hash:010d}`",
        f"- **Total Debits:** `${Decimal(report.total_debit_cents) / 100:,.2f}` | **Total Credits:** `${Decimal(report.total_credit_cents) / 100:,.2f}`",
        f"- **Errors:** {report.error_count} | **Warnings:** {report.warning_count}",
        "",
    ]
    if not report.issues:
        lines.append("All 94-character records, ABA routing checksums, hashes, totals, and blocking-factor padding passed.")
    else:
        lines.extend(
            [
                "| Line | Type | Severity | Code | Message |",
                "| ---: | :---: | :---: | --- | --- |",
            ]
        )
        for issue in report.issues:
            lines.append(
                f"| {issue.line} | `{issue.record_type}` | {issue.severity.upper()} | `{issue.code}` | {issue.message} |"
            )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="csv_to_qbo.py",
        description="Convert bank/Stripe CSVs into QuickBooks Web Connect (.qbo) OFX SGML files, or validate NACHA ACH files.",
    )
    parser.add_argument("input_path", nargs="?", help="Input bank/Stripe CSV file to convert to .qbo")
    parser.add_argument("-o", "--output", help="Output .qbo (or validation report) file path; defaults to stdout")
    parser.add_argument("--intu-bid", default="3000", help="Intuit Bank ID (<INTU.BID>), default 3000")
    parser.add_argument("--org", default="Wells Fargo", help="Financial Institution <ORG> name")
    parser.add_argument("--fid", default="3000", help="Financial Institution <FID>")
    parser.add_argument("--bank-id", default="121000248", help="9-digit routing / <BANKID> for bank accounts")
    parser.add_argument("--account-id", default="000012345678", help="Account number / <ACCTID>")
    parser.add_argument(
        "--account-type",
        default="CHECKING",
        choices=VALID_ACCOUNT_TYPES,
        help="Account type (use CREDITCARD for credit card .qbo statements)",
    )
    parser.add_argument("--currency", default="USD", help="3-letter ISO currency code (default USD)")
    parser.add_argument("--ledger-balance", help="Explicit ending <LEDGERBAL> amount (defaults to sum of transactions)")
    parser.add_argument("--invert-amounts", action="store_true", help="Flip transaction signs (useful for credit card CSVs)")
    parser.add_argument("--use-source-id", action="store_true", help="Prefer CSV transaction ID column for <FITID> when present")
    parser.add_argument("--date-col", help="Explicit CSV date column name")
    parser.add_argument("--name-col", help="Explicit CSV payee/description column name")
    parser.add_argument("--memo-col", help="Explicit CSV memo column name")
    parser.add_argument("--amount-col", help="Explicit CSV amount column name (e.g. 'Net' or 'Amount')")
    parser.add_argument("--validate-nacha", metavar="ACH_FILE", help="Validate a 94-character NACHA ACH file instead of converting CSV")
    parser.add_argument("--format", choices=("qbo", "json", "markdown"), default="qbo", help="Output format (qbo/json for CSV mode; markdown/json for --validate-nacha)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.validate_nacha:
        report = validate_nacha_file(Path(args.validate_nacha))
        out_text = (
            json.dumps(report.to_dict(), indent=2) + "\n"
            if args.format == "json"
            else render_nacha_markdown(report)
        )
        if args.output:
            Path(args.output).write_text(out_text, encoding="utf-8")
        else:
            sys.stdout.write(out_text)
        return 0 if report.valid else 1

    if not args.input_path:
        parser.error("Provide an input CSV path or use --validate-nacha <file.ach>.")

    config = QBOConfig(
        bank_id=args.bank_id,
        account_id=args.account_id,
        account_type=args.account_type,
        currency=args.currency,
        intu_bid=args.intu_bid,
        org=args.org,
        fid=args.fid,
        ledger_balance=parse_money(args.ledger_balance) if args.ledger_balance else None,
        invert_amounts=args.invert_amounts,
        use_source_id=args.use_source_id,
        amount_column=args.amount_col,
        date_column=args.date_col,
        name_column=args.name_col,
        memo_column=args.memo_col,
    )
    transactions = load_transactions_from_csv(Path(args.input_path), config)

    if args.format == "json":
        payload = {
            "account_type": config.account_type,
            "intu_bid": config.intu_bid,
            "transaction_count": len(transactions),
            "net_total": f"{sum((t.amount for t in transactions), Decimal('0.00')):.2f}",
            "transactions": [t.to_dict() for t in transactions],
        }
        out_text = json.dumps(payload, indent=2) + "\n"
    else:
        out_text = render_qbo(transactions, config)

    if args.output:
        Path(args.output).write_text(out_text, encoding="utf-8")
    else:
        sys.stdout.write(out_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

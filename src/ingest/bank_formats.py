"""Held-out bank statement formats (M4.6).

Re-renders the frozen dev statement (HDFC-style narrations from
settlement_chain) in the wording of other banks. Rows, txn ids, dates and
amounts are untouched, so the same ground truth scores every format; only
the text changes - narration wording and where the UTR sits.

Design and predictions were committed before this file existed (a14af4a,
docs/THREE_WAY_PLAN.md "M4.6 held-out formats"). The rules were frozen
before that (cc90d18) and are never tuned against these formats.

Formats:
- dev:          the original statement, unchanged.
- star:         SBI-style "BY TRANSFER-NEFT*<UTR>*..." - separators only (control).
- abbreviated:  ICICI-style, IFSC-prefixed UTR, fixed-width cut, "RTN" for returns.
- ref_column:   UTR moved out of the narration into a separate ref_no column.
"""

import re

from src.ingest.settlement_chain import GATEWAY_NARRATION

FORMATS = ("dev", "star", "abbreviated", "ref_column")
HELD_OUT_FORMATS = FORMATS[1:]
ABBREVIATED_WIDTH = 40

_INTEREST = re.compile(r"^INT\.PD (\S+)$")
_RETURN = re.compile(r"^NEFT RETURN-(\d+)-")
_OTHER = re.compile(r"^NEFT CR-(.+)-(INV\d+)$")


def parse_dev_row(row: dict) -> dict:
    """What a dev-format row says, independent of wording."""
    n = row["narration"]
    if n.startswith(GATEWAY_NARRATION):
        tail = n[len(GATEWAY_NARRATION):].lstrip("-")
        if tail == "BULK STLMT":
            return {"kind": "gateway_bulk", "utr": ""}
        return {"kind": "gateway_credit", "utr": tail}   # full, partial, or "" (missing)
    if m := _RETURN.match(n):
        return {"kind": "return", "utr": m.group(1)}
    if n == "NEFT INWARD CHGS INCL GST":
        return {"kind": "charge"}
    if m := _INTEREST.match(n):
        return {"kind": "interest", "date": m.group(1)}
    if m := _OTHER.match(n):
        return {"kind": "other_credit", "payer": m.group(1), "ref": m.group(2)}
    raise ValueError(f"unrecognised dev narration: {n!r}")


def _star(e: dict) -> tuple[str, str]:
    k = e["kind"]
    if k == "gateway_credit":
        return (f"BY TRANSFER-NEFT*{e['utr']}*RAZORPAY SOFTWARE*" if e["utr"]
                else "BY TRANSFER-NEFT*RAZORPAY SOFTWARE*"), ""
    if k == "gateway_bulk":
        return "BY TRANSFER-NEFT*RAZORPAY SOFTWARE*BULK*", ""
    if k == "return":
        return f"TO TRANSFER-NEFT RETURN*{e['utr']}*", ""
    if k == "charge":
        return "TO TRANSFER-NEFT CHGS", ""
    if k == "interest":
        return "BY INTEREST CREDIT", ""
    return f"BY TRANSFER-NEFT*{e['payer']}*{e['ref']}*", ""


def _abbreviated(e: dict) -> tuple[str, str]:
    k = e["kind"]
    name = "RAZORPAY SOFTWARE PRIVATE LIMITED"
    if k == "gateway_credit":
        n = f"NEFT-YESBN{e['utr']}-{name}" if e["utr"] else f"NEFT-{name}"
    elif k == "gateway_bulk":
        n = f"NEFT-BULK-{name}"
    elif k == "return":
        n = f"NEFT RTN-{e['utr']}-BENEFICIARY ACCT CLOSED"
    elif k == "charge":
        n = "NEFT CHRG+GST"
    elif k == "interest":
        n = f"INT.PD:{e['date']}"
    else:
        n = f"NEFT-{e['payer']}-{e['ref']}"
    return n[:ABBREVIATED_WIDTH], ""


def _ref_column(e: dict) -> tuple[str, str]:
    k = e["kind"]
    if k == "gateway_credit":
        return "NEFT INWARD-RAZORPAY SOFTWARE PVT LTD", e["utr"]
    if k == "gateway_bulk":
        return "NEFT INWARD-RAZORPAY SOFTWARE PVT LTD", ""
    if k == "return":
        return "NEFT REV-INWARD RETURN", e["utr"]
    if k == "charge":
        return "SERVICE CHARGES GST", ""
    if k == "interest":
        return "INTEREST CREDIT", ""
    return f"NEFT INWARD-{e['payer']}", e["ref"]


_RENDERERS = {"star": _star, "abbreviated": _abbreviated, "ref_column": _ref_column}


def render_statement(bank_statement: list[dict], fmt: str) -> list[dict]:
    """The same statement in another bank's wording. Every row gets a ref_no column."""
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; choose from {FORMATS}")
    out = []
    for row in bank_statement:
        new = dict(row)
        if fmt == "dev":
            new.setdefault("ref_no", "")
        else:
            new["narration"], new["ref_no"] = _RENDERERS[fmt](parse_dev_row(row))
        out.append(new)
    return out

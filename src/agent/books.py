"""The books for hop C: the only way any system - rules or agent - changes them.

Every payout and every bank row has a status. A system proposes actions; the
code here verifies each one against the records before applying it. A
rejected action changes nothing and is logged with the reason, so neither
the rules nor the agent can talk their way into a wrong state.

The verifier checks arithmetic and consistency only - amounts, dates,
what's still open - never narration keywords, so it works the same on every
bank format.
"""

import copy
from datetime import date, datetime, timezone

MAX_CHARGE_PAISE = 5_000      # bank charge deducted at source: Rs.50 at most
MATCH_WINDOW_DAYS = 10        # a credit lands within 10 days of its payout
JOURNAL_ACCOUNTS = {          # account -> which side of the bank row it needs
    "bank_charges": "debit",
    "interest_income": "credit",
    "suspense_receipt": "credit",
}
ACTIONS = ("match", "repoint_match", "record_returned_credit", "book_journal", "raise_dispute", "escalate")


class Rejected(Exception):
    """An action that failed verification. The message says why."""


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


class Books:
    def __init__(self, settlements: list[dict], bank_statement: list[dict], hop_c_output: dict):
        self.settlements = {s["id"]: s for s in settlements}
        self.rows = {r["txn_id"]: r for r in bank_statement}
        self.payout = {sid: {"status": "open"} for sid in self.settlements}
        self.row = {t: {"status": "open"} for t in self.rows}
        for m in hop_c_output["matches"]:
            self.row[m["txn_id"]] = {"status": "matched", "settlement_ids": list(m["settlement_ids"])}
            for sid in m["settlement_ids"]:
                self.payout[sid] = {"status": "matched", "txn_id": m["txn_id"]}
        self.journal: list[dict] = []   # balanced entries, built here, never by the proposer
        self.log: list[dict] = []       # every action proposed, with the verdict

    # ---- helpers -------------------------------------------------------
    def _settled_on(self, sid: str) -> date:
        return datetime.fromtimestamp(self.settlements[sid]["created_at"], tz=timezone.utc).date()

    def _date(self, txn_id: str) -> date:
        return date.fromisoformat(self.rows[txn_id]["txn_date"])

    def _need_payout(self, sid: str, status: str = "open") -> None:
        if sid not in self.settlements:
            raise Rejected(f"no payout {sid}")
        if self.payout[sid]["status"] != status:
            raise Rejected(f"payout {sid} is {self.payout[sid]['status']}, not {status}")

    def _need_row(self, txn_id: str, side: str, status: str = "open") -> dict:
        if txn_id not in self.rows:
            raise Rejected(f"no bank row {txn_id}")
        if self.row[txn_id]["status"] != status:
            raise Rejected(f"bank row {txn_id} is {self.row[txn_id]['status']}, not {status}")
        r = self.rows[txn_id]
        if r[side] <= 0:
            raise Rejected(f"bank row {txn_id} is not a {side}")
        return r

    def could_be_payout_credit(self, sid: str, txn_id: str) -> bool:
        """Open credit that fits this payout alone: exact or short by a charge, within the window."""
        r = self.rows[txn_id]
        if self.row[txn_id]["status"] != "open" or r["credit"] <= 0:
            return False
        gap = self.settlements[sid]["amount"] - _paise(r["credit"])
        days = (self._date(txn_id) - self._settled_on(sid)).days
        return 0 <= gap <= MAX_CHARGE_PAISE and 0 <= days <= MATCH_WINDOW_DAYS

    # ---- actions -------------------------------------------------------
    def apply(self, action: dict) -> dict:
        """Verify and apply one action. Returns the log entry ({..., "ok", "reason"})."""
        entry = {"action": copy.deepcopy(action), "ok": True, "reason": ""}
        before = copy.deepcopy((self.payout, self.row, self.journal))
        try:
            kind = action.get("type")
            if kind not in ACTIONS:
                raise Rejected(f"unknown action type {kind!r}")
            getattr(self, f"_{kind}")(action)
        except Rejected as e:
            self.payout, self.row, self.journal = before
            entry.update(ok=False, reason=str(e))
        except (KeyError, TypeError) as e:
            self.payout, self.row, self.journal = before
            entry.update(ok=False, reason=f"malformed action: {e!r}")
        self.log.append(entry)
        return entry

    def _match(self, a: dict) -> None:
        sids = list(dict.fromkeys(a["settlement_ids"]))
        if not sids:
            raise Rejected("no payouts given")
        for sid in sids:
            self._need_payout(sid)
        r = self._need_row(a["txn_id"], "credit")
        gap = sum(self.settlements[s]["amount"] for s in sids) - _paise(r["credit"])
        if not 0 <= gap <= MAX_CHARGE_PAISE:
            raise Rejected(f"payouts sum to {gap / 100:+,.2f} vs the credit; allowed gap is 0 to Rs.{MAX_CHARGE_PAISE / 100:.0f}")
        days = (self._date(a["txn_id"]) - max(self._settled_on(s) for s in sids)).days
        if not 0 <= days <= MATCH_WINDOW_DAYS:
            raise Rejected(f"credit is {days} days after the latest payout; allowed 0-{MATCH_WINDOW_DAYS}")
        self.row[a["txn_id"]] = {"status": "matched", "settlement_ids": sids}
        for sid in sids:
            self.payout[sid] = {"status": "matched", "txn_id": a["txn_id"]}
        if gap:
            self.journal.append({"txn_id": a["txn_id"], "lines": [
                {"account": "bank_charges", "debit": gap}, {"account": "gateway_receivable", "credit": gap}]})

    def _repoint_match(self, a: dict) -> None:
        sid, old, ret, new = a["settlement_id"], a["from_txn"], a["return_txn"], a["to_txn"]
        self._need_payout(sid, "matched")
        if self.payout[sid]["txn_id"] != old:
            raise Rejected(f"payout {sid} is matched to {self.payout[sid]['txn_id']}, not {old}")
        if self.row[old]["settlement_ids"] != [sid]:
            raise Rejected(f"{old} covers several payouts; repoint one-to-one matches only")
        r_ret = self._need_row(ret, "debit")
        if r_ret["debit"] != self.rows[old]["credit"] or self._date(ret) < self._date(old):
            raise Rejected(f"{ret} is not a later debit of exactly {old}'s amount")
        r_new = self._need_row(new, "credit")
        if _paise(r_new["credit"]) != self.settlements[sid]["amount"] or self._date(new) < self._date(ret):
            raise Rejected(f"{new} is not a later credit of exactly the payout amount")
        self.row[old] = {"status": "returned_pair", "pair": ret}
        self.row[ret] = {"status": "returned_pair", "pair": old}
        self.row[new] = {"status": "matched", "settlement_ids": [sid]}
        self.payout[sid] = {"status": "matched", "txn_id": new}

    def _record_returned_credit(self, a: dict) -> None:
        c, d = self._need_row(a["credit_txn"], "credit"), self._need_row(a["return_txn"], "debit")
        if c["credit"] != d["debit"] or self._date(a["return_txn"]) < self._date(a["credit_txn"]):
            raise Rejected("return must be a later debit of exactly the credit's amount")
        self.row[a["credit_txn"]] = {"status": "returned_pair", "pair": a["return_txn"]}
        self.row[a["return_txn"]] = {"status": "returned_pair", "pair": a["credit_txn"]}

    def _book_journal(self, a: dict) -> None:
        account = a["account"]
        if account not in JOURNAL_ACCOUNTS:
            raise Rejected(f"unknown account {account!r}; use one of {sorted(JOURNAL_ACCOUNTS)}")
        side = JOURNAL_ACCOUNTS[account]
        r = self._need_row(a["txn_id"], side)
        amount = _paise(r[side])
        lines = ([{"account": account, "debit": amount}, {"account": "bank", "credit": amount}] if side == "debit"
                 else [{"account": "bank", "debit": amount}, {"account": account, "credit": amount}])
        self.journal.append({"txn_id": a["txn_id"], "lines": lines})
        self.row[a["txn_id"]] = {"status": "journal", "account": account}

    def _raise_dispute(self, a: dict) -> None:
        sid = a["settlement_id"]
        self._need_payout(sid)
        fits = [t for t in self.rows if self.could_be_payout_credit(sid, t)]
        if fits:
            raise Rejected(f"open credit(s) {', '.join(fits)} could be this payout's money; rule them out first")
        self.payout[sid] = {"status": "disputed"}

    def _escalate(self, a: dict) -> None:
        if not a.get("reason"):
            raise Rejected("an escalation needs a reason")

    # ---- view ----------------------------------------------------------
    def state(self) -> dict:
        return {"payout": copy.deepcopy(self.payout), "row": copy.deepcopy(self.row)}

    def journal_balanced(self) -> bool:
        return all(sum(l.get("debit", 0) for l in e["lines"]) == sum(l.get("credit", 0) for l in e["lines"])
                   for e in self.journal)

"""Core data model: vouchers, exceptions and ledger masters shared by all modules."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

ZERO = Decimal("0.00")


def money(x) -> Decimal:
    """Round anything number-like to 2 decimals (paise)."""
    if x is None:
        return ZERO
    if not isinstance(x, Decimal):
        x = Decimal(str(x))
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Entry:
    ledger: str
    amount: Decimal  # always positive
    is_debit: bool

    @property
    def dr(self) -> Decimal:
        return self.amount if self.is_debit else ZERO

    @property
    def cr(self) -> Decimal:
        return ZERO if self.is_debit else self.amount


@dataclass
class Voucher:
    vch_type: str  # Payment / Receipt / Contra / Journal
    date: date
    narration: str = ""
    entries: list[Entry] = field(default_factory=list)
    party_ledger: str | None = None
    reference: str = ""
    source: str = ""  # e.g. "Bank row 12"

    def debit(self, ledger: str, amount) -> "Voucher":
        amt = money(amount)
        if amt < 0:
            return self.credit(ledger, -amt)
        if amt != 0:
            self.entries.append(Entry(ledger, amt, True))
        return self

    def credit(self, ledger: str, amount) -> "Voucher":
        amt = money(amount)
        if amt < 0:
            return self.debit(ledger, -amt)
        if amt != 0:
            self.entries.append(Entry(ledger, amt, False))
        return self

    @property
    def total_dr(self) -> Decimal:
        return sum((e.dr for e in self.entries), ZERO)

    @property
    def total_cr(self) -> Decimal:
        return sum((e.cr for e in self.entries), ZERO)

    def is_balanced(self) -> bool:
        return self.total_dr == self.total_cr and self.total_dr > 0

    def merged(self) -> "Voucher":
        """Net repeated ledgers into one line each (keeps vouchers tidy)."""
        out: dict[str, Decimal] = {}  # ledger -> net debit
        for e in self.entries:
            out[e.ledger] = out.get(e.ledger, ZERO) + (e.amount if e.is_debit else -e.amount)
        self.entries = [Entry(l, abs(a), a > 0) for l, a in out.items() if a != 0]
        return self


@dataclass
class Issue:
    level: str  # "ERROR" (not posted / posted to suspense) or "WARNING" (posted, please review)
    source: str
    message: str
    date: date | None = None
    amount: Decimal | None = None


@dataclass
class Result:
    """Output of one module run."""
    vouchers: list[Voucher] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    # ledger name -> parent group, for ledgers this tool creates or the user listed
    masters: dict[str, str] = field(default_factory=dict)
    # extra report tables: sheet name -> pandas DataFrame
    reports: dict = field(default_factory=dict)
    # entries NOT booked because the ledger is not certain: listed for the user to decide
    doubtful: list = field(default_factory=list)

    def doubt(self, source, d, narration, amount, direction, reason, suggestion=""):
        self.doubtful.append({"Source": source, "Date": d, "Narration": narration,
                              "Amount": float(amount) if amount is not None else None, "Dr/Cr": direction,
                              "Why doubtful": reason, "Suggested ledger (NOT used)": suggestion,
                              "Ledger (fill in)": ""})

    def error(self, source, message, d=None, amount=None):
        self.issues.append(Issue("ERROR", source, message, d, amount))

    def warn(self, source, message, d=None, amount=None):
        self.issues.append(Issue("WARNING", source, message, d, amount))

    def extend(self, other: "Result") -> "Result":
        self.vouchers += other.vouchers
        self.issues += other.issues
        self.doubtful += other.doubtful
        for k, v in other.masters.items():
            self.masters.setdefault(k, v)
        for k, v in other.reports.items():
            if k in self.reports and isinstance(v, list):
                self.reports[k] = self.reports[k] + v
            else:
                self.reports[k] = v
        return self

    def ledgers_used(self) -> list[str]:
        return sorted({e.ledger for v in self.vouchers for e in v.entries}, key=str.lower)

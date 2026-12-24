"""Loan repayment schedules -> principal / interest split.

Three ways to use a schedule (pick ONE per loan, otherwise the EMI is booked twice):

1. "bank"     (recommended) Upload the schedule together with the bank statement. Bank rows
              whose ledger is the loan ledger are matched to the EMI and split into
              Dr Loan (principal) + Dr Interest, Cr Bank in the same Payment voucher.
2. "journal"  The bank import already posts the FULL EMI to the loan ledger. This creates one
              Journal per instalment: Dr Interest, Cr Loan (moves interest out of the loan).
3. "payment"  The EMIs are NOT in the bank import at all. This creates the full Payment vouchers:
              Dr Loan (principal), Dr Interest, Cr Bank.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .core import ZERO, Result, Voucher, money
from .reader import LOAN_FIELDS, LOAN_REQUIRED, read_table, to_amount, to_date


@dataclass
class Instalment:
    date: date
    emi: Decimal
    principal: Decimal
    interest: Decimal
    row: int
    used: bool = False


@dataclass
class LoanSchedule:
    loan_ledger: str
    interest_ledger: str
    instalments: list[Instalment] = field(default_factory=list)
    loan_group: str = "Secured Loans"
    interest_group: str = "Indirect Expenses"


def read_schedule(file, loan_ledger: str, interest_ledger: str, fy_start: date, fy_end: date,
                  result: Result, sheet=None, overrides=None, loan_group="Secured Loans",
                  interest_group="Indirect Expenses") -> LoanSchedule:
    df, mapping = read_table(file, LOAN_FIELDS, LOAN_REQUIRED, sheet, overrides)
    if "principal" not in mapping and "emi" not in mapping:
        raise ValueError("Loan schedule needs a Principal column or an EMI column (besides Interest).")
    sched = LoanSchedule(loan_ledger, interest_ledger, loan_group=loan_group, interest_group=interest_group)
    src = f"Loan schedule ({loan_ledger})"
    for _, r in df.iterrows():
        d = to_date(r["date"])
        if d is None:
            continue  # totals / footer rows
        interest = to_amount(r["interest"])
        principal = to_amount(r["principal"]) if "principal" in mapping else None
        emi = to_amount(r["emi"]) if "emi" in mapping else None
        if principal is None:
            principal = emi - interest
        if emi is None or emi == 0:
            emi = principal + interest
        if abs(principal + interest - emi) > Decimal("1.00"):
            result.warn(src, f"Row {r['_row']}: principal {principal} + interest {interest} != EMI {emi}. "
                        "Using principal + interest.", d, emi)
            emi = principal + interest
        if not (fy_start <= d <= fy_end):
            continue
        if emi <= 0:
            continue
        sched.instalments.append(Instalment(d, money(emi), money(principal), money(interest), int(r["_row"])))
    sched.instalments.sort(key=lambda i: i.date)
    if not sched.instalments:
        result.warn(src, f"No instalments dated between {fy_start} and {fy_end} were found.")
    result.masters.setdefault(loan_ledger, loan_group)
    result.masters.setdefault(interest_ledger, interest_group)
    tot_i = sum((i.interest for i in sched.instalments), ZERO)
    tot_p = sum((i.principal for i in sched.instalments), ZERO)
    result.reports.setdefault("Loan summary", []).append(
        {"Loan ledger": loan_ledger, "Interest ledger": interest_ledger, "Instalments in FY": len(sched.instalments),
         "Principal": float(tot_p), "Interest": float(tot_i), "EMI total": float(tot_p + tot_i)})
    return sched


def match_instalment(sched: LoanSchedule, d: date, amount: Decimal, day_window: int = 10,
                     tolerance: Decimal = Decimal("5.00")) -> Instalment | None:
    """Find the unused instalment closest in date to a bank debit of about the same amount."""
    best = None
    for inst in sched.instalments:
        if inst.used or abs(inst.emi - amount) > tolerance:
            continue
        gap = abs((inst.date - d).days)
        if gap <= day_window and (best is None or gap < abs((best.date - d).days)):
            best = inst
    return best


def schedule_vouchers(sched: LoanSchedule, mode: str, bank_ledger: str | None = None) -> Result:
    """Standalone vouchers from a schedule. mode = 'journal' or 'payment' (see module docstring)."""
    res = Result()
    res.masters[sched.loan_ledger] = sched.loan_group
    res.masters[sched.interest_ledger] = sched.interest_group
    for inst in sched.instalments:
        src = f"Loan schedule ({sched.loan_ledger}) row {inst.row}"
        if mode == "journal":
            if inst.interest <= 0:
                continue
            v = Voucher("Journal", inst.date, source=src,
                        narration=f"Interest on {sched.loan_ledger} for instalment dated "
                                  f"{inst.date:%d-%m-%Y} (EMI {inst.emi}, principal {inst.principal})")
            v.debit(sched.interest_ledger, inst.interest).credit(sched.loan_ledger, inst.interest)
        elif mode == "payment":
            if not bank_ledger:
                raise ValueError("Bank ledger name is needed for 'payment' mode.")
            v = Voucher("Payment", inst.date, source=src, party_ledger=sched.loan_ledger,
                        narration=f"EMI for {sched.loan_ledger} dated {inst.date:%d-%m-%Y}: "
                                  f"principal {inst.principal}, interest {inst.interest}")
            v.debit(sched.loan_ledger, inst.principal).debit(sched.interest_ledger, inst.interest)
            v.credit(bank_ledger, inst.emi)
        else:
            raise ValueError(f"Unknown loan mode {mode!r}")
        res.vouchers.append(v)
    return res

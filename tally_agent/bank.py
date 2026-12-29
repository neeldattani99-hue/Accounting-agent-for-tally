"""Bank statement (with a Ledger column filled in by you) -> Payment / Receipt / Contra vouchers.

Rules
- Money out (withdrawal)  -> Payment : Dr <Ledger>, Cr <Bank>
- Money in  (deposit)     -> Receipt : Dr <Bank>,   Cr <Ledger>
- Ledger is another bank / cash ledger (listed in settings) -> Contra instead.
- A "Voucher Type" column, if present, overrides the above (Payment / Receipt / Contra / Journal).
- Ledger is a loan ledger and a repayment schedule was uploaded -> EMI is split:
  Dr Loan (principal) + Dr Interest, Cr Bank.
- Blank ledger -> posted to the suspense ledger and listed in the exceptions.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from .core import ZERO, Result, Voucher
from .loans import LoanSchedule, match_instalment
from .mapping import Rule, decide
from .reader import BANK_FIELDS, BANK_REQUIRED, read_table, to_amount, to_date, to_text

VCH_TYPES = {"payment": "Payment", "receipt": "Receipt", "contra": "Contra", "journal": "Journal",
             "pymt": "Payment", "rcpt": "Receipt", "jv": "Journal"}


def process_bank(file, bank_ledger: str, fy_start: date, fy_end: date, *, contra_ledgers=(),
                 loans: list[LoanSchedule] = (), suspense_ledger="Suspense A/c", sheet=None,
                 overrides=None, bank_group="Bank Accounts", uploaded_banks=(),
                 rules: list[Rule] = (), decisions: dict | None = None) -> Result:
    """uploaded_banks: ledger names of the OTHER bank statements processed in the same run. A transfer between
    two uploaded banks appears in both statements; it is booked once, from the paying bank's side only.
    rules: narration -> ledger mapping rules (see mapping.py). A row whose ledger is not certain is NOT booked: it goes
    to res.doubtful. Nothing is ever guessed or parked in Suspense.
    decisions: {"Bank (<ledger>) row N": ledger} - the user's answers from the doubtful list, used exactly like a
    ledger typed in the Excel (so a 'sure' mapping rule that disagrees still makes the row doubtful)."""
    res = Result()
    res.masters[bank_ledger] = bank_group
    df, mapping = read_table(file, BANK_FIELDS, BANK_REQUIRED, sheet, overrides)
    has_split = "withdrawal" in mapping or "deposit" in mapping
    if not has_split and not ("amount" in mapping and "drcr" in mapping) and "amount" not in mapping:
        raise ValueError("Need Withdrawal/Deposit columns, or an Amount column (+ Dr/Cr column).")

    contra = {c.strip().lower() for c in contra_ledgers if c and c.strip()}
    other_banks = {b.strip().lower() for b in uploaded_banks if b and b.strip().lower() != bank_ledger.strip().lower()}
    contra |= other_banks
    loan_by_ledger = {s.loan_ledger.strip().lower(): s for s in loans}
    name = f"Bank ({bank_ledger})"
    count_in = count_out = 0
    total_in = total_out = ZERO

    seen_data = False
    for _, r in df.iterrows():
        row = int(r["_row"])
        src = f"{name} row {row}"
        raw_date = to_text(r["date"])
        # end of the transaction table: footer separator line or summary block (e.g. HDFC)
        if seen_data and (raw_date.startswith("***") or "statement summary" in raw_date.lower()):
            break
        d = to_date(r["date"])
        narration = to_text(r.get("narration"))
        if d is not None:
            seen_data = True
        if d is None:
            if narration and any(k in narration.lower() for k in ("opening", "closing", "total")):
                continue
            if any(to_amount(r.get(c)) for c in ("withdrawal", "deposit", "amount")):
                res.error(src, f"Unreadable date '{r['date']}' - row skipped.")
            continue

        # ---- amount & direction
        if has_split:
            out_amt = abs(to_amount(r.get("withdrawal")))
            in_amt = abs(to_amount(r.get("deposit")))
        else:
            amt = to_amount(r.get("amount"))
            flag = to_text(r.get("drcr")).lower()
            if flag.startswith("d") or (not flag and amt < 0):
                out_amt, in_amt = abs(amt), ZERO
            else:
                out_amt, in_amt = ZERO, abs(amt)
        if out_amt and in_amt:
            res.error(src, "Row has both withdrawal and deposit - skipped, please split it.", d)
            continue
        if not out_amt and not in_amt:
            continue
        money_out = out_amt > 0
        amount = out_amt or in_amt

        if not (fy_start <= d <= fy_end):
            res.warn(src, f"Date {d:%d-%m-%Y} is outside the financial year - still included.", d, amount)

        excel_ledger = to_text(r.get("ledger")) or (decisions or {}).get(src, "")
        dec = decide(list(rules), narration, money_out, bank_ledger, excel_ledger)
        if dec.ledger is None:
            res.doubt(src, d, narration, amount, "Dr (out)" if money_out else "Cr (in)", dec.reason, dec.suggestion)
            res.error(src, f"DOUBTFUL - not booked: {dec.reason}. Narration: {narration}", d, amount)
            continue
        ledger = dec.ledger
        if dec.source == "mapping":
            res.warn(src, f"Ledger blank in Excel; filled as '{ledger}' from {dec.reason}.", d, amount)
        if ledger.strip().lower() == bank_ledger.strip().lower():
            res.error(src, "Ledger is the bank ledger itself - skipped.", d, amount)
            continue

        if not money_out and ledger.lower() in other_banks:
            res.warn(src, f"Transfer in from '{ledger}' not booked here - it is booked from the '{ledger}' "
                          "statement (withdrawal side) to avoid a duplicate Contra.", d, amount)
            continue

        vtype = VCH_TYPES.get(to_text(r.get("vch_type")).lower()) or VCH_TYPES.get(dec.voucher_type.lower())
        if not vtype:
            if ledger.lower() in contra:
                vtype = "Contra"
            else:
                vtype = "Payment" if money_out else "Receipt"

        ref = to_text(r.get("ref"))
        full_narr = narration + (f" | Ref: {ref}" if ref and ref not in narration else "")
        v = Voucher(vtype, d, narration=full_narr, party_ledger=ledger if vtype in ("Payment", "Receipt") else None,
                    reference=ref[:50], source=src)

        # ---- loan EMI split
        sched = loan_by_ledger.get(ledger.lower())
        if sched and money_out:
            inst = match_instalment(sched, d, amount)
            if inst:
                inst.used = True
                interest = min(inst.interest, amount)
                v.debit(ledger, amount - interest).debit(sched.interest_ledger, interest).credit(bank_ledger, amount)
                v.narration = (f"{narration} | EMI split as per schedule dated {inst.date:%d-%m-%Y}: "
                               f"principal {amount - interest}, interest {interest}")
                if inst.emi != amount:
                    res.warn(src, f"Bank EMI {amount} differs from schedule EMI {inst.emi}; difference "
                                  "adjusted in principal.", d, amount)
                res.vouchers.append(v)
                count_out += 1
                total_out += amount
                continue
            res.warn(src, f"Paid to loan ledger '{ledger}' but no matching EMI in the schedule - "
                          "full amount posted to the loan ledger (no interest split).", d, amount)

        if money_out:
            v.debit(ledger, amount).credit(bank_ledger, amount)
            count_out += 1
            total_out += amount
        else:
            v.debit(bank_ledger, amount).credit(ledger, amount)
            count_in += 1
            total_in += amount
        res.vouchers.append(v)

    res.reports.setdefault("Bank summary", []).append({
        "Bank ledger": bank_ledger, "Payments/Contra out (count)": count_out, "Total out": float(total_out),
        "Receipts/Contra in (count)": count_in, "Total in": float(total_in),
        "Net movement": float(total_in - total_out),
        "Columns used": ", ".join(f"{k}<-{v}" for k, v in mapping.items()),
    })
    return res


def unused_emi_warnings(loans: list[LoanSchedule]) -> Result:
    """Call after ALL bank statements are processed: EMIs in the schedule never seen in a bank file."""
    res = Result()
    for s in loans:
        for inst in s.instalments:
            if not inst.used:
                res.warn(f"Loan schedule ({s.loan_ledger}) row {inst.row}",
                         f"EMI of {inst.emi} due {inst.date:%d-%m-%Y} was not found in the bank statement(s) "
                         "and is NOT booked. Upload the bank it was paid from, or book it from the Loans tab "
                         "in 'payment' mode.", inst.date, inst.emi)
    return res

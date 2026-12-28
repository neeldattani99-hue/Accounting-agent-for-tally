"""Upstox ledger (with 'Stock name' and 'Buy Amount' columns added by you) -> Journal vouchers.

Rules (all vouchers are Journals, dated by Trade Date):

FO segment
  - Types 'New Margin' and 'Old Margin' are ignored (margin blocking, no P&L effect).
  - Type 'Order': per calendar month, net = total Credit - total Debit.
        Profit: Dr Broker, Cr F&O Turnover.   Loss: Dr F&O Turnover, Cr Broker.
    Dated the last day of the month. Narration:
        BEING PROFIT/(LOSS) ON FUTURES AND OPTIONS RECORDED FOR THE MONTH OF APRIL 2026

EQ segment
  - Type 'Journal voucher' (AMC, pledge and other DP charges): Dr DEMAT Account Charges, Cr Broker.
  - Type 'Order' (purchase): Dr <Stock name> with its Buy Amount, Cr Broker with the Debit amount,
        Dr Brokerage on Purchase of Equity Shares = balancing figure.
    Several stocks in one bill: put one stock per line in 'Stock name' and write
    'Buy Amount' as lines of 'STOCK NAME - 49,757.50'.

Anything else (EQ sales, unknown types) is not booked and is listed as an error.
"""
from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .core import ZERO, Result, Voucher, money
from .reader import read_table, to_amount, to_date, to_text

UPSTOX_FIELDS = {
    "date": ["tradedate", "date", "transactiondate"],
    "segment": ["segment"],
    "type": ["type", "vouchertype"],
    "narration": ["narration", "particulars", "description", "remarks"],
    "debit": ["debit", "debitamount", "dr"],
    "credit": ["credit", "creditamount", "cr"],
    "stock": ["stockname", "stock", "scrip", "scripname"],
    "buy_amount": ["buyamount", "buyvalue", "purchaseamount"],
}
UPSTOX_REQUIRED = ["date", "segment", "type", "debit", "credit"]


@dataclass
class UpstoxConfig:
    broker_ledger: str = "RKSV Securities Pvt Ltd (Upstox)"
    fno_ledger: str = "F&O Turnover"
    demat_charges_ledger: str = "DEMAT Account Charges"
    brokerage_ledger: str = "Brokerage on Purchase of Equity Shares"
    suspense_ledger: str = "Suspense A/c"
    fno_narration: str = "BEING PROFIT/(LOSS) ON FUTURES AND OPTIONS RECORDED FOR THE MONTH OF {month}"
    brokerage_limit_pct: Decimal = Decimal("1.0")  # brokerage above this % of buy value is flagged


_LINE = re.compile(r"^(?P<name>.*?)\s*[-–:=]\s*(?:rs\.?|₹|inr)?\s*(?P<amt>\(?[\d,]+(?:\.\d+)?\)?)\s*$", re.I)


def _lines(text: str) -> list[str]:
    return [l.strip() for l in re.split(r"[\r\n;]+", text or "") if l.strip()]


def parse_purchases(stock_cell, amount_cell) -> tuple[list[tuple[str, Decimal]], str | None]:
    """Return ([(stock ledger, buy amount)], problem or None)."""
    names = _lines(to_text(stock_cell))
    if not names:
        return [], "Stock name is blank"
    amt_text = to_text(amount_cell)
    if not amt_text:
        return [], "Buy Amount is blank"
    single = to_amount(amount_cell)
    if len(names) == 1 and single and "\n" not in amt_text and not _LINE.match(amt_text):
        return [(names[0], single)], None
    out = []
    for line in _lines(amt_text):
        m = _LINE.match(line)
        if not m:
            return [], f"Could not read Buy Amount line '{line}' (expected 'STOCK NAME - 12,345.67')"
        out.append((m["name"].strip(), to_amount(m["amt"])))
    listed = {n.lower() for n in names}
    for n, _ in out:
        if n.lower() not in listed:
            return out, f"'{n}' in Buy Amount is not in the Stock name column ({', '.join(names)})"
    if len(out) != len(names):
        return out, f"{len(names)} stock name(s) but {len(out)} buy amount(s)"
    return out, None


def month_end(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def process_upstox(file, fy_start: date, fy_end: date, cfg: UpstoxConfig | None = None, sheet=None,
                   overrides=None) -> Result:
    cfg = cfg or UpstoxConfig()
    res = Result()
    broker = cfg.broker_ledger
    df, mapping = read_table(file, UPSTOX_FIELDS, UPSTOX_REQUIRED, sheet, overrides)

    fo_months: dict[tuple[int, int], dict] = defaultdict(lambda: {"dr": ZERO, "cr": ZERO, "rows": 0})
    ignored = defaultdict(int)
    last_date = None
    counts = defaultdict(int)

    for _, r in df.iterrows():
        row = int(r["_row"])
        src = f"Upstox ledger row {row}"
        d = to_date(r.get("date"))
        seg = to_text(r.get("segment")).upper()
        typ = to_text(r.get("type")).strip().lower()
        dr, cr = abs(to_amount(r.get("debit"))), abs(to_amount(r.get("credit")))
        if d is None:
            continue  # wallet summary, totals, footer
        if not (fy_start <= d <= fy_end):
            res.warn(src, f"Trade date {d:%d-%m-%Y} is outside the financial year - skipped.", d)
            continue
        last_date = max(last_date or d, d)
        narr = to_text(r.get("narration"))

        if seg == "FO" and typ in ("new margin", "old margin"):
            ignored[f"FO / {typ.title()}"] += 1
            continue
        if seg == "FO" and typ == "order":
            m = fo_months[(d.year, d.month)]
            m["dr"] += dr
            m["cr"] += cr
            m["rows"] += 1
            counts["FO orders"] += 1
            continue
        if seg == "EQ" and typ == "journal voucher":
            v = Voucher("Journal", d, narration=narr, source=src)
            v.debit(cfg.demat_charges_ledger, dr - cr).credit(broker, dr - cr)
            if v.entries:
                res.vouchers.append(v)
                counts["EQ charges"] += 1
            continue
        if seg == "EQ" and typ == "order":
            if cr and not dr:
                res.doubt(src, d, narr, cr, "Cr (in)", "EQ order with a Credit looks like a SALE - no rule for sales")
                res.error(src, f"DOUBTFUL - EQ order with a Credit of {cr} on {d:%d-%m-%Y} looks like a SALE - no rule "
                               "given for sales, so it is NOT booked.", d, cr)
                continue
            buys, problem = parse_purchases(r.get("stock"), r.get("buy_amount"))
            total_buy = sum((a for _, a in buys), ZERO)
            if problem or not buys:
                res.doubt(src, d, narr, dr, "Dr (out)", f"EQ purchase: {problem}", to_text(r.get("stock")))
                res.error(src, f"DOUBTFUL - not booked: {problem}.", d, dr)
                continue
            brokerage = money(dr - total_buy)
            v = Voucher("Journal", d, source=src)
            for name, amt in buys:
                v.debit(name, amt)
            v.debit(cfg.brokerage_ledger, brokerage).credit(broker, dr)
            v.narration = ("BEING PURCHASE OF EQUITY SHARES - "
                           + ", ".join(f"{n} RS. {a:,.2f}" for n, a in buys)
                           + f"; BROKERAGE & CHARGES RS. {brokerage:,.2f} (TRADE DATE {d:%d-%m-%Y})")
            res.vouchers.append(v.merged())
            counts["EQ purchases"] += 1
            if brokerage < 0:
                res.error(src, f"Buy amount {total_buy} is MORE than the ledger debit {dr} - brokerage came out "
                               f"negative ({brokerage}). Check the Buy Amount.", d, brokerage)
            elif brokerage > total_buy * cfg.brokerage_limit_pct / 100:
                res.warn(src, f"Brokerage {brokerage} is more than {cfg.brokerage_limit_pct}% of the buy value "
                              f"{total_buy} - please check.", d, brokerage)
            continue
        if dr or cr:
            res.doubt(src, d, narr, cr - dr, "Dr (out)" if dr else "Cr (in)", f"No rule for Segment '{seg}' / Type '{typ}'")
            res.error(src, f"DOUBTFUL - no rule for Segment '{seg}' / Type '{typ}' ({narr}) - NOT booked.", d, cr - dr)

    report = []
    for (y, mth), m in sorted(fo_months.items()):
        net = money(m["cr"] - m["dr"])
        me = month_end(date(y, mth, 1))
        vdate = min(me, fy_end)
        partial = last_date is not None and last_date < me
        month_name = f"{calendar.month_name[mth].upper()} {y}"
        if net != 0:
            v = Voucher("Journal", vdate, narration=cfg.fno_narration.format(month=month_name),
                        source=f"Upstox FO orders {month_name}")
            v.debit(broker, net).credit(cfg.fno_ledger, net)  # negative net flips to a loss entry
            res.vouchers.append(v)
        if partial:
            res.warn("Upstox FO", f"{month_name}: ledger only runs to {last_date:%d-%m-%Y}, so this month's F&O "
                                  "figure is INCOMPLETE.", vdate, net)
        report.append({"Month": month_name, "Order rows": m["rows"], "Total debit": float(m["dr"]),
                       "Total credit": float(m["cr"]), "Net (Cr - Dr)": float(net),
                       "Result": "Profit" if net > 0 else "Loss" if net < 0 else "Nil",
                       "JE date": vdate, "Complete month?": "No - partial" if partial else "Yes"})
    res.reports["Upstox F&O by month"] = report
    res.reports["Upstox rows used"] = [{"Item": k, "Rows": v} for k, v in counts.items()] + \
                                      [{"Item": f"Ignored: {k}", "Rows": v} for k, v in ignored.items()]

    res.last_date = last_date
    return res

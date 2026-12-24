"""Demat / trading ledger + broker P&L statement -> Journal vouchers.

How it works
1. Every row of the broker LEDGER is classified:
     F&O        - derivative bills          -> Journal: Broker vs F&O Profit/Loss (net of all charges)
     EQUITY     - delivery / cash bills     -> matched with the P&L statement (step 2)
     TRANSFER   - funds added / withdrawn   -> skipped by default (they are in your bank statement,
                                               booked there with the broker ledger), or booked here if asked
     CHARGES    - DP / AMC / pledge / delayed-payment charges -> Journal: Demat charges vs Broker
     OTHER      - anything not recognised   -> Suspense + listed as an exception
   A "Category" column in the ledger file, if you add one, overrides this.
2. From the P&L statement, each trade row gives the buy date, buy qty, buy value (and sell date /
   sell value if sold). Purchases dated in the FY and sales dated in the FY are grouped by trade date.
3. Each trade date is matched to the equity bill in the ledger (same date, or up to a few days
   later if your broker posts on settlement date).
4. For each matched day the Journal is:
     Dr  Investment in <scrip>        buy value  (qty & rate in narration)
     Cr  Investment in <scrip>        cost of shares sold (buy value from P&L)
     Cr/Dr  STCG / LTCG / Speculative  sale value - cost
     Dr  Share trading charges        ONE total = difference between P&L figures and the ledger
                                       (brokerage + STT + exchange txn charges + GST + SEBI + stamp)
     Dr/Cr  Broker                    exactly the net amount in the broker ledger
   so the broker ledger in Tally always agrees with the broker's statement.
   If the difference is negative or too large it is not treated as charges - it goes to
   Suspense and is listed for review (usually a trade missing from the P&L file).
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .core import ZERO, Result, Voucher, money
from .reader import (DEMAT_LEDGER_FIELDS, DEMAT_LEDGER_REQUIRED, PNL_FIELDS, PNL_REQUIRED, read_table,
                     to_amount, to_date, to_text)


@dataclass
class DematConfig:
    broker_ledger: str = "Zerodha Broking Ltd"
    investment_prefix: str = "Investment in Shares - "  # + scrip name; empty prefix & one_investment_ledger
    one_investment_ledger: str = ""  # if set, all scrips go to this single ledger
    stcg_ledger: str = "Short Term Capital Gain on Shares"
    ltcg_ledger: str = "Long Term Capital Gain on Shares"
    speculative_ledger: str = "Speculative (Intraday) Profit/Loss"
    fno_ledger: str = "F&O Profit/Loss"
    charges_ledger: str = "Share Trading Charges"
    demat_charges_ledger: str = "Demat & DP Charges"
    suspense_ledger: str = "Suspense A/c"
    charges_treatment: str = "single"  # "single" = one charges ledger; "absorb" = into cost / gain
    posting_lag_days: int = 4  # how many days after trade date the ledger bill may be posted
    charges_limit_pct: Decimal = Decimal("1.0")  # charges above this % of turnover are flagged
    charges_limit_min: Decimal = Decimal("100")  # ... unless below this absolute amount
    transfer_bank_ledger: str = ""  # if set, fund transfers are booked against this bank ledger
    fno_gross_pnl: Decimal | None = None  # optional, from broker's F&O P&L, to report implied charges
    broker_group: str = "Sundry Debtors"
    investment_group: str = "Investments"
    gains_group: str = "Indirect Incomes"
    fno_group: str = "Indirect Incomes"
    charges_group: str = "Indirect Expenses"


# ---------------------------------------------------------------- classification
RE_BALANCE = re.compile(r"opening balance|closing balance|^balance\b|brought forward|carried forward|\bb/f\b|\bc/f\b",
                        re.I)
RE_TRANSFER = re.compile(r"funds? (added|transferred|received|withdrawn|payout)|pay ?-?in\b|pay ?-?out|withdraw|"
                         r"\bneft\b|\bimps\b|\brtgs\b|\bupi\b|bank receipt|bank payment|cheque|razorpay|"
                         r"net ?banking|fund transfer|payment received|amount received", re.I)
RE_CHARGES = re.compile(r"dp charge|\bdp\b|\bamc\b|maintenance|pledge|delayed payment|\bdpc\b|"
                        r"call ?(&|and) ?trade|demat charge|interest on|account opening|ledger charge|"
                        r"annual charge", re.I)
RE_FNO = re.compile(r"f\s*&\s*o|\bfno\b|\bfo\b|\bnfo\b|deriv|futures|options|\bmcx\b|\bcds\b|commodit|currency",
                    re.I)
RE_EQUITY = re.compile(r"\beq\b|equity|delivery|\bcm\b|cash|capital market|\bbse\b|\bnse\b", re.I)
RE_DERIV_SYMBOL = re.compile(r"(FUT|\d+(CE|PE))$", re.I)

CATEGORY_WORDS = {"equity": "EQUITY", "eq": "EQUITY", "shares": "EQUITY", "f&o": "F&O", "fo": "F&O", "fno": "F&O",
                  "derivatives": "F&O", "transfer": "TRANSFER", "skip": "SKIP", "charges": "CHARGES",
                  "other": "OTHER"}


def classify(particulars: str, segment: str, vch_type: str, category: str) -> str:
    if category:
        return CATEGORY_WORDS.get(category.strip().lower(), "OTHER")
    if RE_BALANCE.search(particulars):
        return "SKIP"
    if RE_TRANSFER.search(particulars) or "bank" in vch_type.lower():
        return "TRANSFER"
    if RE_CHARGES.search(particulars):
        return "CHARGES"
    if RE_FNO.search(segment) or RE_FNO.search(particulars):
        return "F&O"
    if RE_EQUITY.search(segment) or RE_EQUITY.search(particulars):
        return "EQUITY"
    return "OTHER"


# ---------------------------------------------------------------- P&L statement
@dataclass
class Sale:
    symbol: str
    qty: Decimal
    value: Decimal
    cost: Decimal
    buy_date: date
    term: str  # STCG / LTCG


@dataclass
class DayTrades:
    buys: dict  # symbol -> [qty, value]
    sales: list
    intraday: dict  # symbol -> [qty, buy value, sell value]

    @property
    def buy_total(self):
        return sum((v[1] for v in self.buys.values()), ZERO)

    @property
    def sell_total(self):
        return sum((s.value for s in self.sales), ZERO)

    @property
    def intraday_net(self):
        return sum((v[2] - v[1] for v in self.intraday.values()), ZERO)

    @property
    def turnover(self):
        return self.buy_total + self.sell_total + sum((v[1] + v[2] for v in self.intraday.values()), ZERO)


def read_pnl(file, fy_start: date, fy_end: date, res: Result, sheet=None, overrides=None) -> dict[date, DayTrades]:
    df, mapping = read_table(file, PNL_FIELDS, PNL_REQUIRED, sheet, overrides)
    if not ({"buy_value", "buy_rate"} & set(mapping)):
        raise ValueError("P&L statement needs a Buy Value or a Buy Price column.")
    if not ({"qty", "buy_qty"} & set(mapping)):
        raise ValueError("P&L statement needs a Quantity / Buy Qty column.")
    days: dict[date, DayTrades] = defaultdict(lambda: DayTrades({}, [], {}))
    src = "P&L statement"
    for _, r in df.iterrows():
        sym = to_text(r.get("symbol"))
        bdate = to_date(r.get("buy_date"))
        if not sym or bdate is None:
            continue  # headers of sub-sections, totals
        if RE_DERIV_SYMBOL.search(sym.replace(" ", "")):
            res.warn(src, f"Row {r['_row']}: '{sym}' looks like a derivative contract - ignored here "
                          "(F&O is booked from the ledger net).")
            continue
        row = r["_row"]
        qty_any = to_amount(r.get("qty"))
        bqty = to_amount(r.get("buy_qty")) or qty_any
        brate = to_amount(r.get("buy_rate"))
        bval = abs(to_amount(r.get("buy_value"))) or money(bqty * brate)
        sdate = to_date(r.get("sell_date"))
        sqty = qty_any or bqty
        srate = to_amount(r.get("sell_rate"))
        sval = abs(to_amount(r.get("sell_value"))) or money(sqty * srate)
        if sdate and not sval and "pnl" in r:
            sval = bval + to_amount(r.get("pnl"))
        if bval <= 0 or bqty <= 0:
            res.error(src, f"Row {row}: {sym} has no buy quantity/value - ignored.")
            continue
        if sdate and sdate == bdate:
            if fy_start <= sdate <= fy_end:
                t = days[sdate].intraday.setdefault(sym, [ZERO, ZERO, ZERO])
                t[0] += sqty
                t[1] += bval
                t[2] += sval
            continue
        if fy_start <= bdate <= fy_end:
            b = days[bdate].buys.setdefault(sym, [ZERO, ZERO])
            b[0] += bqty
            b[1] += bval
        if sdate and fy_start <= sdate <= fy_end:
            # listed equity shares: long term if held for more than 12 months
            term = "LTCG" if sdate > _add_months(bdate, 12) else "STCG"
            days[sdate].sales.append(Sale(sym, sqty, sval, bval, bdate, term))
    return dict(days)


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    import calendar
    last = calendar.monthrange(d.year + y, m + 1)[1]
    return date(d.year + y, m + 1, min(d.day, last))


# ---------------------------------------------------------------- main
def process_demat(ledger_file, pnl_file, fy_start: date, fy_end: date, cfg: DematConfig, *,
                  ledger_sheet=None, pnl_sheet=None, ledger_overrides=None, pnl_overrides=None) -> Result:
    res = Result()
    broker = cfg.broker_ledger
    res.masters[broker] = cfg.broker_group

    df, mapping = read_table(ledger_file, DEMAT_LEDGER_FIELDS, DEMAT_LEDGER_REQUIRED, ledger_sheet, ledger_overrides)

    rows = []
    for _, r in df.iterrows():
        part = to_text(r.get("particulars"))
        d = to_date(r.get("date"))
        dr, cr = abs(to_amount(r.get("debit"))), abs(to_amount(r.get("credit")))
        cat = classify(part, to_text(r.get("segment")), to_text(r.get("vch_type")), to_text(r.get("category")))
        if d is None:
            if (dr or cr) and cat != "SKIP":
                res.error(f"Demat ledger row {r['_row']}", f"Unreadable date '{r.get('date')}' - skipped.")
            continue
        if not dr and not cr:
            continue
        rows.append({"row": int(r["_row"]), "date": d, "particulars": part, "debit": dr, "credit": cr,
                     "net": cr - dr, "category": cat})

    class_report = [{"Excel row": x["row"], "Date": x["date"], "Particulars": x["particulars"],
                     "Debit": float(x["debit"]), "Credit": float(x["credit"]), "Classified as": x["category"]}
                    for x in rows]
    res.reports["Demat ledger classification"] = class_report

    posted_to_broker = ZERO
    by_cat = defaultdict(list)
    for x in rows:
        if not (fy_start <= x["date"] <= fy_end) and x["category"] != "SKIP":
            res.warn(f"Demat ledger row {x['row']}", f"Date {x['date']:%d-%m-%Y} outside FY - still included.",
                     x["date"], x["net"])
        by_cat[x["category"]].append(x)

    def broker_line(v: Voucher, net: Decimal):
        # net > 0: broker credited our account (broker owes us) -> Dr Broker
        if net > 0:
            v.debit(broker, net)
        else:
            v.credit(broker, -net)

    # ---- F&O: one journal per day
    fno_days = defaultdict(list)
    for x in by_cat["F&O"]:
        fno_days[x["date"]].append(x)
    fno_total = ZERO
    for d, xs in sorted(fno_days.items()):
        net = sum((x["net"] for x in xs), ZERO)
        if net == 0:
            continue
        fno_total += net
        v = Voucher("Journal", d, source=f"Demat ledger rows {', '.join(str(x['row']) for x in xs)}",
                    narration="F&O net settlement (incl. brokerage, STT, exchange charges, GST & other levies): "
                              + "; ".join(x["particulars"] for x in xs)[:900])
        broker_line(v, net)
        v.credit(cfg.fno_ledger, net)  # profit -> Cr F&O P&L; loss -> Dr
        res.vouchers.append(v.merged())
        posted_to_broker += net
    if fno_days:
        res.masters[cfg.fno_ledger] = cfg.fno_group
        summary = {"F&O net as per ledger (after all charges)": float(fno_total), "F&O settlement days": len(fno_days)}
        if cfg.fno_gross_pnl is not None:
            implied = money(cfg.fno_gross_pnl) - fno_total
            summary["F&O gross P&L as per broker"] = float(cfg.fno_gross_pnl)
            summary["Implied F&O charges (gross - net)"] = float(implied)
            if implied < -1:
                res.warn("F&O", f"Ledger F&O net ({fno_total}) is higher than the broker's gross P&L "
                                f"({cfg.fno_gross_pnl}) - please check.")
        res.reports["F&O summary"] = [summary]

    # ---- charges rows
    for x in by_cat["CHARGES"]:
        v = Voucher("Journal", x["date"], narration=x["particulars"], source=f"Demat ledger row {x['row']}")
        broker_line(v, x["net"])
        v.debit(cfg.demat_charges_ledger, -x["net"])
        res.vouchers.append(v)
        res.masters[cfg.demat_charges_ledger] = cfg.charges_group
        posted_to_broker += x["net"]

    # ---- transfers
    transfer_net = sum((x["net"] for x in by_cat["TRANSFER"]), ZERO)
    if cfg.transfer_bank_ledger:
        for x in by_cat["TRANSFER"]:
            # credit in broker ledger = money sent from bank to broker
            vt = "Payment" if x["net"] > 0 else "Receipt"
            v = Voucher(vt, x["date"], narration=x["particulars"], party_ledger=broker,
                        source=f"Demat ledger row {x['row']}")
            broker_line(v, x["net"])
            v.credit(cfg.transfer_bank_ledger, x["net"])
            res.vouchers.append(v)
            posted_to_broker += x["net"]
    elif by_cat["TRANSFER"]:
        res.warn("Demat ledger", f"{len(by_cat['TRANSFER'])} fund transfer row(s) (net {transfer_net}) were not "
                                 f"booked here - they should come from your bank statement with ledger '{broker}'.")

    # ---- other -> suspense
    for x in by_cat["OTHER"]:
        v = Voucher("Journal", x["date"], narration=f"UNCLASSIFIED broker ledger entry: {x['particulars']}",
                    source=f"Demat ledger row {x['row']}")
        broker_line(v, x["net"])
        v.debit(cfg.suspense_ledger, -x["net"])
        res.vouchers.append(v)
        res.masters[cfg.suspense_ledger] = "Suspense A/c"
        posted_to_broker += x["net"]
        res.error(f"Demat ledger row {x['row']}", f"Could not classify '{x['particulars']}' - posted to "
                  f"{cfg.suspense_ledger}. Add a 'Category' column (Equity / F&O / Transfer / Charges) to fix.",
                  x["date"], x["net"])

    # ---- equity
    posted_to_broker += _equity(by_cat["EQUITY"], pnl_file, fy_start, fy_end, cfg, res, pnl_sheet, pnl_overrides,
                                broker_line)

    # ---- tie-out report
    stmt_net = sum((x["net"] for x in rows if x["category"] != "SKIP"), ZERO)
    booked_elsewhere = ZERO if cfg.transfer_bank_ledger else transfer_net
    diff = stmt_net - posted_to_broker - booked_elsewhere
    res.reports["Broker ledger tie-out"] = [
        {"Item": "Net movement in broker ledger (statement, excl. opening/closing rows)", "Amount": float(stmt_net)},
        {"Item": "Posted to broker ledger by this file", "Amount": float(posted_to_broker)},
        {"Item": "Fund transfers to be booked from bank statement", "Amount": float(booked_elsewhere)},
        {"Item": "Difference (should be 0)", "Amount": float(diff)},
    ]
    if diff != 0:
        res.error("Broker tie-out", f"Broker ledger does not tie out by {diff}. See 'Broker ledger tie-out'.")
    return res


def _equity(eq_rows, pnl_file, fy_start, fy_end, cfg: DematConfig, res: Result, pnl_sheet, pnl_overrides,
            broker_line) -> Decimal:
    posted = ZERO
    ledger_days = defaultdict(list)
    for x in eq_rows:
        ledger_days[x["date"]].append(x)
    if not ledger_days and pnl_file is None:
        return posted

    trades: dict[date, DayTrades] = {}
    if pnl_file is not None:
        sheets = pnl_sheet if isinstance(pnl_sheet, (list, tuple)) else [pnl_sheet]
        for sh in sheets:  # e.g. a "Realised" sheet and an "Open positions" sheet
            for td, t in read_pnl(pnl_file, fy_start, fy_end, res, sh, pnl_overrides).items():
                day = trades.setdefault(td, DayTrades({}, [], {}))
                for s, (q, val) in t.buys.items():
                    b = day.buys.setdefault(s, [ZERO, ZERO])
                    b[0] += q
                    b[1] += val
                day.sales += t.sales
                for s, vals in t.intraday.items():
                    it = day.intraday.setdefault(s, [ZERO, ZERO, ZERO])
                    for i in range(3):
                        it[i] += vals[i]
    if pnl_file is None and ledger_days:
        res.error("Equity", "Equity bills found in the ledger but no P&L statement uploaded - they were posted to "
                            "Suspense. Upload the P&L statement to split them into investments and gains.")

    # match each trade date to the nearest ledger bill date on/after it
    free = set(ledger_days)
    match: dict[date, date] = {}
    for td in sorted(trades):
        cands = [ld for ld in free if 0 <= (ld - td).days <= cfg.posting_lag_days]
        if cands:
            ld = min(cands, key=lambda ld: (ld - td).days)
            match[td] = ld
            free.discard(ld)
    # several trade dates could legitimately settle on one ledger date: group by ledger date
    by_ledger = defaultdict(list)
    for td, ld in match.items():
        by_ledger[ld].append(td)

    recon = []
    inv_name = (lambda s: cfg.one_investment_ledger) if cfg.one_investment_ledger else \
        (lambda s: f"{cfg.investment_prefix}{s}")

    for ld in sorted(ledger_days):
        xs = ledger_days[ld]
        net = sum((x["net"] for x in xs), ZERO)
        src = f"Demat ledger rows {', '.join(str(x['row']) for x in xs)}"
        if ld not in by_ledger:
            if net == 0:
                continue
            v = Voucher("Journal", ld, source=src,
                        narration="UNMATCHED equity bill (no trades in P&L statement): "
                                  + "; ".join(x["particulars"] for x in xs)[:800])
            broker_line(v, net)
            v.debit(cfg.suspense_ledger, -net)
            res.vouchers.append(v.merged())
            res.masters[cfg.suspense_ledger] = "Suspense A/c"
            posted += net
            res.error(src, f"Equity bill of {net} on {ld:%d-%m-%Y} has no matching trade in the P&L statement - "
                           f"posted to {cfg.suspense_ledger}.", ld, net)
            recon.append({"Ledger date": ld, "Trade date(s)": "", "Ledger net": float(net), "Bought": 0,
                          "Sold": 0, "Intraday net": 0, "Charges (implied)": None, "Status": "NO TRADES IN P&L"})
            continue

        day = DayTrades({}, [], {})
        for td in by_ledger[ld]:
            t = trades[td]
            for s, (q, val) in t.buys.items():
                b = day.buys.setdefault(s, [ZERO, ZERO])
                b[0] += q
                b[1] += val
            day.sales += t.sales
            for s, vals in t.intraday.items():
                it = day.intraday.setdefault(s, [ZERO, ZERO, ZERO])
                for i in range(3):
                    it[i] += vals[i]

        expected = day.sell_total + day.intraday_net - day.buy_total
        charges = money(expected - net)
        limit = max(money(day.turnover * cfg.charges_limit_pct / 100), cfg.charges_limit_min)
        ok = Decimal("-1") <= charges <= limit
        tds = ", ".join(f"{td:%d-%m-%Y}" for td in sorted(by_ledger[ld]))

        v = Voucher("Journal", ld, source=src)
        narr = []
        for s, (q, val) in sorted(day.buys.items()):
            v.debit(inv_name(s), val)
            res.masters[inv_name(s)] = cfg.investment_group
            narr.append(f"Bought {s} {_q(q)} @ {money(val / q)} = {val}")
        gain_lines = []
        for sale in day.sales:
            v.credit(inv_name(sale.symbol), sale.cost)
            res.masters[inv_name(sale.symbol)] = cfg.investment_group
            gl = cfg.ltcg_ledger if sale.term == "LTCG" else cfg.stcg_ledger
            res.masters[gl] = cfg.gains_group
            v.credit(gl, sale.value - sale.cost)
            gain_lines.append((gl, sale.value))
            narr.append(f"Sold {sale.symbol} {_q(sale.qty)} @ {money(sale.value / sale.qty)} = {sale.value} "
                        f"(bought {sale.buy_date:%d-%m-%Y}, cost {sale.cost}, {sale.term})")
        for s, (q, b, sl) in sorted(day.intraday.items()):
            v.credit(cfg.speculative_ledger, sl - b)
            res.masters[cfg.speculative_ledger] = cfg.gains_group
            gain_lines.append((cfg.speculative_ledger, sl))
            narr.append(f"Intraday {s} {_q(q)}: buy {b}, sell {sl}")

        if ok:
            if cfg.charges_treatment == "absorb":
                if gain_lines:  # reduce the gain of the biggest sale
                    gl = max(gain_lines, key=lambda g: g[1])[0]
                    v.debit(gl, charges)
                else:  # add to cost of shares bought, pro rata
                    syms = sorted(day.buys)
                    left = charges
                    for i, s in enumerate(syms):
                        part = left if i == len(syms) - 1 else money(charges * day.buys[s][1] / day.buy_total)
                        v.debit(inv_name(s), part)
                        left -= part
                narr.append(f"Charges {charges} (brokerage, STT, exchange charges, GST, stamp duty etc.) "
                            "included in cost/gain")
            else:
                v.debit(cfg.charges_ledger, charges)
                res.masters[cfg.charges_ledger] = cfg.charges_group
                narr.append(f"Total charges {charges} (brokerage, STT, exchange charges, GST, stamp duty etc.)")
            status = "OK"
        else:
            v.debit(cfg.suspense_ledger, charges)
            res.masters[cfg.suspense_ledger] = "Suspense A/c"
            status = "MISMATCH" if charges > 0 else "LEDGER HIGHER THAN P&L"
            res.error(src, f"Equity bill {ld:%d-%m-%Y}: ledger net {net} vs P&L trades {expected} - difference "
                           f"{charges} is not plausible as charges (limit {limit}); posted to {cfg.suspense_ledger}. "
                           "A trade is probably missing in the P&L file or the ledger.", ld, charges)
        broker_line(v, net)
        v.narration = (f"Equity trades of {tds}: " + "; ".join(narr))[:1500]
        res.vouchers.append(v.merged())
        posted += net
        recon.append({"Ledger date": ld, "Trade date(s)": tds, "Ledger net": float(net),
                      "Bought": float(day.buy_total), "Sold": float(day.sell_total),
                      "Intraday net": float(day.intraday_net), "Charges (implied)": float(charges), "Status": status})

    for td in sorted(set(trades) - set(match)):
        t = trades[td]
        res.error("P&L statement", f"Trades on {td:%d-%m-%Y} (bought {t.buy_total}, sold {t.sell_total}) have no "
                                   "equity bill in the demat ledger - NOT booked.", td, t.sell_total - t.buy_total)
        recon.append({"Ledger date": None, "Trade date(s)": f"{td:%d-%m-%Y}", "Ledger net": None,
                      "Bought": float(t.buy_total), "Sold": float(t.sell_total), "Intraday net": float(t.intraday_net),
                      "Charges (implied)": None, "Status": "NOT IN LEDGER"})
    res.reports["Equity reconciliation"] = recon
    return posted


def _q(q: Decimal) -> str:
    return f"{int(q)} sh" if q == q.to_integral_value() else f"{q} sh"

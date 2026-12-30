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

  - Type 'Order' with a Credit (SALE), only when the broker's realised P&L statement is given:
        Dr Broker with the Credit, Cr <Stock name> with the FIFO cost (total Buy Amt of the P&L lots
        sold that day), Cr Profit on Sale of Shares with Total PL (Dr if a loss),
        Dr Brokerage = balancing figure.
    The P&L's Total PL must be GROSS (= Sell Amt - Buy Amt); if it is net of charges the sale is doubtful,
    so charges are never counted twice.

Fund transfers (Funds added, withdrawals, quarterly settlement) are NOT booked here: they come from the
bank statement with the broker ledger. They are listed so they can be cross-checked with the bank.

Anything else (unknown types, sales without a P&L, costs that can't be found) is not booked: it goes to
the doubtful list, grouped per month and type. Add a 'type_rules' entry in client.json to book it.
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
    "sell_amount": ["sellamount", "sellvalue", "saleamount", "salevalue"],
}

UPSTOX_PNL_FIELDS = {
    "symbol": ["symbol", "scripname", "scrip", "stockname"],
    "qty": ["qty", "quantity"],
    "buy_date": ["buydate"],
    "buy_amt": ["buyamt", "buyamount", "buyvalue"],
    "sell_date": ["selldate"],
    "sell_amt": ["sellamt", "sellamount", "sellvalue"],
    "total_pl": ["totalpl", "realisedpl", "realizedpl", "pl", "pnl"],
}
UPSTOX_PNL_REQUIRED = ["symbol", "buy_amt", "sell_date", "sell_amt", "total_pl"]

TRANSFER_TYPES = ("fund transfer", "withdrawal", "quarterly settlement", "payout", "pay in", "payin")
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
    profit_ledger: str = "Profit on Sale of Shares"
    sale_brokerage_ledger: str = ""  # blank = same as brokerage_ledger
    # extra rules for other Segment/Type rows, e.g.
    # {"segment": "FO", "type": "Debit Note", "narration_contains": "Cash Shortage",
    #  "ledger": "Interest on Delayed Payment", "monthly": true}
    type_rules: tuple = ()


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


@dataclass
class Lot:
    symbol: str
    qty: Decimal
    buy_date: date | None
    buy_amt: Decimal
    sell_date: date
    sell_amt: Decimal
    total_pl: Decimal
    row: int
    used: bool = False


def read_upstox_pnl(file, sheet=None) -> list[Lot]:
    df, _ = read_table(file, UPSTOX_PNL_FIELDS, UPSTOX_PNL_REQUIRED, sheet)
    lots = []
    for _, r in df.iterrows():
        sd = to_date(r.get("sell_date"))
        sym = to_text(r.get("symbol"))
        if sd is None or not sym:
            continue
        lots.append(Lot(sym, to_amount(r.get("qty")), to_date(r.get("buy_date")), abs(to_amount(r.get("buy_amt"))),
                        sd, abs(to_amount(r.get("sell_amt"))), to_amount(r.get("total_pl")), int(r["_row"])))
    return lots


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _match_rule(cfg, seg, typ, narr):
    for rule in cfg.type_rules:
        if rule.get("segment", "").upper() == seg and rule.get("type", "").lower() == typ and \
                rule.get("narration_contains", "").lower() in narr.lower():
            return rule
    return None


def process_upstox(file, fy_start: date, fy_end: date, cfg: UpstoxConfig | None = None, sheet=None,
                   overrides=None, pnl_file=None, pnl_sheet=None, decisions: dict | None = None) -> Result:
    cfg = cfg or UpstoxConfig()
    res = Result()
    broker = cfg.broker_ledger
    df, mapping = read_table(file, UPSTOX_FIELDS, UPSTOX_REQUIRED, sheet, overrides)

    lots = read_upstox_pnl(pnl_file, pnl_sheet) if pnl_file is not None else None
    sale_brok = cfg.sale_brokerage_ledger or cfg.brokerage_ledger
    purchases: dict[tuple[str, date], Decimal] = defaultdict(lambda: ZERO)  # (stock ledger, date) -> buy amount
    transfers, sale_report, fifo_report = [], [], []
    unknown: dict[tuple, dict] = {}  # (seg, typ, narration head, year, month) -> totals
    rule_months: dict[tuple, dict] = {}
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
        if any(t in typ for t in TRANSFER_TYPES):
            transfers.append({"Date": d, "Type": to_text(r.get("type")), "Narration": narr,
                              "To bank (Debit)": float(dr), "From bank (Credit)": float(cr), "Excel row": row})
            counts["Fund transfers (from bank statement, not booked here)"] += 1
            continue
        rule = _match_rule(cfg, seg, typ, narr)
        if rule:
            if rule.get("monthly"):
                key = (rule["ledger"], seg, typ, d.year, d.month)
                g = rule_months.setdefault(key, {"net": ZERO, "rows": [], "narr": narr, "type": to_text(r.get("type"))})
                g["net"] += cr - dr
                g["rows"].append(row)
            else:
                v = Voucher("Journal", d, narration=narr, source=src)
                v.debit(rule["ledger"], dr - cr).credit(broker, dr - cr)
                if v.entries:
                    res.vouchers.append(v)
            counts[f"{seg} / {to_text(r.get('type'))} -> {rule['ledger']}"] += 1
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
                v, problem = _sale(r, d, cr, lots, cfg, sale_brok, purchases, fy_start, sale_report, fifo_report, res, src)
                if problem:
                    for l in lots or []:  # the P&L lots of that day are covered by this doubtful line
                        if l.sell_date == d:
                            l.used = True
                    res.doubt(src, d, narr, cr, "Cr (in)", f"EQ SALE: {problem}", to_text(r.get("stock")))
                    res.error(src, f"DOUBTFUL - EQ sale of {cr} on {d:%d-%m-%Y} NOT booked: {problem}", d, cr)
                else:
                    res.vouchers.append(v)
                    counts["EQ sales"] += 1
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
                purchases[(name.lower(), d)] += amt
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
        if dr or cr:  # no rule: grouped per month & type, so one decision covers the group
            key = (seg, to_text(r.get("type")), narr[:55], d.year, d.month)
            g = unknown.setdefault(key, {"net": ZERO, "rows": []})
            g["net"] += cr - dr
            g["rows"].append(row)

    for (seg, typ, head, y, mth), g in sorted(unknown.items(), key=lambda kv: (kv[0][3], kv[0][4], kv[0][0], kv[0][1])):
        mname = f"{calendar.month_name[mth].upper()} {y}"
        src = f"Upstox {seg}/{typ} {mname} ({len(g['rows'])} rows: {', '.join(map(str, g['rows'][:6]))}" \
              f"{'...' if len(g['rows']) > 6 else ''})"
        decided = (decisions or {}).get(src)
        if decided:  # the user's answer for exactly this group
            v = Voucher("Journal", min(month_end(date(y, mth, 1)), fy_end), source=src,
                        narration=f"BEING {typ.upper()} - {head} - AS PER UPSTOX LEDGER FOR {mname} "
                                  f"({len(g['rows'])} ENTRIES)")
            v.debit(decided, -g["net"]).credit(broker, -g["net"])
            if v.entries:
                res.vouchers.append(v)
            continue
        res.doubt(src, month_end(date(y, mth, 1)), head, g["net"], "Dr (out)" if g["net"] < 0 else "Cr (in)",
                  f"No rule for Segment '{seg}' / Type '{typ}'")
        res.error(src, f"DOUBTFUL - no rule for {seg} / {typ} ('{head}') - {len(g['rows'])} row(s), net {g['net']} "
                       "NOT booked.", month_end(date(y, mth, 1)), g["net"])
    for (ledger, seg, typ, y, mth), g in sorted(rule_months.items(), key=lambda kv: (kv[0][3], kv[0][4])):
        mname = f"{calendar.month_name[mth].upper()} {y}"
        rows = g["rows"]  # same source label as the doubtful list, so answers and rules line up
        src = f"Upstox {seg}/{g['type']} {mname} ({len(rows)} rows: {', '.join(map(str, rows[:6]))}" \
              f"{'...' if len(rows) > 6 else ''})"
        v = Voucher("Journal", min(month_end(date(y, mth, 1)), fy_end), source=src,
                    narration=f"BEING {typ.upper()} - {g['narr'][:55]} - AS PER UPSTOX LEDGER FOR {mname} "
                              f"({len(rows)} ENTRIES)")
        v.debit(ledger, -g["net"]).credit(broker, -g["net"])
        if v.entries:
            res.vouchers.append(v)
    if lots is not None:
        for lot in lots:
            if not lot.used and fy_start <= lot.sell_date <= fy_end:
                res.doubt(f"Upstox P&L row {lot.row}", lot.sell_date, f"Sale of {lot.qty} {lot.symbol}", lot.sell_amt,
                          "Cr (in)", "Sale in the P&L statement has no matching sale in the Upstox ledger")
                res.error(f"Upstox P&L row {lot.row}", f"DOUBTFUL - P&L sale of {lot.symbol} on {lot.sell_date:%d-%m-%Y} "
                          "not found in the ledger.", lot.sell_date, lot.sell_amt)
    res.reports["Upstox sales"] = sale_report
    res.reports["Upstox FIFO lot check"] = fifo_report
    res.reports["Upstox fund transfers"] = transfers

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


def _sale(r, d, cr, lots, cfg, sale_brok, purchases, fy_start, sale_report, fifo_report, res, src):
    """Book one EQ sale row from the P&L lots sold that day. Returns (voucher, None) or (None, problem)."""
    if lots is None:
        return None, "no realised P&L statement given, so the FIFO cost is unknown"
    names = _lines(to_text(r.get("stock")))
    if not names:
        return None, "Stock name is blank"
    day = [l for l in lots if l.sell_date == d and not l.used]
    if not day:
        return None, f"no sale dated {d:%d-%m-%Y} in the P&L statement - cost unknown"
    by_sym = defaultdict(list)
    for l in day:
        by_sym[l.symbol].append(l)
    # pair each stock ledger with a P&L symbol: by the Sell Amount written in the ledger, else by name
    if to_text(r.get("sell_amount")):
        sells, problem = parse_purchases(r.get("stock"), r.get("sell_amount"))
        if problem:
            return None, problem.replace("Buy Amount", "Sell Amount")
    else:
        sells = [(n, None) for n in names]
    pairs = []
    for name, amt in sells:
        cands = [s for s, ls in by_sym.items() if amt is None or abs(sum(l.sell_amt for l in ls) - amt) <= 1]
        named = [s for s in cands if _norm(s) and _norm(s) in _norm(name)]
        pick = named if len(named) == 1 else cands
        if len(pick) != 1:
            return None, (f"can't tell which P&L scrip is '{name}' on {d:%d-%m-%Y} "
                          f"(P&L has: {', '.join(by_sym)})")
        pairs.append((name, by_sym.pop(pick[0])))
    v = Voucher("Journal", d, source=src)
    narr, tot_sell, tot_cost, tot_pl = [], ZERO, ZERO, ZERO
    for name, ls in pairs:
        sell = sum((l.sell_amt for l in ls), ZERO)
        cost = sum((l.buy_amt for l in ls), ZERO)
        pl = sum((l.total_pl for l in ls), ZERO)
        if any(l.buy_amt <= 0 for l in ls):
            return None, f"Buy Amt (cost) missing in the P&L for {ls[0].symbol}"
        if any(abs(l.total_pl - (l.sell_amt - l.buy_amt)) > 1 for l in ls):
            return None, (f"P&L 'Total PL' for {ls[0].symbol} is not Sell Amt - Buy Amt (it may be net of charges) - "
                          "charges would be counted twice")
        qty = sum((l.qty for l in ls), ZERO)
        v.credit(name, cost)
        tot_sell, tot_cost, tot_pl = tot_sell + sell, tot_cost + cost, tot_pl + pl
        narr.append(f"{_qty(qty)} {name} SOLD FOR RS. {sell:,.2f}, FIFO COST RS. {cost:,.2f} "
                    f"({len(ls)} LOT{'S' if len(ls) > 1 else ''} AS PER UPSTOX P&L), "
                    f"{'PROFIT' if pl >= 0 else 'LOSS'} RS. {abs(pl):,.2f}")
        # FIFO cross-check: lots bought this FY should match purchases booked from this ledger
        for bd in sorted({l.buy_date for l in ls if l.buy_date}):
            lot_amt = sum((l.buy_amt for l in ls if l.buy_date == bd), ZERO)
            booked = purchases.get((name.lower(), bd))
            if bd < fy_start:
                status = "Bought before this FY - cost taken from P&L"
            elif booked is None:
                status = "NOT FOUND in ledger purchases"
            elif lot_amt <= booked + 1:
                status = "OK" if abs(lot_amt - booked) <= 1 else "OK (part of the purchase)"
            else:
                status = "MORE than the purchase booked"
            if status.startswith(("NOT", "MORE")):
                res.warn(src, f"FIFO check: {name} lot bought {bd:%d-%m-%Y} cost {lot_amt}: {status}.", d, lot_amt)
            fifo_report.append({"Sale date": d, "Stock ledger": name, "Buy date": bd, "Lot cost (P&L)": float(lot_amt),
                                "Purchase booked (ledger)": float(booked) if booked is not None else None,
                                "Status": status})
        for l in ls:
            l.used = True
    v.credit(cfg.profit_ledger, tot_pl)  # a loss becomes a debit
    brokerage = money(tot_cost + tot_pl - cr)
    if brokerage < 0:
        for _, ls in pairs:
            for l in ls:
                l.used = False
        return None, (f"ledger credit {cr} is MORE than P&L sale value {tot_sell} - brokerage would be negative "
                      f"({brokerage})")
    v.debit(cfg.broker_ledger, cr).debit(sale_brok, brokerage)
    v.narration = ("BEING SALE OF EQUITY SHARES - " + "; ".join(narr)
                   + f"; BROKERAGE & CHARGES RS. {brokerage:,.2f} (TRADE DATE {d:%d-%m-%Y})")
    if brokerage > tot_sell * cfg.brokerage_limit_pct / 100:
        res.warn(src, f"Sale brokerage {brokerage} is more than {cfg.brokerage_limit_pct}% of sale value {tot_sell}.",
                 d, brokerage)
    sale_report.append({"Trade date": d, "Stocks": ", ".join(n for n, _ in pairs), "Ledger credit": float(cr),
                        "P&L sell amount": float(tot_sell), "FIFO cost": float(tot_cost),
                        "Total PL (gross)": float(tot_pl), "Brokerage (balancing)": float(brokerage)})
    return v.merged(), None


def _qty(q: Decimal) -> str:
    return str(int(q)) if q == q.to_integral_value() else str(q)

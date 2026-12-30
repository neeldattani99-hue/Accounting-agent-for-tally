import io
from datetime import date
from decimal import Decimal as D

from tally_agent.upstox import UpstoxConfig, parse_purchases, process_upstox

FS, FE = date(2026, 4, 1), date(2027, 3, 31)

LEDGER = '''Name,SOMEONE
,
Wallet,Trade Date,Settlement Date,Exchange,Segment,Type,Narration,Debit,Credit,Closing Balance,Stock name,Buy Amount
Trading,2026-04-02,2026-04-06,FON,FO,Order,BILL POSTING,1000,–,0,,
Trading,2026-04-02,2026-04-02,NSE,EQ,Journal voucher,Being AMC,354,–,0,,
Trading,2026-04-06,2026-04-07,FON,FO,Order,BILL POSTING,–,1500.50,0,,
Trading,2026-04-06,2026-04-07,FON,FO,New Margin,BILL POSTING,99999,–,0,,
Trading,2026-04-07,2026-04-08,FON,FO,Old Margin,BILL POSTING,–,99999,0,,
Trading,2026-05-04,2026-05-05,FON,FO,Order,BILL POSTING,800,–,0,,
Trading,2026-05-26,2026-05-27,NSE,EQ,Order,BILL POSTING,1010.00,–,0,ABC SHARE,1000
Trading,2026-05-27,2026-05-28,NSE,EQ,Order,BILL POSTING,3015.00,–,0,"X SHARE
Y SHARE ","X SHARE - 1,000.00
Y SHARE - 2,000"
Trading,2026-05-28,2026-05-29,NSE,EQ,Order,BILL POSTING,–,500,0,,
,,,,,,Total,1,1,1,,
'''


def run():
    f = io.BytesIO(LEDGER.encode())
    f.name = "upstox.csv"
    return process_upstox(f, FS, FE)


def ent(v):
    return {e.ledger: (e.amount if e.is_debit else -e.amount) for e in v.entries}


def test_fo_monthly_net_margins_ignored():
    res = run()
    fo = {v.date: ent(v) for v in res.vouchers if v.narration.startswith("BEING PROFIT")}
    assert fo[date(2026, 4, 30)] == {"RKSV Securities Pvt Ltd (Upstox)": D("500.50"), "F&O Turnover": D("-500.50")}
    assert fo[date(2026, 5, 31)] == {"F&O Turnover": D("800.00"), "RKSV Securities Pvt Ltd (Upstox)": D("-800.00")}
    v = next(v for v in res.vouchers if v.date == date(2026, 4, 30))
    assert v.narration == "BEING PROFIT/(LOSS) ON FUTURES AND OPTIONS RECORDED FOR THE MONTH OF APRIL 2026"
    assert all(v.vch_type == "Journal" and v.is_balanced() for v in res.vouchers)


def test_eq_charges_and_purchases():
    res = run()
    by = {v.date: ent(v) for v in res.vouchers}
    assert by[date(2026, 4, 2)] == {"DEMAT Account Charges": D("354.00"), "RKSV Securities Pvt Ltd (Upstox)": D("-354.00")}
    assert by[date(2026, 5, 26)] == {"ABC SHARE": D("1000.00"), "Brokerage on Purchase of Equity Shares": D("10.00"),
                                     "RKSV Securities Pvt Ltd (Upstox)": D("-1010.00")}
    assert by[date(2026, 5, 27)] == {"X SHARE": D("1000.00"), "Y SHARE": D("2000.00"),
                                     "Brokerage on Purchase of Equity Shares": D("15.00"),
                                     "RKSV Securities Pvt Ltd (Upstox)": D("-3015.00")}


def test_sale_not_booked_and_flagged():
    res = run()
    assert date(2026, 5, 28) not in {v.date for v in res.vouchers}
    assert [x["Why doubtful"] for x in res.doubtful if "SALE" in x["Why doubtful"]] == [
        "EQ SALE: no realised P&L statement given, so the FIFO cost is unknown"]


def test_partial_month_flagged():
    res = run()
    assert any("INCOMPLETE" in i.message and "MAY 2026" in i.message for i in res.issues)


def test_parse_purchases_mismatch():
    _, problem = parse_purchases("A SHARE", "B SHARE - 100")
    assert problem and "not in the Stock name" in problem
    assert parse_purchases("A SHARE", 100) == ([("A SHARE", D("100.00"))], None)


# ---------------------------------------------------------------- sales with a realised P&L
SALE_LEDGER = '''Wallet,Trade Date,Settlement Date,Exchange,Segment,Type,Narration,Debit,Credit,Closing Balance,Stock Name,Buy Amount,Sell Amount
Trading,2026-04-10,2026-04-11,NSE,EQ,Order,BILL POSTING,1001,–,0,ABC SHARE,1000,
Trading,2026-04-20,2026-04-21,NSE,EQ,Order,BILL POSTING,2002,–,0,ABC SHARE,2000,
Trading,2026-05-10,2026-05-11,NSE,EQ,Order,BILL POSTING,–,3594,0,ABC SHARE,,3600
Trading,2026-06-10,2026-06-11,NSE,EQ,Order,BILL POSTING,–,895,0,XYZ SHARE,,900
Trading,2026-07-05,2026-07-05,FON,FO,Fund transfer,Funds added to your trading wallet,–,5000,0,,,
Trading,2026-07-06,2026-07-06,FON,FO,Debit Note,Being Interest charged towards Cash Shortage,10,–,0,,,
Trading,2026-07-07,2026-07-07,FON,FO,Debit Note,Being Interest charged towards Cash Shortage,15,–,0,,,
'''
PNL = '''Realised P&L Details
Scrip Name,Symbol,Qty,Buy Date,Buy Amt,Sell Date,Sell Amt,Total PL
ABC,ABC,10,2026-04-10,1000,2026-05-10,1200,200
ABC,ABC,10,2026-04-20,2000,2026-05-10,2400,400
XYZ,XYZ,5,2025-01-15,1000,2026-06-10,900,-100
'''


def f(text, name):
    b = io.BytesIO(text.encode())
    b.name = name
    return b


def run_sales(pnl=PNL, **kw):
    return process_upstox(f(SALE_LEDGER, "l.csv"), FS, FE, pnl_file=f(pnl, "p.csv"), **kw)


def test_sale_profit_fifo_cost_and_balancing_brokerage():
    res = run_sales()
    v = next(v for v in res.vouchers if v.date == date(2026, 5, 10))
    assert ent(v) == {"RKSV Securities Pvt Ltd (Upstox)": D("3594.00"), "Brokerage on Purchase of Equity Shares": D("6.00"),
                      "ABC SHARE": D("-3000.00"), "Profit on Sale of Shares": D("-600.00")}
    assert [r["Status"] for r in res.reports["Upstox FIFO lot check"] if r["Stock ledger"] == "ABC SHARE"] == ["OK", "OK"]


def test_sale_loss_debits_profit_ledger():
    res = run_sales()
    v = next(v for v in res.vouchers if v.date == date(2026, 6, 10))
    assert ent(v) == {"RKSV Securities Pvt Ltd (Upstox)": D("895.00"), "Brokerage on Purchase of Equity Shares": D("5.00"),
                      "Profit on Sale of Shares": D("100.00"), "XYZ SHARE": D("-1000.00")}


def test_net_of_charges_pnl_is_doubtful():
    res = run_sales(PNL.replace("1200,200", "1200,195"))
    assert date(2026, 5, 10) not in {v.date for v in res.vouchers}
    assert any("net of charges" in x["Why doubtful"] for x in res.doubtful)


def test_missing_cost_is_doubtful():
    res = run_sales(PNL.replace("XYZ,XYZ,5,2025-01-15,1000,2026-06-10", "XYZ,XYZ,5,2025-01-15,,2026-06-10"))
    assert any("cost" in x["Why doubtful"].lower() for x in res.doubtful)


def test_transfers_skipped_and_unknown_grouped_then_decided():
    res = run_sales()
    assert len(res.reports["Upstox fund transfers"]) == 1
    groups = [x for x in res.doubtful if "Debit Note" in x["Source"]]
    assert len(groups) == 1 and groups[0]["Amount"] == -25.0
    res2 = run_sales(decisions={groups[0]["Source"]: "Interest on Delayed Payment"})
    v = next(v for v in res2.vouchers if v.date == date(2026, 7, 31))
    assert ent(v) == {"Interest on Delayed Payment": D("25.00"), "RKSV Securities Pvt Ltd (Upstox)": D("-25.00")}
    assert not [x for x in res2.doubtful if "Debit Note" in x["Source"]]


def test_type_rule_books_same_voucher_as_a_decision():
    rule = {"segment": "FO", "type": "Debit Note", "narration_contains": "Cash Shortage",
            "ledger": "Interest on Delayed Payment", "monthly": True}
    by_rule = process_upstox(
        f(SALE_LEDGER, "l.csv"), FS, FE, UpstoxConfig(type_rules=(rule,)), pnl_file=f(PNL, "p.csv"))
    src = next(x["Source"] for x in run_sales().doubtful if "Debit Note" in x["Source"])
    by_decision = run_sales(decisions={src: "Interest on Delayed Payment"})
    pick = lambda res: next(v for v in res.vouchers if v.date == date(2026, 7, 31))
    assert (pick(by_rule).source, pick(by_rule).narration, ent(pick(by_rule))) == \
           (pick(by_decision).source, pick(by_decision).narration, ent(pick(by_decision)))

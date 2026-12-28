import io
from datetime import date
from decimal import Decimal as D

from tally_agent.upstox import parse_purchases, process_upstox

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
    assert any(i.level == "ERROR" and "SALE" in i.message for i in res.issues)


def test_partial_month_flagged():
    res = run()
    assert any("INCOMPLETE" in i.message and "MAY 2026" in i.message for i in res.issues)


def test_parse_purchases_mismatch():
    _, problem = parse_purchases("A SHARE", "B SHARE - 100")
    assert problem and "not in the Stock name" in problem
    assert parse_purchases("A SHARE", 100) == ([("A SHARE", D("100.00"))], None)

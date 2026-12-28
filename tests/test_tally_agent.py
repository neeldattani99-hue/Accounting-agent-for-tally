import io
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from tally_agent import (DematConfig, Result, build_outputs, process_bank, process_demat, read_schedule,
                         schedule_vouchers, unused_emi_warnings)
from tally_agent.core import Voucher
from tally_agent.reader import to_amount, to_date
from tally_agent.tally_xml import vouchers_xml

S = Path(__file__).parent.parent / "samples"
FS, FE = date(2025, 4, 1), date(2026, 3, 31)
D = Decimal


def csv(text, name="f.csv"):
    b = io.BytesIO(text.strip().encode())
    b.name = name
    return b


def entries(v):
    return {e.ledger: (e.amount if e.is_debit else -e.amount) for e in v.entries}  # +dr / -cr


# ------------------------------------------------------------------ parsing & xml
@pytest.mark.parametrize("raw,val", [("1,23,456.50", "123456.50"), ("(500)", "-500.00"), ("500 Dr", "500.00"),
                                     ("-", "0.00"), (None, "0.00"), (1234.5, "1234.50"), ("₹ 2,000", "2000.00")])
def test_amounts(raw, val):
    assert to_amount(raw) == D(val)


def test_dates_day_first():
    assert to_date("05/04/25") == date(2025, 4, 5)
    assert to_date("05-Apr-2025") == date(2025, 4, 5)
    assert to_date("2025-04-05") == date(2025, 4, 5)


def test_xml_sign_convention():
    v = Voucher("Payment", date(2025, 4, 1)).debit("Rent & Taxes", 100).credit("HDFC Bank", 100)
    root = ET.fromstring(vouchers_xml([v], "My Co"))
    les = root.findall(".//ALLLEDGERENTRIES.LIST")
    assert [(l.findtext("LEDGERNAME"), l.findtext("ISDEEMEDPOSITIVE"), l.findtext("AMOUNT")) for l in les] == [
        ("Rent & Taxes", "Yes", "-100.00"), ("HDFC Bank", "No", "100.00")]
    assert root.findtext(".//SVCURRENTCOMPANY") == "My Co"
    assert root.findtext(".//DATE") == "20250401"


def test_unbalanced_voucher_refused():
    v = Voucher("Journal", date(2025, 4, 1)).debit("A", 100).credit("B", 99)
    with pytest.raises(ValueError):
        vouchers_xml([v])


# ------------------------------------------------------------------ bank
BANK = """
Date,Narration,Withdrawal Amt.,Deposit Amt.,Ledger,Voucher Type
01/04/2025,rent,"1,000.00",,Rent,
02/04/2025,from customer,,5000,ABC Traders,
03/04/2025,atm,2000,,Cash,
04/04/2025,unknown upi,50,,,
05/04/2025,to icici,3000,,ICICI Bank,
06/04/2025,adjustment,10,,Misc,Journal
"""


def test_bank_voucher_types():
    res = process_bank(csv(BANK), "HDFC Bank", FS, FE, contra_ledgers=["Cash"], uploaded_banks=["ICICI Bank"])
    types = [(v.vch_type, entries(v)) for v in res.vouchers]
    assert types[0] == ("Payment", {"Rent": D("1000.00"), "HDFC Bank": D("-1000.00")})
    assert types[1] == ("Receipt", {"HDFC Bank": D("5000.00"), "ABC Traders": D("-5000.00")})
    assert types[2][0] == "Contra"
    assert types[3][0] == "Contra"  # other uploaded bank
    assert types[4][0] == "Journal"  # forced by Voucher Type column
    # blank ledger: never guessed, never parked in Suspense - listed as doubtful
    assert len(res.vouchers) == 5
    assert [x["Narration"] for x in res.doubtful] == ["unknown upi"]
    assert not any("Suspense" in e.ledger for v in res.vouchers for e in v.entries)


def test_interbank_transfer_booked_once():
    icici = csv("Date,Narration,Withdrawal,Deposit,Ledger\n05/04/2025,from hdfc,,3000,HDFC Bank")
    res = process_bank(icici, "ICICI Bank", FS, FE, uploaded_banks=["HDFC Bank", "ICICI Bank"])
    assert res.vouchers == []
    assert "not booked here" in res.issues[0].message


def test_bank_emi_split_with_schedule():
    res = Result()
    sched = read_schedule(S / "loan_schedule_hdfc_home_loan.xlsx", "HDFC Home Loan", "Interest on Home Loan", FS, FE,
                          res)
    assert len(sched.instalments) == 12
    b = process_bank(S / "bank_statement_hdfc.xlsx", "HDFC Bank", FS, FE, contra_ledgers=["Cash", "ICICI Bank"],
                     loans=[sched])
    emis = [v for v in b.vouchers if "HDFC Home Loan" in entries(v)]
    assert len(emis) == 12
    for v in emis:
        e = entries(v)
        assert e["HDFC Bank"] == D("-21696.00")
        assert e["HDFC Home Loan"] + e["Interest on Home Loan"] == D("21696.00")
        assert e["Interest on Home Loan"] > 0
    tot_int = sum(entries(v)["Interest on Home Loan"] for v in emis)
    assert tot_int == sum(i.interest for i in sched.instalments)
    assert not unused_emi_warnings([sched]).issues


def test_loan_journal_and_payment_modes():
    res = Result()
    sched = read_schedule(S / "loan_schedule_hdfc_home_loan.xlsx", "L", "I", FS, FE, res)
    j = schedule_vouchers(sched, "journal")
    assert len(j.vouchers) == 12 and all(v.vch_type == "Journal" for v in j.vouchers)
    assert entries(j.vouchers[0]) == {"I": sched.instalments[0].interest, "L": -sched.instalments[0].interest}
    p = schedule_vouchers(sched, "payment", "HDFC Bank")
    assert entries(p.vouchers[0])["HDFC Bank"] == -sched.instalments[0].emi


# ------------------------------------------------------------------ demat
def run_demat(**kw):
    cfg = DematConfig(**kw)
    return process_demat(S / "broker_ledger.xlsx", S / "broker_pnl_statement.xlsx", FS, FE, cfg,
                         pnl_sheet=["Equity", "Open Positions"])


def test_demat_sample_end_to_end():
    res = run_demat()
    assert not [i for i in res.issues if i.level == "ERROR"]
    assert all(v.is_balanced() for v in res.vouchers)
    tie = {r["Item"][:10]: r["Amount"] for r in res.reports["Broker ledger tie-out"]}
    assert tie["Difference"] == 0
    recon = res.reports["Equity reconciliation"]
    assert [r["Charges (implied)"] for r in recon] == [45.2, 22.1, 25.0, 30.0]
    assert all(r["Status"] == "OK" for r in recon)
    by_date = {v.date: entries(v) for v in res.vouchers if v.vch_type == "Journal"}
    # TCS held > 12 months -> LTCG; cost removed from investment
    assert by_date[date(2025, 6, 10)]["Long Term Capital Gain on Shares"] == D("-2500.00")
    assert by_date[date(2025, 6, 10)]["Investment in Shares - TCS"] == D("-15000.00")
    # Sell RELIANCE (STCG) + buy HDFCBANK on same day, ledger posted T+2
    e = by_date[date(2025, 9, 22)]
    assert e["Short Term Capital Gain on Shares"] == D("-600.00")
    assert e["Investment in Shares - HDFCBANK"] == D("15200.00")
    assert e["Zerodha Broking Ltd"] == D("-9625.00")
    # intraday -> speculative
    assert by_date[date(2025, 11, 5)]["Speculative (Intraday) Profit/Loss"] == D("-250.00")
    # F&O net including charges
    assert by_date[date(2025, 8, 18)]["F&O Profit/Loss"] == D("3100.00")
    files = build_outputs(res, "t")
    for n, b in files.items():
        if n.endswith(".xml"):
            ET.fromstring(b)


def test_demat_absorb_charges():
    res = run_demat(charges_treatment="absorb")
    by_date = {v.date: entries(v) for v in res.vouchers if v.vch_type == "Journal"}
    e = by_date[date(2025, 4, 15)]  # buy-only day: charges in cost
    assert e["Investment in Shares - INFY"] + e["Investment in Shares - RELIANCE"] == D("42545.20")
    assert "Share Trading Charges" not in e
    assert by_date[date(2025, 6, 10)]["Long Term Capital Gain on Shares"] == D("-2477.90")


def test_demat_missing_trade_goes_to_suspense():
    # Without the open-positions sheet, 15-Apr buys of INFY & 6 RELIANCE are missing -> mismatch
    res = process_demat(S / "broker_ledger.xlsx", S / "broker_pnl_statement.xlsx", FS, FE, DematConfig(),
                        pnl_sheet="Equity")
    errs = [i for i in res.issues if i.level == "ERROR"]
    assert errs and "not plausible as charges" in errs[0].message
    assert any("Suspense A/c" in entries(v) for v in res.vouchers)
    assert {r["Item"][:10]: r["Amount"] for r in res.reports["Broker ledger tie-out"]}["Difference"] == 0


def test_demat_category_override_and_unknown():
    led = csv("""
Date,Particulars,Debit,Credit,Category
10/04/2025,something odd,100,,
11/04/2025,something odd,,50,F&O
""")
    res = process_demat(led, None, FS, FE, DematConfig())
    assert any("Could not classify" in i.message for i in res.issues)
    assert any(entries(v).get("F&O Profit/Loss") == D("-50.00") for v in res.vouchers)

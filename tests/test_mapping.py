import io
from datetime import date

import pytest

from tally_agent import process_bank
from tally_agent.mapping import decide, load_mapping

FS, FE = date(2026, 4, 1), date(2027, 3, 31)

MAP = """pattern,match,direction,bank,ledger,voucher_type,status,notes
SALARY CREDIT,contains,Cr,,Salary Income,,sure,
SI .* UTI MUT,regex,Dr,,UTI Mutual Fund,,sure,
NEFT DR-UTIB,contains,Dr,,AXIS BANK,Contra,sure,own account
ACH C-,contains,Cr,,Dividend on Shares,,doubtful,could also be a refund
INTEREST PAID,contains,Cr,HDFC Bank,Interest on HDFC SB,,sure,
INTEREST PAID,contains,Cr,ICICI Bank,Interest on ICICI SB,,sure,
TRANSFER,contains,Any,,Person A,,sure,
TRANSFER,contains,Any,,Person B,,sure,
"""


def rules():
    return load_mapping(io.StringIO(MAP))


def test_sure_rule_fills_blank_ledger_and_voucher_type():
    d = decide(rules(), "NEFT DR-UTIB0001-ME", True, "HDFC Bank", "")
    assert (d.ledger, d.voucher_type, d.source) == ("AXIS BANK", "Contra", "mapping")


def test_direction_and_bank_filters():
    assert decide(rules(), "SALARY CREDIT APR", True, "HDFC Bank", "").ledger is None  # salary must be Cr
    assert decide(rules(), "INTEREST PAID TILL 30-JUN", False, "ICICI Bank", "").ledger == "Interest on ICICI SB"


def test_doubtful_rule_only_suggests():
    d = decide(rules(), "ACH C- SOME CO", False, "HDFC Bank", "")
    assert d.ledger is None and d.suggestion == "Dividend on Shares"


def test_ambiguous_and_no_rule_are_doubtful():
    assert decide(rules(), "FUNDS TRANSFER", True, "HDFC Bank", "").ledger is None
    assert decide(rules(), "SOMETHING NEW", True, "HDFC Bank", "").reason.startswith("Ledger blank and no mapping")


def test_excel_ledger_conflicting_with_mapping_is_doubtful():
    d = decide(rules(), "SI X UTI MUT-15/04", True, "HDFC Bank", "TATA MUTUAL FUND")
    assert d.ledger is None and "mapping rule" in d.reason
    assert decide(rules(), "SI X UTI MUT-15/04", True, "HDFC Bank", "UTI Mutual Fund").ledger == "UTI Mutual Fund"
    assert decide(rules(), "NO RULE HERE", True, "HDFC Bank", "Rent").ledger == "Rent"  # Excel ledger, no rule


def test_bad_mapping_file_rejected():
    with pytest.raises(ValueError):
        load_mapping(io.StringIO("pattern,direction,ledger,status\nX,sideways,L,sure\n"))


def test_bank_with_mapping():
    stmt = io.BytesIO(b"Date,Narration,Withdrawal,Deposit,Ledger\n"
                      b"01/04/2026,SALARY CREDIT APR,,1000,\n"
                      b"02/04/2026,ACH C- XYZ LTD,,50,\n"
                      b"03/04/2026,NEFT DR-UTIB0001-ME,500,,\n")
    stmt.name = "s.csv"
    res = process_bank(stmt, "HDFC Bank", FS, FE, rules=rules())
    assert [(v.vch_type, v.party_ledger) for v in res.vouchers] == [("Receipt", "Salary Income"), ("Contra", None)]
    assert len(res.doubtful) == 1 and res.doubtful[0]["Suggested ledger (NOT used)"] == "Dividend on Shares"


def test_decisions_fill_blank_rows_only_for_that_row():
    stmt = io.BytesIO(b"Date,Narration,Withdrawal,Deposit,Ledger\n"
                      b"01/04/2026,UNKNOWN PAYEE,100,,\n"
                      b"02/04/2026,UNKNOWN PAYEE,200,,\n")
    stmt.name = "s.csv"
    res = process_bank(stmt, "HDFC Bank", FS, FE, rules=rules(), decisions={"Bank (HDFC Bank) row 2": "Rent"})
    assert [(v.party_ledger, v.total_dr) for v in res.vouchers] == [("Rent", 100)]
    assert len(res.doubtful) == 1  # the second, identical-looking row is NOT assumed

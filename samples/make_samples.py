"""Generate realistic sample input files for FY 2025-26 (run: python samples/make_samples.py)."""
from datetime import date
from pathlib import Path

import pandas as pd
from openpyxl import Workbook

OUT = Path(__file__).parent


def write_with_preamble(path, preamble, df, sheet="Sheet1"):
    """Excel file with junk rows above the table, like real bank statements."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for line in preamble:
        ws.append(line)
    ws.append([])
    ws.append(list(df.columns))
    for row in df.itertuples(index=False):
        ws.append([None if pd.isna(x) else x for x in row])
    wb.save(path)


# ---------------------------------------------------------------- loan schedule
principal, rate, emi = 2_500_000.0, 0.085 / 12, 21696.00
sched = []
bal = principal
for k in range(36):  # Jan-2024 .. Dec-2026
    y, m = divmod(k, 12)
    d = date(2024 + y, m + 1, 5)
    interest = round(bal * rate, 2)
    pr = round(emi - interest, 2)
    bal = round(bal - pr, 2)
    sched.append({"Inst No": k + 1, "Due Date": d.strftime("%d-%m-%Y"), "EMI": emi, "Principal": pr,
                  "Interest": interest, "Closing Balance": bal})
write_with_preamble(OUT / "loan_schedule_hdfc_home_loan.xlsx",
                    [["HDFC Ltd - Repayment Schedule"], ["Loan A/c: XXXX1234", "Rate: 8.50%"]],
                    pd.DataFrame(sched))

# ---------------------------------------------------------------- bank statement (HDFC style)
rows = []
def tx(d, narr, ref, wd, dep, ledger):
    rows.append({"Date": d.strftime("%d/%m/%y"), "Narration": narr, "Chq./Ref.No.": ref,
                 "Value Dt": d.strftime("%d/%m/%y"), "Withdrawal Amt.": wd, "Deposit Amt.": dep,
                 "Closing Balance": None, "Ledger": ledger})

tx(date(2025, 4, 3), "NEFT CR-ABC TRADERS-INV 101", "N0931", None, 118000.00, "ABC Traders")
tx(date(2025, 4, 8), "NEFT DR-ZERODHA BROKING LTD-FUNDS", "N1123", 60000.00, None, "Zerodha Broking Ltd")
for k in range(12):
    y, m = divmod(3 + k, 12)
    d = date(2025 + y, m + 1, 5)
    tx(d, "EMI 1234 HDFC LTD HOME LOAN", f"ACH{k:03d}", 21696.00, None, "HDFC Home Loan")
tx(date(2025, 5, 10), "ATW-CASH WDL-MUMBAI", "", 10000.00, None, "Cash")
tx(date(2025, 5, 15), "BILLPAY-MSEDCL ELECTRICITY", "BP221", 3450.00, None, "Electricity Expenses")
tx(date(2025, 5, 20), "IMPS-RENT-MAY-LANDLORD", "IM771", 25000.00, None, "Rent")
tx(date(2025, 6, 30), "CREDIT INTEREST CAPITALISED", "", None, 1234.00, "Bank Interest")
tx(date(2025, 7, 1), "TRF TO ICICI A/C 4455", "TR01", 50000.00, None, "ICICI Bank")
tx(date(2025, 9, 12), "UPI-9876543210@YBL-PAYMENT", "UPI88", 500.00, None, None)  # left blank on purpose
tx(date(2026, 2, 2), "NEFT CR-ZERODHA BROKING LTD-PAYOUT", "N7781", None, 20000.00, "Zerodha Broking Ltd")
tx(date(2026, 3, 25), "NEFT CR-ABC TRADERS-INV 145", "N8812", None, 59000.00, "ABC Traders")
bank = pd.DataFrame(rows)
bank["_d"] = pd.to_datetime(bank["Date"], format="%d/%m/%y")
bank = bank.sort_values("_d").drop(columns="_d")
write_with_preamble(OUT / "bank_statement_hdfc.xlsx",
                    [["HDFC BANK Ltd."], ["Statement of account"], ["Account No : 50100XXXXXXX"],
                     ["Statement From : 01/04/2025 To : 31/03/2026"]], bank)

# ---------------------------------------------------------------- broker P&L (Zerodha tax P&L style)
# Realised trades
realised = pd.DataFrame([
    {"Symbol": "TCS", "ISIN": "INE467B01029", "Entry Date": "2024-01-05", "Exit Date": "2025-06-10",
     "Quantity": 5, "Buy Value": 15000.00, "Sell Value": 17500.00, "Profit": 2500.00},
    {"Symbol": "RELIANCE", "ISIN": "INE002A01018", "Entry Date": "2025-04-15", "Exit Date": "2025-09-20",
     "Quantity": 4, "Buy Value": 5000.00, "Sell Value": 5600.00, "Profit": 600.00},
    {"Symbol": "SBIN", "ISIN": "INE062A01020", "Entry Date": "2025-11-05", "Exit Date": "2025-11-05",
     "Quantity": 50, "Buy Value": 40000.00, "Sell Value": 40250.00, "Profit": 250.00},
])
open_pos = pd.DataFrame([
    {"Symbol": "RELIANCE", "ISIN": "INE002A01018", "Entry Date": "2025-04-15", "Quantity": 6,
     "Buy Value": 7500.00},
    {"Symbol": "INFY", "ISIN": "INE009A01021", "Entry Date": "2025-04-15", "Quantity": 20, "Buy Value": 30000.00},
    {"Symbol": "HDFCBANK", "ISIN": "INE040A01034", "Entry Date": "2025-09-20", "Quantity": 8,
     "Buy Value": 15200.00},
])
with pd.ExcelWriter(OUT / "broker_pnl_statement.xlsx") as xw:
    pd.DataFrame([["Tradewise exits from 2025-04-01 to 2026-03-31"]]).to_excel(xw, sheet_name="Equity", index=False,
                                                                                header=False)
    realised.to_excel(xw, sheet_name="Equity", index=False, startrow=2)
    open_pos.to_excel(xw, sheet_name="Open Positions", index=False)

# ---------------------------------------------------------------- broker ledger (Zerodha style)
led = [
    ("Opening Balance", "2025-04-01", "", "", 0, 0),
    ("Funds added using NEFT", "2025-04-10", "NSE-EQ", "Bank Receipts", 0, 60000.00),
    ("Net settlement for Equity with settlement number: 2025071", "2025-04-15", "NSE-EQ", "Book Voucher",
     42545.20, 0),  # buys 42,500 + charges 45.20
    ("Net settlement for Equity with settlement number: 2025108", "2025-06-10", "NSE-EQ", "Book Voucher",
     0, 17477.90),  # sale 17,500 - charges 22.10
    ("DP Charges for Sale of TCS on 10/06/2025", "2025-06-11", "NSE-EQ", "Journal Entry", 15.93, 0),
    ("Net obligation for F&O with settlement number: 2025128", "2025-07-03", "NSE-FO", "Book Voucher",
     0, 5200.00),
    ("Net obligation for F&O with settlement number: 2025160", "2025-08-18", "NSE-FO", "Book Voucher",
     3100.00, 0),
    ("Net settlement for Equity with settlement number: 2025181", "2025-09-22", "NSE-EQ", "Book Voucher",
     9625.00, 0),  # T+1 posting; sell 5,600 - buy 15,200 - charges 25
    ("Net settlement for Equity with settlement number: 2025212", "2025-11-05", "NSE-EQ", "Book Voucher",
     0, 220.00),  # intraday +250 - charges 30
    ("Net obligation for F&O with settlement number: 2025245", "2025-12-22", "NSE-FO", "Book Voucher",
     0, 1500.00),
    ("Funds transferred back as part of quarterly settlement", "2026-02-02", "", "Bank Payments", 20000.00, 0),
    ("Closing Balance", "2026-03-31", "", "", 0, 0),
]
ledger = pd.DataFrame(led, columns=["particulars", "posting_date", "cost_center", "voucher_type", "debit",
                                    "credit"])
ledger["net_balance"] = (ledger["credit"] - ledger["debit"]).cumsum().round(2)
write_with_preamble(OUT / "broker_ledger.xlsx", [["Client ID: AB1234"], ["Ledger 2025-04-01 to 2026-03-31"]],
                    ledger)
print("Samples written to", OUT)

# ---------------------------------------------------------------- optional ledger list
pd.DataFrame([
    ("ABC Traders", "Sundry Debtors"), ("Electricity Expenses", "Indirect Expenses"), ("Rent", "Indirect Expenses"),
    ("Bank Interest", "Indirect Incomes"), ("ICICI Bank", "Bank Accounts"), ("HDFC Bank", "Bank Accounts"),
], columns=["Ledger", "Group"]).to_excel(OUT / "ledger_list.xlsx", index=False)

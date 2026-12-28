# Tally year-end automation

Turns your year-end Excel files into **Tally XML** you import in one go (Tally ERP 9 and TallyPrime):

| Input | What you get in Tally |
|---|---|
| **Bank statements** (Excel/CSV) with a `Ledger` column filled in | Payment, Receipt and Contra vouchers, one per row |
| **Loan repayment schedules** | Each EMI split into principal (loan ledger) and interest (interest ledger) |
| **Broker / demat ledger** + **P&L statement** | Equity purchases at cost per scrip, sales with STCG / LTCG / intraday, F&O net P&L, DP charges. Brokerage, STT, GST etc. go in as **one total**, not split |

Everything runs on your own computer. No data leaves it.

## Start it

**Windows:** install Python 3.10+ from python.org (tick *Add Python to PATH*), then double-click
`start_windows.bat`. The first run installs the packages. Your browser then opens the app.

**Mac/Linux:**
```bash
pip install -r requirements.txt
```
```bash
streamlit run app.py
```

Then: choose the financial year → upload files in the tabs → **Generate** → download the zip →
import into Tally as described in [IMPORT_STEPS.md](IMPORT_STEPS.md) (masters first, then vouchers).

Try it with the files in `samples/` first.

## Preparing your files

### 1. Bank statements
Download the statement in Excel and **add one column, `Ledger`**, with the exact Tally ledger name for each row.
The app finds the table even if there are bank logos/addresses above it, and recognises common column names
(Date, Narration, Chq/Ref No, Withdrawal Amt, Deposit Amt…). A single Amount + Dr/Cr column also works.

* Withdrawal → **Payment** (Dr ledger, Cr bank). Deposit → **Receipt** (Dr bank, Cr ledger).
* Ledger is `Cash`, another bank ledger, or any name you list as bank/cash → **Contra**.
* Optional `Voucher Type` column forces a type for a row (Payment / Receipt / Contra / Journal).
* Blank ledger → **Suspense A/c**, listed in the exceptions.
* Upload several banks together: a transfer between two of them is booked **once** (from the paying bank).

### 2. Loan schedules
The lender's repayment schedule with Date, EMI, Principal, Interest (EMI or Principal may be missing; it is worked out).
Only instalments dated within the FY are used. Pick **one** booking method per loan:

* **Split bank EMIs (recommended):** in the bank statement, set the EMI rows' ledger to the loan ledger. Each EMI is
  matched to the schedule (same amount ±₹5, within 10 days) and booked as Dr Loan (principal) + Dr Interest / Cr Bank.
  Any EMI in the schedule not found in the bank is listed.
* **Interest journal:** if the full EMI is already posted to the loan ledger. Journal Dr Interest / Cr Loan.
* **Full payment vouchers:** if the EMIs aren't in any uploaded bank statement.

### 3. Demat / broker
* **Ledger:** the broker's funds ledger for the year, all segments (e.g. Zerodha Console → Funds → Statement).
* **P&L statement:** tradewise, with buy date, qty and buy value (and sell date / sell value for sold lots), e.g.
  Zerodha *Tax P&L* → Equity sheet. **Also select the open positions sheet** so shares bought this year and still held
  are captured. Without it those purchase days show up as mismatches.

How each ledger row is treated:

| Ledger row | Treatment |
|---|---|
| F&O / derivatives bill | Journal: Broker vs **F&O Profit/Loss**, net amount (charges included, not split) |
| Equity bill | Matched to the P&L trades of that date (the ledger may post up to *N* days later). Dr Investment per scrip (buy value), Cr Investment at cost for sales, gain to **STCG/LTCG** (held > 12 months = LTCG) or **Speculative** (same-day), and the difference between the P&L figures and the ledger amount as **one charges total** |
| Funds added / withdrawn | Not booked (they come from your bank statement, ledger = broker), unless you set a bank ledger for them |
| DP / AMC / pledge / delayed-payment charges | Journal: Demat & DP Charges vs Broker |
| Anything unrecognised | Suspense + exception. Add a `Category` column (Equity / F&O / Transfer / Charges) to the ledger to override |

**Cross-check:** for every equity bill the *Equity reconciliation* sheet shows ledger amount vs P&L buys/sells and the
implied charges. If that difference is negative or more than 1% of turnover (min ₹100), it is **not** treated as charges:
it goes to Suspense and is flagged, because it nearly always means a trade is missing from one of the files. The
*Broker ledger tie-out* proves the broker ledger in Tally will match the broker's statement.

Charges option: *one total in a charges ledger* (default) or *absorb*, which adds them to the cost of shares bought
(buy-only days) or deducts them from the gain (days with sales).

## Per-client runs, mapping and the doubtful list

For repeat work, keep each client in `clients/<name>/` (copy `clients/_template/`): `client.json` (ledger names,
FY, which file is which), `mapping.csv` (narration → ledger rules) and `inputs/`. Then:

```bash
python run_client.py clients/<name>
```

**Nothing is guessed.** A row is booked only if its ledger is in your Excel, or exactly one `sure` rule in
`mapping.csv` matches it. Everything else (blank ledger and no rule, rules that disagree, Excel ledger that
contradicts a rule, Upstox rows with no rule) is left out of the Tally file and listed in `*_DOUBTFUL.xlsx`.
`clients/` is git-ignored except the template, because client data must not go to this public repository.
The full procedure and rules are in `.claude/skills/tally-year-end/SKILL.md`.

## What you download

* `*_ledger_masters.xml`: ledgers the tool creates, plus your ledger list (sidebar, columns `Ledger`, `Group`)
* `*_vouchers.xml`: all vouchers
* `*_review.xlsx`: **Exceptions**, every voucher line, ledger totals, bank/loan/F&O summaries, equity
  reconciliation, broker tie-out. Review this before importing.

## Project layout

```
app.py                  web app (Streamlit)
tally_agent/reader.py   finds header rows, maps columns, parses Indian dates & amounts
tally_agent/bank.py     bank statements → Payment / Receipt / Contra
tally_agent/loans.py    repayment schedules → principal / interest
tally_agent/demat.py    broker ledger + P&L → journals, reconciliation
tally_agent/upstox.py   Upstox ledger rules (FO monthly net, DP charges, purchases)
tally_agent/mapping.py  narration → ledger rules, doubtful decisions
run_client.py           run a client folder from client.json + mapping.csv
tally_agent/tally_xml.py  Tally XML writer
tally_agent/export.py   review workbook & download files
samples/                sample inputs (python samples/make_samples.py regenerates them)
tests/                  python -m pytest
```

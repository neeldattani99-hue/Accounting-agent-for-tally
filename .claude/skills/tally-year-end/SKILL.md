---
name: tally-year-end
description: Turn a client's bank statements, loan repayment schedules and broker/Upstox ledgers into Tally XML (ERP 9 / TallyPrime) vouchers for year-end accounting. Use when the user gives bank statements with ledger names, an Upstox or other demat/broker ledger, a P&L statement or a loan schedule and wants Tally import files, or asks to add or change narration-to-ledger mapping rules for a client.
---

# Tally year-end entries

The code in this repository does the work; this skill is the procedure and the rules. Never hand-write
vouchers or XML: run the code, so every client gets the same treatment and the same checks.

## Golden rule: never guess

An entry whose ledger is not certain is **not booked** and is **not parked in Suspense**. It goes to the
**doubtful list** (`*_DOUBTFUL.xlsx` and the *Doubtful entries* sheet of each review workbook) with the reason
and, where a rule hints at one, a *suggested* ledger that is **not used**. The user decides; then either fill
the `Ledger` column in their Excel or add a `sure` rule to the client's `mapping.csv`, and run again.

Certain means one of:
- the user wrote the ledger in the Excel (and no `sure` mapping rule says otherwise), or
- exactly one `sure` mapping rule matches the narration, direction and bank.

Doubtful means: blank ledger with no rule, only `doubtful` rules match, several `sure` rules disagree, the
Excel ledger contradicts a `sure` rule, an Upstox row with no rule (e.g. an EQ sale), or a stock purchase whose
names/amounts can't be read.

When you, Claude, think you know the ledger but the user hasn't confirmed it: add it as a `doubtful` rule
(suggestion only), never as `sure`. Promote a rule to `sure` only when the user has labelled such rows or
confirmed it. Write who/what confirmed it in `notes`.

## Client folder

```
clients/<client-name>/          (git-ignored: client data never goes to GitHub; this repo is public)
  client.json                    settings: FY, ledger names, which input file is which
  mapping.csv                    narration -> ledger rules for this client  (the mapping lives HERE)
  inputs/                        files received (bank .xls/.xlsx/.csv, Upstox ledger, loan schedules)
  output/                        generated: *_vouchers.xml, *_review.xlsx, *_DOUBTFUL.xlsx
```
Start a new client by copying `clients/_template/`. Run:
```bash
python run_client.py clients/<client-name>
```
Exit code 1 = there are doubtful entries.

Because `clients/` is not committed, the container losing it loses the client's mapping: hand the user
their `client.json` and `mapping.csv` after every change, and ask them to send them back next session.

## mapping.csv

Columns: `pattern, match, direction, bank, ledger, voucher_type, status, notes`
- `match`: `contains` (case-insensitive, default), `regex`, `startswith`
- `direction`: `Dr` = money out of the bank, `Cr` = money in, `Any`
- `bank`: blank = all banks; otherwise only for that bank ledger (e.g. savings interest differs per bank)
- `voucher_type`: blank = automatic; `Contra` for own-account transfers
- `status`: `sure` (books the entry) or `doubtful` (only suggests)

Patterns must be specific enough to identify the counter-party, e.g. an account number or IFSC plus name
(`NEFT DR-UTIB0001234-RAHUL SHARMA`), not a generic word like `NEFT`. Generic credits such as
`ACH C-` stay `doubtful` unless the user says otherwise. The loader rejects a malformed file; fix it, don't
work around it.

## Bank statement rules (`tally_agent/bank.py`)
- Withdrawal → **Payment** (Dr ledger, Cr bank). Deposit → **Receipt** (Dr bank, Cr ledger).
- Ledger in `contra_ledgers`, another uploaded bank, or a `voucher_type` of Contra → **Contra**.
- A `Voucher Type` column in the Excel overrides the type for that row.
- Transfer between two uploaded banks: booked once, from the paying bank; the receiving side is skipped.
- The table is found under the bank's header rows; reading stops at the footer (`****` line, STATEMENT SUMMARY).
- The bank ledger name must be exactly as in Tally (ask; don't infer it from the account number).

## Loan schedules (`tally_agent/loans.py`)
Only instalments dated inside the FY. One method per loan, or the EMI is booked twice:
`bank` (recommended: bank rows with the loan ledger are split into principal + interest), `journal`
(Dr Interest / Cr Loan when the full EMI is already in the loan ledger), `payment` (full Payment voucher when
the EMI isn't in any uploaded statement). Unmatched EMIs are listed.

## Upstox ledger rules (`tally_agent/upstox.py`), as specified by the user
All **Journal**, dated by **Trade Date**. Ledgers come from `client.json`.
- **FO / New Margin, Old Margin** → ignored (no P&L effect).
- **FO / Order** → per calendar month, net = Σ Credit − Σ Debit, one JE dated the **month end**:
  profit → Dr RKSV Securities Pvt Ltd (Upstox), Cr F&O Turnover; loss → reverse. Narration:
  `BEING PROFIT/(LOSS) ON FUTURES AND OPTIONS RECORDED FOR THE MONTH OF APRIL 2026`.
- **EQ / Journal voucher** (AMC, pledge charges) → Dr DEMAT Account Charges, Cr Upstox, ledger narration.
- **EQ / Order** with a Debit (purchase) → Dr stock ledger (column *Stock name*) with *Buy Amount*,
  Cr Upstox with the Debit, Dr Brokerage on Purchase of Equity Shares = balancing figure.
  Several stocks in one bill: one name per line in *Stock name*, *Buy Amount* as lines `NAME - 49,757.50`.
- **EQ / Order with a Credit (sale)** and any other Segment/Type → doubtful (no rule given yet).
- A month the ledger doesn't cover to its last day is **incomplete**: its vouchers go to a separate
  `..._PARTIAL_HOLD` file, which the user should not import; redo it when the full ledger arrives.
- Upstox fund transfers come through the bank statement (ledger = broker), not from here.

## Other brokers (`tally_agent/demat.py`, app only)
Generic broker ledger + tradewise P&L: F&O net per day, equity buys at cost per scrip, sales to STCG/LTCG
(> 12 months)/speculative, charges as one total = P&L vs ledger difference, with an equity reconciliation and
broker tie-out. Implausible differences go to Suspense with an error: review them before importing.

## Checks before handing over (do all, report the results)
1. `python -m pytest -q` passes.
2. Bank totals out/in equal the statement's own summary (Debits / Credits, Dr/Cr count). Say so explicitly.
3. Every FO month net re-computed independently from the raw sheet (pandas sum of Order rows) matches.
4. Every XML parses; every voucher balances (the writer refuses unbalanced vouchers).
5. Doubtful list is empty, or every item is shown to the user with its reason. Warnings like
   "filled from mapping line N" are listed so the user sees which ledgers came from rules, not from their Excel.
6. Ledger names used are exactly the client's Tally names (review workbook → *Ledgers* sheet). No masters
   file is produced for client runs: the ledgers are expected to exist; a missing one makes Tally reject the
   voucher, which is safer than creating it under a guessed group.

## Handing over / import
Send the `*_vouchers.xml` + `*_review.xlsx` (+ `*_DOUBTFUL.xlsx`). Import order: backup → masters (if any) →
vouchers. TallyPrime: Alt+O Import → Transactions. ERP 9: Import of Data → Vouchers. Errors are in `tally.imp`.
Re-importing duplicates vouchers: delete/restore first. Details in `IMPORT_STEPS.md`.

## Decisions log
- Charges on F&O are not split; the net bill amount is P&L (user's instruction).
- F&O monthly JE date = month end (Claude's default; the user did not object).
- Client ledgers already exist in Tally → no masters file, no auto-created ledgers.
- Partial months are held back rather than booked and re-done later.

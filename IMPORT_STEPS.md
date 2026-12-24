### Importing into Tally

**Always take a backup of the company first** (TallyPrime: *Alt+Y → Data → Backup*; ERP 9: *Gateway → Alt+F3 → Backup*).

You get up to three files:

| File | What it is |
|---|---|
| `..._ledger_masters.xml` | Ledgers this tool creates (investments per scrip, gains, broker, loan, interest, charges…) plus any from your ledger list |
| `..._vouchers.xml` | All Payment / Receipt / Contra / Journal vouchers |
| `..._review.xlsx` | Exceptions, every voucher line, ledger totals, reconciliations. **Read the Exceptions sheet before importing.** |

**1. Import the masters first**

* **TallyPrime:** *Gateway of Tally → Alt+O (Import) → Masters* → choose `..._ledger_masters.xml`.
  Set **Behaviour of import if master already exists = Ignore Duplicates**.
* **Tally ERP 9:** *Gateway of Tally → Import of Data → Masters* → file path → *Behaviour: Ignore duplicates*.

**2. Then import the vouchers**

* **TallyPrime:** *Gateway of Tally → Alt+O (Import) → Transactions* → choose `..._vouchers.xml`.
* **Tally ERP 9:** *Gateway of Tally → Import of Data → Vouchers* → file path.

**3. Check**

* Tally shows *Imported / Errors*. If there are errors, Tally writes them to `tally.imp` in the Tally folder.
  The usual cause is a **ledger name that doesn't exist in Tally**: names must match exactly. Fix the ledger
  name in your Excel (or add the ledger to your ledger list) and generate again.
* Compare the bank ledger's closing balance in Tally with the bank statement, and the broker ledger with the broker's
  closing balance.
* Clear anything posted to **Suspense A/c**.

**Notes**

* Voucher numbers are left to Tally's automatic numbering.
* Importing the same file twice creates duplicates. If you need to re-import, delete the imported vouchers first
  (or restore the backup).
* The voucher types used are the standard *Payment, Receipt, Contra, Journal*. They exist in every Tally company.

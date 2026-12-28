"""Read messy bank / broker Excel or CSV files.

- Finds the real header row (statements often have logos, addresses and
  account details above the table).
- Maps the columns to standard field names using common header variants.
  The mapping can be overridden by passing `overrides={"field": "Header text"}`.
- Parses Indian-style dates (day first) and amounts ("1,23,456.00 Dr", "(500)").
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import pandas as pd

from .core import ZERO, money


def norm(s) -> str:
    return re.sub(r"[^a-z0-9&]", "", str(s).lower())


# field -> header variants (compared after norm()). Earlier variants win.
BANK_FIELDS = {
    "date": ["date", "txndate", "transactiondate", "valuedate", "postingdate", "trandate", "valuedt", "txndt"],
    "narration": ["narration", "description", "particulars", "transactiondetails", "remarks", "details",
                  "transactionremarks", "transactiondescription"],
    "ref": ["chqrefno", "chequeno", "chqno", "refno", "chequerefno", "referenceno", "chqrefnumber",
            "chequenumber", "utr", "reference"],
    "withdrawal": ["withdrawalamt", "withdrawal", "withdrawals", "debit", "debitamount", "withdrawalamount",
                   "dr", "debitamt", "withdrawalinr", "debitinr", "paidout"],
    "deposit": ["depositamt", "deposit", "deposits", "credit", "creditamount", "depositamount", "cr",
                "creditamt", "depositinr", "creditinr", "paidin"],
    "amount": ["amount", "amountinr", "txnamount", "transactionamount"],
    "drcr": ["drcr", "type", "crdr", "debitcredit", "txntype"],
    "ledger": ["ledger", "ledgername", "tallyledger", "account", "accountledger", "head", "accounthead"],
    "vch_type": ["vouchertype", "vchtype", "voucher"],
}
BANK_REQUIRED = ["date", "ledger"]

LOAN_FIELDS = {
    "date": ["duedate", "emidate", "date", "installmentdate", "instalmentdate", "paymentdate", "month"],
    "emi": ["emi", "emiamount", "installment", "instalment", "installmentamount", "instalmentamount",
            "totalpayment", "payment", "amount"],
    "principal": ["principal", "principalamount", "principalcomponent", "principalpaid", "principalrepaid"],
    "interest": ["interest", "interestamount", "interestcomponent", "interestpaid"],
    "balance": ["closingbalance", "balance", "outstanding", "closingprincipal", "principaloutstanding",
                "balanceprincipal"],
}
LOAN_REQUIRED = ["date", "interest"]

DEMAT_LEDGER_FIELDS = {
    "date": ["postingdate", "date", "transactiondate", "voucherdate", "billdate", "trandate", "entrydate"],
    "particulars": ["particulars", "narration", "description", "remarks", "details", "transactiondetails"],
    "segment": ["segment", "costcenter", "costcentre", "exchange", "exchangesegment", "product"],
    "vch_type": ["vouchertype", "vchtype", "voucher", "type"],
    "debit": ["debit", "debitamount", "dr", "debitamt", "debitinr"],
    "credit": ["credit", "creditamount", "cr", "creditamt", "creditinr"],
    "category": ["category", "tallycategory"],
}
DEMAT_LEDGER_REQUIRED = ["date", "particulars", "debit", "credit"]

PNL_FIELDS = {
    "symbol": ["symbol", "scrip", "scripname", "stock", "security", "securityname", "instrument",
               "tradingsymbol", "company", "companyname", "name", "share"],
    "isin": ["isin"],
    "buy_date": ["buydate", "entrydate", "purchasedate", "dateofpurchase", "acquisitiondate", "buytradedate",
                 "openingdate"],
    "sell_date": ["selldate", "exitdate", "saledate", "dateofsale", "selltradedate", "closingdate"],
    "qty": ["quantity", "qty", "sellqty", "closedqty", "soldqty", "units"],
    "buy_qty": ["buyqty", "buyquantity", "purchaseqty", "purchasequantity"],
    "buy_rate": ["buyrate", "buyprice", "purchaseprice", "purchaserate", "avgbuyprice", "entryprice",
                 "buyavg", "buyavgprice", "costprice", "averagebuyprice"],
    "buy_value": ["buyvalue", "purchasevalue", "buyamount", "purchaseamount", "costofacquisition",
                  "totalbuyvalue", "totalcost", "buycost"],
    "sell_rate": ["sellrate", "sellprice", "saleprice", "salerate", "avgsellprice", "exitprice", "sellavg"],
    "sell_value": ["sellvalue", "salevalue", "sellamount", "saleamount", "fullvalueofconsideration",
                   "totalsellvalue", "saleconsideration"],
    "pnl": ["realizedpnl", "realisedpnl", "pnl", "p&l", "profitloss", "realizedprofit", "realisedprofit",
            "gainloss", "profit"],
}
PNL_REQUIRED = ["symbol", "buy_date"]


class MappingError(ValueError):
    pass


def _match_score(cells, fields) -> int:
    normed = {norm(c) for c in cells if pd.notna(c) and str(c).strip()}
    return sum(1 for variants in fields.values() if any(v in normed for v in variants))


def _load_raw(file, sheet=None) -> pd.DataFrame:
    name = getattr(file, "name", str(file)).lower()
    if name.endswith(".csv"):
        if hasattr(file, "seek"):
            file.seek(0)
        # rows of different lengths are normal (title lines above the table), so read with the csv module
        import csv as _csv
        raw = file.read() if hasattr(file, "read") else open(file, "rb").read()
        text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw
        rows = list(_csv.reader(io.StringIO(text)))
        width = max((len(r) for r in rows), default=0)
        return pd.DataFrame([[c if c != "" else None for c in r] + [None] * (width - len(r)) for r in rows],
                            dtype=object)
    if hasattr(file, "seek"):
        file.seek(0)
    return pd.read_excel(file, sheet_name=sheet if sheet is not None else 0, header=None, dtype=object)


def list_sheets(file) -> list[str]:
    name = getattr(file, "name", str(file)).lower()
    if name.endswith(".csv"):
        return []
    if hasattr(file, "seek"):
        file.seek(0)
    return pd.ExcelFile(file).sheet_names


def read_table(file, fields: dict, required: list[str], sheet=None, overrides: dict | None = None):
    """Return (DataFrame with standard field columns, mapping {field: original header})."""
    raw = _load_raw(file, sheet)
    # find header row among first 40 rows: the row matching the most fields
    best_row, best_score = 0, -1
    for i in range(min(40, len(raw))):
        score = _match_score(raw.iloc[i].tolist(), fields)
        if score > best_score:
            best_row, best_score = i, score
    headers = [str(h).strip() if pd.notna(h) else f"col{j}" for j, h in enumerate(raw.iloc[best_row].tolist())]
    data = raw.iloc[best_row + 1:].reset_index(drop=True)
    data.columns = headers

    mapping: dict[str, str] = {}
    used = set()
    normed_headers = {h: norm(h) for h in headers}
    for field, variants in fields.items():
        for v in variants:  # earlier variants have priority
            hit = next((h for h in headers if normed_headers[h] == v and h not in used), None)
            if hit:
                mapping[field] = hit
                used.add(hit)
                break
    for field, header in (overrides or {}).items():
        if header:
            if header not in headers:
                raise MappingError(f"Column '{header}' not found. Columns are: {headers}")
            mapping[field] = header

    missing = [f for f in required if f not in mapping]
    if missing:
        raise MappingError(
            f"Could not find column(s) for {missing}. Columns found (header row {best_row + 1}): {headers}. "
            "Rename the column in Excel or set the mapping manually."
        )
    out = pd.DataFrame({f: data[h] for f, h in mapping.items()})
    out["_row"] = data.index + best_row + 2  # Excel row number, for error messages
    # drop fully empty rows
    content = [c for c in out.columns if c != "_row"]
    out = out[out[content].apply(lambda r: any(pd.notna(x) and str(x).strip() for x in r), axis=1)]
    return out.reset_index(drop=True), mapping


def to_date(x) -> date | None:
    if x is None or (isinstance(x, float) and pd.isna(x)) or (not isinstance(x, str) and pd.isna(x)):
        return None
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    if isinstance(x, (int, float)) and float(x).is_integer() and 20000 < x < 80000:  # Excel serial date
        return (pd.Timestamp("1899-12-30") + pd.Timedelta(days=int(x))).date()
    s = str(x).strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y",
                "%d.%m.%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d %B %Y", "%b %d, %Y", "%d/%b/%Y", "%b-%Y",
                "%b %Y", "%B %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    try:
        ts = pd.to_datetime(s, dayfirst=True)
        return None if pd.isna(ts) else ts.date()
    except (ValueError, TypeError):
        return None


def to_amount(x) -> Decimal:
    """Parse '1,23,456.50', '(500)', '500 Dr', '-', '' -> Decimal. 'Dr'/'Cr' suffix is ignored for sign
    except parentheses / minus which make it negative."""
    if x is None:
        return ZERO
    if isinstance(x, (int, float)):
        return ZERO if pd.isna(x) else money(x)
    s = str(x).strip().replace(",", "").replace("₹", "").replace("INR", "").replace("Rs.", "").strip()
    if s in {"", "-", "--", "nan", "None", "NA", "N/A"}:
        return ZERO
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"(?i)\s*(dr|cr)\.?$", "", s.strip("()")).strip()
    try:
        val = Decimal(s)
    except InvalidOperation:
        return ZERO
    return money(-val if neg else val)


def to_text(x) -> str:
    if x is None or (not isinstance(x, str) and pd.isna(x)):
        return ""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x).strip()


MASTER_FIELDS = {
    "ledger": ["ledger", "ledgername", "name", "account", "accountname"],
    "group": ["group", "parent", "undergroup", "under", "parentgroup", "groupname"],
}


def read_masters(file, sheet=None) -> dict[str, str]:
    """Optional list of your own ledgers with their Tally group (two columns: Ledger, Group)."""
    df, _ = read_table(file, MASTER_FIELDS, ["ledger", "group"], sheet)
    out = {}
    for _, r in df.iterrows():
        l, g = to_text(r["ledger"]), to_text(r["group"])
        if l and g:
            out[l] = g
    return out


def detect(file, fields: dict, sheet=None):
    """For the UI: return (headers, auto mapping) without enforcing required fields."""
    try:
        _, mapping = read_table(file, fields, [], sheet)
    except MappingError:
        mapping = {}
    raw = _load_raw(file, sheet)
    best_row, best_score = 0, -1
    for i in range(min(40, len(raw))):
        score = _match_score(raw.iloc[i].tolist(), fields)
        if score > best_score:
            best_row, best_score = i, score
    headers = [str(h).strip() if pd.notna(h) else f"col{j}" for j, h in enumerate(raw.iloc[best_row].tolist())]
    return headers, mapping

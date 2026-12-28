"""Build the files you download: Tally XML (masters + vouchers) and an Excel review workbook."""
from __future__ import annotations

import io
from collections import Counter

import pandas as pd
from openpyxl.styles import Font

from .core import Result
from .tally_xml import masters_xml, vouchers_xml


def vouchers_frame(res: Result) -> pd.DataFrame:
    rows = []
    for i, v in enumerate(sorted(res.vouchers, key=lambda v: v.date), 1):
        for e in sorted(v.entries, key=lambda e: not e.is_debit):
            rows.append({"#": i, "Date": v.date, "Voucher type": v.vch_type, "Ledger": e.ledger,
                         "Debit": float(e.dr) or None, "Credit": float(e.cr) or None,
                         "Narration": v.narration, "Source": v.source})
    return pd.DataFrame(rows, columns=["#", "Date", "Voucher type", "Ledger", "Debit", "Credit", "Narration",
                                       "Source"])


def issues_frame(res: Result) -> pd.DataFrame:
    return pd.DataFrame([{"Level": i.level, "Source": i.source, "Date": i.date,
                          "Amount": float(i.amount) if i.amount is not None else None, "Message": i.message}
                         for i in sorted(res.issues, key=lambda i: (i.level != "ERROR", i.source))],
                        columns=["Level", "Source", "Date", "Amount", "Message"])


DOUBTFUL_COLS = ["Source", "Date", "Narration", "Amount", "Dr/Cr", "Why doubtful", "Suggested ledger (NOT used)",
                 "Ledger (fill in)"]


def doubtful_frame(res: Result) -> pd.DataFrame:
    return pd.DataFrame(res.doubtful, columns=DOUBTFUL_COLS)


def summary_frame(res: Result) -> pd.DataFrame:
    by_type = Counter(v.vch_type for v in res.vouchers)
    rows = [{"Item": f"{t} vouchers", "Value": n} for t, n in sorted(by_type.items())]
    rows += [
        {"Item": "Total vouchers", "Value": len(res.vouchers)},
        {"Item": "DOUBTFUL entries (not booked - decide the ledger)", "Value": len(res.doubtful)},
        {"Item": "Doubtful amount (total)", "Value": sum(abs(x["Amount"] or 0) for x in res.doubtful)},
        {"Item": "Errors (please fix / review Suspense)", "Value": sum(i.level == "ERROR" for i in res.issues)},
        {"Item": "Warnings (posted, please review)", "Value": sum(i.level == "WARNING" for i in res.issues)},
        {"Item": "Ledgers used", "Value": len(res.ledgers_used())},
    ]
    return pd.DataFrame(rows)


def ledgers_frame(res: Result) -> pd.DataFrame:
    totals = {}
    for v in res.vouchers:
        for e in v.entries:
            t = totals.setdefault(e.ledger, [0.0, 0.0])
            t[0] += float(e.dr)
            t[1] += float(e.cr)
    return pd.DataFrame([{"Ledger": l, "Group (in masters file)": res.masters.get(l, "- must already exist in Tally -"),
                          "Total debit": totals[l][0], "Total credit": totals[l][1]}
                         for l in res.ledgers_used()])


def review_workbook(res: Result) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        sheets = {"Summary": summary_frame(res), "Doubtful entries": doubtful_frame(res),
                  "Exceptions": issues_frame(res), "Vouchers": vouchers_frame(res), "Ledgers": ledgers_frame(res)}
        for name, data in res.reports.items():
            sheets[name[:31]] = pd.DataFrame(data) if isinstance(data, list) else data
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            for col in ws.columns:
                width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 70)
            ws.freeze_panes = "A2"
            for c in ws[1]:
                c.font = Font(bold=True)
    return buf.getvalue()


def build_outputs(res: Result, prefix: str, company: str | None = None) -> dict[str, bytes]:
    files = {f"{prefix}_review.xlsx": review_workbook(res)}
    if res.vouchers:
        files[f"{prefix}_vouchers.xml"] = vouchers_xml(res.vouchers, company).encode("utf-8")
    used = set(res.ledgers_used())
    masters = {k: v for k, v in res.masters.items() if k in used}
    if masters:
        files[f"{prefix}_ledger_masters.xml"] = masters_xml(masters, company).encode("utf-8")
    return files

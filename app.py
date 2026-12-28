"""Year-end Tally automation - web app.  Run with:  streamlit run app.py"""
from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import streamlit as st

from tally_agent import (DematConfig, Result, build_outputs, process_bank, process_demat, read_schedule,
                         schedule_vouchers, unused_emi_warnings)
from tally_agent.export import doubtful_frame, issues_frame, summary_frame, vouchers_frame
from tally_agent.mapping import load_mapping
from tally_agent.upstox import UPSTOX_FIELDS, UpstoxConfig, process_upstox
from tally_agent.reader import (BANK_FIELDS, DEMAT_LEDGER_FIELDS, LOAN_FIELDS, PNL_FIELDS, detect, list_sheets,
                                read_masters)

st.set_page_config(page_title="Tally year-end automation", page_icon="📒", layout="wide")
st.title("📒 Tally year-end automation")
st.caption("Bank statements · Loan schedules · Demat / broker ledger  →  Tally XML (ERP 9 & TallyPrime)")

FIELD_LABELS = {
    "date": "Date", "narration": "Narration", "ref": "Cheque / Ref no", "withdrawal": "Withdrawal (Dr)",
    "deposit": "Deposit (Cr)", "amount": "Amount (single column)", "drcr": "Dr/Cr flag", "ledger": "Ledger",
    "vch_type": "Voucher type", "emi": "EMI", "principal": "Principal", "interest": "Interest",
    "balance": "Balance", "particulars": "Particulars", "segment": "Segment / cost centre", "debit": "Debit",
    "credit": "Credit", "category": "Category (override)", "symbol": "Scrip / Symbol", "isin": "ISIN",
    "buy_date": "Buy date", "sell_date": "Sell date", "qty": "Quantity", "buy_qty": "Buy qty",
    "buy_rate": "Buy price", "buy_value": "Buy value", "sell_rate": "Sell price", "sell_value": "Sell value",
    "pnl": "Realised P&L",
}


def sheet_picker(file, key, label="Sheet", multi=False, default_all=False):
    sheets = list_sheets(file)
    if not sheets:
        return None
    if multi:
        return st.multiselect(label, sheets, default=sheets if default_all else sheets[:1], key=key)
    return st.selectbox(label, sheets, key=key) if len(sheets) > 1 else sheets[0]


def mapping_editor(file, fields, key, sheet=None):
    """Show detected columns; let the user correct them. Returns overrides dict."""
    if isinstance(sheet, list):
        sheet = sheet[0] if sheet else None
    try:
        headers, auto = detect(file, fields, sheet)
    except Exception as e:  # unreadable file
        st.error(f"Could not read file: {e}")
        return {}
    found = ", ".join(f"{FIELD_LABELS.get(f, f)} ← '{h}'" for f, h in auto.items())
    st.caption(f"Detected columns: {found or 'none'}")
    overrides = {}
    with st.expander("Fix column mapping (only if something above is wrong)"):
        cols = st.columns(3)
        for i, f in enumerate(fields):
            opts = ["(auto)", "(none)"] + headers
            choice = cols[i % 3].selectbox(FIELD_LABELS.get(f, f), opts, key=f"{key}_{f}")
            if choice == "(none)":
                overrides[f] = None
            elif choice != "(auto)":
                overrides[f] = choice
    return {k: v for k, v in overrides.items() if v}


# ------------------------------------------------------------------ sidebar settings
with st.sidebar:
    st.header("Settings")
    company = st.text_input("Tally company name (optional)",
                            help="If filled, Tally imports into this company. Leave blank to import into the "
                                 "company currently open.")
    fy = st.selectbox("Financial year", [f"{y}-{str(y + 1)[2:]}" for y in range(2019, 2031)], index=6)
    fy_start = date(int(fy[:4]), 4, 1)
    fy_end = date(int(fy[:4]) + 1, 3, 31)
    st.caption(f"{fy_start:%d %b %Y} to {fy_end:%d %b %Y}")
    suspense = st.text_input("Suspense ledger", "Suspense A/c")
    st.divider()
    st.subheader("Your ledger list (optional)")
    st.caption("Excel with two columns: **Ledger**, **Group**. These ledgers are added to the masters file so "
               "the import does not fail on a missing ledger.")
    masters_file = st.file_uploader("Ledger list", type=["xlsx", "xls", "csv"], key="masters")
    st.subheader("Narration → ledger mapping (optional)")
    st.caption("The client's mapping.csv. Rows with a blank ledger are filled only by a 'sure' rule; anything "
               "uncertain is NOT booked and goes to the Doubtful list.")
    map_file = st.file_uploader("mapping.csv", type=["csv"], key="mapcsv")

tab_bank, tab_loan, tab_demat, tab_help = st.tabs(
    ["1 · Bank statements", "2 · Loan schedules", "3 · Demat / broker", "How to import into Tally"])

# ------------------------------------------------------------------ loans (read first: bank tab uses them)
with tab_loan:
    st.markdown(
        "Upload each loan's **repayment schedule** (Date, EMI, Principal, Interest). Only instalments dated inside "
        "the financial year are used. Choose **one** way of booking per loan, or the EMI gets booked twice.")
    loan_files = st.file_uploader("Repayment schedules", type=["xlsx", "xls", "csv"], accept_multiple_files=True,
                                  key="loans")
    loan_specs = []
    for i, f in enumerate(loan_files or []):
        with st.container(border=True):
            st.markdown(f"**{f.name}**")
            c1, c2, c3 = st.columns(3)
            stem = Path(f.name).stem.replace("_", " ")
            loan_ledger = c1.text_input("Loan ledger (as in Tally)", stem.title(), key=f"ll{i}")
            int_ledger = c2.text_input("Interest ledger", f"Interest on {loan_ledger}", key=f"il{i}")
            group = c3.selectbox("Loan group", ["Secured Loans", "Unsecured Loans", "Loans (Liability)"],
                                 key=f"lg{i}")
            mode = st.radio(
                "How should it be booked?",
                ["bank", "journal", "payment"], key=f"lm{i}", horizontal=False,
                format_func={
                    "bank": "Split the EMI rows in my bank statement (bank row ledger = loan ledger)  ← recommended",
                    "journal": "My bank import already posts the full EMI to the loan ledger → add interest journals "
                               "(Dr Interest, Cr Loan)",
                    "payment": "EMIs are not in any bank statement I upload → create full Payment vouchers",
                }.get)
            pay_bank = st.text_input("Paid from bank ledger", key=f"lb{i}") if mode == "payment" else None
            sheet = sheet_picker(f, f"ls{i}")
            ov = mapping_editor(f, LOAN_FIELDS, f"lmap{i}", sheet)
            loan_specs.append(dict(file=f, loan_ledger=loan_ledger, int_ledger=int_ledger, group=group, mode=mode,
                                   bank=pay_bank, sheet=sheet, overrides=ov))

# ------------------------------------------------------------------ bank
with tab_bank:
    st.markdown(
        "Upload your bank statements in Excel/CSV **with a `Ledger` column filled in** for every row. "
        "Withdrawals become **Payment**, deposits **Receipt**, and transfers to the ledgers listed as bank/cash "
        "become **Contra**. Add a `Voucher Type` column if you want to force a type for a row.")
    bank_files = st.file_uploader("Bank statements", type=["xlsx", "xls", "csv"], accept_multiple_files=True,
                                  key="banks")
    contra_text = st.text_input("Your other bank & cash ledgers (comma separated) → booked as Contra",
                                "Cash")
    bank_specs = []
    for i, f in enumerate(bank_files or []):
        with st.container(border=True):
            st.markdown(f"**{f.name}**")
            c1, c2 = st.columns(2)
            bl = c1.text_input("Bank ledger name (as in Tally)", key=f"bl{i}", placeholder="e.g. HDFC Bank A/c")
            with c2:
                sheet = sheet_picker(f, f"bs{i}")
            ov = mapping_editor(f, BANK_FIELDS, f"bmap{i}", sheet)
            bank_specs.append(dict(file=f, ledger=bl, sheet=sheet, overrides=ov))

# ------------------------------------------------------------------ demat
with tab_demat:
    st.markdown(
        "Upload the **broker ledger** (all segments) and the **P&L statement** (tradewise, with buy date / qty / "
        "value; include open positions so this year's purchases that are still held are captured). "
        "Charges (brokerage, STT, exchange, GST, stamp, SEBI) are **not split**: they are booked as one total, "
        "worked out as the difference between the P&L trades and the ledger.")
    c1, c2 = st.columns(2)
    led_file = c1.file_uploader("Broker / demat ledger", type=["xlsx", "xls", "csv"], key="dl")
    pnl_file = c2.file_uploader("P&L statement (tradewise)", type=["xlsx", "xls", "csv"], key="pnl")
    led_sheet = pnl_sheets = None
    led_ov = pnl_ov = {}
    if led_file:
        with c1:
            led_sheet = sheet_picker(led_file, "dls")
            led_ov = mapping_editor(led_file, DEMAT_LEDGER_FIELDS, "dmap", led_sheet)
    if pnl_file:
        with c2:
            pnl_sheets = sheet_picker(pnl_file, "pls", "Sheets with equity trades (realised + open positions)",
                                      multi=True, default_all=False)
            pnl_ov = mapping_editor(pnl_file, PNL_FIELDS, "pmap", pnl_sheets)

    with st.expander("Ledger names & treatment", expanded=bool(led_file)):
        d = DematConfig()
        c1, c2, c3 = st.columns(3)
        broker = c1.text_input("Broker ledger", d.broker_ledger)
        broker_group = c1.selectbox("Broker ledger group", ["Sundry Debtors", "Current Assets", "Loans & Advances (Asset)"])
        inv_mode = c2.radio("Investment ledgers", ["One ledger per scrip", "One ledger for all shares"])
        inv_prefix = c2.text_input("Per-scrip ledger prefix", d.investment_prefix) if inv_mode.startswith("One ledger per") else ""
        one_inv = c2.text_input("Single investment ledger", "Investment in Shares") if not inv_mode.startswith("One ledger per") else ""
        charges_mode = c3.radio("Charges", ["single", "absorb"], format_func={
            "single": "One total in a charges ledger", "absorb": "Add to cost (buys) / reduce gain (sells)"}.get)
        charges_ledger = c3.text_input("Charges ledger", d.charges_ledger)
        c1, c2, c3 = st.columns(3)
        stcg = c1.text_input("STCG ledger", d.stcg_ledger)
        ltcg = c1.text_input("LTCG ledger", d.ltcg_ledger)
        spec = c2.text_input("Intraday (speculative) ledger", d.speculative_ledger)
        fno = c2.text_input("F&O P&L ledger", d.fno_ledger)
        demat_ch = c3.text_input("DP / AMC charges ledger", d.demat_charges_ledger)
        lag = c3.number_input("Ledger may post up to N days after trade date", 0, 10, d.posting_lag_days)
        c1, c2 = st.columns(2)
        fno_gross = c1.number_input("F&O gross P&L from broker's F&O statement (optional, for cross-check)",
                                    value=None, step=1.0, format="%.2f")
        transfer_bank = c2.text_input(
            "Book fund transfers here against bank ledger (leave blank if they are in your bank statement)", "")

    st.divider()
    st.subheader("Upstox ledger (your rules)")
    st.markdown(
        "Upload the Upstox ledger with **Stock name** and **Buy Amount** columns filled in for EQ purchases. "
        "FO *Order* rows are netted per month (margins ignored); EQ *Journal voucher* rows go to demat charges; "
        "EQ *Order* rows become stock purchases with brokerage as the balancing figure. Journals are dated by "
        "Trade Date (F&O on the month end).")
    up_file = st.file_uploader("Upstox ledger", type=["xlsx", "xls", "csv"], key="upx")
    if up_file:
        up_sheet = sheet_picker(up_file, "upxs")
        up_ov = mapping_editor(up_file, UPSTOX_FIELDS, "upxmap", up_sheet)
        u = UpstoxConfig()
        c1, c2 = st.columns(2)
        up_cfg = UpstoxConfig(
            broker_ledger=c1.text_input("Upstox ledger", u.broker_ledger),
            fno_ledger=c1.text_input("F&O ledger", u.fno_ledger, key="upxfno"),
            demat_charges_ledger=c2.text_input("Demat charges ledger", u.demat_charges_ledger),
            brokerage_ledger=c2.text_input("Brokerage ledger", u.brokerage_ledger),
            suspense_ledger=suspense)

# ------------------------------------------------------------------ help
with tab_help:
    st.markdown(Path(__file__).with_name("IMPORT_STEPS.md").read_text(encoding="utf-8"))

# ------------------------------------------------------------------ generate
st.divider()
if st.button("⚙️ Generate Tally files", type="primary", use_container_width=True):
    res = Result()
    try:
        if masters_file:
            for l, g in read_masters(masters_file).items():
                res.masters[l] = g

        schedules_for_bank = []
        for s in loan_specs:
            sched = read_schedule(s["file"], s["loan_ledger"], s["int_ledger"], fy_start, fy_end, res, s["sheet"],
                                  s["overrides"], loan_group=s["group"])
            if s["mode"] == "bank":
                schedules_for_bank.append(sched)
            else:
                res.extend(schedule_vouchers(sched, s["mode"], s["bank"]))

        rules = load_mapping(map_file) if map_file else []
        contra = [c.strip() for c in contra_text.split(",")]
        all_banks = [b["ledger"] for b in bank_specs]
        for b in bank_specs:
            if not b["ledger"]:
                st.error(f"Enter the bank ledger name for {b['file'].name}")
                st.stop()
            res.extend(process_bank(b["file"], b["ledger"], fy_start, fy_end, contra_ledgers=contra,
                                    loans=schedules_for_bank, suspense_ledger=suspense, sheet=b["sheet"],
                                    overrides=b["overrides"], uploaded_banks=all_banks, rules=rules))
        if schedules_for_bank:
            if bank_specs:
                res.extend(unused_emi_warnings(schedules_for_bank))
            else:
                st.warning("Loan schedules are set to 'split bank EMIs' but no bank statement was uploaded.")

        if led_file:
            cfg = DematConfig(
                broker_ledger=broker, broker_group=broker_group, investment_prefix=inv_prefix,
                one_investment_ledger=one_inv, stcg_ledger=stcg, ltcg_ledger=ltcg, speculative_ledger=spec,
                fno_ledger=fno, charges_ledger=charges_ledger, demat_charges_ledger=demat_ch,
                suspense_ledger=suspense, charges_treatment=charges_mode, posting_lag_days=int(lag),
                transfer_bank_ledger=transfer_bank.strip(),
                fno_gross_pnl=Decimal(str(fno_gross)) if fno_gross is not None else None)
            res.extend(process_demat(led_file, pnl_file, fy_start, fy_end, cfg, ledger_sheet=led_sheet,
                                     pnl_sheet=pnl_sheets or None, ledger_overrides=led_ov,
                                     pnl_overrides=pnl_ov))
        elif pnl_file:
            st.warning("A P&L statement needs the broker ledger too - demat part skipped.")
        if up_file:
            res.extend(process_upstox(up_file, fy_start, fy_end, up_cfg, up_sheet, up_ov))
    except Exception as e:
        st.error(f"❌ {e}")
        st.stop()

    if not res.vouchers and not res.doubtful:
        st.info("Nothing to generate yet - upload at least one file.")
        st.stop()

    files = build_outputs(res, f"Tally_FY{fy}", company.strip() or None)
    st.session_state["files"] = files
    st.session_state["res"] = res

if "files" in st.session_state:
    res, files = st.session_state["res"], st.session_state["files"]
    n_err = sum(i.level == "ERROR" for i in res.issues)
    n_warn = len(res.issues) - n_err
    c1, c2, c3 = st.columns(3)
    c1.metric("Vouchers", len(res.vouchers))
    c2.metric("Errors", n_err)
    c3.metric("Warnings", n_warn)
    if n_err:
        st.error("Some entries went to Suspense or were not booked. See **Exceptions** below and in the review "
                 "workbook. Fix the input and generate again, or correct them in Tally after import.")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in files.items():
            z.writestr(n, b)
    st.download_button("⬇️ Download everything (zip)", zbuf.getvalue(), f"Tally_FY{fy}.zip", type="primary")
    cols = st.columns(len(files))
    for col, (n, b) in zip(cols, files.items()):
        col.download_button(n, b, n)

    if res.doubtful:
        st.warning(f"{len(res.doubtful)} doubtful entr{'y' if len(res.doubtful) == 1 else 'ies'} NOT booked - "
                   "see the Doubtful tab. Fill the ledger in your Excel or add a rule to mapping.csv and generate again.")
    t0, t1, t2, t3, t4 = st.tabs(["Doubtful", "Exceptions", "Vouchers", "Summary", "Reconciliations"])
    t0.dataframe(doubtful_frame(res), use_container_width=True, hide_index=True)
    t1.dataframe(issues_frame(res), use_container_width=True, hide_index=True)
    t2.dataframe(vouchers_frame(res), use_container_width=True, hide_index=True)
    t3.dataframe(summary_frame(res), use_container_width=True, hide_index=True)
    with t4:
        for name, data in res.reports.items():
            st.markdown(f"**{name}**")
            st.dataframe(pd.DataFrame(data), use_container_width=True, hide_index=True)

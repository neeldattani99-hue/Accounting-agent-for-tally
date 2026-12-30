"""Run one client's year-end files from a client folder.

    python run_client.py clients/<client-folder>
    python run_client.py clients/<client-folder> --test-rules

--test-rules runs WITHOUT decisions.xlsx (as if no answers had been given), writes nothing to output/,
and reports how many entries would be doubtful and whether, for every row answered in decisions.xlsx,
the mapping rules give the same ledger the user chose.

The folder holds:
    client.json      settings (ledger names, FY, which files) - see clients/_template/client.json
    mapping.csv      narration -> ledger rules for the bank statements (see tally_agent/mapping.py)
    inputs/          the bank statements, loan schedules, broker ledgers you received
and the Tally files are written to <folder>/output/.

Nothing is guessed: rows whose ledger is not certain are left out of the XML and listed in
*_DOUBTFUL.xlsx. Fill in the 'Ledger (fill in)' column (or add a rule to mapping.csv) and run again.
"""
from __future__ import annotations

import glob
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from tally_agent import Result, build_outputs, process_bank, read_schedule, schedule_vouchers, unused_emi_warnings
from tally_agent.export import doubtful_frame
from tally_agent.mapping import load_mapping
from tally_agent.upstox import UpstoxConfig, month_end, process_upstox


def one_file(folder: Path, pattern: str) -> Path:
    hits = sorted(glob.glob(str(folder / pattern)))
    if len(hits) != 1:
        raise SystemExit(f"'{pattern}' should match exactly one file in {folder}, found {len(hits)}: {hits}")
    return Path(hits[0])


def load_decisions(path: Path) -> dict:
    """The user's filled-in doubtful list: Source -> ledger. Applies to that exact row/group only."""
    if not path.exists():
        return {}
    df = pd.read_excel(path, dtype=object)
    out = {}
    for _, r in df.iterrows():
        led = str(r.get("Ledger (fill in)") or "").strip()
        if led and led.lower() != "nan":
            out[str(r["Source"]).strip()] = led
    return out


def transfer_check(up_res: Result, bank_vouchers, broker: str, have_bank: bool) -> list[dict]:
    """Each Upstox pay-in/pay-out must appear in the bank booked against the broker ledger (same amount,
    within 3 days), and vice versa."""
    bank = []
    for v in bank_vouchers:
        for e in v.entries:
            if e.ledger.lower() == broker.lower():
                # bank paid broker -> broker debited (pay-in); broker paid bank -> broker credited (pay-out)
                bank.append({"date": v.date, "amount": e.amount, "payin": e.is_debit, "used": False})
    rows = []
    for t in up_res.reports.get("Upstox fund transfers", []):
        payin = t["From bank (Credit)"] > 0
        amt = t["From bank (Credit)"] or t["To bank (Debit)"]
        hit = next((b for b in bank if not b["used"] and b["payin"] == payin and abs(float(b["amount"]) - amt) < 0.01
                    and abs((b["date"] - t["Date"]).days) <= 3), None)
        if hit:
            hit["used"] = True
        status = "OK" if hit else ("NOT IN BANK STATEMENT" if have_bank else "no bank statement given")
        if not hit and have_bank:
            up_res.warn("Upstox vs bank", f"Upstox {'pay-in' if payin else 'pay-out'} of {amt} on "
                        f"{t['Date']:%d-%m-%Y} not found in the bank statement(s) against '{broker}'.", t["Date"], amt)
        rows.append({"Upstox date": t["Date"], "Pay-in / Pay-out": "Pay-in" if payin else "Pay-out", "Amount": amt,
                     "Bank date": hit["date"] if hit else None, "Status": status})
    for b in bank:
        if not b["used"]:
            up_res.warn("Upstox vs bank", f"Bank entry of {b['amount']} on {b['date']:%d-%m-%Y} against '{broker}' has "
                        "no matching transfer in the Upstox ledger.", b["date"], b["amount"])
            rows.append({"Upstox date": None, "Pay-in / Pay-out": "Pay-in" if b["payin"] else "Pay-out",
                         "Amount": float(b["amount"]), "Bank date": b["date"], "Status": "NOT IN UPSTOX LEDGER"})
    return rows


def report_rule_test(parts, answers: dict) -> int:
    booked = {}  # source -> set of ledgers in its voucher
    for _, res in parts:
        for v in res.vouchers:
            booked.setdefault(v.source, set()).update(e.ledger for e in v.entries)
    doubtful = [x for _, res in parts for x in res.doubtful]
    same = wrong = still = 0
    for src, led in answers.items():
        if src in booked:
            if led in booked[src]:
                same += 1
            else:
                wrong += 1
                print(f"  !! RULE DISAGREES: {src}: you chose '{led}', rules gave {sorted(booked[src])}")
        else:
            still += 1
    print(f"Rule test (decisions.xlsx ignored): {len(doubtful)} doubtful in total")
    for label, res in parts:
        print(f"  {label:45s} doubtful {len(res.doubtful):3d}")
    print(f"  Of {len(answers)} answered entries: {same} now booked by rules to the SAME ledger, "
          f"{still} still doubtful, {wrong} booked to a DIFFERENT ledger")
    return 1 if wrong else 0


def main(folder: str, test_rules: bool = False) -> int:
    folder = Path(folder)
    cfg = json.loads((folder / "client.json").read_text(encoding="utf-8"))
    y = int(cfg["fy"][:4])
    fs, fe = date(y, 4, 1), date(y + 1, 3, 31)
    tag = f"{cfg['client'].replace(' ', '_')}_FY{cfg['fy']}"
    out = folder / "output"
    out.mkdir(exist_ok=True)
    company = cfg.get("company") or None
    rules = load_mapping(folder / cfg.get("mapping", "mapping.csv")) if (folder / cfg.get("mapping", "mapping.csv")).exists() else []
    parts: list[tuple[str, Result]] = []
    answers = load_decisions(folder / cfg.get("decisions", "decisions.xlsx"))
    decisions = {} if test_rules else answers

    # loans first: the bank statements need them to split EMIs
    loan_holder, bank_scheds = Result(), []
    for ln in cfg.get("loans", []):
        s = read_schedule(one_file(folder, ln["file"]), ln["loan_ledger"], ln["interest_ledger"], fs, fe, loan_holder)
        if ln.get("mode", "bank") == "bank":
            bank_scheds.append(s)
        else:
            parts.append((f"Loan_{ln['loan_ledger']}", schedule_vouchers(s, ln["mode"], ln.get("bank_ledger"))))

    banks = cfg.get("banks", [])
    for b in banks:
        res = process_bank(one_file(folder, b["file"]), b["ledger"], fs, fe, contra_ledgers=cfg.get("contra_ledgers", []),
                           loans=bank_scheds, rules=rules, uploaded_banks=[x["ledger"] for x in banks],
                           decisions=decisions)
        res.masters.clear()  # ledgers already exist in Tally; never auto-create with a guessed group
        parts.append((f"{b.get('label', b['ledger'])}", res))
    if bank_scheds:
        parts.append(("Loan_EMI_check", unused_emi_warnings(bank_scheds)))

    up = cfg.get("upstox")
    if up:
        fields = {k: v for k, v in up.items() if k in UpstoxConfig.__dataclass_fields__}
        fields["type_rules"] = tuple(fields.get("type_rules", ()))
        ucfg = UpstoxConfig(**fields)
        pnl = one_file(folder, up["pnl_file"]) if up.get("pnl_file") else None
        res = process_upstox(one_file(folder, up["file"]), fs, fe, ucfg, pnl_file=pnl, decisions=decisions)
        bank_vouchers = [v for label, r in parts for v in r.vouchers]
        res.reports["Upstox vs bank transfers"] = transfer_check(res, bank_vouchers, ucfg.broker_ledger, bool(banks))
        res.masters.clear()
        last = res.last_date
        # a month is complete only if the ledger reaches its last day; otherwise keep it in a separate file
        cutoff = last if last and last == month_end(last) else (last.replace(day=1) - timedelta(days=1) if last else fe)
        full, partial = Result(), Result()
        for v in res.vouchers:
            (full if v.date <= cutoff else partial).vouchers.append(v)
        full.issues = [i for i in res.issues if not i.date or i.date <= cutoff]
        partial.issues = [i for i in res.issues if i.date and i.date > cutoff]
        full.doubtful = [x for x in res.doubtful if x["Date"] <= cutoff]
        partial.doubtful = [x for x in res.doubtful if x["Date"] > cutoff]
        full.reports = res.reports
        parts.append((f"Upstox_to_{cutoff:%d%b%y}", full))
        if partial.vouchers or partial.doubtful:
            parts.append((f"Upstox_{cutoff + timedelta(days=1):%d%b%y}_onwards_PARTIAL_HOLD", partial))

    if test_rules:
        return report_rule_test(parts, answers)

    all_doubtful = []
    print(f"Client: {cfg['client']}  FY {cfg['fy']}  ->  {out}")
    for label, res in parts:
        name = f"{tag}_{label}".replace(" ", "_").replace("/", "-")
        for fn, data in build_outputs(res, name, company).items():
            (out / fn).write_bytes(data)
        all_doubtful += res.doubtful
        errs = sum(i.level == "ERROR" for i in res.issues)
        print(f"  {label:45s} vouchers {len(res.vouchers):4d}   doubtful {len(res.doubtful):3d}   errors {errs:3d}   "
              f"warnings {len(res.issues) - errs:3d}")
    dpath = out / f"{tag}_DOUBTFUL.xlsx"
    if all_doubtful:
        merged = Result()
        merged.doubtful = all_doubtful
        doubtful_frame(merged).to_excel(dpath, index=False)
        print(f"  !! {len(all_doubtful)} doubtful entr{'y' if len(all_doubtful) == 1 else 'ies'} NOT booked -> {dpath.name}")
    elif dpath.exists():
        dpath.unlink()
    return 1 if all_doubtful else 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        raise SystemExit(__doc__)
    pd.set_option("display.width", 200)
    sys.exit(main(args[0], test_rules="--test-rules" in sys.argv))

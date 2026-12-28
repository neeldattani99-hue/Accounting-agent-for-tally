"""Run one client's year-end files from a client folder.

    python run_client.py clients/<client-folder>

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


def main(folder: str) -> int:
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
                           loans=bank_scheds, rules=rules, uploaded_banks=[x["ledger"] for x in banks])
        res.masters.clear()  # ledgers already exist in Tally; never auto-create with a guessed group
        parts.append((f"{b.get('label', b['ledger'])}", res))
    if bank_scheds:
        parts.append(("Loan_EMI_check", unused_emi_warnings(bank_scheds)))

    up = cfg.get("upstox")
    if up:
        ucfg = UpstoxConfig(**{k: v for k, v in up.items() if k in UpstoxConfig.__dataclass_fields__})
        res = process_upstox(one_file(folder, up["file"]), fs, fe, ucfg)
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
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    pd.set_option("display.width", 200)
    sys.exit(main(sys.argv[1]))

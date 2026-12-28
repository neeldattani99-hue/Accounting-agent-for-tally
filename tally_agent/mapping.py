"""Narration -> ledger mapping, kept in a separate CSV file per client.

CSV columns (header names are case-insensitive):
  pattern       text to look for in the bank narration
  match         contains (default, case-insensitive) | regex | startswith
  direction     Dr (money out) | Cr (money in) | Any (default)
  bank          optional: only for this bank ledger (blank = every bank)
  ledger        Tally ledger name, exactly as in Tally
  voucher_type  optional: Payment / Receipt / Contra / Journal (blank = automatic)
  status        sure | doubtful   (doubtful rules only SUGGEST a ledger; the entry is not booked)
  notes         free text, e.g. why / who confirmed

Decision for one bank row (never guesses):
  ledger filled in Excel:
     a 'sure' rule matches and points to a DIFFERENT ledger  -> DOUBTFUL (conflict)
     otherwise                                                -> use the Excel ledger
  ledger blank in Excel:
     'sure' rules match and all point to ONE ledger           -> use it
     'sure' rules match but point to different ledgers        -> DOUBTFUL (ambiguous)
     only 'doubtful' rules match                              -> DOUBTFUL (with suggestion)
     nothing matches                                          -> DOUBTFUL (no rule)
DOUBTFUL rows are not put in the Tally file; they are listed for you to decide.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

COLUMNS = ["pattern", "match", "direction", "bank", "ledger", "voucher_type", "status", "notes"]


@dataclass
class Rule:
    pattern: str
    match: str = "contains"
    direction: str = "any"
    bank: str = ""
    ledger: str = ""
    voucher_type: str = ""
    status: str = "sure"
    notes: str = ""
    line: int = 0

    def hits(self, narration: str, money_out: bool, bank_ledger: str) -> bool:
        if self.bank and self.bank.strip().lower() != bank_ledger.strip().lower():
            return False
        if self.direction == "dr" and not money_out or self.direction == "cr" and money_out:
            return False
        text = narration or ""
        if self.match == "regex":
            return re.search(self.pattern, text, re.I) is not None
        if self.match == "startswith":
            return text.strip().lower().startswith(self.pattern.strip().lower())
        return self.pattern.strip().lower() in text.lower()


@dataclass
class Decision:
    ledger: str | None  # None = doubtful, do not book
    voucher_type: str = ""
    reason: str = ""
    suggestion: str = ""
    source: str = ""  # "excel" or "mapping"


def load_mapping(path_or_file) -> list[Rule]:
    if hasattr(path_or_file, "read"):
        raw = path_or_file.read()
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
    else:
        text = Path(path_or_file).read_text(encoding="utf-8-sig")
    rules, problems = [], []
    rows = list(csv.DictReader(io.StringIO(text)))
    for i, row in enumerate(rows, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        if not row.get("pattern") or row.get("pattern", "").startswith("#"):
            continue
        r = Rule(pattern=row["pattern"], match=(row.get("match") or "contains").lower(),
                 direction=(row.get("direction") or "any").lower(), bank=row.get("bank", ""),
                 ledger=row.get("ledger", ""), voucher_type=row.get("voucher_type", ""),
                 status=(row.get("status") or "sure").lower(), notes=row.get("notes", ""), line=i)
        if r.match not in ("contains", "regex", "startswith"):
            problems.append(f"line {i}: match must be contains/regex/startswith")
        if r.direction not in ("dr", "cr", "any"):
            problems.append(f"line {i}: direction must be Dr/Cr/Any")
        if r.status not in ("sure", "doubtful"):
            problems.append(f"line {i}: status must be sure/doubtful")
        if r.status == "sure" and not r.ledger:
            problems.append(f"line {i}: a 'sure' rule needs a ledger")
        if r.match == "regex":
            try:
                re.compile(r.pattern)
            except re.error as e:
                problems.append(f"line {i}: bad regex ({e})")
        rules.append(r)
    if problems:
        raise ValueError("Mapping file has problems: " + "; ".join(problems))
    return rules


def decide(rules: list[Rule], narration: str, money_out: bool, bank_ledger: str, excel_ledger: str) -> Decision:
    hits = [r for r in rules if r.hits(narration, money_out, bank_ledger)]
    sure = [r for r in hits if r.status == "sure"]
    sure_ledgers = sorted({r.ledger for r in sure}, key=str.lower)
    hint = ", ".join(sorted({r.ledger for r in hits if r.ledger}, key=str.lower))
    if excel_ledger:
        if sure_ledgers and excel_ledger.lower() not in {l.lower() for l in sure_ledgers}:
            return Decision(None, reason=f"Excel says '{excel_ledger}' but mapping rule(s) say "
                                         f"'{' / '.join(sure_ledgers)}' (line {', '.join(str(r.line) for r in sure)})",
                            suggestion=hint)
        vt = next((r.voucher_type for r in sure if r.ledger.lower() == excel_ledger.lower() and r.voucher_type), "")
        return Decision(excel_ledger, vt, source="excel")
    if len(sure_ledgers) == 1:
        vt = next((r.voucher_type for r in sure if r.voucher_type), "")
        return Decision(sure_ledgers[0], vt, reason=f"mapping line {sure[0].line}", source="mapping")
    if len(sure_ledgers) > 1:
        return Decision(None, reason="Several mapping rules match with different ledgers", suggestion=hint)
    if hits:
        notes = "; ".join(r.notes for r in hits if r.notes)
        return Decision(None, reason="Only a 'doubtful' mapping rule matches" + (f" ({notes})" if notes else ""),
                        suggestion=hint)
    return Decision(None, reason="Ledger blank and no mapping rule matches")


def write_template(path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(COLUMNS)

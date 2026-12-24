"""Write Tally XML import files (works for Tally ERP 9 and TallyPrime).

Tally sign convention inside <ALLLEDGERENTRIES.LIST>:
  Debit  -> ISDEEMEDPOSITIVE = Yes, AMOUNT negative
  Credit -> ISDEEMEDPOSITIVE = No,  AMOUNT positive
"""
from __future__ import annotations

from xml.sax.saxutils import escape

from .core import Voucher

# Characters that are illegal in XML 1.0 (they appear in some bank narrations)
_ILLEGAL = {i: None for i in list(range(0, 9)) + [11, 12] + list(range(14, 32))}


def _x(text) -> str:
    return escape(str(text or "").translate(_ILLEGAL).strip())


def _envelope(report_name: str, company: str | None, body: str) -> str:
    company_tag = (
        f"<STATICVARIABLES><SVCURRENTCOMPANY>{_x(company)}</SVCURRENTCOMPANY></STATICVARIABLES>"
        if company else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<ENVELOPE>\n"
        " <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>\n"
        " <BODY>\n"
        "  <IMPORTDATA>\n"
        f"   <REQUESTDESC><REPORTNAME>{report_name}</REPORTNAME>{company_tag}</REQUESTDESC>\n"
        "   <REQUESTDATA>\n"
        f"{body}"
        "   </REQUESTDATA>\n"
        "  </IMPORTDATA>\n"
        " </BODY>\n"
        "</ENVELOPE>\n"
    )


def voucher_xml(v: Voucher) -> str:
    d = v.date.strftime("%Y%m%d")
    lines = [
        '    <TALLYMESSAGE xmlns:UDF="TallyUDF">',
        f'     <VOUCHER VCHTYPE="{_x(v.vch_type)}" ACTION="Create" OBJVIEW="Accounting Voucher View">',
        f"      <DATE>{d}</DATE>",
        f"      <EFFECTIVEDATE>{d}</EFFECTIVEDATE>",
        f"      <VOUCHERTYPENAME>{_x(v.vch_type)}</VOUCHERTYPENAME>",
        "      <PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>",
    ]
    if v.party_ledger:
        lines.append(f"      <PARTYLEDGERNAME>{_x(v.party_ledger)}</PARTYLEDGERNAME>")
    if v.reference:
        lines.append(f"      <REFERENCE>{_x(v.reference)}</REFERENCE>")
    if v.narration:
        lines.append(f"      <NARRATION>{_x(v.narration)}</NARRATION>")
    # Tally convention: debit lines first, then credits
    for e in sorted(v.entries, key=lambda e: not e.is_debit):
        amt = -e.amount if e.is_debit else e.amount
        lines += [
            "      <ALLLEDGERENTRIES.LIST>",
            f"       <LEDGERNAME>{_x(e.ledger)}</LEDGERNAME>",
            f"       <ISDEEMEDPOSITIVE>{'Yes' if e.is_debit else 'No'}</ISDEEMEDPOSITIVE>",
            f"       <AMOUNT>{amt:.2f}</AMOUNT>",
            "      </ALLLEDGERENTRIES.LIST>",
        ]
    lines += ["     </VOUCHER>", "    </TALLYMESSAGE>"]
    return "\n".join(lines) + "\n"


def vouchers_xml(vouchers: list[Voucher], company: str | None = None) -> str:
    bad = [v for v in vouchers if not v.is_balanced()]
    if bad:
        raise ValueError(f"{len(bad)} voucher(s) do not balance, e.g. {bad[0].source}")
    body = "".join(voucher_xml(v) for v in sorted(vouchers, key=lambda v: v.date))
    return _envelope("Vouchers", company, body)


def masters_xml(masters: dict[str, str], company: str | None = None) -> str:
    """Ledger masters. No ACTION attribute, so Tally's own import setting decides
    what happens to ledgers that already exist (choose 'Ignore Duplicates')."""
    body = ""
    for name, parent in sorted(masters.items(), key=lambda kv: kv[0].lower()):
        body += (
            '    <TALLYMESSAGE xmlns:UDF="TallyUDF">\n'
            f'     <LEDGER NAME="{_x(name)}">\n'
            "      <NAME.LIST>\n"
            f"       <NAME>{_x(name)}</NAME>\n"
            "      </NAME.LIST>\n"
            f"      <PARENT>{_x(parent)}</PARENT>\n"
            "      <ISBILLWISEON>No</ISBILLWISEON>\n"
            "     </LEDGER>\n"
            "    </TALLYMESSAGE>\n"
        )
    return _envelope("All Masters", company, body)

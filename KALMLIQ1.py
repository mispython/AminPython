"""KAPITI repo sale proceeds for the weekly liquidity member."""

import polars as pl

from KALMLIQS import IREP, NREP, customer
from DALWPBBD import arithmetic, calendar_date, sas_date, sum_values, text


def run(k3, report_date):
    output = []
    for row in k3.iter_rows(named=True):
        if (text(row["UTREF"]), text(row["UTSTY"]), text(row["UTDLP"])) != ("RRS", "MGS", "MSS"):
            continue
        issue = sas_date(row["ISSDT"])
        if issue is not None and issue > report_date:
            continue
        cust = customer(row["UTCTP"])
        if not cust:
            continue
        item = "A2.16" if cust in NREP else ("A2.15" if cust in IREP else None)
        maturity = calendar_date(row["UTIDT"]) if text(row["UTIDT"]) else sas_date(row.get("MATDT"))
        principal = arithmetic(lambda a, b: a * b * 0.01, row["UTPCP"], row["UTFCV"])
        output.append(("2-RM", item, maturity, sum_values(principal, row["UTAICT"])))
    return pl.DataFrame(output, schema={"PART": pl.String, "ITEM": pl.String, "MATDT": pl.Date, "AMOUNT": pl.Float64}, orient="row")

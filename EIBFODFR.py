"""SAS member EIBFODFR, included by the EIBWLIQP JCL."""

import argparse
from datetime import date
from pathlib import Path

import polars as pl


AMOUNTS = ["ODTOT", "ODINDV", "ODCORP"]
SAS_EPOCH = date(1960, 1, 1)


def sas_date(frame):
    column = pl.col("REPTDATE")
    dtype = frame.schema["REPTDATE"]
    if dtype.is_numeric():
        return pl.lit(SAS_EPOCH) + pl.duration(days=column.cast(pl.Int64))
    if dtype == pl.String:
        return column.str.to_date("%Y-%m-%d")
    return column.cast(pl.Date)


def current_rows(report_dates, overdrafts):
    dates = report_dates.select(sas_date(report_dates).alias("REPTDATE"))
    if dates.is_empty() or dates[-1, "REPTDATE"] is None:
        raise ValueError("DEPOSIT.REPTDATE must end with a valid reporting date")
    report_date = dates[-1, "REPTDATE"]
    first_of_month = report_date.replace(day=1)
    report = (
        overdrafts.with_columns(
            sas_date(overdrafts).alias("REPTDATE"),
            pl.col("PRODCD").cast(pl.String).str.strip_chars_end(),
        )
        .filter(
            pl.col("REPTDATE") >= first_of_month,
            pl.col("PRODCD").is_in(["34180", "34240"]),
        )
        .sort(["REPTDATE", "PRODCD"], maintain_order=True)
        .select("REPTDATE", "PRODCD", *AMOUNTS)
    )
    return report_date, report


def render(report_id, institution, report_date, report):
    """Produce a text report with the original titles, grouping, and columns."""
    lines = [
        f"REPORT ID : {report_id}",
        institution,
        "OD BALANCE BY INDIVIDUALS AND CORPORATES",
        f"FOR LIQUIDITY FRAMEWORK AS AT: {report_date:%m/%Y}",
        "",
        f"{'REPORT DATE':12} {'PRODUCT/CODE':12} {'TOTAL OD':>18} {'INDIVIDUALS':>18} {'CORPORATES':>18}",
    ]
    previous = None
    for day, product, total, individual, corporate in report.iter_rows():
        day_label = day.strftime("%d/%m/%y") if day != previous else ""
        if previous is not None and day != previous:
            lines.append("")
        values = ["." if value is None else f"{value:,.2f}" for value in (total, individual, corporate)]
        lines.append(f"{day_label:12} {product:12}" + "".join(f" {value:>18}" for value in values))
        previous = day
    return "\n".join(lines) + "\n"


def cli(run):
    parser = argparse.ArgumentParser(description="Generate the ODFR report from Parquet exports")
    parser.add_argument("--report-dates", required=True, type=Path, help="DEPOSIT.REPTDATE export")
    parser.add_argument("--overdrafts", required=True, type=Path, help="BNM.ODmm export for the reporting month")
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    result = run(pl.read_parquet(arguments.report_dates), pl.read_parquet(arguments.overdrafts))
    arguments.output.write_text(result, encoding="utf-8")


def run(report_dates, overdrafts):
    date, rows = current_rows(report_dates, overdrafts)
    return render("EIBFODFR", "PUBLIC BANK BERHAD - FINANCE DIVISION", date, rows)


if __name__ == "__main__":
    cli(run)

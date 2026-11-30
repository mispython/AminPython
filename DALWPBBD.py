"""DALWPBBD deposit preparation for the weekly liquidity jobs."""

import argparse
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

from PBBDPFMT import FORMATS, MACROS, lookup


SCHEMA = {"PART": pl.String, "ITEM": pl.String, "REMMTH": pl.Float64, "AMOUNT": pl.Float64}
EPOCH = date(1960, 1, 1)
PERSONAL = {"77", "78", "95", "96"}


def text(value):
    return "" if value is None else str(value).rstrip()


def sas_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date) or value is None:
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip()) if value.strip() else None
    return EPOCH + timedelta(days=int(value))


def calendar_date(value):
    if value is None or isinstance(value, date):
        return sas_date(value)
    try:
        return date.fromisoformat(str(int(value)) if not isinstance(value, str) else value.strip())
    except ValueError:
        return None


def days_in_month(year, month):
    if month == 2:
        return 29 if year % 4 == 0 else 28
    return 30 if month in (4, 6, 9, 11) else 31


def month_end(day):
    return day.replace(day=days_in_month(day.year, day.month))


def remaining(maturity, reference):
    if maturity is None:
        return None
    days = days_in_month(reference.year, reference.month)
    return (maturity.year - reference.year) * 12 + maturity.month - reference.month + (
        min(maturity.day, days) - reference.day
    ) / days


def under_week(maturity, reference):
    return maturity is None or (maturity - reference).days < 8


def amounts(rows):
    return pl.DataFrame(rows, schema=SCHEMA, orient="row")


def summarize_notes(frame):
    return (
        frame.filter(pl.col("ITEM").is_not_null() & (pl.col("ITEM") != ""), pl.col("REMMTH").is_not_null())
        .group_by("PART", "ITEM", "REMMTH").agg(pl.col("AMOUNT").sum())
        .sort("PART", "ITEM", "REMMTH")
    )


def sum_values(*values):
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def arithmetic(function, *values):
    return function(*values) if all(value is not None for value in values) else None


def report_section(frame, member, institution, day, title, *, part=None, exclude=(), treasury=False):
    source = (Path(__file__).resolve().parents[1] / "original" / f"{member}.sas").read_text()
    block = re.search(r"VALUE\s+\$ITEMF\s+([^;]+)", source, re.I).group(1)
    labels = dict(re.findall(r"'([^']+)'\s*=\s*'([^']+)'", block))
    format_block = re.search(r"VALUE\s+REMFMT\s+([^;]+)", source, re.I).group(1)
    bins = [(float(cap), label) for cap, label in re.findall(r"-\s*([\d.]+)\s*=\s*'([^']+)'", format_block)]
    tail = re.search(r"OTHER\s*=\s*'([^']+)'", format_block).group(1)
    columns = [" ", *(label for _, label in bins), tail]

    def bucket(value):
        return " " if value is None else next((label for cap, label in bins if value <= cap), tail)

    if part is not None:
        frame = frame.filter(pl.col("PART") == part)
    if exclude:
        frame = frame.filter(~pl.col("ITEM").is_in(exclude))
    keys = ["PART", "ITEM"] if treasury else ["ITEM"]
    table = (
        frame.with_columns(pl.col("REMMTH").map_elements(bucket, return_dtype=pl.String, skip_nulls=False).alias("BUCKET"))
        .group_by(*keys, "BUCKET").agg(pl.col("AMOUNT").sum())
    )
    active = set(table.get_column("BUCKET").to_list())
    columns = [label for label in columns if label in active]
    lines = [institution, f"NEW LIQUIDITY FRAMEWORK AS AT {day:%d/%m/%y}"]
    if member != "EIBWLIQ1":
        lines.append("(CONTRACTUAL RUN-OFF)")
    lines += [
        title,
        "TREASURY AND CAPITAL MARKET ACTIVITIES" if treasury else "CORE (NON-TRADING) BANKING ACTIVITIES",
        "\t".join([*keys, *columns, "TOTAL"]),
    ]
    groups = {}
    for row in table.to_dicts():
        key = tuple(row[name] or "" for name in keys)
        groups.setdefault(key, {})[row["BUCKET"]] = row["AMOUNT"]
    for key, group in sorted(groups.items()):
        values = [group.get(label, 0) for label in columns]
        lines.append("\t".join([*key[:-1], labels.get(key[-1], key[-1]).rstrip(), *(f"{v:,.2f}" for v in [*values, sum(values)])]))
    return "\n".join(lines)


SAVING = "BRANCH PRODUCT NAME ACCTNO CURBAL INTPAYBL COSTCTR DNBFISME CURCODE".split()
CURRENT = SAVING + "ODINTACC SECTOR INTRATE BILLERIND".split()
SAVING_OUTPUT = "BRANCH PRODUCT CUSTCD STATECD PRODCD NAME ACCTNO CURBAL INTPAYBL AMTIND COSTCTR DNBFISME CURCODE".split()
CURRENT_OUTPUT = "BRANCH PRODUCT CUSTCD STATECD PRODCD NAME ACCTNO CURBAL INTPAYBL AMTIND ODINTACC COSTCTR SECTOR DNBFISME CURCODE INTRATE BILLERIND".split()
CLASSES = ["BRANCH", "STATECD", "PRODCD", "CUSTCD", "AMTIND"]


def format_column(frame, source, name, width):
    values = frame.get_column(source).unique().to_list()
    results = {
        value: str(lookup({"FORMATS": FORMATS}, name, value))[:width]
        for value in values
    }
    return pl.col(source).replace_strict(results, default="", return_dtype=pl.String)


def eligible(frame, columns):
    return frame.filter(
        ~pl.col("OPENIND").str.strip_chars_end().fill_null("").is_in(["B", "C", "P"]),
        pl.col("CURBAL").is_not_nan() & (pl.col("CURBAL") >= 0),
    ).select(*columns, "CUSTCODE")


def summarize(frame, classes, include_missing):
    if not include_missing:
        frame = frame.filter(pl.all_horizontal(pl.col(column).is_not_null() for column in classes))
        text_fields = [column for column in classes if frame.schema[column] == pl.String]
        if text_fields:
            frame = frame.filter(pl.all_horizontal(pl.col(column).str.strip_chars() != "" for column in text_fields))
    return frame.group_by(classes).agg(
        pl.lit(2 ** len(classes) - 1).alias("_TYPE_"),
        pl.len().alias("_FREQ_"),
        pl.col("CURBAL", "INTPAYBL").sum(),
    ).sort(classes)


def run(saving, current, report_date):
    savings = eligible(saving, SAVING)
    savings = savings.with_columns(
        format_column(savings, "BRANCH", "STATECD", 1).alias("STATECD"),
        format_column(savings, "PRODUCT", "SAPROD", 5).alias("PRODCD"),
        format_column(savings, "PRODUCT", "SADENOM", 1).alias("AMTIND"),
        format_column(savings, "CUSTCODE", "SACUSTCD", 2).alias("CUSTCD"),
    ).select(SAVING_OUTPUT)

    currents = eligible(current, CURRENT)
    product = pl.col("PRODUCT")
    ace = product.is_in(MACROS["ACE"]).fill_null(False)
    foreign = (~ace & (product.is_between(400, 444) | product.is_between(450, 454))).fill_null(False)
    currents = currents.with_columns(
        format_column(currents, "BRANCH", "STATECD", 1).alias("STATECD"),
        format_column(currents, "PRODUCT", "CAPROD", 5).alias("PRODCD"),
        format_column(currents, "PRODUCT", "CADENOM", 1).alias("AMTIND"),
        pl.when(product == 104).then(pl.lit("02"))
        .when(product == 105).then(pl.lit("81"))
        .otherwise(format_column(currents, "CUSTCODE", "DDCUSTCD", 2)).alias("CUSTCD"),
        pl.when(ace).then(0).otherwise(pl.col("INTPAYBL")).alias("INTPAYBL"),
    ).select(CURRENT_OUTPUT)
    sector = pl.col("SECTOR")
    special_customer = pl.col("CUSTCD").is_in(["77", "78", "95"])
    fcy = currents.filter(foreign).with_columns(
        pl.when(special_customer & ~sector.is_in([1, 2, 3]).fill_null(False)).then(1)
        .when(~special_customer & ~sector.is_in([4, 5]).fill_null(False)).then(4)
        .otherwise(sector).alias("SECTOR")
    ).sort("ACCTNO", maintain_order=True)
    curn = pl.concat([currents.filter(~foreign), fcy], how="vertical_relaxed")

    saving_totals = summarize(savings, CLASSES, include_missing=False)
    current_classes = [*CLASSES[:-1], "SECTOR", CLASSES[-1]]
    current_totals = summarize(curn, current_classes, include_missing=True).drop("SECTOR")
    dept = pl.concat([saving_totals, current_totals], how="vertical_relaxed")
    suffix = f"{report_date:%m}{ {8: 1, 15: 2, 22: 3}.get(report_date.day, 4)}"
    return {f"SAVG{suffix}": savings, f"CURN{suffix}": curn, f"FCY{suffix}": fcy, f"DEPT{suffix}": dept}


def main():
    parser = argparse.ArgumentParser(description="Run DALWPBBD on bank-specific Parquet extracts")
    parser.add_argument("--saving", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--report-date", type=date.fromisoformat, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    datasets = run(pl.read_parquet(args.saving), pl.read_parquet(args.current), args.report_date)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for member, frame in datasets.items():
        frame.write_parquet(args.output_dir / f"{member}.parquet")


if __name__ == "__main__":
    main()

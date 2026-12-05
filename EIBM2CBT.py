"""Build the monthly EIBM2CBT trade-bills dataset and CCRIS text extract."""

import argparse
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import re
import tempfile
from time import perf_counter
from zoneinfo import ZoneInfo


JOB = "EIBM2CBT"
TRADE_DIR = "/dwh/btrade_d"
CCRIS_DIR = "/dwh/cris_t86"
BASE_DIR = "/stgsrcsys/host/holding"
REPORT_DIR = Path("/dwh/ftp/drr")
LOG_DIR = Path("/host_pq/logs")
RECORD_LENGTH = 55
OUTPUT_COLUMNS = "ACCTNO TRANSREX TRANSREF BRANCH OUTSTAND PRODTYPE DAYS FACILITY".split()
TRADE_COLUMNS = [name for name in OUTPUT_COLUMNS if name not in {"PRODTYPE", "DAYS"}]
TRADE_INPUT_COLUMNS = [*TRADE_COLUMNS, "RETAILID", "DIRCTIND", "MATDATE"]
CCRIS_INPUT_COLUMNS = ["MASTACC", "IMPAIRED_LOAN"]
CHARACTER_LENGTHS = {"ACCTNO": 10, "TRANSREX": 10, "TRANSREF": 10, "FACILITY": 5}
TEXT_CHARACTER_FIELDS = {"ACCTNO", "TRANSREF"}
TEXT_FIELDS = (("BRANCH", 1, 5), ("ACCTNO", 7, 10), ("TRANSREF", 18, 10),
               ("PRODTYPE", 29, 3), ("DAYS", 33, 10))
SAS_EPOCH = date(1960, 1, 1)
LOGGER = logging.getLogger(JOB)


def submit_checked(sas, statement, action, status="syserr"):
    log = sas.submit(
        f"{statement}\n%put NOTE: CBT_STATUS=&{status}.;", results="text"
    )["LOG"]
    if not re.search(r"(?m)^NOTE: CBT_STATUS=0\s*$", log) or re.search(
        r"(?m)^\s*ERROR(?:\s+\d+(?:-\d+)?)?:", log
    ):
        raise RuntimeError(f"{action} failed\n{log}")


def load_input(sas, pl, library, member, columns):
    started = perf_counter()
    LOGGER.info("Reading %s columns from %s.%s", len(columns), library, member)
    result = sas.sasdata(member, library, dsopts={"keep": " ".join(columns)}).to_df()
    frame = pl.from_pandas(result).rename(str.upper).select(columns)
    LOGGER.info("Read %s rows in %.1fs", f"{frame.height:,}", perf_counter() - started)
    return frame


def build_base(pl, trade, provision, as_of):
    provision = (
        provision.rename({"MASTACC": "ACCTNO"})
        .with_columns(pl.col("ACCTNO").cast(pl.String).str.strip_chars_end().fill_null(""),
                      pl.col("IMPAIRED_LOAN").cast(pl.String))
        .unique(subset="ACCTNO", keep="first", maintain_order=True)
    )
    maturity = pl.col("MATDATE")
    if trade.schema["MATDATE"] == pl.Date or isinstance(trade.schema["MATDATE"], pl.Datetime):
        maturity = (maturity.cast(pl.Date) - SAS_EPOCH).dt.total_days()

    retail = pl.col("RETAILID").cast(pl.String).str.strip_chars_end() == "R"
    direct = pl.col("DIRCTIND").cast(pl.String).str.strip_chars_end() == "D"
    impaired = pl.col("IMPAIRED_LOAN").str.strip_chars_end() == "Y"
    return (
        trade.with_columns(
            pl.col("ACCTNO").cast(pl.String).str.strip_chars_end().fill_null("")
        ).join(provision, on="ACCTNO", how="left", maintain_order="left")
        .with_columns(((as_of - SAS_EPOCH).days - maturity).alias("DAYS"))
        .filter(direct & (pl.col("OUTSTAND") > 0) & (
            (retail & (pl.col("DAYS") >= 31)) | impaired
        ))
        .with_columns(
            pl.when(retail).then(0.0).otherwise(None).alias("PRODTYPE"),
            pl.col(*CHARACTER_LENGTHS).cast(pl.String),
        )
        .sort("ACCTNO", maintain_order=True)
        .select(OUTPUT_COLUMNS)
    )


def encode_record(values):
    record = bytearray(b" " * RECORD_LENGTH)
    for (column, position, width), value in zip(TEXT_FIELDS, values):
        if column in TEXT_CHARACTER_FIELDS:
            field = (value or "").encode("ascii").ljust(width)
        elif value is None:
            field = b"0".rjust(width)
        else:
            digits = format(value, ".0f")
            field = (digits.zfill(width) if column == "PRODTYPE"
                     else digits.rjust(width)).encode("ascii")
        if len(field) != width or b"\r" in field or b"\n" in field:
            raise ValueError(f"{column} exceeds its {width}-byte extract field")
        offset = position - 1
        record[offset:offset + width] = field
    return record


def run_job(sas, report_date):
    import polars as pl

    detail = f"BTDTL{report_date:%y%m%d}"
    provision = f"PROVSUBAC{report_date:%m%y}"
    base = f"BTBASE{report_date:%m}"
    report = REPORT_DIR / f"MNIBASE_BT{report_date:%Y%m%d}.txt"
    LOGGER.info("Report date %s, extract %s", report_date, report)

    for libref, folder, option in (
        ("BT", TRADE_DIR, "access=readonly"),
        ("CCRIS", CCRIS_DIR, "access=readonly"),
        ("OUTBASE", BASE_DIR, ""),
    ):
        submit_checked(sas, f"libname {libref} '{folder}' {option};",
                       f"Assign {libref} to {folder}", status="syslibrc")
    for libref, member in (("BT", detail), ("CCRIS", provision)):
        if not sas.exist(member, libref):
            raise FileNotFoundError(f"Missing SAS input {libref}.{member}")

    trade = load_input(sas, pl, "BT", detail, TRADE_INPUT_COLUMNS)
    ccris = load_input(sas, pl, "CCRIS", provision, CCRIS_INPUT_COLUMNS)
    data = build_base(pl, trade, ccris, report_date + timedelta(days=1))
    LOGGER.info("Selected %s eligible trade bills", f"{data.height:,}")

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=report.parent, delete=False) as stream:
            temporary = Path(stream.name)
            for row in data.select([name for name, _, _ in TEXT_FIELDS]).iter_rows():
                stream.write(encode_record(row) + b"\n")
        if temporary.stat().st_size != data.height * (RECORD_LENGTH + 1):
            raise RuntimeError(f"Invalid staged text extract length for {report.name}")

        # SASPy stages the Polars result, then SAS applies the source field attributes.
        staged = sas.df2sd(data.to_pandas(), table="CBTSTAGE", libref="WORK",
                           char_lengths=CHARACTER_LENGTHS)
        if staged is None or not sas.exist("CBTSTAGE", "WORK"):
            raise RuntimeError("Could not stage the output SAS dataset")
        submit_checked(
            sas,
            f"data work.{base}(keep={' '.join(OUTPUT_COLUMNS)});\n"
            f"    if 0 then set BT.{detail}(obs=0 keep={' '.join(TRADE_COLUMNS)});\n"
            "    set work.CBTSTAGE;\n"
            "run;",
            f"Build {base} with original field attributes",
        )
        submit_checked(sas, f"proc copy in=work out=OUTBASE memtype=data; select {base}; run;",
                       f"Publish {BASE_DIR}/{base.lower()}.sas7bdat")
        temporary.replace(report)
        LOGGER.info("Completed %s records: %s/%s.sas7bdat and %s",
                    f"{data.height:,}", BASE_DIR, base.lower(), report)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cfgname", help="SASPy connection profile")
    parser.add_argument("--run-date", type=date.fromisoformat,
                        help="Override the run date for reruns (YYYY-MM-DD)")
    args = parser.parse_args()

    now = datetime.now(ZoneInfo("Asia/Singapore"))
    run_date = args.run_date or now.date()
    report_date = run_date.replace(day=1) - timedelta(days=1)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / f"{JOB}.{now:%Y%m%dT%H%M%S%f}.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    try:
        import saspy

        LOGGER.info("Opening SAS session for run date %s", run_date)
        with saspy.SASsession(**({"cfgname": args.cfgname} if args.cfgname else {})) as sas:
            run_job(sas, report_date)
    except Exception:
        LOGGER.exception("%s failed", JOB)
        raise


if __name__ == "__main__":
    main()


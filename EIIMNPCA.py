"""Run EIIMNPCA steps 41 through 44 using Polars and SASPy."""

import argparse
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import re
import tempfile
from time import perf_counter
from zoneinfo import ZoneInfo

from PBBELF import sas_branch_format


JOB = "EIIMNPCA"
STEP_PREFIX = "EIIMNP"
BANK = "PIBB"
HP_DIR = "/dwh/iln_hp"
CCRIS_DIR = "/dwh/icrs_t76"
NPL_DIR = "/exdwh/host/ln/npl_hp_sasdata/pibb"
WRITE_OFF_FILE = Path("/host_pq/mis/input/WRI2OFF.txt")
REPORT_DIR = Path("/host_pq/mis/output/report/MNPCA")
LOG_DIR = Path("/host_pq/logs")
SOURCE_DIR = Path(__file__).resolve().parent
PBBELF_PATH = Path("/dwh/ftp/batch/PBBELF.txt")
LOGGER = logging.getLogger(JOB)
HP_PREFIX = "IHP"
CCRIS_PREFIX = "ICREDMSUBAC"
CAP_PREFIX = "ICAP"
SUMBAL = "ISUMBALOLD"
WMIS_REF = "IWMIS"
RECOVERY_RATE = 57.28
BASE_COLUMNS = "ACCTNO NOTENO PRODUCT BALANCE DAYARR BORSTAT USER5 PAIDIND"
QUARTER_COLUMNS = "ACCTNO NOTENO DAYARR BORSTAT USER5 PAIDIND"
CCRIS_COLUMNS = ["ACCTNUM", "NOTENO", "DAYSARR"]
REPORT_NAMES = ("CAPCAMP", "CAPBRCH", "CAPCATE", "FSAS5")
SAS_EPOCH = date(1960, 1, 1)


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def submit(sas, code, label, status="syscc"):
    started = perf_counter()
    LOGGER.info("%s", label)
    result = sas.submit(
        f"%let syscc=0;\n{code}\n%put NOTE: MNP_STATUS=&{status}.;",
        results="text",
    )
    log = result["LOG"]
    errors = re.findall(r"(?m)^ERROR(?:\s+\d+(?:-\d+)?)?:[^\r\n]*", log)
    allowed = "0|4" if status == "syscc" else "0"
    if errors or not re.search(rf"(?m)^NOTE: MNP_STATUS=(?:{allowed})\s*$", log):
        raise RuntimeError(f"{label} failed\n{log}")
    for warning in re.findall(r"(?m)^WARNING:[^\r\n]*", log):
        LOGGER.warning("%s", warning)
    LOGGER.info("%s completed in %.1fs", label, perf_counter() - started)
    return log


def prepare_ccris(sas, member):
    import polars as pl

    started = perf_counter()
    columns = " ".join(CCRIS_COLUMNS)
    log = submit(
        sas,
        f"data work.mnp_ccris_in(keep={columns});\n"
        f"    set ccris.{member}(keep={columns} FACILITY);\n"
        "    where FACILITY in ('34331','34332');\n"
        "run;\n"
        "data _null_;\n"
        "    if 0 then set work.mnp_ccris_in nobs=row_count;\n"
        "    put 'NOTE: MNP_CCRIS_ROWS=' row_count;\n"
        "    stop;\n"
        "run;",
        f"Filter CCRIS.{member} to three required columns in SAS",
    )
    count = re.search(r"(?m)^NOTE: MNP_CCRIS_ROWS=\s*(\d+)\s*$", log)
    if count is None:
        raise RuntimeError(f"Could not determine staged CCRIS row count\n{log}")
    expected_rows = int(count[1])
    if expected_rows == 0:
        submit(sas, "data work.mnp_ccris; set work.mnp_ccris_in; run;",
               "Create empty CCRIS input with original variable types")
        return
    LOGGER.info("Transferring %s CCRIS rows and three fields to Python",
                f"{expected_rows:,}")
    frame = sas.sasdata("MNP_CCRIS_IN", "WORK").to_df()
    if frame is None:
        sas_log = "\n".join(sas.saslog().splitlines()[-35:])
        raise RuntimeError(
            f"SASPy returned no DataFrame for WORK.MNP_CCRIS_IN "
            f"({expected_rows:,} rows expected)\n{sas_log}"
        )
    if len(frame) != expected_rows:
        raise RuntimeError(f"Incomplete CCRIS transfer: received {len(frame):,} "
                           f"of {expected_rows:,} rows")
    data = (
        pl.from_pandas(frame)
        .rename(str.upper)
        .select(CCRIS_COLUMNS)
        .sort("DAYSARR", descending=True, nulls_last=True, maintain_order=True)
        .unique(subset=["ACCTNUM", "NOTENO"], keep="first", maintain_order=True)
    )
    if sas.df2sd(data.to_pandas(), table="MNP_CCRIS", libref="WORK") is None or not sas.exist(
        "MNP_CCRIS", "WORK"
    ):
        raise RuntimeError("Could not stage filtered CCRIS input")
    LOGGER.info("Prepared %s CCRIS account/note keys from three fields in %.1fs",
                f"{data.height:,}", perf_counter() - started)


def load_step(step):
    source = (SOURCE_DIR / f"{STEP_PREFIX}{step}.sas").read_text(encoding="ascii")
    source = re.sub(r"(?i)\bSET LOAN\.REPTDATE;", "SET WORK.MNP_REPORT_DATE;", source)
    source = re.sub(r"(?im)^\s*%INC PGM\(PBBELF\);", "", source)
    source = re.sub(r"(?im)^%LET RECRATE=.*?;", "", source)
    if step == 41:
        source = f"%let RECRATE={RECOVERY_RATE:.2f};\n" + source
        if BANK == "PIBB":
            source = source.replace("RECOVERY RATE OF HIRE PURCHASE LOANS - PBB",
                                    "RECOVERY RATE OF HIRE PURCHASE LOANS - PIBB")

    source = re.sub(
        r"(?im)^([ \t]*SET )HP\.I?HP&REPTMON&NOWK&REPTYEAR;",
        lambda match: f"{match[1]}HP.{HP_PREFIX}&REPTMON&NOWK&REPTYEAR"
        f"(keep={BASE_COLUMNS + (' BRANCH VINNO MARKETVL' if step == 42 else '')});",
        source,
    )
    source = re.sub(
        r"(?im)^([ \t]*SET )HP\.I?HPWO&REPTMON&NOWK&REPTYEAR;",
        lambda match: f"{match[1]}HP.{HP_PREFIX}WO&REPTMON&NOWK&REPTYEAR"
        "(keep=ACCTNO NOTENO PRODUCT);",
        source,
    )
    source = re.sub(
        r"(?im)^([ \t]*SET )WOF\.I?HP&REPTMON1&NOWK&REPTYEAR1;",
        lambda match: f"{match[1]}WOF.{HP_PREFIX}&REPTMON1&NOWK&REPTYEAR1"
        f"(keep={QUARTER_COLUMNS});",
        source,
    )
    source = re.sub(
        r"(?im)^[ \t]*SET CCRIS\.I?CREDMSUBAC&REPTMON&REPTYEAR;\s*"
        r"WHERE FACILITY IN \('34331','34332'\);",
        "   SET WORK.MNP_CCRIS;",
        source,
    )
    source = source.replace(f"NPL.{CAP_PREFIX}&LMON&LYEAR;",
                            f"NPL.{CAP_PREFIX}&LMON&LYEAR"
                            "(keep=ACCTNO NOTENO CAP CATEGORY PRODUCT BRANCH BRANCHABBR);")
    for member in (f"{CAP_PREFIX}1OLD", f"{CAP_PREFIX}OLD", SUMBAL):
        source = source.replace(f"NPL.{member}", f"WORK.{member}")
    source = source.replace("NPL.WMIS", "WORK.WMIS")
    if step == 44:
        source = source.replace("FILE CCRIS;", "FILE CCR_OUT;")
        source = source.replace(f"WORK.{CAP_PREFIX}OLD&REPTMON&REPTYEAR;",
                                f"WORK.{CAP_PREFIX}OLD&REPTMON&REPTYEAR"
                                "(keep=ACCTNO NOTENO BRANCH CAP AANO);")
    return source


def run_job(sas, report_date, woff_dir, branch_format):
    format_code = sas_branch_format(branch_format)
    month = report_date.strftime("%m%y")
    snapshot = f"{report_date:%m}4{report_date:%y}"
    previous = report_date.replace(day=1) - timedelta(days=1)
    opening = f"12{(report_date.year - 1) % 100:02d}"
    quarterly = report_date.month in (3, 6, 9, 12)
    source_requirements = [
        ("HP", f"{HP_PREFIX}{snapshot}"),
        ("HP", f"{HP_PREFIX}WO{snapshot}"),
        ("CCRIS", f"{CCRIS_PREFIX}{month}"),
        ("NPL", f"{CAP_PREFIX}{opening}"),
        ("NPL", "WMIS"),
    ]
    libraries = {"HP": HP_DIR, "CCRIS": CCRIS_DIR, "NPL": NPL_DIR}
    if quarterly:
        if not WRITE_OFF_FILE.is_file():
            raise FileNotFoundError(WRITE_OFF_FILE)
        libraries["WOF"] = woff_dir
        source_requirements.append(("WOF", f"{HP_PREFIX}{previous:%m}4{previous:%y}"))
    for libref, folder in libraries.items():
        option = "" if libref == "NPL" else "access=readonly"
        submit(sas, f"libname {libref} {quote(folder)} {option};",
               f"Assign {libref} to {folder}", status="syslibrc")
    for libref, member in source_requirements:
        if not sas.exist(member, libref):
            raise FileNotFoundError(f"Missing SAS input {libref}.{member}")

    sas_date = (report_date - SAS_EPOCH).days
    # On a quarterly rerun, replace that report date's batch before appending.
    where = f"(where=(REPTDATE ne {sas_date}))" if quarterly else ""
    submit(sas, f"data work.mnp_report_date; reptdate={sas_date}; run;\n"
                f"data work.wmis; set npl.wmis{where}; run;",
           "Prepare reporting date and write-off history")
    prepare_ccris(sas, f"{CCRIS_PREFIX}{month}")

    submit(sas, format_code, f"Load BRCHCD from {branch_format}")

    with tempfile.TemporaryDirectory(prefix=f".{JOB}.", dir=REPORT_DIR) as tmp:
        directory = Path(tmp)
        reports = [directory / f"SAP.{BANK}.{name}.OLD.TEXT" for name in REPORT_NAMES]
        for step, report in enumerate(reports, 41):
            code = load_step(step)
            if step == 41:
                code = f"filename OUTPUT1 {quote(report)} lrecl=1000;\n{code}"
            if step == 42 and quarterly:
                code = f"filename {WMIS_REF} {quote(WRITE_OFF_FILE)} lrecl=32767;\n{code}"
            if step in (42, 43):
                code = f"ods listing; proc printto print={quote(report)} new; run;\n{code}"
            if step == 44:
                code = f"filename CCR_OUT {quote(report)} lrecl=100;\n{code}"
            submit(sas, code, f"Run {STEP_PREFIX}{step}")
            # Check the job outcome before resetting PRINTTO or closing the fileref.
            if step in (42, 43):
                submit(sas, "proc printto; run; title;", "Close SAS listing")
            if step in (41, 44):
                fileref = "OUTPUT1" if step == 41 else "CCR_OUT"
                submit(sas, f"filename {fileref} clear;", f"Close {fileref}")
            if not report.is_file():
                raise RuntimeError(f"Expected SAS report was not created: {report.name}")

        members = f"{CAP_PREFIX}1OLD {SUMBAL} {CAP_PREFIX}OLD{month}"
        if quarterly:
            members += " WMIS"
        submit(sas, f"proc copy in=work out=NPL memtype=data; select {members}; run;",
               f"Publish {members} to {NPL_DIR}")
        for report in reports:
            destination = REPORT_DIR / report.name
            report.replace(destination)
            LOGGER.info("Published %s", destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cfgname", help="SASPy connection profile")
    parser.add_argument("--run-date", type=date.fromisoformat, help="Run date override (YYYY-MM-DD)")
    parser.add_argument("--woff-dir", default=HP_DIR, help="Quarterly prior-month HP snapshot library")
    parser.add_argument("--pbbelf", type=Path, default=PBBELF_PATH,
                        help="Override the user-maintained PBBELF format source path")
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

        LOGGER.info("%s run date %s, report date %s, recovery rate %.2f%%",
                    JOB, run_date, report_date, RECOVERY_RATE)
        options = {"cfgname": args.cfgname} if args.cfgname else {}
        with saspy.SASsession(**options) as sas:
            run_job(sas, report_date, args.woff_dir, args.pbbelf.resolve())
        LOGGER.info("%s completed", JOB)
    except Exception:
        LOGGER.exception("%s failed", JOB)
        raise


if __name__ == "__main__":
    main()


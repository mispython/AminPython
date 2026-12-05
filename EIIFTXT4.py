"""SASPy and Polars implementation of EIIFTXT4."""

import argparse
from datetime import date, datetime, timedelta
import logging
from pathlib import Path, PurePosixPath
import re
import tempfile
from time import perf_counter
from uuid import uuid4
from zoneinfo import ZoneInfo

import polars as pl

import PBBLNFMT

NPL_FOLDER = "/exdwh/host/ln/npl_hp_sasdata/pibb"
OUTPUT_PATH = Path("/stgsrcsys/host/holding/pythonpas/EIIFTXT4.WOFFTXT.txt")
REMOTE_FILENAME = "IHPTXT1.txt"
LOG_DIRECTORY = Path("/host_pq/logs")
SFTP_CONTROL_FILE = Path("/sasdata/dwh/control/ctl_dwh_sftp_info.sas7bdat")
LOGGER = logging.getLogger("EIIFTXT4")
LAYOUT = """
1 BRANCH $7.
9 NAME $40.
50 ACCTNO 10.
61 NOTENO 5.
67 BORSTAT $1.
69 IIS 16.2
85 OI 16.2
101 TOTIIS 16.2
117 SP 16.2
133 TOTAL 16.2
149 CURBAL 16.2
165 PREVBAL 16.2
181 PAYMENT 16.2
197 ECSRRSRV 16.2
213 POSTAMT 16.2
229 OTHERAMT 16.2
245 MATDATE $10.
255 LOANTYPE 3.
258 INTAMT 16.2
274 POSTNTRN $1.
278 MARKETVL 16.2
294 INTEARN4 16.2
310 DAYS 6.
317 CUSTCODE 3.
321 RIND $1.
322 OIFEEAMT 16.2
339 LASTTRA1 $10.
350 LSTTRNCD 3.
354 MTHPDUE 3.
357 BALANCE 16.2
374 CAP 16.2
391 LATECHG 16.2
408 GUAREND $20.
429 GUARNAM1 $40.
470 GUARNAM2 $40.
511 ISSXDTE MMDDYY10.
522 NETPROC 16.2
539 COLLDESC $70.
610 COLLYEAR 4.
615 BILPAID 3.
619 CRRGRADE $5.
625 MARGINFI 16.2
642 NOTETERM 3.
646 PAYAMT 16.2
663 DOBMNI MMDDYY10.
674 ECSRIND $1.
677 DELQCD $2.
680 DELQDES $30.
711 BIZTYPE $1.
713 OCCUPAT $3.
717 OCCUPDES $25.
743 BGC $2.
746 BGCDES $20.
767 PAY75PCT $1.
769 NACODATE $10.
780 CP $1.
782 MODELDES $6.
789 AKPK_STATUS $9.
"""
FIELDS = [line.split() for line in LAYOUT.strip().splitlines()]
KEYS = ["ACCTNO", "NOTENO"]
REPORT_COLUMNS = (
    "BRANCH NAME ACCTNO NOTENO BORSTAT IIS OI TOTIIS SP TOTAL CURBAL "
    "PREVBAL PAYMENT MATDATE LOANTYPE INTAMT POSTNTRN MARKETVL INTEARN4 "
    "DAYS LASTTRA1 LSTTRNCD MTHPDUE BALANCE"
).split()
SUM_COLUMNS = "IIS OI TOTIIS SP TOTAL CURBAL PREVBAL PAYMENT BALANCE".split()


def load_member(sas, member, columns, formats=None):
    start = perf_counter()
    LOGGER.info("Reading NPL.%s through SASPy", member)
    if not sas.exist(member, "NPL"):
        raise RuntimeError(f"SAS input NPL.{member} does not exist")
    options = {"keep": " ".join(columns)}
    if formats:
        options["format"] = formats
    frame = sas.sasdata(member, "NPL", dsopts=options).to_df()
    data = pl.from_pandas(frame).rename(str.upper)
    LOGGER.info("Read %s rows from NPL.%s in %.1fs",
                f"{data.height:,}", member, perf_counter() - start)
    return data.select(columns)


def merge_cap(woff, cap):
    cap = cap.unique(subset=KEYS, keep="first", maintain_order=True)
    return (
        woff.join(cap, on=KEYS, how="left", nulls_equal=True)
        .sort(KEYS, maintain_order=True)
        .with_columns(
            pl.when(pl.col("BORSTAT").str.strip_chars_end() == "A")
            .then(pl.col("TOTAL"))
            .otherwise(pl.col("CAP"))
            .alias("CAP")
        )
    )


def format_field(value, spec, encoding):
    if spec.startswith("$"):
        width = int(spec[1:-1])
        encoded = b"" if PBBLNFMT.missing(value) else str(value).encode(encoding)
        return encoded[:width].ljust(width)

    if spec == "MMDDYY10.":
        width = 10
        if PBBLNFMT.missing(value):
            return b" " * width
        if not isinstance(value, date):
            value = date(1960, 1, 1) + timedelta(days=int(value))
        return value.strftime("%m/%d/%Y").encode("ascii")

    width_text, decimal_text = spec.split(".")
    width = int(width_text)
    if PBBLNFMT.missing(value):
        return b" " * width
    decimals = int(decimal_text or "0")
    for precision in range(decimals, -1, -1):
        formatted = f"{value:.{precision}f}"
        if len(formatted) <= width:
            return formatted.rjust(width).encode("ascii")
    raise ValueError(f"{value} does not fit SAS field {spec}")


def write_extract(data, destination, encoding):
    fields = [(int(position) - 1, name, spec) for position, name, spec in FIELDS]
    ordered = data.select(name for _, name, _ in fields)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as file:
            temporary = Path(file.name)
            for number, row in enumerate(ordered.iter_rows(), start=1):
                record = bytearray(b" " * 800)
                for (start, name, spec), value in zip(fields, row):
                    field = format_field(value, spec, encoding)
                    record[start:start + len(field)] = field
                file.write(record + b"\n")
                if number % 100_000 == 0:
                    LOGGER.info("Formatted %s/%s records", f"{number:,}", f"{data.height:,}")
        # Validate the bytes actually written before publishing the extract.
        record_count = 0
        with temporary.open("rb") as file:
            for record_count, line in enumerate(file, start=1):
                if len(line) != 801 or not line.endswith(b"\n") or b"\r" in line:
                    raise ValueError(f"Invalid fixed-width record at line {record_count}; "
                                     "expected 800 bytes followed by LF")
        if record_count != data.height:
            raise ValueError(f"Extract contains {record_count} records; expected {data.height}")
        LOGGER.info("Validated %s records at 800 bytes each", f"{record_count:,}")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def get_sftp_info(control_file, host_desc):
    import pandas as pd

    control = pd.read_sas(control_file, format="sas7bdat", encoding="utf-8")
    control.columns = control.columns.str.strip().str.upper()
    required = ["HOST_DESC", "SFTP_ID", "SFTP_PW", "HOST_IP"]
    missing = sorted(set(required).difference(control.columns))
    if missing:
        raise ValueError(f"SFTP control file is missing columns: {', '.join(missing)}")

    rows = control.loc[control["HOST_DESC"].fillna("").str.strip().eq(host_desc)]
    if len(rows) != 1:
        raise ValueError(f"Expected one SFTP row for {host_desc!r}; found {len(rows)}")
    row = rows.iloc[0]
    values = []
    for column in required[1:]:
        value = "" if pd.isna(row[column]) else str(row[column]).strip()
        if not value:
            raise ValueError(f"SFTP row for {host_desc!r} is missing {column}")
        values.append(value)
    return tuple(values)


def upload_extract(args):
    import paramiko

    username, password, hostname = get_sftp_info(args.sftp_control, args.sftp_host_desc)
    destination = PurePosixPath(args.sftp_remote_dir) / REMOTE_FILENAME
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    LOGGER.info("Uploading %s to %s at %s", OUTPUT_PATH.name,
                args.sftp_host_desc, destination)

    with paramiko.SSHClient() as client:
        client.load_system_host_keys()
        if args.sftp_known_hosts:
            client.load_host_keys(str(args.sftp_known_hosts))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(hostname, username=username, password=password, timeout=30,
                       banner_timeout=30, auth_timeout=30, look_for_keys=False,
                       allow_agent=False)
        with client.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            try:
                sftp.put(str(OUTPUT_PATH), str(temporary), confirm=True)
                sftp.posix_rename(str(temporary), str(destination))
            except Exception:
                try:
                    sftp.remove(str(temporary))
                except OSError:
                    LOGGER.debug("Could not remove temporary remote file", exc_info=True)
                raise
    LOGGER.info("SFTP completed: %s", destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cfgname", help="SASPy connection profile")
    parser.add_argument("--summary-only", action="store_true",
                        help="Print report totals without the full account listing")
    parser.add_argument("--sftp-control", type=Path,
                        help="Override the default ctl_dwh_sftp_info.sas7bdat path")
    parser.add_argument("--sftp-host-desc", help="HOST_DESC in the SFTP control file")
    parser.add_argument("--sftp-remote-dir", help="Destination folder on the SFTP server")
    parser.add_argument("--sftp-known-hosts", type=Path,
                        help="Additional trusted SSH known_hosts file")
    parser.add_argument("--run-date", type=date.fromisoformat,
                        help="Override the run date for a historical rerun (YYYY-MM-DD)")
    parser.add_argument("--encoding", default="latin-1",
                        help="Single-byte encoding for output character fields")
    args = parser.parse_args()
    sftp_destination = (args.sftp_host_desc, args.sftp_remote_dir)
    if (any(sftp_destination) or args.sftp_control or args.sftp_known_hosts) and not all(sftp_destination):
        parser.error("SFTP requires --sftp-host-desc and --sftp-remote-dir")
    if all(sftp_destination):
        args.sftp_control = args.sftp_control or SFTP_CONTROL_FILE

    import saspy

    started = datetime.now(ZoneInfo("Asia/Singapore"))
    run_date = args.run_date or started.date()
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIRECTORY / f"EIIFTXT4.{started:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    try:
        run_job(saspy, args, run_date)
    except Exception:
        LOGGER.exception("Job failed")
        raise


def run_job(saspy, args, run_date):
    report_date = run_date.replace(day=1) - timedelta(days=1)
    member = f"ICAP{report_date:%m%y}"

    options = {"cfgname": args.cfgname} if args.cfgname else {}
    LOGGER.info("Run date %s, reporting date %s. Opening SAS session for %s",
                run_date, report_date, NPL_FOLDER)
    with saspy.SASsession(**options) as sas:
        result = sas.submit(
            f"libname NPL '{NPL_FOLDER}' access=readonly;\n"
            "%put NOTE: TXT4_NPL_LIBRC=&syslibrc.;",
            results="text",
        )
        if not re.search(r"(?m)^NOTE: TXT4_NPL_LIBRC=0\s*$", result["LOG"]):
            raise RuntimeError(
                f"Could not assign SAS library NPL to {NPL_FOLDER}\n{result['LOG']}"
            )
        woff_columns = [name for _, name, _ in FIELDS if name != "CAP"]
        woff = load_member(sas, "WOFFTXT", woff_columns,
                           {"ISSXDTE": "MMDDYY10.", "DOBMNI": "MMDDYY10."})
        cap = load_member(sas, member, [*KEYS, "CAP"])
    start = perf_counter()
    LOGGER.info("Matching CAP by ACCTNO and NOTENO")
    data = merge_cap(woff, cap)
    LOGGER.info("Prepared %s write-off rows in %.1fs",
                f"{data.height:,}", perf_counter() - start)

    start = perf_counter()
    LOGGER.info("Writing %s", OUTPUT_PATH)
    write_extract(data, OUTPUT_PATH, args.encoding)
    LOGGER.info("Saved extract in %.1fs", perf_counter() - start)
    if args.sftp_control:
        upload_extract(args)

    print("LISTING OF ACCOUNTS FOR BAD DEBT WRITING-OFF EXERCISE")
    print(f"AS AT {report_date:%d/%m/%y}")
    if not args.summary_only:
        LOGGER.info("Writing account listing to stdout")
        listing = data.select(REPORT_COLUMNS)
        print(listing.head(0).write_csv(), end="")
        for batch in listing.iter_slices(n_rows=10_000):
            print(batch.write_csv(include_header=False), end="")
    print("TOTALS")
    print(data.select([pl.col(name).sum() for name in SUM_COLUMNS]).write_csv(), end="")
    LOGGER.info("Completed: %s records from NPL.WOFFTXT and NPL.%s -> %s",
                f"{data.height:,}", member, OUTPUT_PATH)


if __name__ == "__main__":
    main()


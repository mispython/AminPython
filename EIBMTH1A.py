"""Run the PBB RDAL/NSRS report on the SAS server and send it to DRR."""

import argparse
from datetime import date, datetime, time, timedelta
import logging
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import PBBDPFMT
import PBBELF
from EIBMTH1A_PRECHECK import LOG_DIR, TEXT_INPUTS, check_dates, report_period


ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = Path("/stgsrcsys/host/holding/pythonpas")
EQ_TEXT = Path("/sasdata/rawdata/eq")
MIS_TEXT = Path("/host_pq/mis/input/textfile")
KAPITI = Path("/exdwh/host/kapiti")
DRR_DIR = "FD-BNM REPORTING/PBB/BNM RPTG"
DRR_HOST_DESC = "Data Report Repository (DRR)"
LOGGER = logging.getLogger("EIBMTH1A")
SAS_ERROR = re.compile(r"^\s*ERROR(?:\s+\d+(?:-\d+)?\s*)?:", re.I | re.M)
INCLUDE = re.compile(r"^\s*%INC\s+PGM\(([^)]+)\)\s*;", re.I | re.M)
STEPS = (
    "DALMPBBD", "DALWBP", "DALMBP", "Deposit backup",
    "FALMPBBD", "FALWPBBP", "FALMPBBP", "FD backup and loan setup",
    "LALWPBBP", "LALMPBBP", "Loan cleanup",
    "KALWPBBP", "KALMPBBP", "KALMSTOR", "NALMPBBP", "EIBRDL1A",
    "EIBRDL2A", "KALMLIFE", "EIBMSAPC", "EIBWRDLA", "Final WORK cleanup",
)


def sas_string(value):
    value = str(value)
    if "\n" in value or "\r" in value:
        raise ValueError("SAS path or literal contains a line break")
    return "'" + value.replace("'", "''") + "'"


def sas_date(value):
    return (value - date(1960, 1, 1)).days


def period_code(report_date, week):
    previous = report_date.replace(day=1) - timedelta(days=1)
    start = report_date.replace(day=(1, 9, 16, 23)[week - 1])
    macros = {
        "NOWK": week, "NOWK1": "1", "NOWK2": "2", "NOWK3": "3",
        "REPTMON": report_date.strftime("%m"),
        "REPTMON1": (previous if week == 1 else report_date).strftime("%m"),
        "REPTMON2": previous.strftime("%m"),
        "REPTYEAR": report_date.strftime("%Y"), "REPTYR": report_date.strftime("%y"),
        "REPTDAY": report_date.strftime("%d"), "RDATE": report_date.strftime("%d/%m/%y"),
        "TDATE": sas_date(report_date), "REPTDATE": sas_date(report_date),
        "SDATE": start.strftime("%d/%m/%y"), "SDESC": "'PUBLIC BANK BERHAD'",
    }
    code = [f"%let {name}={value};" for name, value in macros.items()]
    return "\n".join(code + ["data reptdate; reptdate=&TDATE; run;"])


def input_datasets(run_date, report_date, week):
    month = report_date.strftime("%m")
    day = report_date.strftime("%d")
    stamp = report_date.strftime("%y%m%d")
    mmw = f"{month}{week}"
    mmwyy = mmw + report_date.strftime("%y")
    previous = report_date.replace(day=1) - timedelta(days=1)
    prior_mmw = previous.strftime("%m") + str(week)
    previous_run_day = run_date - timedelta(days=1)
    loan_enrichment = "/sas/ln/dwh/enrichment"
    deposit_integration = "/sas/deposit/dwh/integration"
    loan_stage = "/dwh/dwh_m/tempsource/ln"
    dispay = "/exdwh/host/ln/dispay"
    sources = {
        "LOAN.LNNOTE": f"{loan_enrichment}/enrh_ln_note_d{day}",
        "LOAN.LNCOMM": f"{loan_enrichment}/enrh_ln_comm_d{day}",
        "DEPOSIT.CURRENT": f"{deposit_integration}/intg_dp_acct_current_d{day}",
        "DEPOSIT.SAVING": f"{deposit_integration}/intg_dp_acct_saving_d{day}",
        "DEPOSIT.UMA": f"{deposit_integration}/intg_dp_acct_uma_d{day}",
        "FD.FD": f"/sas/deposit/dwh/enrichment/enrh_dp_fd_cert_d{day}",
        "LMTE.OVERDFT": f"{deposit_integration}/intg_dp_acct_overdft_d{previous_run_day:%d}",
        f"FEE.LNFEE{mmw}": f"/exdwh/host/ln_fees/lnfee{mmwyy}",
        f"SASD.LOAN{month}": f"/exdwh/host/ln/store_sasdata/loan{month}",
        f"DAILY.EXCLUDE_{day}": f"{dispay}_daily/exclude_{day}",
        "LNHIST.LNHIST": f"{dispay}/lnhist",
        f"NID.RNID{day}": f"/dwh/rnid/rnid{stamp}",
        "FORATE.FORATE": "/exdwh/host/forate/forate",
        "FORATE.FORATEBKP": "/exdwh/host/forate/foratebkp",
    }
    for member in ("loan", "lnwof", "lnwod"):
        for suffix in (mmw, prior_mmw):
            sources[f"BNM1.{member.upper()}{suffix}"] = f"{loan_stage}/{member}{suffix}"
    sources[f"BNM1.ULOAN{mmw}"] = f"{loan_stage}/uloan{mmw}"
    for member in ("disburn", "repayn", "rollover"):
        sources[f"DISPAY.{member.upper()}{month}"] = f"{dispay}/{member}{month}"
    for member in ("k1tbl", "k3tbl", "dciwtb"):
        sources[f"BNMK.{member.upper()}{mmw}"] = str(KAPITI / f"{member}{mmw}")
    for library, folder, members in (
        ("EQ", "/dwh/eq_d", ("cra", "utrp")),
        ("DCIWH", "/dwh/dci", ("dci", "dcimatured")),
    ):
        alias_suffix = mmwyy if library == "EQ" else mmw
        for member in members:
            sources[f"{library}.{member.upper()}{alias_suffix}"] = f"{folder}/{member}{mmwyy}"
    return {name: Path(path).with_suffix(".sas7bdat") for name, path in sources.items()}


def uma_input(run_date):
    if (1, 2) <= (run_date.month, run_date.day) <= (5, 1):
        suffix = (run_date - timedelta(days=1)).strftime("%y%m%d")
        for separator in ("", "_"):
            path = Path(f"/dwh/uma_hoe/uma_hoe{separator}{suffix}.sas7bdat")
            try:
                path.stat()
            except FileNotFoundError:
                continue
            return path
    return None


def prepare_libraries(scratch, backup, sources):
    libraries = {"BNM": scratch / "bnm", "DEPOBACK": backup}
    locations = {}
    statements = []
    for target, source in sources.items():
        if not source.is_file():
            raise FileNotFoundError(f"{target}: {source}")
        LOGGER.info("%s <- %s", target, source)
        library = target.split(".")[0]
        libraries.setdefault(library, scratch / library.lower())
        if source.parent not in locations:
            locations[source.parent] = f"SRC{len(locations) + 1}"
        original = f"{locations[source.parent]}.{source.stem}"
        where = " where entity_cd ne 'PIBB';" if target in (
            "DEPOSIT.UMA", "LMTE.OVERDFT") else ""
        statements.append(f"data {target} / view={target}; set {original};{where} run;")
    if "UMA.UMA_HOE" not in sources:
        LOGGER.info("UMA_HOE: using zero records")
        libraries["UMA"] = scratch / "uma"
        statements.append("data UMA.UMA_HOE; length acctno amount 8 custcode $2 amtind $1; stop; run;")
    for directory in libraries.values():
        directory.mkdir()
    assignments = [f"libname {name} {sas_string(path)};" for name, path in libraries.items()]
    assignments.extend(f"libname {name} {sas_string(path)} access=readonly;"
                       for path, name in locations.items())
    return "\n".join(assignments + statements)


def prepare_members(args, scratch):
    includes = {
        name: ROOT / (name + ".sas")
        for name in ("KALMNIDS", "KALMPBBF", "KALWNIDS", "KALWPBBF", "PBBLNFMT")
    }
    for name, module, source_path in (
        ("PBBDPFMT", PBBDPFMT, args.pbbdpfmt),
        ("PBBELF", PBBELF, args.pbbelf),
    ):
        path = scratch / f"{name}.sas"
        path.write_text(module.sas_include(source_path), encoding=args.sas_source_encoding)
        includes[name] = path
    for path in includes.values():
        if not path.is_file():
            raise FileNotFoundError(path)
    backup_or_cleanup = {
        "Deposit backup": """
            proc copy in=BNM out=DEPOBACK;
                select SAVG&REPTMON&NOWK CURN&REPTMON&NOWK DEPT&REPTMON&NOWK;
            run;
            proc datasets lib=BNM nolist;
                delete SAVG&REPTMON&NOWK CURN&REPTMON&NOWK DEPT&REPTMON&NOWK;
            quit;""",
        "FD backup and loan setup": """
            proc copy in=BNM out=DEPOBACK; select FDWKLY FDMTHLY; run;
            proc datasets lib=BNM nolist; delete FDWKLY FDMTHLY; quit;
            data BNM.LOAN&REPTMON&NOWK; set BNM1.LOAN&REPTMON&NOWK; run;
            data BNM.ULOAN&REPTMON&NOWK; set BNM1.ULOAN&REPTMON&NOWK; run;
            proc datasets lib=WORK kill nolist; quit;""",
        "Loan cleanup": """
            proc datasets lib=WORK kill nolist; quit;
            proc datasets lib=BNM nolist; delete LOAN&REPTMON&NOWK ULOAN&REPTMON&NOWK; quit;""",
        "Final WORK cleanup": "proc datasets lib=WORK kill nolist; quit;",
    }
    for name in STEPS:
        if name in backup_or_cleanup:
            yield name, backup_or_cleanup[name]
            continue
        source = (ROOT / (name + ".sas")).read_text(encoding="utf-8-sig")
        if name == "EIBMSAPC":
            # Both the dates and the week already come from the Python precheck.
            marker = "PROC FORMAT;"
            source = "OPTIONS YEARCUTOFF=1950 LS=132 PS=60 NOCENTER;\n" + marker + source.split(marker, 1)[1]
        source = re.sub(r"(?im)^OPTIONS SORTDEV=3390 ", "OPTIONS ", source)
        source = re.sub(r'(?im)^(TITLE\d?[^\n]*?)(?<!")&RDATE(?=;)', r'\1"&RDATE"', source)
        source = INCLUDE.sub(
            lambda match: "\n".join(f"%include {sas_string(includes[item.strip().upper()])};"
                                     for item in match[1].split(",")),
            source,
        )
        path = scratch / (name + ".sas")
        path.write_text(source, encoding=args.sas_source_encoding)
        yield name, f"%include {sas_string(path)};"


def submit(sas, name, code):
    LOGGER.info("START %s", name)
    result = sas.submit(code, results="text")
    log = result["LOG"]
    if SAS_ERROR.search(log):
        for line in log.splitlines():
            if SAS_ERROR.search(line):
                LOGGER.error("%s", line.strip())
        raise RuntimeError(f"SAS failed in {name}")
    LOGGER.info("SUCCESS %s", name)


def reports(sas, args, run_date, report_date, week, scratch, backup):
    sources = input_datasets(run_date, report_date, week)
    if args.fd_dataset is not None:
        sources["FD.FD"] = args.fd_dataset.resolve()
    hoe = uma_input(run_date)
    if hoe is not None:
        sources["UMA.UMA_HOE"] = hoe
    rdalkm, nsrskm = scratch / "rdal.raw", scratch / "nsrs.raw"
    files = {
        "BNMTBL1": args.kapiti1, "BNMTBL2": args.kapiti2, "BNMTBL3": args.kapiti3,
        "BNMTBLX": args.kapitix, "CISDP": args.cisdp, "DCIMTBL": args.dcimtbl,
    }
    for name, path in files.items():
        if not path.is_file():
            raise FileNotFoundError(f"{name}: {path}")
        LOGGER.info("%s <- %s", name, path)
    setup = prepare_libraries(scratch, backup, sources)
    setup += "\n" + "\n".join(f"filename {name} {sas_string(path)} lrecl=32767;"
                               for name, path in files.items())
    setup += f"\nfilename RDALKM {sas_string(rdalkm)} lrecl=32767;\n"
    setup += f"filename NSRSKM {sas_string(nsrskm)} lrecl=32767;\n"
    setup += "options yearcutoff=1950 ls=132 ps=60 nocenter;\n"
    setup += period_code(report_date, week)
    steps = list(prepare_members(args, scratch))
    submit(sas, "Input libraries and report period", setup)
    submit(sas, "FD schema check", """
        data _null_;
            length required $200 field $32;
            required='BRANCH ACCTNO OPENIND CURBAL TERM NAME ORGDATE MATDATE RATE '
                     ||'RENEWAL INTPLAN INTPAY INTDATE LASTACTV PURPOSE FORATE ACCTTYPE '
                     ||'CURCODE LMATDATE CUSTCD';
            dsid=open('FD.FD','I');
            if not dsid then putlog 'ERROR: Unable to open FD.FD.';
            else do;
                do position=1 to countw(required);
                    field=scan(required,position);
                    if varnum(dsid,field)=0 then
                        putlog 'ERROR: FD.FD lacks original SAS field ' field;
                end;
                rc=close(dsid);
            end;
        run;
    """)
    for name, code in steps:
        submit(sas, name, code)
    return rdalkm, nsrskm


def output_names(run_date, run_time):
    eir = run_date.day > 2 or (run_date.day == 2 and run_time.hour > 20)
    suffix = " EIR.TXT" if eir else ".TXT"
    return f"RDAL KAPMNI{suffix}", f"NSRS KAPMNI{suffix}"


def publish_report(source, destination, report_date):
    import polars as pl

    # Latin-1 provides a reversible byte mapping even when the SAS session is UTF-8.
    records = source.read_bytes().splitlines()
    expected = f"RDAL{report_date:%d%m%Y}".encode("ascii")
    if not records or records[0].rstrip(b" ") != expected:
        raise ValueError(f"{source.name}: missing report header for {report_date}")
    frame = pl.DataFrame({"record": [row.decode("latin-1") for row in records]})
    counts = frame.select(
        pl.col("record").count().alias("records"),
        pl.col("record").str.len_chars().max().alias("width"),
    ).row(0, named=True)
    if counts["records"] < 3 or counts["width"] > 80:
        raise ValueError(f"{source.name}: invalid record count or width: {counts}")
    padded = frame.select(pl.col("record").str.pad_end(80, " ")).to_series()
    destination.write_bytes(("\n".join(padded) + "\n").encode("latin-1"))
    LOGGER.info("%s: %s records, 80 bytes per record", destination.name, counts["records"])


def sftp_credentials(control_file, host_desc):
    import pandas as pd

    control = pd.read_sas(control_file, format="sas7bdat", encoding="utf-8")
    control.columns = control.columns.str.strip().str.upper()
    fields = ("HOST_IP", "SFTP_ID", "SFTP_PW")
    missing = sorted({"HOST_DESC", *fields}.difference(control.columns))
    if missing:
        raise ValueError(f"Missing SFTP control columns: {', '.join(missing)}")
    descriptions = control["HOST_DESC"].fillna("").str.strip()
    matches = control.loc[descriptions.eq(host_desc)]
    if matches.empty and host_desc == DRR_HOST_DESC:
        matches = control.loc[descriptions.str.contains(host_desc, regex=False)]
    if len(matches) != 1:
        raise ValueError(f"Expected one HOST_DESC row for {host_desc!r}; found {len(matches)}")
    row = matches.iloc[0]
    details = []
    for field in fields:
        if pd.isna(row[field]) or not str(row[field]).strip():
            raise ValueError(f"SFTP control field {field} is blank for {host_desc!r}")
        details.append(str(row[field]).rstrip())
    return tuple(details)


def run_psftp(directory, commands, credentials, host_key):
    host, username, password = credentials
    if "\n" in password or "\r" in password:
        raise ValueError("SFTP password must fit on one line for PSFTP")
    batch = directory / "transfer.sftp"
    batch.write_text("\n".join([*commands, "quit", ""]), encoding="utf-8")
    password_file = directory / "password"
    password_file.touch(mode=0o600)
    password_file.write_text(password + "\n", encoding="utf-8")
    command = ["psftp", "-batch", "-b", str(batch)]
    if host_key:
        command.extend(["-hostkey", host_key])
    endpoint = f"{username}@{host}"
    options = dict(cwd=directory, capture_output=True, text=True, errors="replace", timeout=120)
    try:
        result = subprocess.run([*command, "-pwfile", str(password_file), endpoint], **options)
        output = result.stdout + result.stderr
        if result.returncode and "-pwfile" in output and "unknown option" in output.lower():
            LOGGER.info("PSFTP version requires the legacy -pw option")
            result = subprocess.run([*command, "-pw", password, endpoint], **options)
            output = result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        raise RuntimeError("PSFTP transfer timed out") from None
    if output.strip():
        LOGGER.log(logging.ERROR if result.returncode else logging.INFO,
                   "PSFTP output:\n%s", output.replace(password, "[redacted]").rstrip())
    if result.returncode:
        raise RuntimeError(f"PSFTP transfer failed with exit code {result.returncode}")


def upload(args, reports_dir, names):
    credentials = sftp_credentials(args.sftp_control, DRR_HOST_DESC)
    with TemporaryDirectory(prefix="eibmth1a-sftp-") as directory:
        commands = [f'cd "{DRR_DIR}"']
        commands.extend(f'put "{reports_dir / name}" "{name}"' for name in names)
        run_psftp(Path(directory), commands, credentials, args.host_key)
    LOGGER.info("Uploaded both reports to DRR folder %s", DRR_DIR)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-date", type=date.fromisoformat)
    parser.add_argument("--run-time", type=time.fromisoformat, help="Singapore time override (HH:MM)")
    for label in (*TEXT_INPUTS, "kapitix", "cisdp", "dcimtbl"):
        parser.add_argument(f"--{label}", type=Path)
    parser.add_argument("--fd-dataset", type=Path,
                        help="Path to a SAS dataset with the original FD.FD schema")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--pbbdpfmt", type=Path, default=PBBDPFMT.SOURCE)
    parser.add_argument("--pbbelf", type=Path, default=PBBELF.SOURCE)
    parser.add_argument("--sas-source-encoding", default="utf-8")
    parser.add_argument("--sas-config", help="SASPy configuration name")
    parser.add_argument("--sftp-control", type=Path,
                        default=Path("/sasdata/dwh/control/ctl_dwh_sftp_info.sas7bdat"))
    parser.add_argument("--host-key", help="Verified SSH host-key fingerprint for PSFTP")
    parser.add_argument("--no-upload", action="store_true", help="Generate and validate reports locally")
    return parser.parse_args(argv)


def main(argv=None):
    args = arguments(argv)
    now = datetime.now(ZoneInfo("Asia/Singapore"))
    run_date = args.run_date or now.date()
    report_date, week = report_period(run_date)
    stamp = f"{now:%Y%m%dT%H%M%S%f}"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"EIBMTH1A.{stamp}.log"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(log_path, encoding="utf-8"),
                                  logging.StreamHandler()])
    LOGGER.info("Log file: %s", log_path)
    LOGGER.info("Run date %s, report date %s, week %d", run_date, report_date, week)
    for number, label in enumerate(TEXT_INPUTS, 1):
        if getattr(args, label) is None:
            setattr(args, label, EQ_TEXT / f"BNMTBL{number}_{report_date:%Y%m%d}.txt")
    if not check_dates(args, report_date):
        LOGGER.error("KAPITI precheck failed; exit code 77")
        return 77
    args.kapitix = args.kapitix or MIS_TEXT / f"UTMS307A_{report_date:%Y%m%d}.txt"
    args.cisdp = args.cisdp or MIS_TEXT / f"CISDEMO_DP_GDG_{report_date:%y%m%d}"
    if args.dcimtbl is None and report_date == date(2026, 11, 30):
        args.dcimtbl = EQ_TEXT / "UTDC013_20261208.txt"
    if args.dcimtbl is None:
        LOGGER.error("--dcimtbl is required for report date %s", report_date)
        return 1
    try:
        import saspy

        root = args.output_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        names = output_names(run_date, args.run_time or now.time())
        reports_dir = root / f"EIBMTH1A.{report_date:%Y%m%d}.{stamp}"
        with TemporaryDirectory(prefix=".eibmth1a-", dir=root) as directory:
            staging = Path(directory) / "publish"
            staging.mkdir()
            options = {"cfgname": args.sas_config} if args.sas_config else {}
            sas = saspy.SASsession(**options)
            try:
                raw = reports(sas, args, run_date, report_date, week,
                              Path(directory), staging / "DEPOBACK")
            finally:
                sas.endsas()
            for source, name in zip(raw, names):
                publish_report(source, staging / name, report_date)
            staging.rename(reports_dir)
        LOGGER.info("Reports and DEPOBACK: %s", reports_dir)
        if not args.no_upload:
            upload(args, reports_dir, names)
        LOGGER.info("EIBMTH1A completed")
        return 0
    except Exception:
        LOGGER.exception("EIBMTH1A failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

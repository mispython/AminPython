"""EIBWLIQP weekly liquidity and ODFR job for Public Bank."""

import argparse
import logging
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import polars as pl

import DALWPBBD
import EIBWLIQ1
import EIBWLIQ2
import EIBWLQP2
from PBBLNFMT import FORMATS as LOAN_FORMATS
from PBBDPFMT import lookup
from EIBFODFR import run

INTEGRATION = Path("/sas/deposit/dwh/integration")
LOAN_ENRICHMENT = Path("/sas/ln/dwh/enrichment")
DEPOSIT_ENRICHMENT = Path("/sas/deposit/dwh/enrichment")
OD_ROOT = Path("/dwh/dwh_m/tempsource/ln")
KAPITI_ROOT = Path("/exdwh/host/kapiti")
OUTPUT_ROOT = Path("/stgsrcsys/host/holding/pythonpas")
LOGGER = logging.getLogger(__name__)


def progress(percent, message, *details):
    LOGGER.info("%d%% " + message, percent, *details)


def paths(day, entity, od_root):
    week = {8: 1, 15: 2, 22: 3}.get(day.day, 4)
    daily = f"D{day:%d}"
    weekly = f"{day:%m}{week}"
    loan_suffix = f"{weekly}{day:%y}"
    islamic = entity == "PIBB"
    loan_dir = Path("/dwh/iln_ln" if islamic else "/dwh/ln_ln")
    kapiti = KAPITI_ROOT / ("pibb_sasdata_dly" if islamic else "sasdata_dly")
    return {
        "saving": INTEGRATION / f"INTG_DP_ACCT_SAVING_{daily}",
        "current": INTEGRATION / f"INTG_DP_ACCT_CURRENT_{daily}",
        "lncomm": LOAN_ENRICHMENT / f"ENRH_LN_COMM_{daily}",
        "ln_note": LOAN_ENRICHMENT / "enrh_ln_note.sas7bdat",
        "fd": DEPOSIT_ENRICHMENT / f"ENRH_DP_FD_CERT_{daily}",
        "loan": OD_ROOT / f"loan{weekly}.sas7bdat",
        "uloan": loan_dir / f"uloan{loan_suffix}",
        "k1": kapiti / f"k1tbl{weekly}.sas7bdat",
        "k3": kapiti / f"k3tbl{weekly}.sas7bdat",
        "od": od_root / f"{'iod' if islamic else 'od'}{day:%m}.sas7bdat",
    }


class InputReader:
    """Reuse one SASPy connection and one read-only libref per source directory."""

    def __init__(self, stack, config):
        self.stack = stack
        self.config = config
        self.session = None
        self.libraries = {}

    def __call__(self, path):
        if path.suffix.lower() == ".parquet":
            frame = pl.read_parquet(path)
        else:
            frame = self.read_sas(path)
        frame = frame.with_columns(
            pl.col(name).fill_nan(None) for name, dtype in frame.schema.items() if dtype.is_float()
        )
        return frame.rename({name: name.upper() for name in frame.columns})

    def read_sas(self, path):
        if self.session is None:
            import saspy

            options = {"cfgname": self.config} if self.config else {}
            self.session = saspy.SASsession(**options)
            self.stack.callback(self.session.endsas)
        directory = path.parent.as_posix()
        if directory not in self.libraries:
            libref = f"WLIQ{len(self.libraries) + 1:04d}"
            log = self.session.saslib(libref, path=directory, options="access=readonly")
            if any(line.lstrip().startswith(("ERROR:", "ERROR ")) for line in log.splitlines()):
                raise OSError(f"SAS LIBNAME assignment failed for {directory}: {log.strip()}")
            self.libraries[directory] = libref
        libref = self.libraries[directory]
        member = path.stem
        if not self.session.exist(member, libref=libref):
            raise FileNotFoundError(f"SAS dataset missing: {path}")
        data = self.session.sasdata2dataframe(member, libref=libref)
        if data is None:
            raise RuntimeError(f"SASPy could not read {path}: {self.session.lastlog()}")
        return pl.from_pandas(data)


def liquidity(inputs, day, institution, work):
    prepared = DALWPBBD.run(inputs["saving"], inputs["current"], day)
    for name, frame in prepared.items():
        frame.write_parquet(work / f"{name}.parquet")
    pl.DataFrame({"REPTDATE": [day], "SDESC": [institution]}).write_parquet(work / "REPTDATE.parquet")
    week = {8: 1, 15: 2, 22: 3}.get(day.day, 4)
    suffix = f"{day:%m}{week}"
    savings, current = prepared[f"SAVG{suffix}"], prepared[f"CURN{suffix}"]
    progress(40, "DALWPBBD complete. Running EIBWLIQ1.")
    sections = EIBWLIQ1.run(inputs, {"saving": savings, "current": current}, day, institution, work)
    progress(60, "EIBWLIQ1 complete. Running EIBWLIQ2 and EIBWLQP2.")
    sections.extend(EIBWLIQ2.run(inputs, day, institution, work))
    sections.extend(EIBWLQP2.run(inputs, day, institution))
    return "\n\n".join(sections) + "\n"


def execute(args, job, entity, institution, report):
    with ExitStack() as stack:
        read_input = InputReader(stack, getattr(args, "sas_config", None))
        run_reports(args, job, entity, institution, report, read_input)


def normalize_fd(frame):
    """Map the FD enrichment columns to the original SAS member fields."""
    names = {
        "CURR_BAL": "CURBAL",
        "MATURE_DT": "MATDATE",
        "OPEN_IND": "OPENIND",
        "INT_PLAN": "INTPLAN",
        "CUSTOMER_CD": "CUSTCD",
        "ACCOUNT_TYPE_CD": "ACCTTYPE",
    }
    if "MATDATE" not in frame.columns and "MATURE_DT" in frame.columns:
        maturity = pl.col("MATURE_DT")
        dtype = frame.schema["MATURE_DT"]
        if dtype.is_numeric():
            maturity = pl.lit(datetime(1960, 1, 1)) + pl.duration(seconds=maturity.cast(pl.Int64))
        frame = frame.with_columns(maturity.cast(pl.Date).alias("MATURE_DT"))
    return frame.rename({
        source: target for source, target in names.items()
        if source in frame.columns and target not in frame.columns
    })


def normalize_loan(frame):
    """Apply the confirmed rules for missing loan classification fields."""
    if "ISSDTE" not in frame.columns and "ISSUEDT" in frame.columns:
        frame = frame.rename({"ISSUEDT": "ISSDTE"})
    if "CUSTCD" not in frame.columns:
        frame = frame.with_columns(
            pl.col("CUSTCODE").cast(pl.Int64).cast(pl.String).alias("CUSTCD")
        )
    if "ACCTYPE" not in frame.columns:
        raise ValueError("TEMP.LOAN input must contain ACCTYPE")
    if "PRODCD" not in frame.columns:
        products = frame["PRODUCT"].unique().to_list()
        codes = {
            product: str(lookup({"FORMATS": LOAN_FORMATS}, "LNPROD", product))[:5]
            for product in products
        }
        frame = frame.with_columns(
            pl.col("PRODUCT").replace_strict(codes, default=None, return_dtype=pl.String).alias("PRODCD")
        )
    return frame


def normalize_uloan(frame, entity):
    if entity == "PBB" and "ACCTYPE" not in frame.columns:
        return frame.with_columns(
            pl.when(pl.col("ACCTNO").is_between(3000000000, 3999999999))
            .then(pl.lit("OD")).otherwise(pl.lit("LN")).alias("ACCTYPE")
        )
    return frame


def select_lncomm(commitments, notes, entity):
    keys = ["ACCTNO", "COMMNO"]
    assignments = (
        notes.select(
            *keys,
            pl.col("ENTITY_CD").cast(pl.String).str.strip_chars_end().alias("ENTITY_CD"),
        )
        .filter(pl.col("ENTITY_CD").is_in(["PBB", "PIBB"]))
        .unique()
    )
    ambiguous = assignments.group_by(keys).len().filter(pl.col("len") > 1)
    if not commitments.join(ambiguous, on=keys, how="semi", nulls_equal=True).is_empty():
        raise ValueError("ENRH_LN_NOTE assigns at least one LNCOMM key to both PBB and PIBB.")

    return (
        commitments.drop("ENTITY_CD", strict=False)
        .join(assignments, on=keys, how="left", maintain_order="left", nulls_equal=True)
        .filter(pl.col("ENTITY_CD") == entity)
    )


def run_reports(args, job, entity, institution, report, read_input):
    day = args.report_date or (datetime.now(ZoneInfo("Asia/Singapore")).date() - timedelta(days=1))
    progress(0, "%s started for %s. Resolving source files.", job, day)
    sources = paths(day, entity, args.od_root)
    if args.odfr_only:
        data = read_input(sources["od"])
        progress(20, "ODFR input loaded. Generating report.")
        odfr = report(pl.DataFrame({"REPTDATE": [day]}), data)
        progress(80, "ODFR report generated. Writing output.")
        args.output.write_text(odfr, encoding="utf-8")
        progress(100, "Complete. ODFR: %s", args.output)
        return

    if args.liqp_output.resolve() == args.output.resolve():
        raise ValueError("LIQP and ODFR output paths must be different")
    inputs = {}
    for name, path in sources.items():
        frame = read_input(path)
        if name in {"saving", "current", "fd", "loan"}:
            bank = pl.col("ENTITY_CD").cast(pl.String).str.strip_chars_end()
            if name == "loan" and entity == "PBB":
                frame = frame.filter(bank.fill_null("").is_in(["", "PBB"]))
            else:
                frame = frame.filter(bank == entity)
        if name == "loan":
            frame = normalize_loan(frame)
            active = frame.filter(
                ~pl.col("PAIDIND").cast(pl.String).str.strip_chars_end().fill_null("").is_in(["P", "C"])
            )
            if active.filter(pl.col("ACCTYPE").is_null() | pl.col("PRODCD").is_null()).height:
                raise ValueError(
                    f"{path}: active loan rows are missing ACCTYPE or PRODCD. "
                    "Check ACCTYPE and PRODUCT in TEMP.LOAN."
                )
        if name == "fd":
            frame = normalize_fd(frame)
        if name == "uloan":
            frame = normalize_uloan(frame, entity)
        inputs[name] = frame
    inputs["lncomm"] = select_lncomm(inputs["lncomm"], inputs.pop("ln_note"), entity)
    progress(20, "Source files loaded. Running DALWPBBD.")
    args.temp_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f"{job}-", dir=args.temp_root) as directory:
        liqp = liquidity(inputs, day, institution, Path(directory))
        odfr = report(pl.DataFrame({"REPTDATE": [day]}), inputs["od"])
    progress(80, "LIQP and ODFR reports generated. Writing outputs.")
    args.liqp_output.write_text(liqp, encoding="utf-8")
    args.output.write_text(odfr, encoding="utf-8")
    progress(100, "Complete. LIQP: %s | ODFR: %s", args.liqp_output, args.output)


def run_job(job, entity, institution, report):
    parser = argparse.ArgumentParser(description=f"Run {job}'s weekly LIQP and ODFR reports")
    parser.add_argument("--odfr-only", action="store_true", help="Run only the ODFR SAS step.")
    parser.add_argument("--sas-config", help="SASPy configuration name from sascfg_personal.py.")
    parser.add_argument("--od-root", type=Path, default=OD_ROOT)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_ROOT, help="Default report and log directory.")
    parser.add_argument("--output", type=Path, help="Override the ODFR report path.")
    parser.add_argument("--liqp-output", type=Path, help="Override the LIQP report path.")
    parser.add_argument("--temp-root", type=Path, default=Path("/host_pq/mis/temp"))
    parser.add_argument("--report-date", type=date.fromisoformat, help="Override the Singapore run date minus one day.")
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Singapore"))
    args.report_date = args.report_date or (now.date() - timedelta(days=1))
    basename = f"{job}_{args.report_date:%Y%m%d}"
    args.output = args.output or args.output_dir / f"{basename}_ODFR.txt"
    args.liqp_output = args.liqp_output or args.output_dir / f"{basename}_LIQP.txt"
    args.output_dir.mkdir(parents=True, exist_ok=True)
    log_path = args.output_dir / f"{basename}_{now:%Y%m%dT%H%M%S%f}.log"
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_log = logging.FileHandler(log_path, encoding="utf-8")
    try:
        console = logging.StreamHandler()
        handlers = (console, file_log)
        for handler in handlers:
            handler.setFormatter(formatter)
            LOGGER.addHandler(handler)
        LOGGER.setLevel(logging.INFO)
        LOGGER.propagate = False
        try:
            execute(args, job, entity, institution, report)
        except Exception as error:
            LOGGER.exception("%s failed", job)
            parser.exit(1, f"{job} failed: {error} (log: {log_path})\n")
        finally:
            for handler in handlers:
                LOGGER.removeHandler(handler)
            LOGGER.propagate = True
    finally:
        file_log.close()


if __name__ == "__main__":
    run_job("EIBWLIQP", "PBB", "PUBLIC BANK BERHAD", run)

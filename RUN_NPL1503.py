"""Run and process the monthly NPL1503 batch."""

import argparse
import csv
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import logging
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from PBBLNFMT import HPCC


SOURCE_DIR = Path("/stgsrcsys/host/ftpfiles")
OUTPUT_DIR = Path("/host_pq/mis/input/textfile")
LOG_DIR = Path("/host_pq/logs")
RESULTS = ("AMT", "CNT", "AVG")
CENT = Decimal("0.01")
ZERO = Decimal(0)
LOGGER = logging.getLogger("npl1503")


def month_end_before(value):
    return value.replace(day=1) - timedelta(days=1)


def filename(bank, family, kind, period):
    return f"SAP.{bank}.{family}.{kind}.{period:%m%y}"


def decimal_field(field, places):
    field = field.strip()
    if not field or field == b".":
        return ZERO
    value = Decimal(field.decode("ascii"))
    return value if b"." in field else value.scaleb(-places)


def read_mappings():
    products, branches = {}, {}
    for account_type, name, product_at, lob_at in (
        ("LN", "FMSLN.txt", 26, 39), ("OD", "FMSDP.txt", 16, 30)
    ):
        with (OUTPUT_DIR / name).open("rb") as source:
            for line in source:
                if not line.strip():
                    continue
                key = account_type, int(line[5:8])
                products.setdefault(key, (line[product_at:product_at + 7].decode("latin-1").strip(),
                                          line[lob_at:lob_at + 4].decode("latin-1").strip()))
    with (OUTPUT_DIR / "FMS_DRIVER_MAPPING.txt").open(encoding="latin-1", newline="") as source:
        for row in csv.reader(source):
            if row and row[1].strip():
                branches.setdefault(int(row[1][:4]), row[2].strip())
    return products, branches


def aggregate(path, report_date, mappings):
    products, branches = mappings
    totals = defaultdict(lambda: [ZERO, 0])
    missing = set()
    expected = report_date.strftime("%d/%m/%y").encode("ascii")
    with path.open("rb") as source:
        header = source.readline()[:8]
        if header != expected:
            raise ValueError(f"{path.name}: expected header {expected.decode()}, got {header!r}")
        for line in source:
            if not line.strip() or line[45:46] == b"P":
                continue
            amount = decimal_field(line[75:88], 2)
            if not amount:
                continue
            branch = int(line[:4])
            if branch > 3000:
                branch -= 3000
            account = int(line[15:25])
            product = int(line[90:93])
            branch_key = str(HPCC(branch)).strip() if 800 <= branch < 900 else f"A{branch:03d}"
            if 2500000000 <= account <= 2599999999:
                code, lob = "LTF_OT", "CORP" if product == 999 else "RETL"
            else:
                account_type = "OD" if 3000000000 <= account <= 3999999999 else "LN"
                mapping = products.get((account_type, product))
                if mapping is None:
                    missing.add((account_type, product))
                    continue
                code, lob = mapping
            if branch_key.startswith("H") and code == "LSTAFF":
                lob = "HPOP"
            if lob == "PCCC":
                if branch not in branches:
                    missing.add(("PCCC branch", branch))
                    continue
                lob = branches[branch]
            totals[branch_key, code, lob][0] += amount
            totals[branch_key, code, lob][1] += 1
    if missing:
        raise ValueError("Mapping missing for: " + ", ".join(f"{kind} {code}" for kind, code in sorted(missing)))
    LOGGER.info("Read %s; %s groups and %s eligible accounts",
                path, len(totals), sum(row[1] for row in totals.values()))
    return totals


def detail_rows(path):
    with path.open("rb") as source:
        for line in source:
            if line.startswith(b"D,"):
                yield line.rstrip(b"\r\n")


def previous_amounts(path, previous_date):
    totals = defaultdict(lambda: ZERO)
    expected = previous_date.strftime("%Y%m").encode("ascii")
    for line in detail_rows(path):
        if line[266:272] != expected:
            raise ValueError(f"{path.name} contains a record for another reporting month")
        branch = line[167:171].decode("latin-1").strip()
        if not branch.startswith("H"):
            branch = "A" + branch[:3]
        key = branch, line[233:239].decode("latin-1").strip(), line[200:204].decode("latin-1").strip()
        totals[key] += decimal_field(line[299:314], 2)
    LOGGER.info("Read %s historical groups from %s", len(totals), path)
    return totals


def position(fields, delimiter=b","):
    record = bytearray(b" " * 500)
    for offset in (35, 68, 101, 134, 167, 200, 233, 266, 299, 315, 317, 350, 383, 416):
        record[offset - 1:offset] = delimiter
    for offset, value in fields:
        encoded = str(value).encode("latin-1")
        record[offset - 1:offset - 1 + len(encoded)] = encoded
    return bytes(record)


def detail(bank, key, label, period, subtype, value, marker, kind):
    branch, product, lob = key
    if branch.startswith("A"):
        branch = branch[1:]
    numeric = f"{int(value):15d}" if kind == "CNT" else f"{value:15.2f}"
    if len(numeric) != 15:
        raise ValueError(f"{kind} value exceeds the 15-byte FMS field")
    return position(((1, "D,"), (3, bank), (36, "EXT"), (69, label), (102, subtype),
                     (135, "MYR"), (168, branch), (201, lob), (234, product),
                     (267, period), (300, numeric), (316, marker)))


def write_report(path, rows, kind):
    count = 0
    total = ZERO
    with path.open("wb") as target:
        for row in rows:
            target.write(row.ljust(500) + b"\n")
            total += decimal_field(row[299:314], 0 if kind == "CNT" else 2)
            count += 1
        if count:
            number = f"{int(total):15d}" if kind == "CNT" else f"{total:15.2f}"
            target.write(f"T,{count:10d},{number},".encode("ascii").ljust(500) + b"\n")
    LOGGER.info("%s: %s detail records, total %s", path.name, count, total)


def generate(bank, special, period, staging):
    family = "SPCL1503" if special else "FMGL1503"
    name = ("sfmsnpl" if special else "fmsnpl") + f"_{bank.lower()}.txt"
    previous = month_end_before(period)
    data = aggregate(SOURCE_DIR / name, period, read_mappings())
    historical = previous_amounts(OUTPUT_DIR / filename(bank, family, "AMT", previous), previous)
    month = period.strftime("%Y%m")
    for kind in ("AMT", "CNT"):
        label = ("C_" if kind == "CNT" else "B_") + ("IL" if special else "NPL")
        value_at = int(kind == "CNT")
        rows = (detail(bank, key, label, month, "ACTUAL", values[value_at], "Y", kind)
                for key, values in sorted(data.items()))
        write_report(staging / filename(bank, family, kind, period), rows, kind)

    average_current = defaultdict(lambda: ZERO)
    for (branch, product, lob), (amount, _) in data.items():
        average_current[branch, product[:6], lob] += amount
    def average_rows():
        for key in sorted(average_current.keys() | historical.keys()):
            average = ((average_current[key] + historical[key]) / 2).quantize(CENT, rounding=ROUND_HALF_UP)
            for subtype, marker in (("AVG", "Y"), ("ACCM_AVG", "N")):
                yield detail(bank, key, "B_IL" if special else "B_NPL",
                             month, subtype, average, marker, "AVG")
    write_report(staging / filename(bank, family, "AVG", period), average_rows(), "AVG")


def merge(bank, period, staging):
    paths = {kind: [OUTPUT_DIR / filename(bank, family, kind, period)
                    for family in ("FMGL1503", "SPCL1503")] for kind in RESULTS}
    for family in paths.values():
        for path in family:
            if not path.is_file():
                raise FileNotFoundError(path)

    def combined(kind):
        for path in paths[kind]:
            yield from detail_rows(path)

    for kind in RESULTS:
        write_report(staging / filename(bank, "FM1503", kind, period), combined(kind), kind)
    pipe = staging / filename(bank, "TM0683", "AMT", period)
    with pipe.open("wb") as target:
        for row in combined("AMT"):
            record = bytearray(row.ljust(500))
            for offset in (2, 35, 68, 101, 134, 167, 200, 233, 266, 299, 315, 317, 350, 383, 416):
                record[offset - 1] = ord("|")
            target.write(bytes(record) + b"\n")


def run_job_main(job, bank, stage):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-date", type=date.fromisoformat, help="Run date in YYYY-MM-DD")
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Singapore"))
    period = month_end_before(args.run_date or now.date())
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{job}.{now:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    LOGGER.info("Log file: %s", log_path)
    LOGGER.info("%s report date %s, output directory %s", job, period, OUTPUT_DIR)
    try:
        with TemporaryDirectory(prefix=f".{job}-", dir=OUTPUT_DIR) as tmp:
            staging = Path(tmp)
            if stage == "merge":
                merge(bank, period, staging)
            else:
                generate(bank, stage == "special", period, staging)
            for path in sorted(staging.iterdir()):
                target = OUTPUT_DIR / path.name
                path.replace(target)
                LOGGER.info("Published %s", target)
    except Exception:
        LOGGER.exception("%s failed", job)
        raise


JOB_DIR = Path(__file__).resolve().parent
JOBS = ("EIBX1503", "EIBM1503", "EIBMSPCL", "EIBMERGE", "EIIM1503", "EIIMSPCL", "EIIMERGE")
BATCH_LOGGER = logging.getLogger("RUN_NPL1503")


def run_batch(run_date):
    for index, job in enumerate(JOBS):
        BATCH_LOGGER.info("START %s", job)
        command = [sys.executable, "-u", str(JOB_DIR / f"{job}.py"),
                   "--run-date", run_date.isoformat()]
        try:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                for line in process.stdout:
                    BATCH_LOGGER.info("[%s] %s", job, line.rstrip("\r\n"))
                result = process.wait()
        except OSError:
            BATCH_LOGGER.exception("Unable to start %s", job)
            result = 1
        if result:
            BATCH_LOGGER.error("FAILED %s exit_code=%s", job, result)
            for skipped in JOBS[index + 1:]:
                BATCH_LOGGER.info("SKIPPED %s", skipped)
            return result if result > 0 else 128 - result
        BATCH_LOGGER.info("SUCCESS %s", job)
    BATCH_LOGGER.info("SUCCESS all %s jobs", len(JOBS))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-date", type=date.fromisoformat, help="Run date in YYYY-MM-DD")
    args = parser.parse_args()

    now = datetime.now(ZoneInfo("Asia/Singapore"))
    run_date = args.run_date or now.date()
    report_date = run_date.replace(day=1) - timedelta(days=1)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"RUN_NPL1503.{now:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    BATCH_LOGGER.info("Log file: %s", log_path)
    BATCH_LOGGER.info("Run date %s, report date %s", run_date, report_date)
    return run_batch(run_date)


if __name__ == "__main__":
    raise SystemExit(main())

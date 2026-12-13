"""Calculate the EIBMTH1A report period and validate KAPITI dates."""

import argparse
import csv
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
from zoneinfo import ZoneInfo


LOG_DIR = Path("/host_pq/logs")
LOGGER = logging.getLogger("EIBMTH1A_PRECHECK")
TEXT_INPUTS = ("kapiti1", "kapiti2", "kapiti3")


def report_period(run_date):
    """Return the shared LOAN, DEPOSIT and FD report date and week."""
    if run_date.day <= 8:
        return run_date.replace(day=1) - timedelta(days=1), 4
    if run_date.day <= 15:
        return run_date.replace(day=8), 1
    if run_date.day <= 22:
        return run_date.replace(day=16), 2
    return run_date.replace(day=22), 3


def kapiti_report_date(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        record = next(csv.reader(source, delimiter="|"), [])
    field = record[0].strip() if record else ""
    if len(field) != 8 or not field.isascii() or not field.isdigit():
        raise ValueError("Expected YYYYMMDD in the first pipe-delimited field")
    return datetime.strptime(field, "%Y%m%d").date()


def check_dates(args, expected):
    valid = True
    for label in TEXT_INPUTS:
        path = getattr(args, label)
        try:
            actual = kapiti_report_date(path)
        except (OSError, ValueError, OverflowError) as error:
            LOGGER.error("%s: cannot read %s: %s", label.upper(), path, error)
            valid = False
            continue
        if actual != expected:
            LOGGER.error("%s: %s has date %s; expected %s", label.upper(), path, actual, expected)
            valid = False
        else:
            LOGGER.info("%s: %s matches %s", label.upper(), path, expected)
    return valid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for label in TEXT_INPUTS:
        parser.add_argument(f"--{label}", type=Path, required=True,
                            help=f"Path to the {label.upper()} text extract")
    parser.add_argument("--run-date", type=date.fromisoformat, help="Run date in YYYY-MM-DD")
    args = parser.parse_args()

    now = datetime.now(ZoneInfo("Asia/Singapore"))
    run_date = args.run_date or now.date()
    expected, week = report_period(run_date)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"EIBMTH1A_PRECHECK.{now:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    LOGGER.info("Log file: %s", log_path)
    LOGGER.info("Run date %s; LOAN/DEPOSIT/FD REPTDATE %s, week %d", run_date, expected, week)
    if not check_dates(args, expected):
        LOGGER.error("EIBMTH1A precheck failed; exit code 77")
        return 77
    LOGGER.info("EIBMTH1A precheck passed for all three KAPITI inputs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

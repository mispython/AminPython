"""Run the monthly NPL1503 jobs in order and record each job's status."""

import argparse
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo


JOB_DIR = Path(__file__).resolve().parent
LOG_DIR = Path("/host_pq/logs")
JOBS = ("EIBX1503", "EIBM1503", "EIBMSPCL", "EIBMERGE", "EIIM1503", "EIIMSPCL", "EIIMERGE")
LOGGER = logging.getLogger("RUN_NPL1503")


def run_batch(run_date):
    for index, job in enumerate(JOBS):
        LOGGER.info("START %s", job)
        command = [sys.executable, "-u", str(JOB_DIR / f"{job}.py"),
                   "--run-date", run_date.isoformat()]
        try:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                for line in process.stdout:
                    LOGGER.info("[%s] %s", job, line.rstrip("\r\n"))
                result = process.wait()
        except OSError:
            LOGGER.exception("Unable to start %s", job)
            result = 1
        if result:
            LOGGER.error("FAILED %s exit_code=%s", job, result)
            for skipped in JOBS[index + 1:]:
                LOGGER.info("SKIPPED %s", skipped)
            return result if result > 0 else 128 - result
        LOGGER.info("SUCCESS %s", job)
    LOGGER.info("SUCCESS all %s jobs", len(JOBS))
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
    LOGGER.info("Log file: %s", log_path)
    LOGGER.info("Run date %s, report date %s", run_date, report_date)
    return run_batch(run_date)


if __name__ == "__main__":
    raise SystemExit(main())

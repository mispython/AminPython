"""Download EIBMTH1A's BNMTBLX input from Fusion Kondor."""

import argparse
from datetime import date, datetime
import logging
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from EIBMTH1A import MIS_TEXT, run_psftp, sftp_credentials
from EIBMTH1A_PRECHECK import LOG_DIR, report_period


HOST_DESC = "Fusion Kondor"
REMOTE_DIR = PurePosixPath("/finastra/InterfaceFiles/output/PBB/EDW")
CONTROL_FILE = Path("/sasdata/dwh/control/ctl_dwh_sftp_info.sas7bdat")
LOGGER = logging.getLogger("DOWNLOAD_UTMS307A")


def download(report_date, remote_path, control_file, host_key):
    filename = f"UTMS307A_{report_date:%Y%m%d}.txt"
    destination = MIS_TEXT / filename
    remote_path = remote_path or str(REMOTE_DIR / filename)
    if any(char in remote_path for char in ('"', "\r", "\n", "\0")):
        raise ValueError("Remote path contains a quote or control character")
    credentials = sftp_credentials(control_file, HOST_DESC)
    destination.parent.mkdir(parents=True, exist_ok=True)
    LOGGER.info("Downloading %s from %s to %s", remote_path, HOST_DESC, destination)
    with TemporaryDirectory(prefix=".utms307a-", dir=destination.parent) as directory:
        directory = Path(directory)
        staged = directory / filename
        run_psftp(directory, [f'get "{remote_path}" "{staged}"'], credentials, host_key)
        size = staged.stat().st_size
        if not size:
            raise ValueError(f"Downloaded {filename} is empty")
        staged.replace(destination)
    LOGGER.info("Downloaded %s bytes to %s", size, destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-date", type=date.fromisoformat,
                        help="Override the EIBMTH1A report date (YYYY-MM-DD)")
    parser.add_argument("--remote-path",
                        help=f"Override the remote file path under {REMOTE_DIR}")
    parser.add_argument("--sftp-control", type=Path, default=CONTROL_FILE)
    parser.add_argument("--host-key", help="Verified SSH host-key fingerprint for PSFTP")
    args = parser.parse_args(argv)

    now = datetime.now(ZoneInfo("Asia/Singapore"))
    report_date = args.report_date or report_period(now.date())[0]
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"DOWNLOAD_UTMS307A.{now:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(log_path, encoding="utf-8"),
                                  logging.StreamHandler()])
    LOGGER.info("Log file: %s", log_path)
    LOGGER.info("Report date: %s", report_date)
    try:
        download(report_date, args.remote_path, args.sftp_control, args.host_key)
    except Exception:
        LOGGER.exception("DOWNLOAD_UTMS307A failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

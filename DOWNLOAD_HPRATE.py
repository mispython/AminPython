"""DOWNLOAD_HPRATE: download PBB and PIBB recovery rates from eCCRIS."""

import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


CONTROL_FILE = Path("/sasdata/dwh/control/ctl_dwh_sftp_info.sas7bdat")
HOST_DESC = "eCCRIS Server (svccr001)"
DRR_HOST_DESC = "Data Report Repository (DRR)"
DRR_TEST_FILE = ("/FD-MA/LOAN/BTLIMIT.TXT", "BTLIMIT_DRR_TEST.TXT")
REMOTE_FILES = {
    "pbb": "/ftp/Upload/HPRECOVERYRATE",
    "pibb": "/ftp/UploadI/IHPRECOVERYRATE",
}
OUTPUT_DIR = Path("/host_pq/mis/input/textfile")


def connection_details(control_file, host_desc):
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


def run_psftp(directory, commands, credentials, host_key=None):
    host, username, password = credentials
    batch = directory / "transfer.sftp"
    batch.write_text("\n".join([*commands, "quit", ""]), encoding="ascii")
    if "\n" in password or "\r" in password:
        raise ValueError("SFTP password must fit on one line for PSFTP")
    password_file = directory / "password"
    password_file.write_text(password + "\n", encoding="utf-8")
    command = ["psftp", "-batch", "-b", str(batch)]
    if host_key:
        command.extend(["-hostkey", host_key])
    endpoint = f"{username}@{host}"
    try:
        result = subprocess.run(
            [*command, "-pwfile", str(password_file), endpoint],
            cwd=directory, capture_output=True, text=True, errors="replace", timeout=120,
        )
        output = result.stdout + result.stderr
        if result.returncode and "-pwfile" in output and "unknown option" in output.lower():
            print("PSFTP version requires the legacy -pw option", flush=True)
            result = subprocess.run(
                [*command, "-pw", password, endpoint],
                cwd=directory, capture_output=True, text=True, errors="replace", timeout=120,
            )
            output = result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        raise RuntimeError("PSFTP transfer timed out") from None
    if output:
        print(output.replace(password, "[redacted]"), end="", flush=True)
    if result.returncode:
        raise RuntimeError(f"PSFTP transfer failed with exit code {result.returncode}")


def download(args):
    default_host = DRR_HOST_DESC if args.test_drr else HOST_DESC
    credentials = connection_details(args.sftp_control, args.host_desc or default_host)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    selected = [
        (remote, remote.rsplit("/", 1)[-1])
        for bank, remote in REMOTE_FILES.items()
        if args.bank in ("both", bank)
    ]
    if args.test_drr:
        selected = [DRR_TEST_FILE]
    with TemporaryDirectory(prefix=".hprecoveryrate-", dir=args.output_dir.resolve()) as directory:
        directory = Path(directory)
        names = [name for _, name in selected]
        commands = [f"get {remote} {name}" for remote, name in selected]
        run_psftp(directory, commands, credentials, args.host_key)
        for name in names:
            if not (directory / name).is_file() or (directory / name).stat().st_size == 0:
                raise IOError(f"PSFTP did not download a non-empty {name}")
        for name in names:
            output = args.output_dir / name
            (directory / name).replace(output)
            print(f"Downloaded {output.stat().st_size} bytes to {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-desc",
                        help="Override HOST_DESC from the SFTP control file")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--test-drr", dest="test_drr", action="store_true",
                        help="Download the existing EIBMBTMY file from DRR")
    target.add_argument("--eccris", dest="test_drr", action="store_false",
                        help="Download the recovery rate files from eCCRIS (default)")
    parser.set_defaults(test_drr=False)
    parser.add_argument("--sftp-control", type=Path, default=CONTROL_FILE)
    parser.add_argument("--host-key", help="Verified SSH host-key fingerprint for PSFTP")
    parser.add_argument("--bank", choices=("both", "pbb", "pibb"), default="both")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    download(parser.parse_args())


if __name__ == "__main__":
    main()

"""Send the CCAP reports and CCRIS extracts to their original destinations."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from DOWNLOAD_HPRATE import CONTROL_FILE, DRR_HOST_DESC, HOST_DESC, connection_details, run_psftp


REPORT_DIR = Path("/host_pq/mis/output/report/CCAP")
DESTINATIONS = {
    "ccris": (HOST_DESC, "/ftp/Download", {
        "SAP.PBB.FSAS5.TEXT": "fsas5.txt",
        "SAP.PIBB.FSAS5.TEXT": "ifsas5.txt",
    }),
    "drr": (DRR_HOST_DESC, "HPCC/MFRS", {
        "SAP.PBB.CAPBRCH.TEXT": "CAP.TXT",
        "SAP.PBB.CAPBRCH.STAFF.TEXT": "CAP_STAFF.TXT",
        "SAP.PBB.CAPCAMP.STAFF.TEXT": "CAPROVI_STAFF.TXT",
        "SAP.PBB.CAPCAMP.TEXT": "CAPROVI.TXT",
        "SAP.PIBB.CAPBRCH.TEXT": "ICA.TXT",
        "SAP.PIBB.CAPCAMP.TEXT": "ICAPROVI.TXT",
        "SAP.PBB.CAPCATE.TEXT": "SCAP.TXT",
        "SAP.PBB.CAPCATE.STAFF.TEXT": "SCAP_STAFF.TXT",
        "SAP.PIBB.CAPCATE.TEXT": "SICAP.TXT",
        "SAP.PIBB.CAPBRCH.STAFF.TEXT": "ICA_STAFF.TXT",
        "SAP.PIBB.CAPCAMP.STAFF.TEXT": "ICAPROVI_STAFF.TXT",
        "SAP.PIBB.CAPCATE.STAFF.TEXT": "SICAP_STAFF.TXT",
    }),
}


def upload(args):
    targets = [(key, *value) for key, value in DESTINATIONS.items()
               if args.destination in ("both", key)]
    missing = [
        str(REPORT_DIR / source)
        for _, _, _, files in targets
        for source in files
        if not (REPORT_DIR / source).is_file()
    ]
    if missing:
        raise FileNotFoundError("Missing CCAP outputs:\n" + "\n".join(missing))

    for key, host_desc, remote_directory, files in targets:
        credentials = connection_details(args.sftp_control, host_desc)
        commands = [f"cd {remote_directory}"]
        commands.extend(f'put "{REPORT_DIR / source}" "{remote}"'
                        for source, remote in files.items())
        host_key = args.ccris_host_key if key == "ccris" else args.drr_host_key
        print(f"Sending {len(files)} files to {host_desc}: {remote_directory}", flush=True)
        with TemporaryDirectory(prefix=".ftpm2cap-") as directory:
            run_psftp(Path(directory), commands, credentials, host_key)
        print(f"Sent {len(files)} files to {host_desc}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", choices=("both", "ccris", "drr"), default="both")
    parser.add_argument("--sftp-control", type=Path, default=CONTROL_FILE)
    parser.add_argument("--ccris-host-key", help="Verified eCCRIS SSH host-key fingerprint")
    parser.add_argument("--drr-host-key", help="Verified DRR SSH host-key fingerprint")
    upload(parser.parse_args())


if __name__ == "__main__":
    main()

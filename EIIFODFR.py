"""SAS member EIIFODFR, included by the EIIWLIQP JCL."""

from EIBFODFR import cli, current_rows, render


def run(report_dates, overdrafts):
    date, rows = current_rows(report_dates, overdrafts)
    return render("EIIFODFR", "PUBLIC ISLAMIC BANK BERHAD", date, rows)


if __name__ == "__main__":
    cli(run)

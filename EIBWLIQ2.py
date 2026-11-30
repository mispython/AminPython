"""EIBWLIQ2 month-end contractual runoff member."""

import polars as pl

import PBBLNFMT
import PBBDPFMT
import PBBELF
import KALMLIQS
import KALMLIQ3
from EIBWLIQ1 import treasury
from DALWPBBD import month_end, report_section, summarize_notes
from EIBWLIQ1 import fd_notes
from EIBWLIQ1 import loan_notes

MEMBER = "EIBWLIQ2"


def run(inputs, day, institution, work):
    PBBELF.write_tables(work)
    reference = month_end(day)
    loans = loan_notes(inputs["loan"], day, reference, "runoff")
    fd = fd_notes(inputs["fd"], reference, runoff=True)
    note = pl.concat([summarize_notes(loans), summarize_notes(fd)])
    ktbl = treasury(KALMLIQS.run(inputs["k1"], inputs["k3"]), reference, runoff=True)
    KALMLIQ3.run(inputs["k3"], day, reference).write_parquet(work / "EIBWLIQ2_K3TBL3.parquet")
    return [
        report_section(note, MEMBER, institution, day, "BREAKDOWN BY BEHAVIOURAL MATURITY PROFILE (PART 1-RM)", part="1-RM"),
        report_section(note, MEMBER, institution, day, "BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE (PART 2-RM)", part="2-RM"),
        report_section(ktbl, MEMBER, institution, day, "BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE", treasury=True),
        report_section(note, MEMBER, institution, day, "BREAKDOWN BY BEHAVIOURAL MATURITY PROFILE (PART 1-FCY)", part="1-FC"),
    ]


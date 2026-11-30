"""EIBWLQP2 month-end contractual runoff for term loans."""

import PBBLNFMT
import PBBDPFMT
from DALWPBBD import month_end, report_section, summarize_notes
from EIBWLIQ1 import loan_notes

MEMBER = "EIBWLQP2"


def run(inputs, day, institution):
    note = summarize_notes(loan_notes(inputs["loan"], day, month_end(day), "part2"))
    return [
        report_section(note, MEMBER, institution, day, "BREAKDOWN BY BEHAVIOURAL MATURITY PROFILE (PART 2-RM)", part="2-RM"),
        report_section(note, MEMBER, institution, day, "BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE (PART 2-FCY)", part="2-FC"),
    ]

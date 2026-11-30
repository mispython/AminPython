"""Month-end KAPITI repo sale proceeds."""

from KALMLIQ1 import run as repo_proceeds
from DALWPBBD import amounts, remaining, under_week


def run(k3, report_date, runoff):
    return amounts([
        (part, item, 0.1 if under_week(maturity, runoff) else remaining(maturity, runoff), amount)
        for part, item, maturity, amount in repo_proceeds(k3, report_date).iter_rows()
    ])

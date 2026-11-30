"""EIBWLIQ1 weekly liquidity SAS member."""

from datetime import timedelta
from itertools import groupby

import polars as pl

import KALMLIQS
import KALMLIQ1
import PBBELF
import PBBDPFMT
from PBBLNFMT import FORMATS as LOAN_FORMATS
from PBBDPFMT import lookup
from PBBDPFMT import FORMATS as DEPOSIT_FORMATS
from DALWPBBD import (
    PERSONAL, amounts, arithmetic, calendar_date, days_in_month, remaining,
    report_section, sas_date, summarize_notes, text, under_week,
)

FCY = set(range(800, 815)) | set(range(851, 861))


def advance(bill, issue, payfreq, frequency):
    if payfreq == "6":
        return bill + timedelta(days=14)
    if not frequency or issue is None:
        raise ValueError(f"Loan schedule cannot advance for PAYFREQ={payfreq!r}")
    year, month = divmod(bill.year * 12 + bill.month - 1 + frequency, 12)
    return bill.replace(year=year, month=month + 1, day=min(issue.day, days_in_month(year, month + 1)))


def loan_notes(loans, day, reference, mode):
    rows = []
    for row in loans.sort("ACCTNO", maintain_order=True).iter_rows(named=True):
        product, code = row["PRODUCT"], text(row["PRODCD"])
        account_type = text(row["ACCTYPE"])
        if text(row["PAIDIND"]) in {"P", "C"} or not (code.startswith("34") or product in (225, 226)):
            continue
        if mode != "part2" and account_type == "OD" and product in (151, 152, 181):
            continue
        person = text(row["CUSTCD"]) in PERSONAL
        balance = row["BALANCE"]
        if account_type == "OD" and mode != "part2":
            item = "A1.07" if person else "A1.03"
            if mode == "weekly" and code == "34240":
                item = "A1.08B" if person else "A1.04A"
            rows.append(("2-RM", item, 0.1, balance))
        if mode == "runoff" and code == "34240":
            rows.append(("1-RM", "A1.08B" if person else "A1.04A", 0.1, balance))
        if account_type != "LN":
            continue
        prod = lookup({"FORMATS": LOAN_FORMATS}, "LIQPFMT", product)
        item_prefix = "A2." if mode == "part2" else "A1."
        if product in FCY:
            item = {"FL": "B1.01", "RC": "B1.02"}.get(prod)
        elif product == 100:
            item = item_prefix + "05"
        elif person:
            item = item_prefix + {"HL": "05", "RC": "08A"}.get(prod, "08")
        else:
            item = item_prefix + {"FL": "01", "HL": "01", "RC": "02"}.get(prod, "04")
        currency = "FC" if product in FCY else "RM"
        expiry, bill, issue = (sas_date(row[name]) for name in ("EXPRDATE", "BLDATE", "ISSDTE"))
        days = (day - bill).days if bill is not None and bill.year >= 1960 and bill != sas_date(0) else None
        stressed = (days is not None and days > 89) or row["LOANSTAT"] != 1

        def emit(maturity, value):
            if mode == "weekly":
                rows.append((f"2-{currency}", item, maturity, value))
                rows.append((f"1-{currency}", item, 13 if stressed else maturity, value))
            elif mode == "runoff":
                rows.append((f"1-{currency}", item, 13 if stressed else maturity, value))
            else:
                rows.append((f"2-{currency}", item, 0.1 if stressed else maturity, value))

        if mode != "weekly" and (expiry is None or expiry <= reference):
            rem = None
        elif under_week(expiry, reference):
            rem = 0.1
        else:
            freq = text(row["PAYFREQ"])
            months = {"1": 1, "2": 3, "3": 6, "4": 12}.get(freq)
            payment = row["PAYAMT"]
            payment = max(payment, 0) if payment is not None else 0
            if freq in {"5", "9", ""} or product in (350, 910, 925):
                bill = expiry
            elif bill is None or bill <= sas_date(0):
                bill = issue
                while bill is not None and bill <= day:
                    bill = advance(bill, issue, freq, months)
            if bill is None or bill > expiry or balance is None or balance <= payment:
                bill = expiry
            while bill <= expiry:
                rem = remaining(bill, reference)
                if mode != "weekly":
                    rem = None if bill <= reference else (0.1 if under_week(bill, reference) else rem)
                if bill == expiry or (rem is not None and rem > (12 if mode == "weekly" else 1)):
                    break
                if mode == "weekly" and rem > 0.255 and under_week(bill, day):
                    rem = 0.255
                emit(rem, payment)
                balance = arithmetic(lambda x, y: x - y, balance, payment)
                bill = advance(bill, issue, freq, months)
                if bill > expiry or balance is None or balance <= payment:
                    bill = expiry
        emit(rem, balance)
    return amounts(rows)


PLAN_GROUPS = [
    ({429,470,471,472,473,474,475,540,560,751,752,753,754}, "B1.18", "B1.17"),
    ({432,488,489,490,491,492,493,543,563}, "B1.20", "B1.19"),
    ({435,546,554,555,556,557,558,559,566}, "B1.26", "B1.25"),
    ({431,542,562,482,483,484,485,486,487,759,760,761,762}, "B1.30", "B1.29"),
]


def fd_notes(fd, reference, *, runoff=False):
    rows = []
    for row in fd.iter_rows(named=True):
        amount = row["CURBAL"]
        if amount is None or amount <= 0:
            continue
        maturity = calendar_date(row["MATDATE"])
        if runoff and (maturity is None or maturity <= reference):
            continue
        rem = 0.1 if text(row["OPENIND"]) == "D" or under_week(maturity, reference) else remaining(maturity, reference)
        plan = row["INTPLAN"]
        code = lookup({"FORMATS": DEPOSIT_FORMATS}, "FDPROD", plan)
        person = row["CUSTCD"] in (77,78,95,96)
        if code == "42630":
            part = "2-RM" if runoff else "2-F$"
            rows.append((part, "B1.15" if person else "B1.12", rem, amount))
            if not runoff:
                rows.extend((part, individual if person else corporate, rem, amount)
                            for plans, individual, corporate in PLAN_GROUPS if plan in plans)
        else:
            item = "A1.15" if person else "A1.12"
            if code == "42132" and row["ACCTTYPE"] not in (315,394):
                item += "A"
            rows.append(("2-RM", item, rem, amount))
    return amounts(rows)


def deposit_notes(saving, current, raw_current, current_products):
    savings = [
        ("2-RM", "A1.16" if text(row["CUSTCD"]) in PERSONAL else "A1.13", 0.1, row["CURBAL"])
        for row in saving.iter_rows(named=True) if text(row["PRODCD"]) != "N"
    ]
    currents = [
        ("2-RM", "A1.17" if text(row["CUSTCD"]) in PERSONAL else "A1.14", 0.1, row["CURBAL"])
        for row in current.iter_rows(named=True)
        if row["PRODUCT"] in current_products and text(row["PRODCD"])[:3] in {"421", "423"}
    ]
    foreign = []
    by_currency = {400: (22,21), 403: (24,23), 406: (28,27), 402: (32,31), 440: (22,21)}
    for row in raw_current.iter_rows(named=True):
        product = row["PRODUCT"]
        person = row["CUSTCODE"] in (77,78,95,96)
        if product in set(range(400,411)) | set(range(440,445)):
            foreign.append(("2-F$", "B1.16" if person else "B1.13", 0.1, row["CURBAL"]))
        if product in by_currency:
            items = by_currency[product]
            foreign.append(("2-F$", f"B1.{items[0 if person else 1]}", 0.1, row["CURBAL"]))
    return tuple(map(amounts, (savings, currents, foreign)))


MEMBER = "EIBWLIQ1"
SPECIAL = {"34190", "34690"}


def sas_commitments(approved, commitments):
    def key(row):
        return row["ACCTNO"], row["COMMNO"]

    right = {key: list(group) for key, group in groupby(commitments, key)}
    for group_key, group in groupby(approved, key):
        left_rows, right_rows = list(group), right.get(group_key, [])
        values = {}
        for index in range(max(len(left_rows), len(right_rows))):
            if index < len(left_rows):
                values.update(left_rows[index])
            if index < len(right_rows):
                values.update(right_rows[index])
            if index == 0 or text(values["PRODCD"]) not in SPECIAL:
                yield values.copy()


def undrawn(loans, undrawn_loans, commitments, day):
    selected = [
        row for row in loans.sort(["ACCTNO", "NOTENO"], maintain_order=True).iter_rows(named=True)
        if text(row["PAIDIND"]) not in {"P", "C"}
        and not (text(row["ACCTYPE"]) == "OD" and row["PRODUCT"] in (151, 152, 181))
    ]
    committed = sorted((row for row in selected if (row["COMMNO"] or 0) > 0), key=lambda r: (r["ACCTNO"], r["COMMNO"]))
    other = sorted((row for row in selected if (row["COMMNO"] or 0) <= 0),
                   key=lambda r: (r["ACCTNO"], r["APPRLIM2"] is not None, r["APPRLIM2"], r["COMMNO"] or 0))
    kept = list(sas_commitments(committed, commitments.sort(["ACCTNO", "COMMNO"], maintain_order=True).iter_rows(named=True)))
    for _, group in groupby(other, lambda r: (r["ACCTNO"], r["APPRLIM2"])):
        rows = list(group)
        meets = lambda row: row["BALANCE"] is not None and (
            row["APPRLIM2"] is None or row["BALANCE"] >= row["APPRLIM2"]
        )
        duplicate = any(text(row["PRODCD"]) in SPECIAL and meets(row) for row in rows[1:])
        kept.extend(row for index, row in enumerate(rows) if text(row["PRODCD"]) not in SPECIAL
                    or (meets(row) if duplicate else index == 0))
    kept.extend(
        row for row in undrawn_loans.iter_rows(named=True)
        if not (row["ACCTNO"] is not None and 3000000000 <= row["ACCTNO"] <= 3999999999
                and row["PRODUCT"] in (151, 152, 181))
    )
    result, part = [], "2-RM"
    for row in sorted(kept, key=lambda r: (r["ACCTNO"] is not None, r["ACCTNO"])):
        code = text(row["PRODCD"])
        if not (code.startswith("34") or row["PRODUCT"] in (225, 226)):
            continue
        if text(row["ACCTYPE"]) == "LN":
            maturity = sas_date(row["EXPRDATE"])
            item = {"34190": "A1.26", "34690": "B2.26", "34600": "B2.28"}.get(code, "A1.28")
        else:
            approval = sas_date(row["APPRDATE"])
            maturity = approval + timedelta(days=365) if approval else None
            item = "A1.28A" if code == "34240" else "A1.25"
        if code in {"34600", "34690"}:
            part = "2-FC"
        result.append((part, item, 0.1 if under_week(maturity, day) else remaining(maturity, day), row["UNDRAWN"]))
    return amounts(result)


def distribution(k1, k3):
    rows = []
    for r in k1.iter_rows(named=True):
        if (text(r["GWCCY"]), text(r["GWMVT"]), text(r["GWMVTS"])) == ("MYR", "P", "M") and (
            not text(r["GWCTP"]).startswith("B") and text(r["GWDLP"])[1:3] in {"MI", "MT"}
        ):
            rows.append(("NON-INTERBANK REPOS", text(r["GWSHN"])[:24], r["GWBALC"]))
    for r in k3.iter_rows(named=True):
        if (not text(r["UTCTP"]).startswith("B") and text(r["UTREF"]) in {"PFD", "PLD", "PSD", "PZD"}
            and text(r["UTSTY"]) in {"IFD", "ILD", "ISD", "IZD", "IZP"}):
            rows.append(("NON-INTERBANK NIDS", (str(r["UTCUS"] or "") + str(r["UTCLC"] or ""))[:24],
                         arithmetic(lambda a, b: a - b, r["UTAMOC"], r["UTDPF"])))
    return (pl.DataFrame(rows, schema={"CAT": pl.String, "NAME": pl.String, "AMOUNT": pl.Float64}, orient="row")
            .filter(pl.col("NAME").str.strip_chars() != "").group_by("CAT", "NAME").agg(pl.col("AMOUNT").sum()))


def treasury(rows, reference, *, runoff=False):
    return amounts([
        (part, item, 0.1 if under_week(maturity, reference) else remaining(maturity, reference), amount)
        for part, item, maturity, amount in rows.iter_rows()
        if item and (not runoff or (maturity and maturity > reference))
    ])


def fcyfd(note):
    rows = []
    for _, item, rem, amount in note.filter(pl.col("PART") == "2-F$").iter_rows():
        if item in {"B1.13", "B1.16"}:
            code = "9631309010000Y" if item == "B1.13" else "9631308010000Y"
        elif item in {"B1.12", "B1.15"}:
            band = next((i for i, cap in enumerate((0.255, 1, 3, 6, 12), 1) if rem <= cap), 6)
            code = f"963110{9 if item == 'B1.12' else 8}0{band}0000Y"
        else:
            continue
        rows.append((code, amount))
    table = (pl.DataFrame(rows, schema={"BICCODE": pl.String, "AMOUNT": pl.Float64}, orient="row")
             .group_by("BICCODE").agg(pl.col("AMOUNT").sum()).sort("BICCODE"))
    return "\n".join(["BICCODE\tAMOUNT", *(f"{code}\t{amount:,.2f}" for code, amount in table.iter_rows()),
                      f"TOTAL\t{table['AMOUNT'].sum():,.2f}"])


def run(inputs, prepared, day, institution, work):
    PBBELF.write_tables(work)
    notes = loan_notes(inputs["loan"], day, day, "weekly")
    fd = fd_notes(inputs["fd"], day)
    sa, ca, fcy = deposit_notes(prepared["saving"], prepared["current"], inputs["current"],
                               set(PBBDPFMT.MACROS["CURX"]) | {53, 63, 103})
    unote = undrawn(inputs["loan"], inputs["uloan"], inputs["lncomm"], day)
    notes = pl.concat([summarize_notes(part) for part in (notes, fd, sa, ca, fcy, unote)])
    kapiti = KALMLIQS.run(inputs["k1"], inputs["k3"])
    KALMLIQ1.run(inputs["k3"], day).write_parquet(work / "EIBWLIQ1_K3TBL3.parquet")
    distribution(inputs["k1"], inputs["k3"]).write_parquet(work / "EIBWLIQ1_K1TBL.parquet")
    ktbl = treasury(kapiti, day)

    def render(title, **options):
        return report_section(notes, MEMBER, institution, day, title, **options)

    return [
        render("BREAKDOWN BY BEHAVIOURAL MATURITY PROFILE (PART 1-RM)", part="1-RM", exclude=("B1.12","B1.15")),
        render("BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE (PART 2-RM)", part="2-RM", exclude=("B2.26","B2.28")),
        render("BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE (PART 2-F$)", part="2-F$"),
        report_section(ktbl, MEMBER, institution, day, "BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE", treasury=True),
        fcyfd(notes),
        render("BREAKDOWN BY BEHAVIOURAL MATURITY PROFILE (PART 1-FCY)", part="1-FC"),
        render("BREAKDOWN BY PURE CONTRACTUAL MATURITY PROFILE (PART 2-FCY)", part="2-FC"),
    ]


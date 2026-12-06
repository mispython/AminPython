"""EIIMCCAP: standalone monthly PIBB CAP job."""

import argparse
from datetime import date, datetime, timedelta
from decimal import Decimal
import logging
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


NPL_ROOT = Path("/exdwh/host/ln/npl_hp_sasdata")
RATE_DIR = Path("/host_pq/mis/input/textfile")
BRANCH_FORMAT = Path("/dwh/ftp/batch/PBBELF.txt")
BRCHCD_DEFINITION = re.compile(
    r"""(?imx)^[\t ]*value\s+brchcd\b
    (?: /\*[\s\S]*?\*/ | '(?:[^']|'')*' | "(?:[^"]|"")*" | [^;/'"] | /(?!\*) )*
    ;"""
)
WRITE_OFF = Path("/host_pq/mis/input/WRI2OFF.txt")
BANK_INPUTS = {
    "pbb": (Path("/dwh/ln_hp"), Path("/dwh/ln_ln"), Path("/dwh/cris_t76"), ""),
    "pibb": (Path("/dwh/iln_hp"), Path("/dwh/iln_ln"), Path("/dwh/icrs_t76"), "i"),
}
RATE_PATTERN = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
REPORT_DIR = Path("/host_pq/mis/output/report/CCAP")
LOG_DIR = Path("/host_pq/logs")
SAS_EPOCH = date(1960, 1, 1)
LOGGER = logging.getLogger("ccap")
PRODUCTS = {"pbb": ((700, 705, 720, 725, 380, 381), (15, 20, 71, 72)),
            "pibb": ((128, 130, 131, 132), (103, 104, 107, 108))}
REASSIGN = {"pbb": {8044: 902, 8048: 903}, "pibb": {4048: 903, 4043: 906}}
KEYS = ["ACCTNO", "NOTENO"]
AGING_FIELDS = [*KEYS, "DAYARR", "BORSTAT", "USER5", "PAIDIND"]
ACCOUNT_FIELDS = [*AGING_FIELDS, "BALANCE", "PRODUCT", "BRANCH", "COSTCTR", "VINNO", "MARKETVL"]
OPEN_FIELDS = [*KEYS, "CAP", "CATEGORY", "PRODUCT", "BRANCH", "BRANCHABBR"]
MOVEMENT_FIELDS = ["BALANCE", "OPEN_BALANCE", "SUSPEND", "WRBACK", "WRIOFF_BAL", "CAP", "NET"]
AGES = ("CURRENT", "1-2 MTHS", "3-5 MTHS", "6-11 MTHS", ">=12 MTHS", "IRREGULAR",
        "REPOSSESSED <12 MTHS", "REPOSSESSED >=12 MTHS", "DEFICIT")
SCENARIOS = ("CONTINUE PAYING", "SUCCESSFUL REPOSSESSION", "NOT REPOSSESSED YET",
             "- 3-5 MONTHS IN ARREARS", "- >6-11 MONTHS IN ARREARS", "- OTHERS")
DEFAULT_RATES = {
    "pbb": ((99.63, .23, .14, .06, .07, .01), (93.09, 4.06, 2.85, .91, 1.12, .82),
            (0, 60.22, 39.78, 5.43, 5.92, 28.43), (0, 33.59, 66.41, 1.38, 2.44, 62.59)),
    "pibb": ((99.52, .31, .17, .08, .08, .01), (92.73, 4.26, 3.01, .99, 1.17, .85),
             (0, 62.27, 37.73, 6.43, 6.36, 24.94), (0, 34.91, 65.09, 1.85, 2.04, 61.20)),
}


def read_recovery_ratio(path):
    """Read one recovery rate using the source job's column-one 6.2 informat."""
    lines = path.read_bytes().splitlines()
    if len(lines) != 1:
        raise ValueError(f"Expected one recovery rate record in {path}")
    field = lines[0][:6].strip()
    if not RATE_PATTERN.fullmatch(field):
        raise ValueError(f"Invalid recovery rate in the first six bytes of {path}")
    value = Decimal(field.decode("ascii"))
    return value if b"." in field else value.scaleb(-2)


def input_paths(bank, report_date, woff_dir=None):
    hp, loan, ccris, prefix = BANK_INPUTS[bank]
    npl = NPL_ROOT / bank
    snapshot = f"{report_date:%m}4{report_date:%y}"
    opening = f"12{(report_date.year - 1) % 100:02d}"
    paths = {
        "HP": hp / f"{prefix}hp{snapshot}.sas7bdat",
        "HPWO": hp / f"{prefix}hpwo{snapshot}.sas7bdat",
        "LN": loan / f"{prefix}ln{snapshot}.sas7bdat",
        "CCRIS": ccris / f"{prefix}credmsubac{report_date:%m%y}.sas7bdat",
        "CAP_OPEN": npl / f"{prefix}cap{opening}.sas7bdat",
        "CAP_STAFF_OPEN": npl / f"{prefix}cap_staff{opening}.sas7bdat",
        "WMIS": npl / "wmis.sas7bdat",
        "RATE": RATE_DIR / f"{prefix.upper()}HPRECOVERYRATE",
        "BRANCH_FORMAT": BRANCH_FORMAT,
    }
    if report_date.month in (3, 6, 9, 12):
        previous = report_date.replace(day=1) - timedelta(days=1)
        paths["WRI2OFF"] = WRITE_OFF
        paths["WOF_SNAPSHOT"] = (woff_dir or hp) / f"{prefix}hp{previous:%m}4{previous:%y}.sas7bdat"
    return paths


def load_sas(sas, pl, path, columns):
    libref = "CIN"
    directory = str(path.parent).replace("'", "''")
    result = sas.submit(
        f"libname {libref} '{directory}' access=readonly;\n"
        "%put NOTE: CCAP_LIBRC=&syslibrc.;", results="text",
    )
    if not re.search(r"(?m)^NOTE: CCAP_LIBRC=0\s*$", result["LOG"]):
        raise RuntimeError(f"Cannot open input library {path.parent}\n{result['LOG']}")
    frame = sas.sasdata(path.stem, libref, dsopts={"keep": " ".join(columns)}).to_df()
    if frame is None:
        raise RuntimeError(f"SASPy returned no data frame for {path}")
    data = pl.from_pandas(frame).rename(str.upper)
    LOGGER.info("Read %s rows and %s fields from %s", f"{data.height:,}", len(columns), path)
    character = {"BORSTAT", "USER5", "PAIDIND", "VINNO", "CATEGORY", "BRANCHABBR", "FACILITY"}
    return data.select(
        pl.col(name).cast(pl.String if name in character else pl.Float64)
        for name in columns
    )


def aging(pl):
    days = pl.col("DAYARR").fill_null(-float("inf"))
    status = pl.col("BORSTAT").str.strip_chars_end().fill_null("")
    user = pl.col("USER5").str.strip_chars_end().fill_null("")
    paid = pl.col("PAIDIND").str.strip_chars_end() == "M"
    return (
        pl.when(paid & (status == "I")).then(pl.lit(AGES[5]))
        .when(paid & (status == "F")).then(pl.lit(AGES[8]))
        .when(paid & (status == "R")).then(
            pl.when(days < 365).then(pl.lit(AGES[6])).otherwise(pl.lit(AGES[7])))
        .when(paid & ~status.is_in(["F", "I", "R", "E", "W", "Z"]))
        .then(pl.when(days >= 365).then(pl.lit(AGES[4]))
              .when(days >= 183).then(pl.lit(AGES[3]))
              .when((days >= 90) | (user == "N")).then(pl.lit(AGES[2]))
              .when(days >= 31).then(pl.lit(AGES[1]))
              .otherwise(pl.lit(AGES[0])))
        .otherwise(None)
    )


def lookup_branches(path):
    definitions = list(BRCHCD_DEFINITION.finditer(path.read_text(encoding="utf-8-sig")))
    if len(definitions) != 1:
        raise ValueError(f"Expected one VALUE BRCHCD definition in {path}; found {len(definitions)}")
    code = re.sub(r"/\*.*?\*/", "", definitions[0].group(), flags=re.S)
    body = re.search(r"(?is)\bvalue\s+brchcd\b(.*?);", code)[1].strip()
    codes, fallback = {}, None
    position = 0
    for match in re.finditer(r"([^=]+)=\s*'((?:[^']|'')*)'\s*", body):
        if match.start() != position:
            raise ValueError(f"Unsupported BRCHCD syntax in {path}")
        position = match.end()
        label = match[2].replace("''", "'")
        for item in match[1].strip().upper().split(","):
            rule = item.strip()
            if rule == "OTHER":
                fallback = label
                continue
            if rule == ".":
                codes[None] = label
                continue
            bounds = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", rule)
            if not bounds:
                raise ValueError(f"Unsupported BRCHCD range {rule!r} in {path}")
            first, last = int(bounds[1]), int(bounds[2] or bounds[1])
            for number in range(first, last + 1):
                codes.setdefault(number, label)
    if position != len(body):
        raise ValueError(f"Incomplete BRCHCD parse in {path}")
    return codes, fallback


def merge_sas(pl, left, right, keys, keep_right=False, flag=None):
    """Pair duplicates by row within key, retaining each side's last record."""
    left_columns = [name for name in left.columns if name not in keys]
    right_columns = [name for name in right.columns if name not in keys]
    order = "__row_number"

    def pack(frame, columns, name):
        return frame.select(
            *keys,
            pl.int_range(pl.len()).over(keys).alias(order),
            pl.struct(columns).alias(name),
        )

    merged = (
        pack(left, left_columns, "__left")
        .join(pack(right, right_columns, "__right"), on=[*keys, order],
              how="full", coalesce=True, nulls_equal=True)
        .sort([*keys, order])
        .with_columns(pl.col("__left", "__right").forward_fill().over(keys))
    )
    if not keep_right:
        merged = merged.filter(pl.col("__left").is_not_null())
    # Read a shared value from whichever side supplied a new row at this position.
    shared = set(left_columns).intersection(right_columns)
    if shared:
        right_lengths = right.group_by(keys).len().rename({"len": "__right_n"})
        merged = merged.join(right_lengths, on=keys, how="left",
                             nulls_equal=True, maintain_order="left")
    output = [pl.col(name) for name in keys]
    for name in dict.fromkeys([*left_columns, *right_columns]):
        take_left = pl.col("__left").struct.field(name) if name in left_columns else None
        take_right = pl.col("__right").struct.field(name) if name in right_columns else None
        if name in shared:
            output.append(
                pl.when(pl.col(order) < pl.col("__right_n").fill_null(0))
                .then(take_right).otherwise(take_left).alias(name))
        else:
            output.append((take_left if take_right is None else take_right).alias(name))
    if flag:
        output.append(pl.col("__right").is_not_null().alias(flag))
    if keep_right:
        output.append(
            pl.when(pl.col("__left").is_null()).then(pl.lit("P"))
            .when(pl.col("__right").is_null()).then(pl.lit("C"))
            .otherwise(pl.lit("")).alias("STATUS"))
    return merged.select(output)


def accounts(pl, frame, ccris, bank, staff, branches):
    products = [float(product) for product in PRODUCTS[bank][int(staff)]]
    frame = frame.filter((pl.col("BALANCE") > 0) & pl.col("PRODUCT").is_in(products))
    if staff:
        frame = frame.filter((pl.col("DAYARR") >= 90) |
                             pl.col("BORSTAT").is_in(["F", "I", "R"]) | (pl.col("USER5") == "N"))
    codes, fallback = branches
    branch_codes = {float(cost): float(number) for cost, number in REASSIGN[bank].items()}
    branch = pl.col("COSTCTR").replace_strict(branch_codes, default=pl.col("BRANCH"),
                                             return_dtype=pl.Float64)
    frame = frame.with_columns(branch.alias("BRANCH"))
    return (
        merge_sas(pl, frame, ccris, KEYS)
        .with_columns(
            aging(pl).alias("CATEGORY"),
            pl.lit(bank.upper()).alias("IND"),
            pl.col("VINNO").str.strip_chars_start().str.slice(0, 13).alias("AANO"),
            pl.col("BRANCH").map_elements(
                lambda value: codes.get(value, fallback or str(int(value))[:3]),
                return_dtype=pl.String,
            ).alias("BRANCHABBR"),
        )
        .filter(pl.col("CATEGORY").is_not_null())
        .select(*KEYS, "BRANCH", "BRANCHABBR", "PRODUCT", "CATEGORY", "IND",
                "BALANCE", "AANO", "PAIDIND", "MARKETVL")
    )


def money(value):
    return f"{value:,.2f}" if value is not None else "0"


def company_rows(totals, bank, rate):
    rows, cap = [], []
    for age, rates in zip(AGES, DEFAULT_RATES[bank]):
        if age not in totals:
            continue
        balance = totals[age]
        defaults = [balance * (percent / 100) for percent in rates]
        ratios = (100, rate, None, 25, 25, 25)
        recovery = [amount * (ratio or 0) / 100 for amount, ratio in zip(defaults, ratios)]
        recovery[2] = sum(recovery[3:])
        pd = rates[1] + rates[2]
        default = defaults[1] + defaults[2]
        expected = recovery[1] + recovery[2]
        lgd = round(100 - (expected / default * 100), 2) if default else 100
        provision = sum(defaults[i] - recovery[i] for i in (1, 3, 4, 5))
        cap.append((age, provision, round(pd, 2), lgd))
        rows.append((age, balance, rates, defaults, ratios, recovery, pd, lgd))
    for age in AGES[4:]:
        if age not in totals and age in (AGES[4], AGES[6], AGES[7]):
            continue
        balance = totals.get(age)
        ratio = rate if age == AGES[6] else 0
        expected = balance * ratio / 100 if balance is not None else None
        lgd = round(100 - ratio, 2) if balance else 100
        if age != AGES[4]:
            provision = 0 if age in (AGES[7], AGES[8]) else (balance or 0) - (expected or 0)
            cap.append((age, provision, 100, lgd))
        rows.append((age, balance, ratio, expected, lgd))
    return rows, cap


def positioned(fields):
    line = ""
    for position, value in fields:
        line = line[:position - 1].ljust(position - 1) + str(value)
    return line.rstrip()


def company_report(path, rows, bank):
    header = [
        f"RECOVERY RATE OF HIRE PURCHASE LOANS - {bank.upper()}",
        " ",
        positioned(zip((1, 16, 34, 59, 74, 104, 139, 149, 169, 179, 189, 214, 225),
                       ("CATEGORY", "MONTHS IN", "OUTSTANDING BALANCE", "AVERAGE", "LOAN STATUS",
                        "OUTSTANDING BALANCE", "RECOVERY", "EXPECTED RECOVERY", "TIMING OF",
                        "DISCOUNT", "DISCOUNTED", "PD", "LOSS GIVEN"))),
        positioned(zip((16, 34, 59, 104, 139, 149, 169, 179, 189, 214, 225),
                       ("ARREARS", "AT CURRENT DATE", "DEFAULT RATE", "AT CURRENT DATE X DEFAULT RATE",
                        "RATE", "AMOUNT", "RECOVERY", "RATE", "EXPECTED", "%", "DEFAULT %"))),
        positioned(zip((16, 34, 59, 104, 139, 149, 169, 179, 189),
                       ("AT CURRENT DATE", "(A)", "(B)", "(C)=(A)X(B)", "(D)", "(E)=(C)X(D)",
                        "(F)", "(G)", "RECOVERY(PRESENT VALUE)"))),
        positioned((p, "   (RM)") for p in (34, 104, 149, 189)),
        "-" * 237,
    ]
    totals = [0.0, 0.0, 0.0, 0.0]
    with path.open("w", encoding="latin-1", newline="\n") as output:
        output.write("\n".join(header) + "\n")
        for row in rows:
            age, balance, *_ = row
            totals[0] += balance or 0
            if len(row) == 8:
                _, _, rates, defaults, ratios, recovery, pd, lgd = row
                totals[1] += sum(recovery[:3])
                totals[2] += sum(defaults[1:3])
                totals[3] += sum(recovery[1:3])
                for index, scenario in enumerate(SCENARIOS):
                    detail_pd = f"{rates[index]:.2f}" if index in (1, 2) else ""
                    detail_lgd = (f"{100 - (recovery[index] / defaults[index] * 100 if defaults[index] else 0):.2f}"
                                  if index in (1, 2) else "")
                    output.write(positioned(((1, "OTHERS" if age == AGES[0] and index == 0 else ""),
                                             (16, age if index == 0 else ""),
                                             (34, money(balance) if index == 0 else ""),
                                             (59, f"{rates[index]:.2f}%"), (74, scenario),
                                             (104, money(defaults[index])),
                                             (139, "" if ratios[index] is None else f"{ratios[index]:.2f}%"),
                                             (149, money(recovery[index])),
                                             (214, detail_pd), (225, detail_lgd))) + "\n")
                output.write(" " * 73 + "-" * 164 + "\n")
                output.write(positioned(((74, "SUB"), (214, f"{pd:.2f}"), (225, f"{lgd:.2f}"))) + "\n")
                output.write(" " * 73 + "-" * 164 + "\n \n")
            else:
                _, _, ratio, expected, lgd = row
                totals[1] += expected or 0
                totals[2] += balance or 0
                totals[3] += expected or 0
                if age == AGES[4]:
                    group, subgroup, category, default_rate = "", age, SCENARIOS[2], "100.00%"
                elif age in AGES[6:8]:
                    group = "REPOSSESSED" if age == AGES[6] else ""
                    subgroup, category = age.split(" ", 1)[1], "N/A"
                    default_rate = "100.00%" if age == AGES[7] else "N/A"
                else:
                    group, subgroup, category, default_rate = age, "N/A", "N/A", "N/A"
                output.write(positioned(((1, group), (16, subgroup), (34, money(balance)),
                                         (59, default_rate), (74, category), (104, money(balance)),
                                         (139, f"{ratio:.2f}%"), (149, money(expected)),
                                         (214, "100.00"), (225, f"{lgd:.2f}"))) + "\n \n")
                if age != AGES[6]:
                    output.write(("=" if age == AGES[8] else "-") * 237 + "\n")
        balance, expected, default, eligible_recovery = totals
        pd = f"{default / balance * 100:.2f}" if balance else "0"
        lgd = f"{100 - eligible_recovery / default * 100:.2f}" if default else "0"
        output.write(positioned(((1, "TOTAL"), (34, money(balance)), (104, money(balance)),
                                 (149, money(expected)), (214, pd), (225, lgd))) + "\n \n")
        output.write("-" * 237 + "\n")


def writeoff_history(pl, history, paths, report_date, bank):
    history = history.with_columns(
        pl.when(pl.col("CATEGORY").str.strip_chars_end() == "REPOSSESSED >=12 MTH")
        .then(pl.lit(AGES[7])).otherwise(pl.col("CATEGORY")).alias("CATEGORY")
    )
    if "WRI2OFF" not in paths:
        return history

    rows = []
    for number, line in enumerate(paths["WRI2OFF"].read_bytes().splitlines(), 1):
        if not line.strip():
            continue
        try:
            account = int(line[141:151])
            note = int(line[151:156])
            raw_amount = line[219:235].strip().decode("ascii")
            amount = Decimal(raw_amount) if raw_amount else None
            if amount is not None and "." not in raw_amount:
                amount = amount.scaleb(-2)
            cost = int(line[235:239])
        except (ValueError, ArithmeticError) as error:
            raise ValueError(f"Invalid write-off record at line {number}") from error
        islamic = 3000 <= cost <= 3999 or cost in (4043, 4048)
        if islamic == (bank == "pibb"):
            rows.append((account, note, float(amount) if amount is not None else None))
    if not rows:
        return history
    incoming = pl.DataFrame(rows, schema={"ACCTNO": pl.Float64, "NOTENO": pl.Float64,
                                         "WRIOFF_BAL": pl.Float64}, orient="row")
    snapshot = paths["WOF_DATA"]
    categories = snapshot.with_columns(aging(pl).alias("CATEGORY")).select(*KEYS, "CATEGORY")
    sas_date = (report_date - SAS_EPOCH).days
    incoming = merge_sas(pl, incoming, categories, KEYS).with_columns(
        pl.lit(float(sas_date)).alias("REPTDATE"))
    if bank == "pbb":
        history = history.filter((pl.col("REPTDATE") != sas_date).fill_null(True))
    return pl.concat([history, incoming.select(history.columns)], how="vertical_relaxed")


def movement(pl, current, opening, history, hpwo, cap1, staff, bank, force_full):
    totals = current.group_by("CATEGORY").agg(pl.col("BALANCE").sum()).sort("CATEGORY")
    rate = (merge_sas(pl, totals, cap1, ["CATEGORY"])
            .with_columns(
                pl.when(pl.col("CATEGORY").is_in([AGES[4], *force_full]))
                .then(100.0).otherwise(pl.col("CAPROVISION") / pl.col("BALANCE") * 100)
                .alias("CARATE"))
            .select("CATEGORY", "CARATE", "PD", "LGD"))
    current = merge_sas(pl, current, rate, ["CATEGORY"]).with_columns(
        (pl.col("BALANCE") * pl.col("CARATE") / 100).alias("CAP"))
    opening = (
        opening.filter(pl.col("CATEGORY").str.strip_chars_end() != "")
        .with_columns(pl.col("CATEGORY").str.strip_chars_end().replace({">=6 MTHS": AGES[3]}))
        .rename({"CAP": "OPEN_BALANCE", "CATEGORY": "CATEGORY1"})
    )
    zero_products = [983, 993] if staff and bank == "pbb" else [983, 993, 678, 679, 698, 699]
    data = (
        merge_sas(pl, opening, current, KEYS, keep_right=True)
        .with_columns(
            pl.when(pl.col("PRODUCT").is_in([float(product) for product in zero_products]))
            .then(0).otherwise(pl.col("CAP"))
            .fill_null(0).alias("CAP"),
            pl.col("OPEN_BALANCE").fill_null(0),
            pl.when(pl.col("STATUS") == "P").then(pl.col("CATEGORY1")).otherwise(pl.col("CATEGORY"))
            .alias("CATEGORY"),
            pl.concat_str(
                pl.col("BRANCHABBR").fill_null("").str.pad_end(3), pl.lit(" "),
                pl.col("BRANCH").cast(pl.Int64).cast(pl.String).str.zfill(3).fill_null("."),
            ).alias("BRANCH1"),
            pl.lit(0.0).alias("WRIOFF_BAL"),
        )
        .with_columns((pl.col("CAP") - pl.col("OPEN_BALANCE")).alias("CHARCAP"))
        .with_columns(
            pl.when(pl.col("STATUS") == "P").then(0)
            .otherwise(pl.col("CHARCAP").clip(lower_bound=0)).alias("SUSPEND"),
            pl.when(pl.col("STATUS") == "C").then(0)
            .otherwise((-pl.col("CHARCAP")).clip(lower_bound=0)).alias("WRBACK"),
        )
    )
    history = history.with_columns(pl.col("CATEGORY").str.strip_chars_end().replace({">=6 MTHS": AGES[3]}))
    keys = ["ACCTNO"] if staff else KEYS
    data = merge_sas(pl, data, history, keys, flag="__writeoff")
    amount = pl.col("WRIOFF_BAL") - pl.col("OPEN_BALANCE")
    closed_writeoff = pl.col("__writeoff") & (pl.col("STATUS") == "P")
    data = data.with_columns(
        pl.when(closed_writeoff).then(amount.clip(lower_bound=0))
        .otherwise(pl.col("SUSPEND")).alias("SUSPEND"),
        pl.when(closed_writeoff).then((-amount).clip(lower_bound=0))
        .otherwise(pl.col("WRBACK")).alias("WRBACK"),
        pl.when(pl.col("__writeoff")).then(pl.lit("Y")).otherwise(pl.lit("N")).alias("WRITEOFF"),
    ).drop("__writeoff").with_columns((pl.col("SUSPEND") - pl.col("WRBACK")).alias("NET"))
    return totals, merge_sas(pl, data, hpwo, KEYS)


def movement_report(pl, path, data, bank, staff, by_category, report_date):
    keys = ["CATEGORY", "BRANCH1"] if by_category else ["BRANCH1"]
    rank = {name: rank for rank, name in enumerate(AGES, 1)}
    specs = [
        ("BALANCE", "BALANCE"),
        ("OPEN_BALANCE", "OPENING BALANCE"),
        ("SUSPEND", "CHARGE FOR THE YEAR"),
        ("WRBACK", "WRITTEN BACK TO P & L"),
        ("WRIOFF_BAL", "WRITTEN-OFF"),
        ("CAP", "CLOSING BALANCE"),
        ("NET", "NET INCREASE/DECREASE"),
    ]
    amounts = [pl.col(name).sum() for name, _ in specs]
    summary = data.group_by(keys).agg(pl.len().alias("COUNT"), *amounts)
    if by_category:
        summary = summary.with_columns(
            pl.col("CATEGORY").replace_strict(rank, default=0, return_dtype=pl.Int32).alias("__rank")
        ).sort("__rank", "CATEGORY", "BRANCH1")
        subtotals = {row["CATEGORY"]: row for row in data.group_by("CATEGORY").agg(*amounts).iter_rows(named=True)}
    else:
        summary = summary.sort("BRANCH1")
    report_type = "CATEGORY" if by_category else "BRANCH"
    ident = bank.upper() + ("(STAFF)" if staff else "")
    widths = [40 if by_category else 15, *([] if by_category else [13]), *([23] * 7)]
    separator = "+" + "+".join("-" * width for width in widths) + "+"

    def line(items):
        return "|" + "|".join(f"{str(item):>{width}}" for item, width in zip(items, widths)) + "|"

    def values(label, row):
        count = [] if by_category else [f"{row['COUNT']:,}"]
        return line([label, *count, *(money(row[name]) for name, _ in specs)])

    with path.open("w", encoding="latin-1", newline="\n") as output:
        headers = ["CATEGORY      BRANCH"] if by_category else ["BRANCH", "NO OF ACCOUNT"]
        output.write(f"{ident} MOVEMENT OF CAP BY {report_type} AS AT {report_date:%d/%m/%y}\n")
        output.write(separator + "\n" + line(headers + [label for _, label in specs]) + "\n" + separator + "\n")
        previous = None
        for row in summary.iter_rows(named=True):
            branch = row["BRANCH1"] or ""
            if by_category:
                category = row["CATEGORY"]
                if previous is not None and category != previous:
                    output.write(values("SUB TOTAL", subtotals[previous]) + "\n")
                branch = f"{category or ''} {branch}"
                previous = category
            output.write(values(branch, row) + "\n")
        if by_category and previous is not None:
            output.write(values("SUB TOTAL", subtotals[previous]) + "\n")
        total = data.select(pl.len().alias("COUNT"), *amounts).row(0, named=True)
        output.write(separator + "\n" + values("GRAND TOTAL" if by_category else "TOTAL", total))
        output.write("\n" + separator + "\n")


def fsas5(pl, path, datasets, bank):
    fields = (*KEYS, "BRANCH", "CAP", "AANO", "PD", "LGD")
    positions = (1, 12, 18, 24, 45, 59, 66)
    with path.open("w", encoding="latin-1", newline="\n") as output:
        for data in datasets:
            if bank == "pbb":
                data = data.filter(pl.col("CAP") > 0)
            for account, note, branch, cap, aano, pd, lgd in data.select(fields).iter_rows():
                missing = "."
                values = (
                    f"{account:>10.0f}" if account is not None else missing.rjust(10),
                    f"{int(note):05d}" if note is not None else missing.rjust(5),
                    f"{int(branch):05d}" if branch is not None else missing.rjust(5),
                    f"{cap:20.2f}" if cap is not None else missing.rjust(20),
                    (aano or "")[:13].ljust(13),
                    f"{pd:6.2f}" if pd is not None else missing.rjust(6),
                    f"{lgd:6.2f}" if lgd is not None else missing.rjust(6),
                )
                if any(len(value) > width for value, width in zip(values, (10, 5, 5, 20, 13, 6, 6))):
                    raise ValueError(f"{bank.upper()} CCRIS output has a field wider than its layout")
                output.write(positioned(zip(positions, values)) + "\n")


def publish_datasets(sas, bank, datasets):
    directory = str(NPL_ROOT / bank).replace("'", "''")
    result = sas.submit(
        f"libname CAPOUT '{directory}';\n%put NOTE: CCAP_LIBRC=&syslibrc.;", results="text"
    )
    if not re.search(r"(?m)^NOTE: CCAP_LIBRC=0\s*$", result["LOG"]):
        raise RuntimeError(f"Cannot open output library {directory}\n{result['LOG']}")
    widths = {"CATEGORY": 25, "CATEGORY1": 25, "BRANCHABBR": 3, "BRANCH1": 12,
              "AANO": 13, "IND": 4, "PAIDIND": 1, "STATUS": 1, "WRITEOFF": 1}
    for name, frame in datasets.items():
        char_lengths = {column: size for column, size in widths.items() if column in frame.columns}
        result = sas.df2sd(frame.to_pandas(), table=name, libref="CAPOUT", char_lengths=char_lengths)
        if result is None or not sas.exist(name, "CAPOUT"):
            raise RuntimeError(f"SASPy did not publish {name}")
        LOGGER.info("Wrote %s rows to %s/%s.sas7bdat", f"{frame.height:,}", directory, name.lower())


def run_job(sas, pl, bank, report_date, paths, save_outputs):
    branches = lookup_branches(paths["BRANCH_FORMAT"])
    rate = float(read_recovery_ratio(paths["RATE"]))
    LOGGER.info("Recovery ratio %.2f%% for %s", rate, report_date)
    history = load_sas(sas, pl, paths["WMIS"], [*KEYS, "WRIOFF_BAL", "REPTDATE", "CATEGORY"])
    if "WOF_SNAPSHOT" in paths:
        paths["WOF_DATA"] = load_sas(sas, pl, paths["WOF_SNAPSHOT"], AGING_FIELDS)
    history = writeoff_history(pl, history, paths, report_date, bank)
    ccris = load_sas(sas, pl, paths["CCRIS"], ["ACCTNUM", "NOTENO", "DAYSARR", "FACILITY"])
    hpwo = load_sas(sas, pl, paths["HPWO"], [*KEYS, "PRODUCT"])
    prefix = "I" if bank == "pibb" else ""
    datasets, fsas_frames, reports = {}, [], []
    with TemporaryDirectory(prefix=".ccap-", dir=REPORT_DIR) as temporary:
        temporary = Path(temporary)
        for staff in (False, True):
            name_suffix = "_STAFF" if staff else ""
            report_suffix = ".STAFF" if staff else ""
            report_name = f"SAP.{bank.upper()}.CAP"
            report_paths = {
                form: temporary / f"{report_name}{form}{report_suffix}.TEXT"
                for form in ("CAMP", "BRCH", "CATE")
            }
            source = load_sas(sas, pl, paths["LN" if staff else "HP"], ACCOUNT_FIELDS)
            facilities = ["34331", "34332", "34371"] if staff else ["34331", "34332"]
            provision = (
                ccris.filter(pl.col("FACILITY").str.strip_chars_end().is_in(facilities))
                .select(pl.col("ACCTNUM").alias("ACCTNO"), "NOTENO", pl.col("DAYSARR").alias("DAYARR"))
                .sort("DAYARR", descending=True, nulls_last=True, maintain_order=True)
                .unique(subset=KEYS, keep="first", maintain_order=True)
            )
            current = accounts(pl, source, provision, bank, staff, branches)
            balances = dict(current.group_by("CATEGORY").agg(pl.col("BALANCE").sum()).iter_rows())
            company, provisions = company_rows(balances, bank, rate)
            cap1 = pl.DataFrame(provisions, schema={"CATEGORY": pl.String, "CAPROVISION": pl.Float64,
                                                    "PD": pl.Float64, "LGD": pl.Float64}, orient="row")
            opening = load_sas(sas, pl, paths["CAP_STAFF_OPEN" if staff else "CAP_OPEN"], OPEN_FIELDS)
            totals, cap = movement(pl, current, opening, history, hpwo, cap1, staff, bank,
                                   (AGES[5], AGES[7], AGES[8]))
            datasets[f"{prefix}CAP1{name_suffix}"] = cap1.sort("CATEGORY")
            datasets[f"{prefix}SUMBAL{name_suffix}"] = totals
            datasets[f"{prefix}CAP{name_suffix}{report_date:%m%y}"] = cap
            fsas_frames.append(cap)
            company_report(report_paths["CAMP"], company, bank)
            movement_report(pl, report_paths["BRCH"], cap, bank, staff, False, report_date)
            movement_report(pl, report_paths["CATE"], cap, bank, staff, True, report_date)
            reports.extend(report_paths.values())
        extract = temporary / f"SAP.{bank.upper()}.FSAS5.TEXT"
        fsas5(pl, extract, fsas_frames, bank)
        reports.append(extract)
        if not save_outputs:
            LOGGER.info("Validation finished: %s SAS datasets and %s text outputs staged",
                        len(datasets) + 1, len(reports))
            return
        datasets["WMIS"] = history
        publish_datasets(sas, bank, datasets)
        for path in reports:
            target = REPORT_DIR / path.name
            path.replace(target)
            LOGGER.info("Published %s", target)


def main(bank):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-date", type=date.fromisoformat)
    parser.add_argument("--cfgname", help="SASPy connection profile")
    parser.add_argument("--woff-dir", type=Path, help="Override prior-month write-off snapshot library")
    parser.add_argument("--validate-only", action="store_true",
                        help="Compute and stage reports without replacing production outputs")
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Singapore"))
    selected = args.run_date or now.date()
    report_date = selected.replace(day=1) - timedelta(days=1)
    job = "EIBMCCAP" if bank == "pbb" else "EIIMCCAP"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{job}.{now:%Y%m%dT%H%M%S%f}.log"
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"),
                  logging.StreamHandler()],
    )
    LOGGER.info("Log file: %s", log_path)
    try:
        import polars as pl
        import saspy

        paths = input_paths(bank, report_date, args.woff_dir)
        missing = [str(path) for path in paths.values() if not path.is_file()]
        if missing:
            raise FileNotFoundError("Missing CCAP inputs:\n" + "\n".join(missing))
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        LOGGER.info("%s processing %s", job, report_date)
        with saspy.SASsession(**({"cfgname": args.cfgname} if args.cfgname else {})) as sas:
            run_job(sas, pl, bank, report_date, paths, not args.validate_only)
        LOGGER.info("%s completed", job)
    except Exception:
        LOGGER.exception("%s failed", job)
        raise


if __name__ == "__main__":
    main("pibb")

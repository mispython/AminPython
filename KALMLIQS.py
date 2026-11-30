"""KAPITI securities and commitments included by EIBWLIQ1 and EIBWLIQ2."""

import polars as pl

from PBBELF import FORMATS
from PBBDPFMT import lookup
from DALWPBBD import arithmetic, sas_date, text

IREP = {"01", "02", "11", "12", "81"}
NREP = {"13", "17", "20", "60", "71", "72", "74", "76", "79", "85"}
FX = set("FXS FXO FXF TS1 TS2 SF1 SF2 FF1 FF2".split())
GOV = set("CB1 CB2 CF1 CF2 CNT MGS MTB BNB BNN ITB SAC BMN BMC BMF SCD CMB MGI SMC".split())


def customer(value):
    return text(lookup({"FORMATS": FORMATS}, "$CTYPE", text(value)))


def run(k1, k3):
    rows = []
    for row in k1.iter_rows(named=True):
        ref, currency, mv, mv_type, ctp, activity, name = (
            text(row[key]) for key in ("GWDLP", "GWCCY", "GWMVT", "GWMVTS", "GWCTP", "GWACT", "GWSHN")
        )
        if mv != "P" or currency == "XAU" or text(row["GWOCY"]) == "XAU":
            continue
        maturity, amount = sas_date(row["GWMDT"]), row["GWBALC"]
        part = "2-RM" if currency == "MYR" else "2-F$"
        items = []
        if currency == "MYR":
            if mv_type == "M":
                if ref in {"BCD", "BCI", "BCS"}:
                    items.append(("A2.16", amount))
                if ctp.startswith("B"):
                    if ref in "LO LC LF LS LOI LSI LSC LSW FDA FDB FDS FDL".split():
                        items.append(("A2.01", arithmetic(abs, amount)))
                    if ref in "BO BF BOI BFI BSC BSW".split():
                        items.append(("A2.14", amount))
                if ref[1:3] in {"MI", "MT"}:
                    items.append(("A2.15" if customer(ctp) in IREP else "A2.16", amount))
                if ref[1:3] in {"XI", "XT"}:
                    items.append(("A2.02", amount))
            elif ref in FX:
                items.append(({"P": "A2.09", "S": "A2.19"}.get(mv_type), amount))
        elif mv_type == "M" and ctp.startswith("B"):
            if ref in "LO LC LS LF LOI LSI LSC LOC FDA FDB FDS FDL LOW LSW".split():
                items.append(("B2.01", amount))
            if ref in "BC BF BO BSC BOC BOW BSW".split() and not name.startswith("FCY-FD"):
                items.append(("B2.14", amount))
        elif mv_type != "M" and ref in FX and activity not in {"RV", "RW"}:
            items.append(({"P": "B2.09", "S": "B2.19"}.get(mv_type), amount))
        rows.extend((part, item, maturity, value) for item, value in items)

    for row in k3.iter_rows(named=True):
        ref, style, deal = (text(row[key]) for key in ("UTREF", "UTSTY", "UTDLP"))
        amount = arithmetic(lambda x, y: x + y if style == "IDC" else x - y, row["UTAMOC"], row["UTDPF"])
        maturity = sas_date(row.get("MATDT"))
        item = None
        if ref in "IAFSLIQ AFSLIQ AFSBOND INV DRI DLG AFS IINV IDRI IDLG".split():
            islamic = ref in {"IINV", "IDRI", "IDLG"}
            if style in GOV:
                item, amount = "A2.03", arithmetic(lambda x, y: x + y, amount, row["UTAICT"])
            elif style in {"SDC", "LDC", "SLD", "SSD", "SFD", "SZD"}:
                item = "A2.04"
                if style == "SDC":
                    amount = arithmetic(lambda a, b, c, d: a * b / 100 + c + d, row["UTAMOC"], row["UTPCP"], row["UTDPEY"], row["UTDPE"])
                elif style in {"SLD", "SSD"}:
                    amount = arithmetic(lambda a, b, c, d: a * b / 100 + c + d, row["UTAMOC"], row["UTPCP"], row["UTAICY"], row["UTAIT"])
                else:
                    amount = arithmetic(lambda x, y: x + y, amount, row["UTAICT"])
            elif style == "SBA" and (deal == "IOP" if islamic else deal not in {"MOS", "MSS"}):
                item = "A2.05"
            elif style in {"ISB", "DHB", "KHA"}:
                item = "A2.06"
            elif not islamic and style == "DBD":
                item = "A2.07"
            elif style in ({"IBZ", "DBZ"} if islamic else {"DMB", "GRL", "MTL", "RUL", "IBZ", "DBZ"}):
                item = "A2.08"
            elif not islamic and style == "PBA" and deal in {"MOS", "MSS"}:
                item = "A2.18"
        elif ref in {"PFD", "PLD", "PSD", "PZD", "PDC"} and style in {"IFD", "ILD", "ISD", "IZD", "IDC", "IDP", "IZP"}:
            item = "A2.17"
        if item is not None:
            rows.append(("2-RM", item, maturity, amount))
        if style == "SIP":
            rows.append(("2-RM", "A2.01", maturity, arithmetic(abs, amount)))
    return pl.DataFrame(rows, schema={"PART": pl.String, "ITEM": pl.String, "MATDT": pl.Date, "AMOUNT": pl.Float64}, orient="row")

"""EIIWLIQP weekly liquidity and ODFR job for Public Islamic Bank."""

from EIIFODFR import run
from EIBWLIQP import run_job


if __name__ == "__main__":
    run_job("EIIWLIQP", "PIBB", "PUBLIC ISLAMIC BANK BERHAD", run)

"""
India Sugarcane Area / Yield / Production Extractor

National sugarcane statistics for India, 1961 to the latest FAOSTAT vintage.
This is the yield side of the India monsoon work: paired with the cane-weighted
rainfall history from `in_monsoon_rainfall`, it is what lets the dashboard ask
how much of the variance in cane yield the monsoon actually explains.

Source: FAOSTAT "Production: Crops and livestock products" (QCL), Asia bulk
download (free, keyless, ~5 MB, one file covering every Asian country).
  https://bulks-faostat.fao.org/production/Production_Crops_Livestock_E_Asia.zip

CROP-YEAR ALIGNMENT (the part that is easy to get wrong)
--------------------------------------------------------
FAOSTAT reports India's crops on the Indian agricultural year, July-June, and
labels each observation with the year in which that agricultural year ENDS.
So FAOSTAT year 2023 is crop year 2022/23, whose cane grew through the
southwest monsoon of calendar 2022. Verified against India's official crop
estimates: 2022/23 = 490.5 Mt and 2023/24 = 453.2 Mt appear in FAOSTAT as 2023
and 2024 respectively.

    monsoon_year = fao_year - 1

That mapping is materialised as a column here rather than left to consumers,
because joining rainfall to yield on the raw FAOSTAT year would shift the whole
relationship by a season and quietly produce a near-zero correlation.

Note the reporting lag: FAOSTAT's latest year covers a crop already harvested,
so the two most recent monsoons have no FAOSTAT yield yet. For those, the
dashboard reads USDA PSD sugar (Global_WASDE_Sugar) as the current-season
anchor.

Dataset produced:
  IN_SUGARCANE_YIELD_ANNUAL.csv - one row per crop year: area, yield,
                                  production, YoY changes, and the monsoon year
                                  that drove the crop.
"""

import io
import logging
import os
import sys
import zipfile

import pandas as pd
import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import save_dataset

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BULK_URL = ("https://bulks-faostat.fao.org/production/"
            "Production_Crops_Livestock_E_Asia.zip")

# The NOFLAG variant drops the per-cell flag columns, halving the file size.
PREFERRED_MEMBER_SUFFIX = "_NOFLAG.csv"

AREA_NAME = "India"
SUGARCANE_ITEM_CODE = 156

# FAOSTAT element codes for the three series we keep.
ELEMENTS = {
    5312: "area_ha",        # Area harvested, ha
    5412: "yield_kg_ha",    # Yield, kg/ha
    5510: "production_t",   # Production, t
}

# India's agricultural year runs July-June and FAOSTAT labels it by its END
# year; the monsoon that grew the crop is therefore the previous calendar year.
MONSOON_YEAR_OFFSET = -1

REQUEST_TIMEOUT = 180


# ---------------------------------------------------------------------------
# Acquisition
# ---------------------------------------------------------------------------

def fetch_bulk() -> pd.DataFrame:
    """Download the FAOSTAT Asia crops bulk file and return it as a DataFrame."""
    logger.info("Downloading FAOSTAT Asia crops bulk...")
    resp = requests.get(BULK_URL, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise RuntimeError("FAOSTAT bulk archive contains no CSV member")
        member = next((n for n in names if n.endswith(PREFERRED_MEMBER_SUFFIX)),
                      names[0])
        logger.info("Reading %s", member)
        with zf.open(member) as fh:
            # FAOSTAT bulk files are latin-1, not utf-8.
            return pd.read_csv(fh, encoding="latin-1", low_memory=False)


# ---------------------------------------------------------------------------
# Shaping
# ---------------------------------------------------------------------------

def _year_columns(df: pd.DataFrame) -> list:
    """FAOSTAT bulk files are wide: one Y<year> column per year."""
    return [c for c in df.columns
            if c.startswith("Y") and c[1:].isdigit()]


def build_annual(bulk: pd.DataFrame) -> pd.DataFrame:
    """Pivot the wide FAOSTAT block for India/sugarcane into one row per year."""
    rows = bulk[(bulk["Area"] == AREA_NAME)
                & (bulk["Item Code"] == SUGARCANE_ITEM_CODE)
                & (bulk["Element Code"].isin(ELEMENTS))]
    if rows.empty:
        raise RuntimeError("No India sugarcane rows in the FAOSTAT bulk file")

    year_cols = _year_columns(bulk)
    series = {}
    for _, row in rows.iterrows():
        name = ELEMENTS[int(row["Element Code"])]
        series[name] = pd.Series(
            {int(c[1:]): pd.to_numeric(row[c], errors="coerce") for c in year_cols}
        )

    missing = set(ELEMENTS.values()) - set(series)
    if missing:
        raise RuntimeError(f"FAOSTAT is missing element(s) {sorted(missing)}")

    df = pd.DataFrame(series).sort_index()
    df.index.name = "fao_year"
    df = df.reset_index()

    # Drop years where FAOSTAT carries no observation at all.
    df = df.dropna(subset=["yield_kg_ha", "production_t"], how="all")
    df = df[df["area_ha"].notna() & (df["area_ha"] > 0)].reset_index(drop=True)

    df["monsoon_year"] = df["fao_year"] + MONSOON_YEAR_OFFSET
    df["crop_year"] = [f"{y - 1}/{str(y)[-2:]}" for y in df["fao_year"]]

    df["yield_t_ha"] = df["yield_kg_ha"] / 1000.0
    df["area_mha"] = df["area_ha"] / 1e6
    df["production_mt"] = df["production_t"] / 1e6

    for col in ["yield_t_ha", "area_mha", "production_mt"]:
        df[f"{col}_yoy_pct"] = df[col].pct_change() * 100.0

    out = df[[
        "fao_year", "crop_year", "monsoon_year",
        "area_ha", "area_mha", "area_mha_yoy_pct",
        "yield_kg_ha", "yield_t_ha", "yield_t_ha_yoy_pct",
        "production_t", "production_mt", "production_mt_yoy_pct",
    ]].copy()

    num_cols = out.select_dtypes(include="number").columns
    out[num_cols] = out[num_cols].round(4)
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    bulk = fetch_bulk()
    annual = build_annual(bulk)

    if len(annual) < 40:
        logger.error("Only %d years of India sugarcane data - refusing to "
                     "overwrite the dataset with a partial series.", len(annual))
        return 1

    save_dataset(annual, "IN_SUGARCANE_YIELD_ANNUAL.csv")

    last = annual.iloc[-1]
    logger.info("Saved IN_SUGARCANE_YIELD_ANNUAL.csv - %d crop years (%s to %s).",
                len(annual), annual["crop_year"].iloc[0], last["crop_year"])
    logger.info("Latest: %s -> %.1f t/ha on %.2f Mha = %.1f Mt "
                "(monsoon %d)",
                last["crop_year"], last["yield_t_ha"], last["area_mha"],
                last["production_mt"], int(last["monsoon_year"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

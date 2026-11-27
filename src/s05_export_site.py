"""Step 5 - Export compact JSON for the static website in docs/ (served by GitHub Pages).

Outputs (docs/data/):
  species.json      one record per medicinal species (short keys, see KEYS)
  metrics.json      validation + headline numbers (copied)
  importance.json   permutation importances
  hotspots.json     0.5-degree cells where unassessed, screened-threatened species occur
  points/<key>.json native-range grid cells per species, [lat, lon, records, last_year]
                    (display only; capped at 1,500 cells by random sample)
  features.json     feature analysis on the 1,619 training species: per-feature separation of
                    threatened vs not threatened (univariate ROC-AUC), class medians, histograms,
                    permutation importance, and the range-only ablation
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

from common import INTERIM, PROCESSED, ROOT
from s04_model import FEATURES, LIFEFORMS, prepare

SITE = ROOT / "docs" / "data"
MAX_CELLS = 1500

KEYS = {  # column -> short key in species.json
    "speciesKey": "k", "accepted_name": "n", "family": "f", "lifeform": "lf", "climate": "cl",
    "iucn_code": "iu", "iucn_source": "src", "p_threatened": "p", "p_threatened_lo": "plo",
    "p_threatened_hi": "phi", "p_threatened_oof": "poof", "criterion_b_prelim": "cb", "eoo_km2": "eoo",
    "aoo_km2": "aoo", "n_native": "nn", "frac_native": "fn", "gbif_count": "gc", "use_records_global": "u",
    "use_activities_south_asia": "ua", "use_pressure_pct": "up", "top_uses": "tu", "sa_communities": "sc",
    "assessment_gap": "gap", "widely_cultivated": "cult", "native_range_unknown": "unk",
    "screen_threatened": "scr", "harvest_watchlist": "wl", "native_subcontinent": "nsc",
    "endemic_indian_subcontinent": "end", "enough_data": "ok", "native_l3": "l3",
    "p_calibrated": "pc", "p_calibrated_oof": "pco", "drivers": "dr",
}
BOOLS = ["assessment_gap", "widely_cultivated", "native_range_unknown", "screen_threatened",
         "harvest_watchlist", "native_subcontinent", "enough_data"]


def clean(v):
    if isinstance(v, (float, np.floating)):
        return None if np.isnan(v) else round(float(v), 4)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.bool_,)):
        return bool(v)
    return v


# feature -> (group, label, description, raw column for display, unit)
FEATURE_INFO = {
    "log_eoo": ("range", "Extent of occurrence", "Area of the smallest convex polygon drawn around all native-range records.", "eoo_km2", "km2"),
    "log_aoo": ("range", "Area of occupancy", "Occupied grid cells × 4 km², a lower bound on the area the plant actually occupies.", "aoo_km2", "km2"),
    "log_cells_10km": ("range", "Occupied 10 km cells", "Number of 10 × 10 km equal-area cells holding at least one record.", "n_cells_10km", "count"),
    "log_cells_50km": ("range", "Occupied 50 km cells", "Number of 50 × 50 km equal-area cells holding at least one record.", "n_cells_50km", "count"),
    "lat_range": ("range", "Latitudinal span", "Distance between the northernmost and southernmost records.", "lat_range", "deg"),
    "lon_range": ("range", "Longitudinal span", "Distance between the easternmost and westernmost records.", "lon_range", "deg"),
    "abs_lat_median": ("geo", "Distance from the equator", "Median absolute latitude of the records.", "abs_lat_median", "deg"),
    "lat_median": ("geo", "Latitude", "Median latitude of the records.", "lat_median", "deg"),
    "lon_median": ("geo", "Longitude", "Median longitude of the records.", "lon_median", "deg"),
    "log_native_l3": ("geo", "Native botanical countries", "Number of TDWG level-3 regions in the native range (Kew WCVP).", "n_native_l3", "count"),
    "endemic_indian_subcontinent": ("geo", "Endemic to the Indian subcontinent", "The whole native range lies inside TDWG region 40.", None, "bool"),
    "log_gbif_count": ("sampling", "GBIF records", "All GBIF occurrence records of the species, anywhere in the world.", "gbif_count", "count"),
    "log_n_native": ("sampling", "Native-range records", "Records that fall inside the native range.", "n_native", "count"),
    "frac_native": ("sampling", "Share of records in native range", "Native-range records ÷ all gridded records. Low values mean mostly cultivated or introduced records.", "frac_native", "pct"),
    "frac_since_2000": ("sampling", "Share of records since 2000", "Among dated native-range records.", "frac_since_2000", "pct"),
    "frac_specimen": ("sampling", "Share of herbarium specimens", "Preserved specimens as a share of all GBIF records, against field observations.", "frac_specimen", "pct"),
    "last_year": ("sampling", "Most recent record", "Year of the latest native-range record.", "last_year", "year"),
    "n_countries_gbif": ("sampling", "Countries with records", "Countries with GBIF records. GBIF returned no country facet in this snapshot, so the value is 0 for every species and the model cannot use it.", "n_countries_gbif", "count"),
    "frac_cells_single_record": ("sampling", "Cells with a single record", "Share of occupied cells with only one record, a sign of sparse sampling.", "frac_cells_single_record", "pct"),
    **{f"life_{l}": ("life", f"Life form: {l}", f"Kew WCVP describes the species as {'an' if l[0] in 'aeiou' else 'a'} {l}.", None, "bool") for l in LIFEFORMS},
    "climate_tropical": ("climate", "Climate: tropical", "Kew WCVP climate zone includes tropical.", None, "bool"),
    "climate_temperate": ("climate", "Climate: temperate", "Kew WCVP climate zone includes temperate.", None, "bool"),
    "climate_subalpine": ("climate", "Climate: subalpine or montane", "Kew WCVP climate zone includes subalpine, alpine or montane.", None, "bool"),
}
GROUPS = [("range", "Range size"), ("geo", "Geography"), ("sampling", "Sampling effort and recency"),
          ("life", "Life form"), ("climate", "Climate")]


def export_features(m: dict):
    """Feature analysis on the training species (the same 1,619 the model is validated on)."""
    lab = pd.read_csv(PROCESSED / "oof_predictions.csv")[["speciesKey", "threatened"]] \
        .merge(prepare(pd.read_csv(PROCESSED / "features.csv")), on="speciesKey", how="left")
    y = lab["threatened"].values
    imp = pd.read_csv(PROCESSED / "importance.csv").set_index("feature")
    out = []
    for f in FEATURES:
        group, label, desc, raw, unit = FEATURE_INFO[f]
        x = lab[f].astype(float)
        ok = x.notna().values
        const = x[ok].nunique() <= 1
        rec = {"key": f, "group": group, "label": label, "desc": desc, "unit": unit, "constant": bool(const),
               "n_missing": int((~ok).sum()),
               "auc": None if const else round(float(roc_auc_score(y[ok], x[ok])), 4),
               "importance": round(float(imp.loc[f, "importance"]), 5), "importance_sd": round(float(imp.loc[f, "sd"]), 5)}
        if unit == "bool":
            rec["share"] = [round(float(x[ok & (y == c)].mean()), 4) for c in (1, 0)]
        else:
            r = lab[raw].astype(float)
            rec["median"] = [round(float(r[(y == c) & r.notna().values].median()), 4) for c in (1, 0)]
            if not const:
                lo, hi = np.nanpercentile(x, [1, 99])
                edges = np.linspace(lo, hi, 21)
                xc = np.clip(x[ok], lo, hi)
                rec["log"] = f.startswith("log_")
                rec["edges"] = [round(float(e), 4) for e in edges]
                rec["hist"] = [[round(float(v), 4) for v in np.histogram(xc[y[ok] == c], edges)[0] / max(1, (y[ok] == c).sum())]
                               for c in (1, 0)]
        out.append(rec)
    payload = {"n": int(len(lab)), "n_threatened": int(y.sum()), "groups": GROUPS, "features": out,
               "ablation": {"range_only": m["range_only_auc_mean"], "range_only_sd": m["range_only_auc_sd"],
                            "all": m["ml_all"]["roc_auc"], "all_sd": m["ml_all_sd"]["roc_auc"],
                            "criterion_b": m["baseline_all"]["roc_auc"]}}
    (SITE / "features.json").write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")


def main():
    SITE.mkdir(parents=True, exist_ok=True)
    df = pd.read_csv(PROCESSED / "predictions.csv")
    df["iucn_code"] = df["iucn_code"].fillna("NE")
    for c in BOOLS:
        df[c] = df[c].astype(bool)
    df["endemic_indian_subcontinent"] = (df["endemic_indian_subcontinent"] == 1)
    if "iucn_source" not in df:
        df["iucn_source"] = None
    recs = [{KEYS[c]: clean(r[c]) for c in KEYS} for _, r in df[list(KEYS)].iterrows()]
    for rec in recs:  # score drivers are stored as JSON text in the CSV
        rec["dr"] = json.loads(rec["dr"]) if isinstance(rec["dr"], str) else None
    (SITE / "species.json").write_text(json.dumps(recs, separators=(",", ":")), encoding="utf-8")

    m = json.loads((PROCESSED / "metrics.json").read_text())
    rec = INTERIM / "iucn_reconciled.csv"
    if rec.exists():
        m["n_rejected_synonyms"] = int(pd.read_csv(rec)["rejected_synonym_assessments"].notna().sum())
    def no_nan(o):  # browsers reject NaN in JSON
        if isinstance(o, dict):
            return {k: no_nan(v) for k, v in o.items()}
        if isinstance(o, list):
            return [no_nan(v) for v in o]
        return None if isinstance(o, float) and np.isnan(o) else o
    (SITE / "metrics.json").write_text(json.dumps(no_nan(m), indent=1, allow_nan=False))
    imp = pd.read_csv(PROCESSED / "importance.csv").head(12)
    (SITE / "importance.json").write_text(imp[["label", "importance", "sd"]].round(5).to_json(orient="records"))

    pts = pd.read_csv(PROCESSED / "points.csv.gz")
    out = SITE / "points"
    out.mkdir(exist_ok=True)
    for key, g in pts.groupby("speciesKey"):
        if len(g) > MAX_CELLS:
            g = g.sample(MAX_CELLS, random_state=0)
        arr = [[round(a, 3), round(b, 3), int(c), int(d) if pd.notna(d) else None]
               for a, b, c, d in g[["lat", "lon", "records", "last_year"]].itertuples(index=False)]
        (out / f"{int(key)}.json").write_text(json.dumps(arr, separators=(",", ":")))

    # hotspots of unassessed, screened-threatened, non-cultivated species (0.5 degree cells)
    sel = df[df["assessment_gap"] & df["screen_threatened"] & ~df["widely_cultivated"]]
    hp = pts[pts["speciesKey"].isin(sel["speciesKey"])].copy()
    hp["cy"] = (np.floor(hp["lat"] / 0.5) * 0.5 + 0.25).round(2)
    hp["cx"] = (np.floor(hp["lon"] / 0.5) * 0.5 + 0.25).round(2)
    names = dict(zip(sel["speciesKey"], sel["accepted_name"]))
    hs = hp.groupby(["cy", "cx"])["speciesKey"].agg(lambda s: sorted({names[k] for k in s})).reset_index()
    hs = [[r.cy, r.cx, r.speciesKey] for r in hs.itertuples()]
    (SITE / "hotspots.json").write_text(json.dumps(hs, separators=(",", ":")))

    export_features(m)

    size = sum(f.stat().st_size for f in SITE.rglob("*") if f.is_file()) / 1e6
    print(f"{len(recs)} species, {len(hs)} hotspot cells, site data {size:.1f} MB")


if __name__ == "__main__":
    main()

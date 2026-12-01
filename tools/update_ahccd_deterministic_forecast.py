#!/usr/bin/env python3

# ============================================================
# 1. Imports and configuration
# ============================================================

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import re

import numpy as np
import pandas as pd
import requests
import urllib3
import xarray as xr

urllib3.disable_warnings(
    urllib3.exceptions.InsecureRequestWarning
)

DASH = Path(__file__).resolve().parents[1]
ROOT = Path("/FOME/jupyter/Apps/Forecast_Benchmark")

RAW = ROOT / "Data/raw/deterministic"
INTERIM = ROOT / "Data/interim/deterministic"

RAW.mkdir(parents=True, exist_ok=True)
INTERIM.mkdir(parents=True, exist_ok=True)

API = "https://api.open-meteo.com/v1/forecast"
TZ = "America/Whitehorse"

ISSUE = datetime.now(
    ZoneInfo(TZ)
).date().isoformat()

MODELS = {
    "gdps": ("cmc_gem_gdps", 11),
    "rdps": ("cmc_gem_rdps", 5),
    "hrdps": ("cmc_gem_hrdps", 3),
    "ifs_det": ("ecmwf_ifs", 16),
    "aifs_det": ("ecmwf_aifs025_single", 16),
    "gfs_det": ("ncep_gfs_global", 16),
}

SESSION = requests.Session()


# ============================================================
# 2. Read existing AHCCD station coordinates
# ============================================================

manifest = json.loads(
    (
        DASH /
        "data/interactive/ahccd_temperature/manifest.json"
    ).read_text()
)

stations = manifest["stations"]


def slug(value):

    if isinstance(value, bytes):
        value = value.decode("utf-8")

    return re.sub(
        r"[^A-Z0-9]+",
        "_",
        str(value).upper()
    ).strip("_")


with xr.open_dataset(manifest["source_file"]) as ds:

    indices = {
        slug(v): i
        for i, v in enumerate(ds.station_name.values)
    }

    coords = {
        s["id"]: {
            field: float(
                ds[field].isel(
                    station=indices[s["id"]]
                ).item()
            )
            for field in [
                "latitude",
                "longitude",
                "elevation"
            ]
        }
        for s in stations
    }


# ============================================================
# 3. Download one model for multiple stations
# ============================================================

def fetch(model, days, station_ids):

    locations = {
        field: ",".join(
            str(coords[s][field])
            for s in station_ids
        )
        for field in [
            "latitude",
            "longitude",
            "elevation"
        ]
    }

    response = SESSION.get(
        API,
        params={
            **locations,
            "models": model,
            "hourly": "temperature_2m",
            "forecast_days": days,
            "timezone": TZ,
            "temperature_unit": "celsius",
        },
        verify=False,
        timeout=120,
    )

    if not response.ok:
        print(response.text[:500], flush=True)

    response.raise_for_status()

    stamp = datetime.now(timezone.utc).isoformat()

    payloads = response.json()

    if isinstance(payloads, dict):
        payloads = [payloads]

    if len(payloads) != len(station_ids):
        raise ValueError("Unexpected station response count")

    return {
        station: {
            "downloaded_utc": stamp,
            "payload": payload,
        }
        for station, payload in zip(
            station_ids, payloads
        )
    }


# ============================================================
# 4. Calculate complete local daily forecasts
# ============================================================

def daily_records(station, result):

    hourly = result["payload"]["hourly"]

    series = pd.Series(
        hourly["temperature_2m"],
        index=pd.to_datetime(hourly["time"]),
        dtype=float,
    )

    records = []

    for day, group in series.groupby(
        series.index.normalize()
    ):

        valid_date = day.date().isoformat()

        if valid_date <= ISSUE:
            continue

        if len(group) != 24:
            continue

        if group.index.hour.nunique() != 24:
            continue

        if not np.isfinite(group.to_numpy()).all():
            continue

        records.append({
            "station_id": station,
            "date": valid_date,
            "mean": round(float(group.mean()), 2),
            "downloaded_utc": result["downloaded_utc"],
        })

    return records


def save_json(path, payload):

    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            payload,
            separators=(",", ":"),
            allow_nan=False,
        ) + "\n"
    )

    temporary.replace(path)


# ============================================================
# 5. Collect each model and preserve previous downloads
# ============================================================

failures = []

for key, (api_model, days) in MODELS.items():

    path = INTERIM / f"{ISSUE}_{key}.json"

    archive = (
        json.loads(path.read_text())
        if path.exists()
        else {
            "model": key,
            "api_model": api_model,
            "issue_date_local": ISSUE,
            "records": [],
        }
    )

    covered = {
        r["station_id"]
        for r in archive["records"]
    }

    missing = [
        station
        for station in coords
        if station not in covered
    ]

    if not missing:

        print(
            f"{key}: already archived for all stations",
            flush=True,
        )

        continue

    results = {}

    try:

        results = fetch(
            api_model,
            days,
            missing
        )

    except requests.HTTPError as exc:

        # Regional models may not cover every station.
        # If a combined request fails, try individual stations.

        if (
            key in {"rdps", "hrdps"}
            and exc.response.status_code == 400
        ):

            for station in missing:

                try:

                    results.update(
                        fetch(
                            api_model,
                            days,
                            [station]
                        )
                    )

                except Exception as err:

                    print(
                        f"{key} {station}: {err}",
                        flush=True,
                    )

        else:

            failures.append(key)
            print(f"{key}: {exc}", flush=True)
            continue

    except Exception as exc:

        failures.append(key)
        print(f"{key}: {exc}", flush=True)
        continue

    # Preserve original API responses.

    raw_folder = RAW / ISSUE
    raw_folder.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )

    save_json(
        raw_folder / f"{key}_{stamp}.json",
        results,
    )

    # Add forecasts only for previously missing stations.

    for station, result in results.items():

        archive["records"].extend(
            daily_records(station, result)
        )

    if archive["records"]:

        save_json(path, archive)

        coverage = pd.DataFrame(archive["records"])

        print(
            f"{key}: "
            f"{coverage.station_id.nunique()}/"
            f"{len(coords)} stations | "
            f"{len(coverage)} daily forecasts",
            flush=True,
        )

    else:

        print(
            f"{key}: no complete future local days",
            flush=True,
        )

        failures.append(key)

if failures:
    print("Models requiring retry:", failures)
    raise SystemExit(1)


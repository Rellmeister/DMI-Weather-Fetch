"""
DMI HARMONIE-DINI point forecast - downloader.

Called by dmi_update.py. For every forecast hour of the selected model run it:
  1. reads the GRIB file's ".index" (a table of contents: which weather
     field starts at which byte),
  2. downloads only the wanted fields with HTTP Range requests
     (instead of the whole ~600 MB file),
  3. asks wgrib2 for the value at the grid point nearest to LAT/LON,
  4. writes everything to one JSON file.

Run it through dmi_update.py. Direct use:
  python dmi_stream.py --manifest dmi_selected_run.json --lat 55.6761 --lon 12.5683
"""

import argparse
import concurrent.futures
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

USER_AGENT = "dmi-harmonie-point/1.0"
TIMEOUT = 180

# Largest allowed distance between your point and the chosen grid point.
# DINI grid spacing is about 2 km, so a correct point is always within
# ~1.5 km. Anything further away means the point is outside the model area.
MAX_GRID_DISTANCE_KM = 5.0

# Parameter -> GRIB level, as written in DMI's .index files.
WANTED = {
    # Temperature / humidity
    "TMP": "2 m above ground",
    "DPT": "2 m above ground",
    "RH": "2 m above ground",
    # Wind
    "WIND": "10 m above ground",
    "WDIR": "10 m above ground",
    "GUST": "10 m above ground",
    # Pressure / visibility
    "PRES": "0 m above mean sea level",
    "VIS": "0 m above ground",
    # Clouds
    "HCDC": "0 m above ground",
    "MCDC": "0 m above ground",
    "LCDC": "0 m above ground",
    "FRACCC": "0 m above ground",
    # Cloud base / top
    "CDCB": "atmos col",
    "CDCTOP": "atmos col",
    "CTOPTMP": "cloud top",
    # Cloud water / ice
    "TCOLW": "atmos col",
    "TCOLI": "atmos col",
    # Precipitation
    "TPRATE": "surface",
    "RPRATE": "0 m above ground",
    "GPRATE": "0 m above ground",
    # Radiation
    "GRAD": "0 m above ground",
    "DSWRF": "0 m above ground",
    # Convection
    "CAPE": "atmos col",
    "CIN": "atmos col",
}


# ============================================================
# Small helpers
# ============================================================

def parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def human_size(size):
    if size is None:
        return "unknown"
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} kB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024 ** 3:.2f} GB"


def safe_round(value, digits=2):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except Exception:
        return None


def normalize_percent(value):
    if value is None:
        return None
    value = float(value)
    if 0.0 <= value <= 1.0:
        value *= 100.0
    return max(0.0, min(100.0, value))


def normalize_pressure_hpa(value):
    if value is None:
        return None
    value = float(value)
    if value > 2000:
        value /= 100.0
    return value


def normalize_visibility_km(value):
    if value is None:
        return None
    value = float(value)
    if value > 100:
        value /= 1000.0
    return value


def kelvin_to_celsius(value):
    if value is None:
        return None
    value = float(value)
    if value > 150:
        value -= 273.15
    return value


def distance_km(lat1, lon1, lat2, lon2):
    """Great-circle distance. Handles longitudes given as 0..360."""
    dlon = ((lon2 - lon1 + 180.0) % 360.0) - 180.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(dlon)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


# ============================================================
# HTTP with retry (one requests.get per call: used from threads)
# ============================================================

def http_get(url, headers=None, timeout=TIMEOUT, attempts=4):
    last_error = None
    base_headers = {"User-Agent": USER_AGENT}
    if headers:
        base_headers.update(headers)

    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(url, headers=base_headers, timeout=timeout)
            if response.status_code in {429, 500, 502, 503, 504}:
                raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
            response.raise_for_status()
            return response
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                break
            wait = attempt * 2
            print(f"  HTTP attempt {attempt} failed. Retrying in {wait} s...")
            time.sleep(wait)

    raise last_error


# ============================================================
# Read the .index (table of contents) of one GRIB file
# ============================================================

def get_index_entries(grib_url):
    response = http_get(grib_url + ".index")
    entries = []

    for line in response.text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(":")
        if len(parts) < 5:
            continue
        try:
            message_number = int(parts[0])
            offset = int(parts[1])
        except ValueError:
            continue

        fields = parts[2:]
        entries.append({
            "message_number": message_number,
            "offset": offset,
            "parameter": fields[1].strip() if len(fields) >= 2 else "",
            "level": fields[2].strip() if len(fields) >= 3 else "",
            "step": fields[3].strip() if len(fields) >= 4 else "",
            "size": None,
        })

    entries.sort(key=lambda x: x["offset"])
    if len(entries) < 2:
        raise RuntimeError("Too few entries in the DMI index.")

    # Ask for one byte to learn the total file size.
    response = http_get(grib_url, headers={"Range": "bytes=0-0"})
    if response.status_code != 206:
        raise RuntimeError("DMI server did not answer HTTP 206 to a Range request.")
    try:
        full_size = int(response.headers.get("Content-Range", "").split("/")[-1])
    except Exception as exc:
        raise RuntimeError("Could not read the full GRIB file size.") from exc

    for i, entry in enumerate(entries):
        next_offset = entries[i + 1]["offset"] if i < len(entries) - 1 else full_size
        entry["size"] = next_offset - entry["offset"]

    return entries, full_size


def select_entries(entries):
    selected = []
    for entry in entries:
        parameter = entry["parameter"].strip().upper()
        if parameter not in WANTED:
            continue
        wanted_level = WANTED[parameter]
        if wanted_level is not None and entry["level"].strip().lower() != wanted_level.lower():
            continue
        if parameter == "TMP":
            step = entry["step"].lower()
            if "min" in step or "max" in step:
                continue
        selected.append(entry)
    selected.sort(key=lambda x: x["offset"])
    return selected


# ============================================================
# The downloader (one instance per run)
# ============================================================

class PointDownloader:

    def __init__(self, lat, lon, wgrib2, parallel_downloads, forecast_workers):
        self.lat = lat
        self.lon = lon
        self.wgrib2 = wgrib2
        self.parallel_downloads = parallel_downloads
        self.forecast_workers = forecast_workers
        # Global limit: never more than parallel_downloads Range requests at once,
        # even when several forecast hours run in parallel.
        self.range_semaphore = threading.BoundedSemaphore(parallel_downloads)
        self.grid_point = None
        self.grid_lock = threading.Lock()

    def download_message(self, grib_url, entry):
        start = entry["offset"]
        end = start + entry["size"] - 1
        with self.range_semaphore:
            response = http_get(grib_url, headers={"Range": f"bytes={start}-{end}"})
        if response.status_code != 206:
            raise RuntimeError("Range request did not return HTTP 206.")
        content = response.content
        if len(content) != entry["size"]:
            raise RuntimeError(
                f"Wrong size for {entry['parameter']}: {len(content)} vs {entry['size']}."
            )
        if content[:4] != b"GRIB":
            raise RuntimeError(f"{entry['parameter']} does not start with GRIB.")
        return content

    def check_grid_point(self, line):
        """Stop if wgrib2's nearest grid point is far from the requested point."""
        match = re.search(r"lon=([^\s,]+),lat=([^\s,]+)", line)
        if not match:
            return
        grid_lon, grid_lat = float(match.group(1)), float(match.group(2))
        if grid_lat > 90 or grid_lat < -90:
            # wgrib2 answers lon=999,lat=999 when the point is not on the grid.
            raise RuntimeError(
                f"The point {self.lat}, {self.lon} is outside the HARMONIE-DINI "
                "model area. Choose a point inside the area (see README)."
            )
        dist = distance_km(self.lat, self.lon, grid_lat, grid_lon)
        with self.grid_lock:
            if self.grid_point is None:
                self.grid_point = {
                    "lat": round(grid_lat, 5),
                    "lon": round(((grid_lon + 180.0) % 360.0) - 180.0, 5),
                    "distance_km": round(dist, 2),
                }
        if dist > MAX_GRID_DISTANCE_KM:
            raise RuntimeError(
                f"The point {self.lat}, {self.lon} seems to be outside the "
                f"HARMONIE-DINI model area: nearest grid point is {dist:.0f} km away "
                f"({grid_lat:.3f}, {grid_lon:.3f}). Choose a point inside the area."
            )

    def read_grib_blobs(self, contents):
        """Write the messages to a temp file and let wgrib2 read the point value."""
        if not contents:
            return []

        fd, filename = tempfile.mkstemp(prefix="dmi_wgrib2_batch_", suffix=".grib2")
        os.close(fd)

        try:
            with open(filename, "wb") as f:
                for content in contents:
                    f.write(content)

            command = [self.wgrib2, filename, "-lon", str(self.lon), str(self.lat)]
            wgrib2_dir = os.path.dirname(self.wgrib2) or None
            result = subprocess.run(command, capture_output=True, text=True, cwd=wgrib2_dir)
            if result.returncode != 0:
                raise RuntimeError(f"wgrib2 returned {result.returncode}: {result.stderr}")

            decoded = []
            for line in result.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                self.check_grid_point(line)
                match = re.search(r"(?:^|,)val=([^\s,]+)", line)
                if not match:
                    raise RuntimeError(f"Could not read a value from wgrib2 output: {line}")
                value_text = match.group(1)
                if value_text.lower() in {"nan", "undefined", "missing"}:
                    value = None
                else:
                    value = float(value_text)
                    # wgrib2 uses e.g. 9.999e+20 for missing values.
                    if abs(value) >= 9.0e20:
                        value = None
                decoded.append({"value": value})

            if len(decoded) != len(contents):
                raise RuntimeError(
                    f"Wrong number of values from wgrib2: expected {len(contents)}, "
                    f"got {len(decoded)}."
                )
            return decoded

        finally:
            for attempt in range(10):
                try:
                    if os.path.exists(filename):
                        os.remove(filename)
                    break
                except PermissionError:
                    if attempt == 9:
                        print("WARNING: could not delete temporary GRIB file:", filename)
                        break
                    time.sleep(0.1)

    def precheck_point(self, item):
        """Download one small field and check the point before the big download."""
        grib_url = item["asset"]["data"]["href"]
        entries, _ = get_index_entries(grib_url)
        candidates = [e for e in select_entries(entries) if e["parameter"].strip().upper() == "TMP"]
        if not candidates:
            return
        self.read_grib_blobs([self.download_message(grib_url, candidates[0])])

    def download_weather_package(self, item):
        grib_url = item["asset"]["data"]["href"]
        entries, full_size = get_index_entries(grib_url)
        selected = select_entries(entries)
        if not selected:
            raise RuntimeError("None of the wanted DMI parameters were found.")

        contents = [None] * len(selected)
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.parallel_downloads) as executor:
            future_map = {
                executor.submit(self.download_message, grib_url, entry): i
                for i, entry in enumerate(selected)
            }
            for future in concurrent.futures.as_completed(future_map):
                contents[future_map[future]] = future.result()

        decoded_messages = self.read_grib_blobs(contents)

        values = {}
        downloaded_bytes = 0
        for entry, content, decoded in zip(selected, contents, decoded_messages):
            # If a parameter appears twice, the last one wins.
            values[entry["parameter"].strip().upper()] = decoded
            downloaded_bytes += len(content)

        return {
            "values": values,
            "downloaded_bytes": downloaded_bytes,
            "full_size": full_size,
            "message_count": len(selected),
        }


# ============================================================
# Build the forecast rows
# ============================================================

def raw_value(values, parameter):
    field = values.get(parameter)
    if not field:
        return None
    return field.get("value")


def build_forecast(run_entries, value_cache, latest_run):
    by_valid = {entry["valid"]: entry for entry in run_entries}
    forecast = []

    for entry in run_entries:
        valid = entry["valid"]
        step = int((valid - latest_run).total_seconds() / 3600)
        values = value_cache[entry["item"]["id"]]["values"]

        previous_values = {}
        previous_entry = by_valid.get(valid - timedelta(hours=1))
        if previous_entry is not None:
            previous_values = value_cache[previous_entry["item"]["id"]]["values"]

        cloud_base = raw_value(values, "CDCB")
        cloud_top = raw_value(values, "CDCTOP")
        if cloud_base is not None and cloud_base >= 9999:
            cloud_base = None
        if cloud_top is not None and cloud_top >= 9999:
            cloud_top = None

        # TPRATE and GRAD are accumulated since model start:
        # the hourly amount is this hour minus the previous hour.
        precipitation = None
        current_precip = raw_value(values, "TPRATE")
        previous_precip = raw_value(previous_values, "TPRATE")
        if current_precip is not None and previous_precip is not None:
            precipitation = max(0.0, current_precip - previous_precip)

        solar = None
        current_grad = raw_value(values, "GRAD")
        previous_grad = raw_value(previous_values, "GRAD")
        if current_grad is not None and previous_grad is not None:
            solar = max(0.0, (current_grad - previous_grad) / 3600.0)

        forecast.append({
            "horizon_hours": step,
            "valid_time": valid.isoformat(),
            "model_run": latest_run.isoformat(),
            "model_step_hours": step,
            "temperature_c": safe_round(kelvin_to_celsius(raw_value(values, "TMP")), 2),
            "dewpoint_c": safe_round(kelvin_to_celsius(raw_value(values, "DPT")), 2),
            "relative_humidity_pct": safe_round(normalize_percent(raw_value(values, "RH")), 1),
            "pressure_hpa": safe_round(normalize_pressure_hpa(raw_value(values, "PRES")), 1),
            "visibility_km": safe_round(normalize_visibility_km(raw_value(values, "VIS")), 2),
            "wind_speed_ms": safe_round(raw_value(values, "WIND"), 2),
            "wind_direction_deg": safe_round(raw_value(values, "WDIR"), 0),
            "wind_gust_ms": safe_round(raw_value(values, "GUST"), 2),
            "cloud_total_pct": safe_round(normalize_percent(raw_value(values, "FRACCC")), 1),
            "cloud_low_pct": safe_round(normalize_percent(raw_value(values, "LCDC")), 1),
            "cloud_medium_pct": safe_round(normalize_percent(raw_value(values, "MCDC")), 1),
            "cloud_high_pct": safe_round(normalize_percent(raw_value(values, "HCDC")), 1),
            "cloud_base_m": safe_round(cloud_base, 0),
            "cloud_top_m": safe_round(cloud_top, 0),
            "cloud_top_temperature_c": safe_round(kelvin_to_celsius(raw_value(values, "CTOPTMP")), 2),
            "cloud_water_kgm2": safe_round(raw_value(values, "TCOLW"), 4),
            "cloud_ice_kgm2": safe_round(raw_value(values, "TCOLI"), 4),
            "precipitation_mm_1h": safe_round(precipitation, 3),
            "rain_rate": safe_round(raw_value(values, "RPRATE"), 6),
            "graupel_rate": safe_round(raw_value(values, "GPRATE"), 6),
            "solar_radiation_wm2": safe_round(solar, 1),
            "downward_shortwave": safe_round(raw_value(values, "DSWRF"), 2),
            "cape_jkg": safe_round(raw_value(values, "CAPE"), 1),
            "cin_jkg": safe_round(raw_value(values, "CIN"), 1),
        })

    return forecast


# ============================================================
# Main
# ============================================================

def load_manifest(path):
    path = Path(path)
    if not path.exists():
        raise RuntimeError(f"DMI manifest missing: {path}")
    with path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    latest_run = parse_time(manifest.get("model_run"))
    items = manifest.get("items", [])
    if latest_run is None or not items:
        raise RuntimeError("DMI manifest has no model_run or no usable items.")

    run_entries = []
    for item in items:
        properties = item.get("properties", {})
        run = parse_time(properties.get("modelRun"))
        valid = parse_time(properties.get("datetime"))
        href = item.get("asset", {}).get("data", {}).get("href")
        if run == latest_run and valid is not None and href:
            run_entries.append({"run": run, "valid": valid, "item": item})
    run_entries.sort(key=lambda x: x["valid"])

    expected_count = manifest.get("forecast_count")
    if expected_count is not None and len(run_entries) != int(expected_count):
        raise RuntimeError(
            f"DMI manifest mismatch: {len(run_entries)} usable items != expected {expected_count}."
        )
    if not run_entries:
        raise RuntimeError("DMI manifest gave no usable forecast times.")
    return latest_run, run_entries


def main():
    sys.stdout.reconfigure(line_buffering=True)
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Download a DMI HARMONIE-DINI point forecast.")
    parser.add_argument("--manifest", required=True, help="Manifest written by dmi_update.py.")
    parser.add_argument("--lat", type=float, required=True, help="Latitude, decimal degrees.")
    parser.add_argument("--lon", type=float, required=True, help="Longitude, decimal degrees (east positive).")
    parser.add_argument("--wgrib2", default="wgrib2", help="Path to wgrib2 (default: found on PATH).")
    parser.add_argument("--output", default=str(here / "dmi_forecast.json"), help="Output JSON file.")
    parser.add_argument("--parallel-downloads", type=int, default=12)
    parser.add_argument("--forecast-workers", type=int, default=6)
    args = parser.parse_args()

    output_path = Path(args.output)
    latest_run, run_entries = load_manifest(args.manifest)

    downloader = PointDownloader(
        lat=args.lat,
        lon=args.lon,
        wgrib2=args.wgrib2,
        parallel_downloads=args.parallel_downloads,
        forecast_workers=args.forecast_workers,
    )

    print()
    print("=" * 76)
    print("DMI HARMONIE-DINI - RANGE STREAM + WGRIB2")
    print("=" * 76)
    print("Point:", args.lat, args.lon)
    print("Max parallel Range requests:", args.parallel_downloads)
    print("Parallel forecast hours:", args.forecast_workers)
    print("Model run:", latest_run.isoformat())
    print("Forecast hours:", len(run_entries))
    print("First valid time:", run_entries[0]["valid"].isoformat())
    print("Last valid time:", run_entries[-1]["valid"].isoformat())
    print()

    downloader.precheck_point(run_entries[0]["item"])
    print("Point is inside the model area. Grid point:", downloader.grid_point)
    print()

    value_cache = {}
    total_downloaded = 0
    total_full_equivalent = 0
    total_messages = 0
    whole_start = time.perf_counter()

    def fetch_one(number, entry):
        print(f"Fetching {number}/{len(run_entries)}: {entry['valid'].isoformat()}")
        return entry["item"]["id"], downloader.download_weather_package(entry["item"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.forecast_workers) as executor:
        futures = [
            executor.submit(fetch_one, i, entry)
            for i, entry in enumerate(run_entries, start=1)
        ]
        for future in concurrent.futures.as_completed(futures):
            file_id, package = future.result()
            value_cache[file_id] = package
            total_downloaded += package["downloaded_bytes"]
            total_full_equivalent += package["full_size"]
            total_messages += package["message_count"]

    snapshot_created_at = datetime.now(timezone.utc).isoformat()
    forecast = build_forecast(run_entries, value_cache, latest_run)

    reduction = (
        round((1.0 - total_downloaded / total_full_equivalent) * 100.0, 1)
        if total_full_equivalent else None
    )

    output = {
        "source": "DMI HARMONIE-DINI (DMI open data)",
        "retrieval_method": "STAC GRIB index + HTTP Range + wgrib2",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_created_at": snapshot_created_at,
        "base_time": latest_run.isoformat(),
        "latitude": args.lat,
        "longitude": args.lon,
        "grid_point": downloader.grid_point,
        "model_run": latest_run.isoformat(),
        "forecast_count": len(forecast),
        "download_stats": {
            "forecast_files": len(run_entries),
            "grib_messages": total_messages,
            "downloaded_bytes": total_downloaded,
            "downloaded_mb": round(total_downloaded / 1024 / 1024, 1),
            "full_grib_equivalent_bytes": total_full_equivalent,
            "full_grib_equivalent_gb": round(total_full_equivalent / 1024 ** 3, 2),
            "traffic_reduction_pct": reduction,
        },
        "forecast": forecast,
    }

    # Write to a temp file first, then swap: a reader never sees half a file.
    temporary_output = output_path.with_suffix(".json.tmp")
    with temporary_output.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    temporary_output.replace(output_path)

    whole_seconds = time.perf_counter() - whole_start
    print()
    print("=" * 76)
    print("DONE")
    print("=" * 76)
    print("Model run:", latest_run.isoformat())
    print("Forecast rows:", len(forecast))
    if downloader.grid_point:
        print("Grid point used:", downloader.grid_point)
    print("GRIB messages:", total_messages)
    print("Downloaded:", human_size(total_downloaded))
    print("Full GRIB files would be:", human_size(total_full_equivalent))
    if reduction is not None:
        print("Traffic saved:", f"{reduction:.1f} %")
    print("Run time:", f"{whole_seconds:.1f} s")
    print("JSON:", output_path)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print()
        print("STOP:", error)
        sys.exit(1)

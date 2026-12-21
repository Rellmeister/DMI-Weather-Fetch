"""
DMI HARMONIE-DINI point forecast - start here.

  python dmi_update.py                 uses settings.json
  python dmi_update.py --lat 55.6761 --lon 12.5683
  python dmi_update.py --hours 12      only the next 12 hours (less data)
  python dmi_update.py --dry-run       choose a model run, download nothing big

What it does:
  1. Asks DMI's open-data catalogue (STAC) which HARMONIE-DINI model runs exist.
  2. Picks the newest run where every hour from +1 h to +24 h (from now) is
     published and its .index file can be read.
  3. If your local dmi_forecast.json already holds that run for the same
     point, it stops: nothing is downloaded.
  4. Otherwise it runs dmi_stream.py, which downloads only the needed weather
     fields and reads out your point with wgrib2.
  5. Checks the new file. If anything is wrong, the previous file is restored.

No API key is needed.
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
PYTHON = sys.executable

API = (
    "https://opendataapi.dmi.dk/v1/forecastdata/"
    "collections/harmonie_dini_sf/items?limit=1000"
)
USER_AGENT = "dmi-harmonie-point/1.0"

# Hours from now that MUST be available before a run is accepted.
OPERATIVE_HORIZON_HOURS = 24
CORE_INDEX_ATTEMPTS = 3
CORE_INDEX_RETRY_SECONDS = 2
INDEX_TIMEOUT = 20

DEFAULT_SETTINGS = {
    "latitude": None,
    "longitude": None,
    "wgrib2": "wgrib2",
    "output": "dmi_forecast.json",
    "max_hours": None,
    "parallel_downloads": 12,
    "forecast_workers": 6,
}


# ============================================================
# Settings
# ============================================================

def load_settings(path, args):
    settings = dict(DEFAULT_SETTINGS)
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            settings.update({k: v for k, v in json.load(f).items() if not k.startswith("_")})
    elif args.lat is None or args.lon is None:
        print(f"STOP: {path.name} not found and no --lat/--lon given.")
        print("Copy settings.example.json to settings.json and enter your point.")
        raise SystemExit(1)

    if args.lat is not None:
        settings["latitude"] = args.lat
    if args.lon is not None:
        settings["longitude"] = args.lon
    if args.hours is not None:
        settings["max_hours"] = args.hours
    if args.output is not None:
        settings["output"] = args.output
    if args.wgrib2 is not None:
        settings["wgrib2"] = args.wgrib2

    try:
        settings["latitude"] = float(settings["latitude"])
        settings["longitude"] = float(settings["longitude"])
    except (TypeError, ValueError):
        print("STOP: latitude/longitude missing or not numbers in settings.")
        raise SystemExit(1)

    if settings["max_hours"] is not None:
        settings["max_hours"] = int(settings["max_hours"])
        if settings["max_hours"] < 1:
            print("STOP: max_hours must be at least 1.")
            raise SystemExit(1)

    output = Path(settings["output"])
    settings["output"] = output if output.is_absolute() else HERE / output
    return settings


def find_wgrib2(setting):
    """Return a runnable wgrib2 path, or stop with a helpful message."""
    candidates = []
    p = Path(setting)
    if p.is_absolute() or p.parent != Path("."):
        candidates.append(p if p.is_absolute() else HERE / p)
    else:
        found = shutil.which(setting)
        if found:
            candidates.append(Path(found))
        # Also look in a "wgrib2" folder next to this script.
        candidates.append(HERE / "wgrib2" / "wgrib2.exe")
        candidates.append(HERE / "wgrib2" / "wgrib2")

    for c in candidates:
        if c.exists():
            return str(c)

    print("STOP: wgrib2 was not found.")
    print("Install it (see README.md) and either put it on PATH,")
    print("in a folder called 'wgrib2' next to this script,")
    print('or set "wgrib2" in settings.json to its full path.')
    raise SystemExit(1)


# ============================================================
# Choosing the model run
# ============================================================

def parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def round_to_hour(dt):
    dt = dt.astimezone(timezone.utc)
    if dt.minute >= 30:
        dt = dt + timedelta(hours=1)
    return dt.replace(minute=0, second=0, microsecond=0)


def item_valid_time(item):
    return parse_time(item.get("properties", {}).get("datetime"))


def item_href(item):
    return item.get("asset", {}).get("data", {}).get("href")


def check_index(session, item, attempts=1):
    href = item_href(item)
    if not href:
        return False, "NO HREF", 0

    index_url = href + ".index"
    last_status = None
    for attempt in range(1, attempts + 1):
        try:
            response = session.get(index_url, timeout=INDEX_TIMEOUT, stream=True)
            last_status = response.status_code
            response.close()
        except requests.RequestException as exc:
            last_status = f"ERROR {type(exc).__name__}"
        if last_status == 200:
            return True, last_status, attempt
        if attempt < attempts:
            time.sleep(CORE_INDEX_RETRY_SECONDS)
    return False, last_status, attempts


def select_remote_target(items, max_hours=None, now=None):
    if now is None:
        now = datetime.now(timezone.utc)

    reference_hour = round_to_hour(now)
    horizon = OPERATIVE_HORIZON_HOURS
    if max_hours is not None:
        horizon = min(horizon, max_hours)
    cutoff = reference_hour + timedelta(hours=max_hours) if max_hours is not None else None

    required_times = [reference_hour + timedelta(hours=h) for h in range(1, horizon + 1)]
    required_set = set(required_times)

    run_items = {}
    for item in items:
        props = item.get("properties", {})
        run = parse_time(props.get("modelRun"))
        valid = parse_time(props.get("datetime"))
        if run is not None and valid is not None and item_href(item):
            if cutoff is not None and valid > cutoff:
                continue
            run_items.setdefault(run, []).append(item)

    if not run_items:
        raise RuntimeError("No usable DMI items found.")

    available_runs = sorted(run_items, reverse=True)
    newest_run = available_runs[0]
    newest_count = len({item_valid_time(i) for i in run_items[newest_run] if item_valid_time(i)})

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    for run in available_runs:
        items_for_run = sorted(run_items[run], key=item_valid_time)
        by_valid = {item_valid_time(i): i for i in items_for_run if item_valid_time(i) is not None}

        # A run cannot qualify if a required hour is not even listed yet.
        if any(valid not in by_valid for valid in required_times):
            continue

        # +1..+24 h is the guaranteed core. Short retry, because the catalogue
        # and the file storage can be a few seconds out of sync while publishing.
        accessible_required = []
        core_ok = True
        for valid in required_times:
            ok, _, _ = check_index(session, by_valid[valid], attempts=CORE_INDEX_ATTEMPTS)
            if not ok:
                core_ok = False
                break
            accessible_required.append(by_valid[valid])
        if not core_ok:
            continue

        # Other hours are best effort: a gap outside the core does not reject the run.
        accessible_optional = []
        skipped_optional = []
        for item in items_for_run:
            valid = item_valid_time(item)
            if valid in required_set:
                continue
            ok, status, _ = check_index(session, item, attempts=1)
            if ok:
                accessible_optional.append(item)
            else:
                skipped_optional.append((valid, status))

        accessible_items = sorted(accessible_required + accessible_optional, key=item_valid_time)
        accessible_valids = [item_valid_time(i) for i in accessible_items]
        if not accessible_valids:
            continue

        return {
            "run": run,
            "count": len(accessible_valids),
            "last_valid": accessible_valids[-1],
            "reference_hour": reference_hour,
            "required_through": reference_hour + timedelta(hours=horizon),
            "newest_run": newest_run,
            "newest_count": newest_count,
            "stac_count": len(items_for_run),
            "skipped_optional": skipped_optional,
            "items": accessible_items,
        }

    raise RuntimeError(
        "No DMI run has all hours published (with readable .index files) "
        f"from +1 h to +{horizon} h, {required_times[0].isoformat()} to "
        f"{required_times[-1].isoformat()}. Try again later."
    )


def fetch_remote_target(max_hours):
    response = requests.get(API, timeout=30, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    return select_remote_target(response.json().get("features", []), max_hours=max_hours)


# ============================================================
# Local file
# ============================================================

def load_local_state(path):
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    points = data.get("forecast", [])
    run = parse_time(data.get("model_run") or data.get("base_time"))
    valid_times = [parse_time(p.get("valid_time")) for p in points]
    valid_times = [v for v in valid_times if v is not None]
    if run is None or not valid_times:
        return None

    return {
        "run": run,
        "count": len(points),
        "last_valid": max(valid_times),
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
    }


def state_text(state):
    if state is None:
        return "none"
    return (
        f"run={state['run'].isoformat()}, "
        f"forecast hours={state['count']}, "
        f"last valid={state['last_valid'].isoformat()}"
    )


def local_covers_remote(local, remote, settings):
    if local is None:
        return False
    return (
        local["latitude"] == settings["latitude"]
        and local["longitude"] == settings["longitude"]
        and local["run"] == remote["run"]
        and local["count"] >= remote["count"]
        and local["last_valid"] >= remote["last_valid"]
    )


def validate_new_forecast(path, remote):
    local = load_local_state(path)
    if local is None:
        raise RuntimeError("The new forecast file cannot be read.")
    if local["run"] != remote["run"]:
        raise RuntimeError(
            f"Wrong model run after download: {local['run'].isoformat()} != {remote['run'].isoformat()}"
        )
    if local["count"] < remote["count"]:
        raise RuntimeError(f"Too few forecast rows after download: {local['count']} < {remote['count']}")
    if local["last_valid"] < remote["last_valid"]:
        raise RuntimeError(
            "Forecast too short after download: "
            f"{local['last_valid'].isoformat()} < {remote['last_valid'].isoformat()}"
        )
    return local


# ============================================================
# Main
# ============================================================

def main():
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description="DMI HARMONIE-DINI point forecast.")
    parser.add_argument("--settings", default=str(HERE / "settings.json"))
    parser.add_argument("--lat", type=float, help="Latitude (overrides settings).")
    parser.add_argument("--lon", type=float, help="Longitude, east positive (overrides settings).")
    parser.add_argument("--hours", type=int, help="Only fetch up to this many hours ahead.")
    parser.add_argument("--output", help="Output JSON file (overrides settings).")
    parser.add_argument("--wgrib2", help="Path to wgrib2 (overrides settings).")
    parser.add_argument("--force", action="store_true", help="Download even if the local file is current.")
    parser.add_argument("--dry-run", action="store_true", help="Choose a run and stop before downloading.")
    args = parser.parse_args()

    settings = load_settings(Path(args.settings), args)
    forecast_path = settings["output"]
    backup_path = forecast_path.with_name(forecast_path.stem + ".before_update.json")
    manifest_path = forecast_path.with_name("dmi_selected_run.json")
    wgrib2 = find_wgrib2(settings["wgrib2"])

    print()
    print("=" * 64)
    print("DMI HARMONIE-DINI - POINT FORECAST UPDATE")
    print("=" * 64)
    start = datetime.now()
    print("Start:", start.strftime("%Y-%m-%d %H:%M:%S"))
    print("Point:", settings["latitude"], settings["longitude"])
    print("wgrib2:", wgrib2)
    if settings["max_hours"] is not None:
        print("Limited to:", settings["max_hours"], "hours ahead")

    local_before = load_local_state(forecast_path)
    print("Local file:", state_text(local_before))
    print()
    print("Checking DMI catalogue...")

    try:
        remote = fetch_remote_target(settings["max_hours"])
    except Exception as e:
        print("STOP: could not choose a usable DMI model run.")
        print(e)
        raise SystemExit(1)

    print("Chosen DMI run:", state_text(remote))
    print(
        "Required:",
        (remote["reference_hour"] + timedelta(hours=1)).isoformat(),
        "->",
        remote["required_through"].isoformat(),
    )
    print("Listed / reachable forecast hours:", f"{remote['stac_count']} / {remote['count']}")
    if remote["skipped_optional"]:
        print("Optional hours skipped:", len(remote["skipped_optional"]))
        for valid, status in remote["skipped_optional"]:
            print(" ", valid.isoformat() if valid else "unknown", "->", status)
    if remote["newest_run"] != remote["run"]:
        print(
            "Newest run not complete yet:",
            remote["newest_run"].isoformat(),
            f"({remote['newest_count']} hours listed)",
        )

    if args.dry_run:
        print()
        print("DRY RUN - nothing downloaded.")
        return

    if not args.force and local_covers_remote(local_before, remote, settings):
        print()
        print("Local forecast already holds this run for this point. Nothing to download.")
        return

    print()
    print("New data available. Downloading...")

    had_old_forecast = forecast_path.exists()
    if had_old_forecast:
        shutil.copy2(forecast_path, backup_path)
    elif backup_path.exists():
        backup_path.unlink()

    try:
        manifest_payload = {
            "model_run": remote["run"].isoformat(),
            "forecast_count": remote["count"],
            "last_valid": remote["last_valid"].isoformat(),
            "reference_hour": remote["reference_hour"].isoformat(),
            "required_through": remote["required_through"].isoformat(),
            "stac_forecast_count": remote["stac_count"],
            "items": remote["items"],
        }
        temp_manifest = manifest_path.with_suffix(".json.tmp")
        with temp_manifest.open("w", encoding="utf-8") as f:
            json.dump(manifest_payload, f, ensure_ascii=False)
        temp_manifest.replace(manifest_path)

        command = [
            PYTHON, str(HERE / "dmi_stream.py"),
            "--manifest", str(manifest_path),
            "--lat", repr(settings["latitude"]),
            "--lon", repr(settings["longitude"]),
            "--wgrib2", wgrib2,
            "--output", str(forecast_path),
            "--parallel-downloads", str(int(settings["parallel_downloads"])),
            "--forecast-workers", str(int(settings["forecast_workers"])),
        ]
        result = subprocess.run(command, cwd=HERE)
        if result.returncode != 0:
            raise RuntimeError(f"dmi_stream.py ended with code {result.returncode}")

        new_state = validate_new_forecast(forecast_path, remote)
        print("New forecast verified:", state_text(new_state))

    except Exception as e:
        print()
        print("STOP: the new DMI forecast was not accepted.")
        print(e)
        if had_old_forecast and backup_path.exists():
            shutil.copy2(backup_path, forecast_path)
            print("The previous forecast file has been restored.")
        elif not had_old_forecast and forecast_path.exists():
            forecast_path.unlink()
        raise SystemExit(1)

    if backup_path.exists():
        backup_path.unlink()

    duration = (datetime.now() - start).total_seconds()
    print()
    print("=" * 64)
    print("UPDATE DONE")
    print("=" * 64)
    print("Run time:", f"{duration / 60:.1f} minutes")
    print("Forecast rows:", new_state["count"])
    print("File:", forecast_path)


if __name__ == "__main__":
    main()

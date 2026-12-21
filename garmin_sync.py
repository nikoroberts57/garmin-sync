"""Pull today's Garmin Connect data into Health Hub.

On your PC:
    python garmin_sync.py                       # sign in, print today's data and copy it
    python garmin_sync.py --setup GITHUB_USER   # one-time setup for the automatic GitHub sync

On GitHub (the workflow runs this every hour):
    python garmin_sync.py --publish data/garmin.json
    Needs GARMIN_TOKENS (the saved Garmin login) and GARMIN_KEY (the encryption key).

Your password is typed here once and never saved; Garmin issues a login token instead.
The published file is encrypted (AES-256-GCM); only a device with the key can read it.
Uses the unofficial python-garminconnect library, so Garmin changes can break it.
"""

import base64
import getpass
import json
import os
import secrets
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from garminconnect import Garmin, GarminConnectAuthenticationError

TOKENS = "~/.garminconnect/garmin_tokens.json"
APP_URL = "https://niko57.expo.app"


def login(tokens: str = TOKENS, interactive: bool = True) -> Garmin:
    try:
        api = Garmin()
        api.login(tokens)
        return api
    except (GarminConnectAuthenticationError, FileNotFoundError):
        if not interactive:
            raise SystemExit("Saved Garmin login no longer works. Run --setup on your PC again.")
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    api = Garmin(email, password, prompt_mfa=lambda: input("Garmin verification code: ").strip())
    api.login(tokens)
    return api


def latest_vo2(metrics) -> float | None:
    """Garmin's newest running VO2 max from a max-metrics range (it only updates after qualifying runs)."""
    items = [m for m in (metrics if isinstance(metrics, list) else [metrics]) if isinstance(m, dict)]
    items.sort(key=lambda m: (m.get("generic") or {}).get("calendarDate") or "")
    for m in reversed(items):
        g = m.get("generic") or {}
        v = g.get("vo2MaxPreciseValue") or g.get("vo2MaxValue")
        if v:
            return v
    return None


def to_import(summary: dict, hrv: dict | None, sleep: dict | None, readiness: list | None, vo2: float | None = None) -> dict:
    """Maps Garmin responses to Health Hub's import keys, dropping anything missing."""
    s = summary or {}
    h = (hrv or {}).get("hrvSummary") or {}
    dto = (sleep or {}).get("dailySleepDTO") or {}
    dist = s.get("totalDistanceMeters")
    out = {
        "steps": s.get("totalSteps"),
        "activeKcal": s.get("activeKilocalories"),
        "restingKcal": s.get("bmrKilocalories"),
        "distanceKm": dist / 1000 if dist is not None else None,
        "flights": s.get("floorsAscended"),
        "restingHR": s.get("restingHeartRate"),
        "restingHRBaseline": s.get("lastSevenDaysAvgRestingHeartRate"),
        "spo2": s.get("averageSpo2"),
        "respRate": s.get("avgWakingRespirationValue"),
        "hrv": h.get("lastNightAvg"),
        "hrvBaseline": h.get("weeklyAvg"),
        # Seconds, like the Shortcut sends; the app converts.
        "sleepHours": dto.get("sleepTimeSeconds") or None,
        "sleepDeep": dto.get("deepSleepSeconds"),
        "sleepCore": dto.get("lightSleepSeconds"),
        "sleepREM": dto.get("remSleepSeconds"),
        "sleepAwake": dto.get("awakeSleepSeconds"),
        "bodyBattery": s.get("bodyBatteryMostRecentValue"),
        "stress": s.get("averageStressLevel"),
        "garminReadiness": (readiness or [{}])[0].get("score") if readiness else None,
        # Garmin counts vigorous minutes double toward the weekly 150.
        "intensityMinutes": (s.get("moderateIntensityMinutes") or 0) + 2 * (s.get("vigorousIntensityMinutes") or 0)
        if s.get("moderateIntensityMinutes") is not None or s.get("vigorousIntensityMinutes") is not None else None,
        "maxHR": s.get("maxHeartRate"),
        "minHR": s.get("minHeartRate"),
        "bbHigh": s.get("bodyBatteryHighestValue"),
        "bbLow": s.get("bodyBatteryLowestValue"),
        "sleepScore": ((dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
        "vo2max": vo2,
    }
    # Garmin reports "no data" as negative numbers (e.g. stress -1).
    return {k: round(v, 2) for k, v in out.items() if isinstance(v, (int, float)) and v >= 0}


def to_activity(a: dict) -> dict:
    """One Garmin activity, trimmed to what the app shows (times local, distance m, duration s)."""
    sets = [x for x in a.get("summarizedExerciseSets") or [] if isinstance(x, dict)]
    out = {
        "id": str(a.get("activityId") or ""),
        "name": a.get("activityName"),
        "type": (a.get("activityType") or {}).get("typeKey") or "other",
        "start": a.get("startTimeLocal"),
        "sec": a.get("duration"),
        "m": a.get("distance"),
        "kcal": a.get("calories"),
        "avgHR": a.get("averageHR"),
        "maxHR": a.get("maxHR"),
        "elev": a.get("elevationGain"),
        "aerobicTE": a.get("aerobicTrainingEffect"),
        "anaerobicTE": a.get("anaerobicTrainingEffect"),
        "load": a.get("activityTrainingLoad"),
        "sets": a.get("activeSets") or a.get("totalSets"),
        "reps": a.get("totalReps"),
        "exercises": [
            {"name": (x.get("subCategory") or x.get("category") or "Exercise").replace("_", " ").title(), "sets": x.get("sets"), "reps": x.get("reps")}
            for x in sets
        ],
    }
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items() if v not in (None, "", [])}


def heart_day(resp: dict | None, step: int = 120) -> dict | None:
    """Garmin's [[ms, bpm], ...] for the day as evenly spaced readings, None where the watch has none."""
    pts = [(p[0] // 1000, p[1]) for p in (resp or {}).get("heartRateValues") or [] if len(p) > 1 and p[0] and p[1]]
    if not pts:
        return None
    t0 = min(t for t, _ in pts)
    v = [None] * ((max(t for t, _ in pts) - t0) // step + 1)
    for t, bpm in pts:
        v[(t - t0) // step] = bpm
    return {"t0": t0, "step": step, "v": v}


def fetch(call, *args):
    try:
        return call(*args)
    except Exception as e:  # one missing metric shouldn't stop the rest
        print(f"  skipped {call.__name__}: {e}", file=sys.stderr)
        return None


def today_data(api: Garmin) -> dict:
    tz = fetch(api.get_user_timezone)  # Garmin's "today" is in your profile's timezone, not the server's
    today = datetime.now(ZoneInfo(tz)).date().isoformat() if tz else date.today().isoformat()
    data = to_import(
        fetch(api.get_user_summary, today),
        fetch(api.get_hrv_data, today),
        fetch(api.get_sleep_data, today),
        fetch(api.get_training_readiness, today),
        latest_vo2(fetch(api.get_max_metrics_range, (date.fromisoformat(today) - timedelta(days=60)).isoformat(), today)),
    )
    week_ago = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    acts = [to_activity(a) for a in fetch(api.get_activities_by_date, week_ago, today) or [] if isinstance(a, dict)]
    return {**data, "hr": heart_day(fetch(api.get_heart_rates, today)), "activities": acts, "date": today, "fetchedAt": datetime.now(timezone.utc).isoformat()}


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def encrypt(data: dict, key_b64url: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = base64.urlsafe_b64decode(key_b64url + "=" * (-len(key_b64url) % 4))
    iv = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(data).encode(), None)
    return {"v": 1, "iv": b64url(iv), "ct": b64url(ct)}


def publish(out: str) -> None:
    key, tokens = os.environ.get("GARMIN_KEY"), os.environ.get("GARMIN_TOKENS")
    if not key or not tokens:
        raise SystemExit("GARMIN_KEY and GARMIN_TOKENS must be set (GitHub repo secrets).")
    path = Path(TOKENS).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tokens)  # the library writes refreshed tokens back here; the workflow saves them
    data = today_data(login(str(path), interactive=False))
    if os.environ.get("ANTHROPIC_API_KEY"):
        data["anthropicKey"] = os.environ["ANTHROPIC_API_KEY"].strip()  # rides inside the encrypted file, so the phone gets it without typing
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(encrypt(data, key)))
    print(f"Published Garmin data and {len(data.get('activities', []))} activities for {data['date']}.")


def copy(text: str) -> None:
    subprocess.run("clip", input=text.encode("utf-8"), check=False)  # Windows clipboard


def setup(github_user: str) -> None:
    login()  # signs in if needed and saves the token file
    tokens = Path(TOKENS).expanduser().read_text()
    key = b64url(secrets.token_bytes(32))
    raw = f"https://raw.githubusercontent.com/{github_user}/garmin-sync/main/data/garmin.json"
    print("\nAdd two secrets in GitHub: repo garmin-sync -> Settings -> Secrets and variables -> Actions -> New repository secret.")
    input("Press Enter to copy GARMIN_TOKENS to the clipboard...")
    copy(tokens)
    input("Paste it as secret GARMIN_TOKENS, then press Enter to copy GARMIN_KEY...")
    copy(key)
    input("Paste it as secret GARMIN_KEY, then press Enter to copy your phone link...")
    link = f"{APP_URL}/#garminsync=" + quote(json.dumps({"u": raw, "k": key}))
    copy(link)
    print("Copied. Send this link to your iPhone (e.g. email it to yourself) and open it once in Safari.")
    print("It contains your key, so don't share it.")


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "--publish":
        return publish(sys.argv[2])
    if len(sys.argv) > 2 and sys.argv[1] == "--setup":
        return setup(sys.argv[2])
    data = today_data(login())
    text = json.dumps(data)
    print(text)
    copy(text)
    print("Copied. In Health Hub: Settings -> Paste health data.")


if __name__ == "__main__":
    main()

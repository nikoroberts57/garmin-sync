"""Pull today's Garmin Connect data into Health Hub.

On your PC:
    python garmin_sync.py                       # sign in, print today's data and copy it
    python garmin_sync.py --setup GITHUB_USER   # one-time setup for the automatic GitHub sync

On GitHub (the workflow runs this every hour):
    python garmin_sync.py --publish data/garmin.json
    Needs GARMIN_TOKENS (the saved Garmin login) and GARMIN_KEY (the encryption key).
    Repos set up from the app (LOGIN_FILE is set) can use GARMIN_EMAIL and GARMIN_PASSWORD instead of GARMIN_TOKENS.

On your PC your password is typed once and never saved; Garmin issues a login token instead.
The published file is encrypted (AES-256-GCM); only a device with the key can read it.
Uses the unofficial python-garminconnect library, so Garmin changes can break it.
"""

import base64
import getpass
import hmac
import json
import os
import secrets
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from garminconnect import Garmin, GarminConnectAuthenticationError, GarminConnectConnectionError, GarminConnectTooManyRequestsError

TOKENS = "~/.garminconnect/garmin_tokens.json"
APP_URL = "https://niko57.expo.app"
PUSH_URL = "https://better-garmin-push.niko57.workers.dev"  # the notification sender (push-worker); src/push.ts has it too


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


def intensity(s: dict) -> int | None:
    """Garmin counts vigorous minutes double toward the weekly 150."""
    moderate, vigorous = s.get("moderateIntensityMinutes"), s.get("vigorousIntensityMinutes")
    return None if moderate is None and vigorous is None else (moderate or 0) + 2 * (vigorous or 0)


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
        "intensityMinutes": intensity(s),
        "maxHR": s.get("maxHeartRate"),
        "minHR": s.get("minHeartRate"),
        "bbHigh": s.get("bodyBatteryHighestValue"),
        "bbLow": s.get("bodyBatteryLowestValue"),
        "bbCharged": s.get("bodyBatteryChargedValue"),
        "bbDrained": s.get("bodyBatteryDrainedValue"),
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


def evenly(rows: list | None, step: int) -> dict | None:
    """Garmin's [[ms, value], ...] or [[ms, "status", value, version], ...] as evenly spaced readings, None where the watch has none."""
    pts = []
    for ms, *rest in rows or []:
        v = next((x for x in rest if not isinstance(x, str)), None)
        if ms and v and v > 0:  # negative means "couldn't measure"
            pts.append((ms // 1000, v))
    if not pts:
        return None
    t0 = min(t for t, _ in pts)
    out = [None] * ((max(t for t, _ in pts) - t0) // step + 1)
    for t, v in pts:
        out[(t - t0) // step] = v
    return {"t0": t0, "step": step, "v": out}


def heart_day(resp: dict | None) -> dict | None:
    return evenly((resp or {}).get("heartRateValues"), 120)


def during(days: list, raw: dict) -> dict | None:
    """The heart rate readings taken during one activity, out of whole days of them."""
    try:
        start, sec = datetime.fromisoformat(raw["startTimeGMT"]).replace(tzinfo=timezone.utc).timestamp(), raw.get("elapsedDuration") or raw["duration"]
    except (KeyError, TypeError, ValueError):
        return None
    for d in days:
        if d and d["t0"] <= start < d["t0"] + len(d["v"]) * d["step"]:  # shortcut: one that passes midnight stops there
            i = int(-(-(start - d["t0"]) // d["step"]))
            v = d["v"][i:int((start + sec - d["t0"]) // d["step"]) + 1]
            return {"t0": d["t0"] + i * d["step"], "step": d["step"], "v": v} if sum(1 for b in v if b) >= 3 else None


def energy_day(stress: dict | None, events: list | None, sleep: dict | None) -> dict:
    """Stress and Body Battery through the day, and what Garmin says charged or drained it (sleep, naps, activities)."""
    out = []
    for x in events or []:
        e = (x or {}).get("event") or {}
        try:
            start = datetime.fromisoformat(e["eventStartTimeGmt"].replace("Z", "+00:00"))
            start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
            out.append({"type": str(e.get("eventType") or "").upper(), "start": int(start.timestamp()), "sec": e["durationInMilliseconds"] // 1000,
                        "impact": e.get("bodyBatteryImpact"), "name": x.get("activityName")})
        except (KeyError, AttributeError, TypeError, ValueError):
            continue  # one odd event shouldn't stop the rest
    dto = (sleep or {}).get("dailySleepDTO") or {}
    a, b = dto.get("sleepStartTimestampGMT"), dto.get("sleepEndTimestampGMT")
    if a and b and not any(e["type"] == "SLEEP" for e in out):
        out.append({"type": "SLEEP", "start": a // 1000, "sec": (b - a) // 1000, "impact": None, "name": None})
    s = stress or {}
    return {"stress": evenly(s.get("stressValuesArray"), 180), "battery": evenly(s.get("bodyBatteryValuesArray"), 180), "events": out}


def sleep_levels(sleep: dict | None) -> list[list[int]]:
    """Last night's stages in order: [start, seconds, 0 deep / 1 light / 2 REM / 3 awake]."""
    out = []
    for x in (sleep or {}).get("sleepLevels") or []:
        try:
            a, b = (datetime.fromisoformat(x[k].replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp() for k in ("startGMT", "endGMT"))
            if b > a and int(x["activityLevel"]) in range(4):
                out.append([int(a), int(b - a), int(x["activityLevel"])])
        except (KeyError, AttributeError, TypeError, ValueError):
            continue  # one odd row shouldn't stop the rest
    return sorted(out)


def hrv_status(hrv: dict | None) -> dict | None:
    """Garmin's HRV Status and the balanced range it's judged against, in ms. None until the watch has a baseline."""
    h = (hrv or {}).get("hrvSummary") or {}
    b = h.get("baseline") or {}
    if not (h.get("status") and b.get("lowUpper") and b.get("balancedLow") and b.get("balancedUpper")):
        return None
    return {"status": h["status"], "low": b["lowUpper"], "from": b["balancedLow"], "to": b["balancedUpper"]}


def when(gmt: str) -> int:
    return int(datetime.fromisoformat(gmt.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp())


def running(rows: list | None, start: str | int, *keys) -> list[list[int]]:
    """Garmin's per-slice counts as running totals through the day: [time, total, ...], only where a total changes."""
    out, totals = [], [0] * len(keys)
    for x in rows or []:
        try:
            at, new = when(x[start]), [int(x[k] or 0) for k in keys]
        except (KeyError, IndexError, AttributeError, TypeError, ValueError):
            continue  # one odd row shouldn't stop the rest
        totals = [a + b for a, b in zip(totals, new)]
        if not out or any(new):
            out.append([at, *totals])
    return out


def day_more(summary, steps, floors, resp, hrv, sleep, fitness, status) -> dict:
    """What Garmin's detail screens show beyond today's totals. Times are epoch seconds."""
    s, resp, hrv, dto = summary or {}, resp or {}, hrv or {}, (sleep or {}).get("dailySleepDTO") or {}
    readings = [[when(x["readingTimeGMT"]) * 1000, x.get("hrvValue")] for x in hrv.get("hrvReadings") or [] if isinstance(x, dict) and x.get("readingTimeGMT")]
    scores = dto.get("sleepScores") or {}
    grade = lambda k: (scores.get(k) or {}).get("qualifierKey")
    fit = fitness or {}
    return {
        "steps": running(steps, "startGMT", "steps"), "floors": running((floors or {}).get("floorValuesArray"), 0, 2, 3),
        "floorsGoal": s.get("userFloorsAscendedGoal"), "floorsDown": s.get("floorsDescended"),
        "resp": evenly(resp.get("respirationValuesArray"), 120), "respLow": resp.get("lowestRespirationValue"), "respHigh": resp.get("highestRespirationValue"),
        "respAwake": resp.get("avgWakingRespirationValue"), "respSleep": resp.get("avgSleepRespirationValue"),
        "hrv": evenly(readings, 300), "hrvHigh": (hrv.get("hrvSummary") or {}).get("lastNight5MinHigh"),
        "night": {"duration": grade("totalDuration"), "stress": grade("stress"), "deep": grade("deepPercentage"), "light": grade("lightPercentage"), "rem": grade("remPercentage"), "restless": grade("restlessness"),
                  "stressAvg": dto.get("avgSleepStress"), "restlessCount": (sleep or {}).get("restlessMomentsCount"), "hr": dto.get("avgHeartRate"), "battery": (sleep or {}).get("bodyBatteryChange"),
                  "resp": dto.get("averageRespirationValue"), "respLow": dto.get("lowestRespirationValue"), "spo2": dto.get("averageSpO2Value"), "spo2Low": dto.get("lowestSpO2Value")},
        "fitness": {"age": fit.get("chronologicalAge"), "fitnessAge": fit.get("fitnessAge"), "target": fit.get("achievableFitnessAge"), "parts": fit.get("components")},
        "status": status,
    }


def heart_history(api, today: str, old: list, days: int = 30, readings: list | None = None) -> list[dict]:
    """Resting and average heart rate for each past day; the days asked for are also added in full to `readings`. Days already in `old` aren't asked for again, except the last 3: the watch may sync late."""
    have = {d["day"]: d for d in old}
    out = []
    for n in range(days, 0, -1):
        day = (date.fromisoformat(today) - timedelta(days=n)).isoformat()
        resp = None if n > 3 and day in have else fetch(api.get_heart_rates, day)
        if resp is None:
            if day in have:
                out.append(have[day])
            continue
        full = heart_day(resp)
        (readings if readings is not None else []).append(full)
        bpm = [b for b in (full or {}).get("v", []) if b]
        out.append({**have.get(day, {}), "day": day, "rest": resp.get("restingHeartRate"), "avg": round(sum(bpm) / len(bpm), 1) if bpm else None})
    return out


def add_day_totals(api, today: str, days: list[dict]) -> list[dict]:
    """Finished steps, active calories, stress, sleep and HRV for the past days. What Garmin doesn't send stays as it was."""
    have = {d["day"]: d for d in days}
    span = [(date.fromisoformat(today) - timedelta(days=n)).isoformat() for n in (28, 1)]
    by_day = {}

    def put(day, **values):
        if good := {k: v for k, v in values.items() if isinstance(v, (int, float)) and v > 0}:
            by_day.setdefault(day, {}).update(good)

    # A day at a time: Garmin's bulk get_daily_summaries came back without usable rows. Saved days aren't asked for again, except the last 3.
    fresh = 3 if any("intensity" in d for d in days) else 7  # once, to fill in this week for a file from before it was saved
    for n in range(28, 0, -1):
        day = (date.fromisoformat(today) - timedelta(days=n)).isoformat()
        if n > fresh and "high" in have.get(day, {}):
            continue
        s = fetch(api.get_user_summary, day) or {}
        put(day, steps=s.get("totalSteps"), active=s.get("activeKilocalories"), stress=s.get("averageStressLevel"),
            high=s.get("maxHeartRate"), floors=s.get("floorsAscended"), resting=s.get("bmrKilocalories"), resp=s.get("avgWakingRespirationValue"),
            bbHigh=s.get("bodyBatteryHighestValue"), bbLow=s.get("bodyBatteryLowestValue"), intensity=intensity(s))
    for s in fetch(api.get_sleep_daily, *span) or []:
        v = s.get("values") or {}
        put(s.get("calendarDate"), sleep=v.get("totalSleepTimeInSeconds"), score=v.get("sleepScore"), respSleep=v.get("respiration"))
    for s in (fetch(api.get_hrv_data_range, *span) or {}).get("hrvSummaries") or []:
        put(s.get("calendarDate"), hrv=s.get("lastNightAvg"), hrvWeek=s.get("weeklyAvg"))
    return [{"day": d, **have.get(d, {}), **by_day.get(d, {})} for d in sorted(have.keys() | (by_day.keys() - {None}))]


def garmin_stats(api, stamp: str) -> dict:
    """Garmin's Profile page: personal records by Garmin's type number, lifetime totals, and miles run by month."""
    acts = [a for a in fetch(api.get_activities, 0, 1000) or [] if isinstance(a, dict)]  # shortcut: the newest 1,000, page through them past that
    months = {}
    for a in acts:
        if "running" in ((a.get("activityType") or {}).get("typeKey") or ""):
            month = (a.get("startTimeLocal") or "")[:7]
            months[month] = round(months.get(month, 0) + (a.get("distance") or 0))
    life = fetch(api.get_lifetime_totals) or {}
    life = (life.get("userMetrics") or [life])[0]
    records = fetch(api.get_personal_record)
    return {"stamp": stamp if acts and records and life else None, "records": {str(r["typeId"]): r["value"] for r in records if isinstance(r, dict) and r.get("typeId") and r.get("value")} if isinstance(records, list) else {},
            "steps": life.get("totalSteps"), "stepsM": life.get("totalDistance"), "days": life.get("totalActiveDays"),
            "activities": len(acts), "activitiesM": round(sum(a.get("distance") or 0 for a in acts)), "runM": months}


def fetch(call, *args):
    try:
        return call(*args)
    except Exception as e:  # one missing metric shouldn't stop the rest
        print(f"  skipped {call.__name__}: {e}", file=sys.stderr)
        return None


def sleep_need(sleep: dict | None) -> dict | None:
    """Garmin's sleep coach for tonight (falls back to last night's), in minutes, with what raised or lowered it."""
    dto = (sleep or {}).get("dailySleepDTO") or {}
    n = dto.get("nextSleepNeed") or dto.get("sleepNeed")
    if not isinstance(n, dict) or not n.get("actual") or not n.get("baseline"):
        return None
    return {"baseline": n["baseline"], "need": n["actual"], "history": n.get("sleepHistoryAdjustment"),
            "training": n.get("trainingFeedback"), "hrv": n.get("hrvAdjustment"), "naps": n.get("napAdjustment")}


def today_data(api: Garmin, before: dict = {}) -> dict:
    tz = fetch(api.get_user_timezone)  # Garmin's "today" is in your profile's timezone, not the server's
    today = datetime.now(ZoneInfo(tz)).date().isoformat() if tz else date.today().isoformat()
    sleep = fetch(api.get_sleep_data, today)
    hrv = fetch(api.get_hrv_data, today)
    summary = fetch(api.get_user_summary, today)
    data = to_import(
        summary,
        hrv,
        sleep,
        fetch(api.get_training_readiness, today),
        latest_vo2(fetch(api.get_max_metrics_range, (date.fromisoformat(today) - timedelta(days=60)).isoformat(), today)),
    )
    start = (date.fromisoformat(today) - timedelta(days=90)).isoformat()  # the app's activity timeline
    readings = [heart_day(fetch(api.get_heart_rates, today))]
    past = heart_history(api, today, before.get("hrDays") or [], readings=readings)
    saved = {a["id"]: a["hr"] for a in before.get("activities") or [] if a.get("id") and a.get("hr")}  # Garmin is only asked for the last days' readings again
    raws = [a for a in fetch(api.get_activities_by_date, start, today) or [] if isinstance(a, dict)]
    acts = [{**to_activity(a), **({"hr": hr} if (hr := during(readings, a) or saved.get(str(a.get("activityId")))) else {})} for a in raws]
    stamp = f"{today} {acts[0].get('id') if acts else ''}"  # these change at most once a day or after an activity
    stats = before.get("stats") or {}
    if stats.get("stamp") != stamp:
        stats = garmin_stats(api, stamp)
    return {**data, "hr": readings[0], "hrDays": add_day_totals(api, today, past), "stats": stats,
            "sleepNeed": sleep_need(sleep), "sleepLevels": sleep_levels(sleep), "hrvStatus": hrv_status(hrv), "energy": energy_day(fetch(api.get_stress_data, today), fetch(api.get_body_battery_events, today), sleep), "activities": acts,
            "more": day_more(summary, fetch(api.get_steps_data, today), fetch(api.get_floors, today), fetch(api.get_respiration_data, today), hrv, sleep, fetch(api.get_fitnessage_data, today), fetch(api.get_health_status, today)), "date": today, "fetchedAt": datetime.now(timezone.utc).isoformat()}


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def encrypt(data: dict, key_b64url: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = base64.urlsafe_b64decode(key_b64url + "=" * (-len(key_b64url) % 4))
    iv = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(data).encode(), None)
    return {"v": 1, "iv": b64url(iv), "ct": b64url(ct)}


def decrypt(blob: dict, key_b64url: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    return json.loads(AESGCM(raw(key_b64url)).decrypt(raw(blob["iv"]), raw(blob["ct"]), None))


def login_key(key: str, secret: str) -> str:
    """The saved login's own key. The phone's key alone opens the health data, but not the Garmin account."""
    return b64url(hmac.digest(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)), secret.encode(), "sha256"))


def cloud_login(path: Path, file: Path, lock: str) -> Garmin:
    """Signs in on GitHub with the login saved in the repo, or the email and password when someone taps Run workflow.
    Scheduled runs never try the password: repeated failures could lock the Garmin account."""
    try:
        path.write_text(json.dumps(decrypt(json.loads(file.read_text()), lock)))
    except Exception:  # first run, or the password or key was changed
        path.write_text(os.environ.get("GARMIN_TOKENS") or "")
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

    def code():
        raise SystemExit("Garmin asked for a verification code, which this sync can't enter. Accounts with two-step verification need the PC setup.")

    email, password = (os.environ.get(k, "").strip("\r\n ") for k in ("GARMIN_EMAIL", "GARMIN_PASSWORD"))
    api = Garmin(email, password, prompt_mfa=code) if manual and email and password else Garmin()
    try:
        api.login(str(path))
    except GarminConnectTooManyRequestsError:
        raise SystemExit("Garmin is turning away sign-ins right now. Wait an hour, then tap Run workflow once.") from None
    except (GarminConnectAuthenticationError, FileNotFoundError):
        raise SystemExit("Garmin didn't accept the login. Check GARMIN_EMAIL and GARMIN_PASSWORD, then tap Run workflow." if manual else "Not signed in to Garmin. Tap Run workflow to sign in.") from None
    except GarminConnectConnectionError:
        raise SystemExit("Couldn't reach Garmin, or it blocked the sign-in from GitHub. Wait an hour, then tap Run workflow once.") from None
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(encrypt(json.loads(path.read_text()), lock)))
    return api


def tell_sender(data: dict, key: str, url: str = PUSH_URL) -> None:
    """Gives the notification sender today's sleep score, Body Battery and steps, but only for someone who turned notifications on."""
    def post(body: dict) -> bool:
        req = Request(f"{url}/garmin", json.dumps({"person": login_key(key, "notifications"), **body}).encode(), {"Content-Type": "application/json", "User-Agent": "garmin-sync"})
        with urlopen(req, timeout=15) as r:
            return json.load(r).get("on") is True

    if not url:
        return
    try:
        on = post({})
        if on:
            hours = data.get("sleepHours")
            post({"data": {"day": data["date"], "sleep": data.get("sleepScore"), "hours": hours and hours / 3600, "battery": data.get("bodyBattery"), "steps": data.get("steps")}})
    except Exception as e:  # also a 404, for someone without notifications; the sync itself worked
        on = getattr(e, "code", type(e).__name__)
    print(f"Notifications: {on}.")


def publish(out: str) -> None:
    file, key = os.environ.get("LOGIN_FILE"), os.environ.get("GARMIN_KEY", "").strip()
    tokens = os.environ.get("GARMIN_TOKENS") or (file and os.environ.get("GARMIN_PASSWORD"))
    if file and not (key and tokens) and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        return print("Setup isn't finished yet, so there is nothing to sync.")  # not an error, or GitHub emails about it every run
    if not key or not tokens:
        raise SystemExit("Add the GitHub secrets first: GARMIN_KEY, GARMIN_EMAIL and GARMIN_PASSWORD." if file else "GARMIN_KEY and GARMIN_TOKENS must be set (GitHub repo secrets).")
    path = Path(TOKENS).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not file:
        path.write_text(tokens)  # the library writes refreshed tokens back here; the workflow saves them
    try:
        before = decrypt(json.loads(Path(out).read_text()), key)
    except Exception:  # first run, or the key was changed: fetch every day again
        before = {}
    lock = login_key(key, os.environ.get("GARMIN_PASSWORD") or tokens) if file else ""
    api = cloud_login(path, Path(file), lock) if file else login(str(path), interactive=False)
    saved = path.read_text()
    data = today_data(api, before)
    if file and path.read_text() != saved:  # Garmin refreshed the login on the way
        Path(file).write_text(json.dumps(encrypt(json.loads(path.read_text()), lock)))
    if os.environ.get("ANTHROPIC_API_KEY"):
        data["anthropicKey"] = os.environ["ANTHROPIC_API_KEY"].strip()  # rides inside the encrypted file, so the phone gets it without typing
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(encrypt(data, key)))
    e = data["energy"]
    print(f"Has stress: {bool(e['stress'])}, Body Battery: {bool(e['battery'])}, events: {len(e['events'])}, past heart rate days: {len(data['hrDays'])}, sleep need: {bool(data['sleepNeed'])}, sleep stage rows: {len(data['sleepLevels'])}, HRV status: {bool(data['hrvStatus'])}, charged/drained: {'bbCharged' in data and 'bbDrained' in data}.")
    print("Past days with " + ", ".join(f"{k}: {sum(k in d for d in data['hrDays'])}" for k in ("steps", "active", "stress", "high", "resp", "sleep", "score", "hrv")) + f". Records: {len(data['stats']['records'])}, lifetime steps: {bool(data['stats']['steps'])}.")
    print("Detail screens: " + ", ".join(f"{k}: {bool(v)}" for k, v in data["more"].items()) + ".")
    tell_sender(data, key)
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

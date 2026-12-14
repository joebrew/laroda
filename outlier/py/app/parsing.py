"""Turn Intervals.icu payloads into the fields the portal stores."""

from __future__ import annotations

from datetime import date, datetime, timezone


def parse_datetime(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace("Z", "+00:00")
    if len(text) == 10:
        text = text + "T00:00:00+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_date(value) -> date | None:
    parsed = parse_datetime(value)
    return parsed.date() if parsed else None


def normalize_sex(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    if text in {"M", "MALE"}:
        return "M"
    if text in {"F", "FEMALE"}:
        return "F"
    return None


def _float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def normalize_athlete(payload: dict) -> dict:
    dob = parse_date(payload.get("date_of_birth") or payload.get("birthday") or payload.get("dob"))
    weight = _float(payload.get("weight"))
    if weight is None:
        weight = _float(payload.get("weight_kg"))
    return {
        "intervals_athlete_id": str(payload.get("id")),
        "name": (payload.get("name") or "Athlete").strip() or "Athlete",
        "email": payload.get("email") or None,
        "sex": normalize_sex(payload.get("sex")),
        "dob": dob,
        "country": payload.get("country") or payload.get("country_code") or None,
        "weight": weight,
    }


def normalize_wellness(payload) -> list[dict]:
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("wellness") or payload.get("list") or list(payload.values())
    if not isinstance(rows, list):
        return []
    points = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = parse_date(row.get("id") or row.get("date") or row.get("day"))
        if day is None:
            continue
        points.append(
            {
                "day": day,
                "weight": _float(row.get("weight")),
                "resting_hr": _float(row.get("restingHR") if "restingHR" in row else row.get("resting_hr")),
                "hrv": _float(row.get("hrv")),
            }
        )
    return points


def structured_interval_count(activity: dict) -> int | None:
    if activity.get("icu_interval_count") is not None:
        try:
            return int(activity["icu_interval_count"])
        except (TypeError, ValueError):
            return None
    intervals = activity.get("icu_intervals")
    if not isinstance(intervals, list):
        return None
    typed = [item for item in intervals if isinstance(item, dict) and item.get("type")]
    if typed:
        return sum(1 for item in typed if str(item.get("type")).upper() == "WORK")
    return len(intervals)


def _joules_to_kj(activity: dict) -> float:
    joules = _float(activity.get("icu_joules"))
    if joules is None:
        joules = _float(activity.get("joules"))
    if joules is None:
        return 0.0
    return joules / 1000.0


def normalize_activities(payload) -> list[dict]:
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("activities") or payload.get("list") or []
    if not isinstance(rows, list):
        return []
    activities = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        activity_type = row.get("type") or ""
        if activity_type not in ("Ride", "VirtualRide"):
            continue
        if row.get("device_watts") is not True:
            continue
        start = parse_datetime(row.get("start_date_local") or row.get("start_date"))
        if start is None:
            continue
        moving = row.get("moving_time")
        if moving is None:
            moving = row.get("moving_time_sec") or 0
        heart = _float(row.get("average_heartrate"))
        if heart is None:
            heart = _float(row.get("avg_hr"))
        activities.append(
            {
                "id": str(row.get("id")),
                "start": start,
                "type": activity_type,
                "moving_time_sec": int(float(moving)),
                "total_kj": _joules_to_kj(row),
                "normalized_power": _float(row.get("icu_weighted_avg_watts") or row.get("weighted_average_watts")),
                "avg_hr": heart,
                "device_watts": True,
                "structured_interval_count": structured_interval_count(row),
                "is_outdoor": activity_type == "Ride",
            }
        )
    return activities


def _series_from_dict(container: dict, key: str):
    value = container.get(key)
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and isinstance(value.get("data"), list):
        return value["data"]
    return None


def normalize_streams(payload) -> tuple[list, list | None]:
    """Return (watts, time_seconds) from either a dict or a list of typed streams."""

    if isinstance(payload, dict):
        watts = _series_from_dict(payload, "watts")
        time_s = _series_from_dict(payload, "time")
        if watts is None:
            for key in ("streams", "list"):
                nested = payload.get(key)
                if isinstance(nested, list):
                    return normalize_streams(nested)
        return watts or [], time_s
    if isinstance(payload, list):
        watts = None
        time_s = None
        for item in payload:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("name") or "").lower()
            data = item.get("data")
            if not isinstance(data, list):
                continue
            if kind in {"watts", "power"}:
                watts = data
            elif kind in {"time", "secs"}:
                time_s = data
        return watts or [], time_s
    return [], None

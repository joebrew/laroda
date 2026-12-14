"""Build one portal report from Intervals.icu JSON.

The laroda.bike page loads this with the same analytics engine as the portal.
The rider's API key never enters this module.
"""

from __future__ import annotations

import json
from datetime import date

from analytics.engine import ActivityPoint, StreamPoint, WellnessPoint, build_report
from app.parsing import normalize_activities, normalize_athlete, normalize_streams, normalize_wellness


def build_from_payload(payload: dict) -> dict:
    profile = normalize_athlete(payload["athlete"])
    wellness = [
        WellnessPoint(
            day=row["day"],
            weight=row["weight"],
            resting_hr=row["resting_hr"],
            hrv=row["hrv"],
        )
        for row in normalize_wellness(payload.get("wellness"))
    ]
    activities = [
        ActivityPoint(
            id=row["id"],
            start=row["start"],
            type=row["type"],
            moving_time_sec=row["moving_time_sec"],
            total_kj=row["total_kj"],
            normalized_power=row["normalized_power"],
            avg_hr=row["avg_hr"],
            device_watts=True,
            structured_interval_count=row["structured_interval_count"],
            is_outdoor=row["is_outdoor"],
        )
        for row in normalize_activities(payload.get("activities"))
    ]
    streams = {}
    for activity_id, raw in (payload.get("streams") or {}).items():
        watts, time_s = normalize_streams(raw)
        if watts:
            streams[str(activity_id)] = StreamPoint(watts=watts, time_s=time_s)
    report = build_report(
        sex=profile["sex"],
        dob=profile["dob"],
        as_of=date.today(),
        profile_weight=profile["weight"],
        wellness=wellness,
        activities=activities,
        streams=streams,
        native_curves=payload.get("curves") or [],
    )
    report["athlete"] = {
        "name": profile["name"],
        "sex": profile["sex"],
        "country": profile["country"],
        "age": report["metrics"].get("age"),
    }
    return json.loads(json.dumps(report, default=_json_default))


def _json_default(value):
    item = getattr(value, "item", None)
    if callable(item):
        return item()
    return str(value)

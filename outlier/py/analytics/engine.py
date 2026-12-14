"""Deterministic WorldTour U23 benchmark math.

Pillar A — fresh power-duration profile at 5s, 15s, 1m, 5m, 12m, 20m, 60m.
Pillar B — durability after 0, 30, and 45 kJ/kg of mechanical work.
    W_cum(t) = (1/1000) * sum_{i=0..t} P(i)   in kJ
    W_kg(t)  = W_cum(t) / weight_kg
    DR_45    = best 20 min W/kg after 45 kJ/kg / fresh best 20 min W/kg
Pillar C — training-dose efficiency.
    residual = 20m W/kg / ln(avg_weekly_hours + 1)
Pillar D — spike, weight, and outdoor guardrails.

Non-finite power samples contribute 0 kJ. The spike filter writes NaN for
samples it discards, and cumulative work then ignores them.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

DURATIONS: dict[str, int] = {
    "5s": 5,
    "15s": 15,
    "1m": 60,
    "5m": 300,
    "12m": 720,
    "20m": 1200,
    "60m": 3600,
}

OVERALL_WEIGHTS: dict[str, float] = {
    "5s": 0.05,
    "15s": 0.05,
    "1m": 0.10,
    "5m": 0.20,
    "12m": 0.15,
    "20m": 0.30,
    "60m": 0.15,
}

FATIGUE_THRESHOLDS = {"fresh": 0.0, "post_30": 30.0, "post_45": 45.0}
SPIKE_WATTS = 2500.0
SPIKE_5MIN_WKG = 7.5
ELITE_DR_45 = 0.90
MIN_WEIGHT_KG = 45.0
WEIGHT_WINDOW_DAYS = 14
UNTAPPED_HOURS = 12.0
UNTAPPED_WKG = {"M": 5.5, "F": 4.7}

COMPOSITE_NOTE = (
    "scout_composite_score = weighted mean of "
    "U23 percentile (50%), "
    "durability mapped linearly from DR_45 0.75→0 to 0.95→100 (30%), "
    "and efficiency residual mapped from 1.2→0 to 2.8→100 (20%). "
    "Missing components are dropped and the remaining weights are renormalized. "
    "Efficiency residual uses the natural log."
)


@dataclass
class WellnessPoint:
    day: date
    weight: float | None
    resting_hr: float | None = None
    hrv: float | None = None


@dataclass
class ActivityPoint:
    id: str
    start: datetime
    type: str
    moving_time_sec: int
    total_kj: float
    normalized_power: float | None = None
    avg_hr: float | None = None
    device_watts: bool = False
    structured_interval_count: int | None = None
    is_outdoor: bool | None = None


@dataclass
class StreamPoint:
    watts: list | np.ndarray
    time_s: list | np.ndarray | None = None


@dataclass
class _Effort:
    label: str
    duration_s: int
    watts: float | None = None
    wkg: float | None = None
    source: str | None = None
    activity_id: str | None = None
    is_outdoor: bool | None = None
    percentile: float | None = None
    band: dict | None = None


@dataclass
class _RideWork:
    activity_id: str
    is_outdoor: bool | None
    weight: float | None
    flags: list[str] = field(default_factory=list)
    slice_wkg: dict[str, dict[str, float | None]] = field(default_factory=dict)
    qualifying: bool = False


def cumulative_work_kj(power_watts: np.ndarray) -> np.ndarray:
    """W_cum(t) = (1/1000) * sum_{i=0}^{t} P(i), in kJ.

    Non-finite samples contribute 0. A caller that has already discarded
    spikes by writing NaN therefore keeps those joules out of the sum.
    """

    power = np.asarray(power_watts, dtype=float)
    if power.size == 0:
        return power.copy()
    clean = np.where(np.isfinite(power), power, 0.0)
    return np.cumsum(clean) / 1000.0


def durability_retention_ratio(
    fresh_20m_wkg: float | None, fatigued_20m_wkg: float | None
) -> float | None:
    """DR_45 = best 20 min W/kg after 45 kJ/kg / fresh best 20 min W/kg."""

    if fresh_20m_wkg is None or fatigued_20m_wkg is None:
        return None
    if not math.isfinite(fresh_20m_wkg) or fresh_20m_wkg <= 0:
        return None
    if not math.isfinite(fatigued_20m_wkg):
        return None
    return float(fatigued_20m_wkg) / float(fresh_20m_wkg)


def efficiency_residual(wkg_20m: float | None, avg_weekly_hours: float | None) -> float | None:
    """20m W/kg / ln(avg_weekly_hours + 1)."""

    if wkg_20m is None or avg_weekly_hours is None:
        return None
    if not math.isfinite(wkg_20m) or not math.isfinite(avg_weekly_hours):
        return None
    if avg_weekly_hours < 0:
        return None
    denom = math.log(avg_weekly_hours + 1.0)
    if denom <= 0:
        return None
    return float(wkg_20m) / denom


def untapped_ceiling(sex: str | None, wkg_20m: float | None, avg_weekly_hours: float | None) -> bool:
    if sex not in UNTAPPED_WKG or wkg_20m is None or avg_weekly_hours is None:
        return False
    return wkg_20m >= UNTAPPED_WKG[sex] and avg_weekly_hours < UNTAPPED_HOURS


def scout_composite_score(
    percentile: float | None, dr_45: float | None, residual: float | None
) -> float | None:
    parts: list[tuple[float, float]] = []
    if percentile is not None and math.isfinite(percentile):
        parts.append((float(percentile), 0.50))
    if dr_45 is not None and math.isfinite(dr_45):
        durability = max(0.0, min(100.0, (dr_45 - 0.75) / 0.20 * 100.0))
        parts.append((durability, 0.30))
    if residual is not None and math.isfinite(residual):
        efficiency = max(0.0, min(100.0, (residual - 1.2) / 1.6 * 100.0))
        parts.append((efficiency, 0.20))
    if not parts:
        return None
    weight = sum(item[1] for item in parts)
    score = sum(value * item_weight for value, item_weight in parts) / weight
    return round(score, 2)


def percentile_for_wkg(wkg: float, band: dict) -> float:
    """Interpolate a W/kg value onto the p50/p75/p90/p95 knots.

    Below p50 the scale is linear from 0 W/kg → 0th percentile.
    Above p95 the last segment (p90→p95) is extended and capped at 99.
    """

    knots = [
        (50.0, float(band["p50"])),
        (75.0, float(band["p75"])),
        (90.0, float(band["p90"])),
        (95.0, float(band["p95"])),
    ]
    if wkg <= knots[0][1]:
        if knots[0][1] <= 0:
            return 50.0
        return max(0.0, 50.0 * wkg / knots[0][1])
    if wkg >= knots[-1][1]:
        span_w = knots[-1][1] - knots[-2][1]
        span_p = knots[-1][0] - knots[-2][0]
        if span_w <= 0:
            return 99.0
        extra = (wkg - knots[-1][1]) / span_w * span_p
        return min(99.0, knots[-1][0] + extra)
    for (p0, w0), (p1, w1) in zip(knots, knots[1:]):
        if w0 <= wkg <= w1:
            if w1 == w0:
                return p1
            return p0 + (p1 - p0) * (wkg - w0) / (w1 - w0)
    return knots[-1][0]


def best_rolling_mean(values: np.ndarray, window: int) -> float | None:
    """Highest mean of any fully finite window. O(n) via prefix sums."""

    arr = np.asarray(values, dtype=float)
    if window <= 0 or arr.size < window:
        return None
    finite = np.isfinite(arr)
    clean = np.where(finite, arr, 0.0)
    cumulative = np.cumsum(clean)
    finite_count = np.cumsum(finite.astype(np.int32))
    totals = cumulative[window - 1 :] - np.concatenate(([0.0], cumulative[:-window]))
    counts = finite_count[window - 1 :] - np.concatenate(([0], finite_count[:-window]))
    valid = counts == window
    if not np.any(valid):
        return None
    return float(np.max(totals[valid] / window))


def clean_power(power: np.ndarray, weight_kg: float | None) -> tuple[np.ndarray, list[str]]:
    """Discard 1Hz samples above 2500 W and 5-minute means above 7.5 W/kg."""

    arr = np.asarray(power, dtype=float).copy()
    flags: list[str] = []
    spikes = np.isfinite(arr) & (arr > SPIKE_WATTS)
    if np.any(spikes):
        arr[spikes] = np.nan
        flags.append("power_spike_above_2500w")
    if weight_kg is None or not math.isfinite(weight_kg) or weight_kg <= 0:
        return arr, flags
    window = DURATIONS["5m"]
    if arr.size < window:
        return arr, flags
    finite = np.isfinite(arr)
    clean = np.where(finite, arr, 0.0)
    cumulative = np.cumsum(clean)
    finite_count = np.cumsum(finite.astype(np.int32))
    totals = cumulative[window - 1 :] - np.concatenate(([0.0], cumulative[:-window]))
    counts = finite_count[window - 1 :] - np.concatenate(([0], finite_count[:-window]))
    means = np.where(counts == window, totals / window, np.nan)
    limit = SPIKE_5MIN_WKG * weight_kg
    bad = np.flatnonzero(np.isfinite(means) & (means > limit))
    if bad.size == 0:
        return arr, flags
    diff = np.zeros(arr.size + 1, dtype=np.int32)
    for start in bad:
        diff[start] += 1
        diff[start + window] -= 1
    kill = np.cumsum(diff[:-1]) > 0
    arr[kill] = np.nan
    flags.append("five_min_wkg_above_7_5")
    return arr, flags


def slice_after_kj_per_kg(power: np.ndarray, weight_kg: float, threshold: float) -> np.ndarray:
    """Return the power stream from the first second where W_kg >= threshold."""

    if power.size == 0 or weight_kg <= 0:
        return np.asarray([], dtype=float)
    if threshold <= 0:
        return power
    work_kg = cumulative_work_kj(power) / weight_kg
    hits = np.flatnonzero(work_kg >= threshold)
    if hits.size == 0:
        return np.asarray([], dtype=float)
    return power[int(hits[0]) :]


def to_1hz(watts_raw, time_raw) -> np.ndarray:
    """Coerce a stream to 1Hz. Uniform second steps are kept as-is."""

    if watts_raw is None:
        return np.asarray([], dtype=float)
    watts = np.array(
        [np.nan if w is None else float(w) for w in list(watts_raw)],
        dtype=float,
    )
    if time_raw is None:
        return watts
    time_s = np.asarray(list(time_raw), dtype=float)
    n = min(watts.size, time_s.size)
    if n == 0:
        return np.asarray([], dtype=float)
    watts = watts[:n]
    time_s = time_s[:n]
    order = np.argsort(time_s)
    time_s = time_s[order]
    watts = watts[order]
    if time_s.size < 2:
        return watts
    dt = np.diff(time_s)
    if np.nanmax(dt) <= 1.5 and np.nanmedian(dt) <= 1.5:
        return watts
    start = int(math.floor(float(time_s[0])))
    end = int(math.ceil(float(time_s[-1])))
    if end <= start:
        return watts
    grid = np.arange(start, end + 1, dtype=float)
    finite = np.isfinite(watts) & np.isfinite(time_s)
    if int(finite.sum()) < 2:
        return watts
    interp = np.interp(grid, time_s[finite], watts[finite])
    idx = np.searchsorted(time_s, grid)
    idx = np.clip(idx, 1, time_s.size - 1)
    nearest = np.minimum(np.abs(grid - time_s[idx - 1]), np.abs(grid - time_s[idx]))
    interp[nearest > 1.5] = np.nan
    return interp


def _round(value: float | None, places: int = 3) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), places)


def load_norms(path: Path | None = None) -> dict:
    return _load_norms_cached(str(path) if path else "")


@lru_cache(maxsize=4)
def _load_norms_cached(path_str: str) -> dict:
    path = Path(path_str) if path_str else Path(__file__).resolve().parents[1] / "benchmarks" / "wt_u23_norms.json"
    with path.open() as handle:
        return json.load(handle)


def cohort_for(sex: str | None, age: int | None) -> str | None:
    if sex not in ("M", "F"):
        return None
    band = "U19" if age is not None and age <= 19 else "U23"
    return f"{sex}_{band}"


def age_on(dob: date | None, today: date) -> int | None:
    if dob is None:
        return None
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def closest_weight(
    wellness: list[WellnessPoint], ride_day: date, profile_weight: float | None
) -> tuple[float | None, bool]:
    """Closest wellness weight within ±14 days. Profile weight is the fallback.

    The boolean is True when the profile fallback was used.
    Weights under 45 kg are ignored so a bad scale cannot inflate W/kg.
    """

    best: float | None = None
    best_delta: int | None = None
    best_day: date | None = None
    for point in wellness:
        if point.weight is None or not math.isfinite(point.weight):
            continue
        if point.weight < MIN_WEIGHT_KG:
            continue
        delta = abs((point.day - ride_day).days)
        if delta > WEIGHT_WINDOW_DAYS:
            continue
        if best_delta is None or delta < best_delta or (delta == best_delta and best_day is not None and point.day > best_day):
            best = float(point.weight)
            best_delta = delta
            best_day = point.day
    if best is not None:
        return best, False
    if profile_weight is not None and math.isfinite(profile_weight) and profile_weight >= MIN_WEIGHT_KG:
        return float(profile_weight), True
    return None, False


def weight_integrity_flags(wellness: list[WellnessPoint], profile_weight: float | None) -> list[str]:
    flags: list[str] = []
    usable = [
        point
        for point in wellness
        if point.weight is not None and math.isfinite(point.weight)
    ]
    if not usable and (profile_weight is None or not math.isfinite(profile_weight)):
        flags.append("weight_missing")
    low_sources = [point.weight for point in usable]
    if profile_weight is not None and math.isfinite(profile_weight):
        low_sources.append(profile_weight)
    if any(weight < MIN_WEIGHT_KG for weight in low_sources):
        flags.append("weight_below_45kg")
    ordered = sorted(usable, key=lambda point: point.day)
    for earlier, later in zip(ordered, ordered[1:]):
        span = (later.day - earlier.day).days
        if span <= 0 or span > 7:
            continue
        if earlier.weight and later.weight < earlier.weight * 0.95:
            flags.append("weight_drop_gt_5pct_7d")
            break
    return flags


def _usable_activity(activity: ActivityPoint) -> bool:
    return activity.device_watts and activity.type in ("Ride", "VirtualRide")


def _outdoor(activity: ActivityPoint) -> bool:
    if activity.is_outdoor is not None:
        return activity.is_outdoor
    return activity.type == "Ride"


def _analyze_ride(power: np.ndarray, weight: float | None) -> tuple[dict[str, dict[str, float | None]], list[str]]:
    cleaned, flags = clean_power(power, weight)
    slices: dict[str, dict[str, float | None]] = {}
    if weight is None or weight <= 0:
        return slices, flags
    for name, threshold in FATIGUE_THRESHOLDS.items():
        segment = slice_after_kj_per_kg(cleaned, weight, threshold)
        durations: dict[str, float | None] = {}
        for label, seconds in DURATIONS.items():
            mean = best_rolling_mean(segment, seconds)
            durations[label] = None if mean is None else mean / weight
        slices[name] = durations
    return slices, flags


def _watts_at_duration(curve: dict, duration: int) -> tuple[float | None, str | None]:
    secs = curve.get("secs") or []
    values = curve.get("values") or []
    raw_ids = curve.get("activity_id") or curve.get("activity_ids") or []
    if not isinstance(secs, list) or not isinstance(values, list) or not secs:
        return None, None
    points = []
    for index, (sec, value) in enumerate(zip(secs, values)):
        if sec is None or value is None:
            continue
        try:
            sec_f = float(sec)
            watts = float(value)
        except (TypeError, ValueError):
            continue
        if sec_f <= 0 or not math.isfinite(watts):
            continue
        activity_id = None
        if index < len(raw_ids) and raw_ids[index] not in (None, ""):
            activity_id = str(raw_ids[index])
        points.append((sec_f, watts, activity_id))
    if not points:
        return None, None
    points.sort(key=lambda item: item[0])
    for sec, watts, activity_id in points:
        if int(round(sec)) == int(duration):
            return watts, activity_id
    bracket_low = None
    bracket_high = None
    for point in points:
        if point[0] <= duration:
            bracket_low = point
        if point[0] >= duration and bracket_high is None:
            bracket_high = point
    if bracket_low and bracket_high and bracket_low[0] != bracket_high[0]:
        log_span = math.log(bracket_high[0]) - math.log(bracket_low[0])
        if log_span > 0:
            fraction = (math.log(duration) - math.log(bracket_low[0])) / log_span
            watts = bracket_low[1] + fraction * (bracket_high[1] - bracket_low[1])
            activity_id = bracket_low[2] if fraction < 0.5 else bracket_high[2]
            return watts, activity_id
    tolerance = max(2.0, 0.10 * duration)
    nearest = min(points, key=lambda item: abs(item[0] - duration))
    if abs(nearest[0] - duration) <= tolerance:
        return nearest[1], nearest[2]
    return None, None


def iter_native_curves(payload) -> list[tuple[str, dict]]:
    if payload is None:
        return []
    curves: list[tuple[str, dict]] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                curves.extend(iter_native_curves(item))
        return curves
    if not isinstance(payload, dict):
        return []
    listed = payload.get("list")
    if isinstance(listed, list):
        for curve in listed:
            if isinstance(curve, dict) and ("secs" in curve or "values" in curve):
                name = str(curve.get("name") or curve.get("id") or "curve")
                curves.append((name, curve))
        return curves
    if "secs" in payload and "values" in payload:
        curves.append((str(payload.get("name") or "curve"), payload))
        return curves
    for key, value in payload.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and ("secs" in value or "values" in value):
            curves.append((str(key), value))
    return curves


def _fresh_native_curves(payload) -> list[dict]:
    fresh = []
    for name, curve in iter_native_curves(payload):
        lowered = name.lower()
        if "kj" in lowered:
            continue
        fresh.append(curve)
    return fresh


def _week_starts(as_of: date) -> list[date]:
    monday = as_of - timedelta(days=as_of.weekday())
    return [monday - timedelta(weeks=offset) for offset in range(51, -1, -1)]


def _weekly_rollup(records: list[dict], as_of: date) -> tuple[list[dict], float, float, float | None, int]:
    starts = _week_starts(as_of)
    empty = [
        {"week_start": day.isoformat(), "hours": 0.0, "kj": 0.0, "peak_wkg": None}
        for day in starts
    ]
    if not records:
        return empty, 0.0, 0.0, None, 0
    frame = pd.DataFrame(records)
    frame["week_start"] = frame["start"].apply(lambda day: day - timedelta(days=day.weekday()))
    grouped = frame.groupby("week_start", as_index=False).agg(
        hours=("hours", "sum"),
        kj=("kj", "sum"),
        peak_wkg=("peak_wkg", "max"),
    )
    lookup = {}
    for row in grouped.itertuples(index=False):
        key = row.week_start
        if isinstance(key, datetime):
            key = key.date()
        elif not isinstance(key, date):
            key = pd.Timestamp(key).date()
        lookup[key] = row
    weekly = []
    for day in starts:
        row = lookup.get(day)
        if row is None:
            weekly.append({"week_start": day.isoformat(), "hours": 0.0, "kj": 0.0, "peak_wkg": None})
            continue
        peak = row.peak_wkg
        if peak is None or (isinstance(peak, float) and math.isnan(peak)):
            peak = None
        weekly.append(
            {
                "week_start": day.isoformat(),
                "hours": round(float(row.hours), 3),
                "kj": round(float(row.kj), 1),
                "peak_wkg": _round(float(peak) if peak is not None else None, 3),
            }
        )
    hours = pd.Series([row["hours"] for row in weekly], dtype=float)
    avg_hours = float(hours.mean()) if len(hours) else 0.0
    avg_kj = float(np.mean([row["kj"] for row in weekly])) if weekly else 0.0
    cv = None
    if len(hours) > 1 and float(hours.mean()) > 0:
        cv = float(hours.std(ddof=1) / hours.mean())
    weeks_with_rides = int((hours > 0).sum())
    return weekly, avg_hours, avg_kj, cv, weeks_with_rides


def _overall_percentile(efforts: list[_Effort]) -> float | None:
    weighted = []
    for effort in efforts:
        if effort.percentile is None:
            continue
        weighted.append((effort.percentile, OVERALL_WEIGHTS[effort.label]))
    if not weighted:
        return None
    total = sum(weight for _, weight in weighted)
    return round(sum(value * weight for value, weight in weighted) / total, 2)


def build_report(
    *,
    sex: str | None,
    dob: date | None,
    as_of: date,
    profile_weight: float | None,
    wellness: list[WellnessPoint],
    activities: list[ActivityPoint],
    streams: dict[str, StreamPoint],
    native_curves=None,
    norms: dict | None = None,
) -> dict:
    """Compute the four pillars and the scout scores for one athlete."""

    table = norms if norms is not None else load_norms()
    cohorts = table.get("cohorts", table)
    age = age_on(dob, as_of)
    cohort = cohort_for(sex, age)
    band_table = cohorts.get(cohort) if cohort else None

    flags = weight_integrity_flags(wellness, profile_weight)
    warnings: list[str] = []
    if sex not in ("M", "F"):
        warnings.append("sex_unknown")
    if dob is None:
        warnings.append("dob_missing")
    if age is not None and age > 22:
        warnings.append("above_u23_age")

    rides = [activity for activity in activities if _usable_activity(activity)]
    if not rides:
        warnings.append("no_device_watts_rides")

    used_profile_weight = False
    ride_results: list[_RideWork] = []
    week_records: list[dict] = []
    activity_by_id = {activity.id: activity for activity in rides}

    for activity in rides:
        weight, from_profile = closest_weight(wellness, activity.start.date(), profile_weight)
        if from_profile:
            used_profile_weight = True
        qualifying = activity.moving_time_sec >= 7200 or activity.total_kj >= 2000
        result = _RideWork(
            activity_id=activity.id,
            is_outdoor=_outdoor(activity),
            weight=weight,
            qualifying=qualifying,
        )
        stream = streams.get(activity.id)
        if stream is not None:
            power = to_1hz(stream.watts, stream.time_s)
            slices, ride_flags = _analyze_ride(power, weight)
            result.flags.extend(ride_flags)
            result.slice_wkg = slices
        ride_results.append(result)
        peak = None
        fresh = result.slice_wkg.get("fresh", {})
        if fresh.get("20m") is not None:
            peak = fresh["20m"]
        elif activity.normalized_power and weight:
            peak = activity.normalized_power / weight
        week_records.append(
            {
                "start": activity.start.date(),
                "hours": activity.moving_time_sec / 3600.0,
                "kj": activity.total_kj,
                "peak_wkg": peak,
            }
        )

    if used_profile_weight:
        flags.append("stale_profile_weight")
    for result in ride_results:
        for flag in result.flags:
            if flag not in flags:
                flags.append(flag)

    efforts: dict[str, _Effort] = {
        label: _Effort(label=label, duration_s=seconds) for label, seconds in DURATIONS.items()
    }
    for result in ride_results:
        fresh = result.slice_wkg.get("fresh") or {}
        for label, wkg in fresh.items():
            if wkg is None:
                continue
            current = efforts[label]
            if current.wkg is None or wkg > current.wkg:
                weight = result.weight or 0
                current.wkg = wkg
                current.watts = wkg * weight
                current.source = "stream"
                current.activity_id = result.activity_id
                current.is_outdoor = result.is_outdoor

    native_efforts: dict[str, tuple[float, str | None]] = {}
    for curve in _fresh_native_curves(native_curves):
        for label, seconds in DURATIONS.items():
            watts, activity_id = _watts_at_duration(curve, seconds)
            if watts is None:
                continue
            previous = native_efforts.get(label)
            if previous is None or watts > previous[0]:
                native_efforts[label] = (watts, activity_id)

    for label, (watts, activity_id) in native_efforts.items():
        activity = activity_by_id.get(activity_id) if activity_id else None
        if activity is not None:
            weight, _ = closest_weight(wellness, activity.start.date(), profile_weight)
            outdoor = _outdoor(activity)
        else:
            weight, _ = _median_weight(wellness, profile_weight)
            outdoor = None
        if weight is None or weight <= 0:
            continue
        wkg = watts / weight
        current = efforts[label]
        if current.wkg is None or wkg > current.wkg:
            current.wkg = wkg
            current.watts = watts
            current.source = "native"
            current.activity_id = activity_id
            current.is_outdoor = outdoor

    for effort in efforts.values():
        if effort.wkg is None or not band_table or effort.label not in band_table:
            continue
        effort.band = band_table[effort.label]
        effort.percentile = percentile_for_wkg(effort.wkg, effort.band)

    known_outdoor = [effort for effort in efforts.values() if effort.is_outdoor is not None and effort.wkg is not None]
    outdoor_ratio = None
    if known_outdoor:
        outdoor_ratio = sum(1 for effort in known_outdoor if effort.is_outdoor) / len(known_outdoor)

    def _best(slice_name: str, label: str) -> float | None:
        values = [
            result.slice_wkg.get(slice_name, {}).get(label)
            for result in ride_results
            if result.slice_wkg.get(slice_name, {}).get(label) is not None
        ]
        if not values:
            return None
        return max(values)

    fresh_20 = _best("fresh", "20m")
    post_45_20 = _best("post_45", "20m")
    dr_45 = durability_retention_ratio(fresh_20, post_45_20)
    qualifying_count = sum(1 for result in ride_results if result.qualifying)
    if qualifying_count == 0 or dr_45 is None:
        warnings.append("no_durability_data")

    weekly, avg_hours, avg_kj, cv, weeks_with_rides = _weekly_rollup(week_records, as_of)
    if weeks_with_rides < 8:
        warnings.append("short_history")

    counted = [activity for activity in rides if activity.structured_interval_count is not None]
    if rides and not counted:
        warnings.append("interval_laps_unavailable")
        zero_pct = None
    elif counted:
        zeros = sum(1 for activity in counted if activity.structured_interval_count == 0)
        zero_pct = 100.0 * zeros / len(counted)
    else:
        zero_pct = None

    wkg_20 = efforts["20m"].wkg
    residual = efficiency_residual(wkg_20, avg_hours)
    ceiling = untapped_ceiling(sex, wkg_20, avg_hours)
    overall = _overall_percentile(list(efforts.values()))
    composite = scout_composite_score(overall, dr_45, residual)

    curve = []
    for label, seconds in DURATIONS.items():
        effort = efforts[label]
        band = effort.band or {}
        fresh_line = effort.wkg if effort.wkg is not None else _best("fresh", label)
        curve.append(
            {
                "label": label,
                "duration_s": seconds,
                "fresh_wkg": _round(fresh_line),
                "post_30_wkg": _round(_best("post_30", label)),
                "post_45_wkg": _round(_best("post_45", label)),
                "p50": band.get("p50"),
                "p75": band.get("p75"),
                "p90": band.get("p90"),
                "p95": band.get("p95"),
            }
        )

    pillar_a = []
    for label in DURATIONS:
        effort = efforts[label]
        pillar_a.append(
            {
                "label": label,
                "duration_s": effort.duration_s,
                "watts": _round(effort.watts, 1),
                "wkg": _round(effort.wkg),
                "percentile": _round(effort.percentile, 1),
                "source": effort.source,
                "is_outdoor": effort.is_outdoor,
                "band": effort.band,
            }
        )

    metrics = {
        "cohort": cohort,
        "age": age,
        "data_quality_flags": flags,
        "warnings": warnings,
        "composite_definition": COMPOSITE_NOTE,
        "pillar_a": {"efforts": pillar_a},
        "pillar_b": {
            "qualifying_rides": qualifying_count,
            "fresh": {"5m_wkg": _round(_best("fresh", "5m")), "20m_wkg": _round(fresh_20)},
            "post_30": {"5m_wkg": _round(_best("post_30", "5m")), "20m_wkg": _round(_best("post_30", "20m"))},
            "post_45": {"5m_wkg": _round(_best("post_45", "5m")), "20m_wkg": _round(post_45_20)},
            "dr_45": _round(dr_45, 4),
            "elite_target": ELITE_DR_45,
            "curve": curve,
        },
        "pillar_c": {
            "avg_weekly_hours": round(avg_hours, 3),
            "avg_weekly_kj": round(avg_kj, 1),
            "weeks_with_rides": weeks_with_rides,
            "cv_weekly_hours": _round(cv, 3),
            "pct_rides_zero_structured_intervals": _round(zero_pct, 1),
            "efficiency_residual": _round(residual, 3),
            "untapped_ceiling": ceiling,
            "weekly": weekly,
        },
        "pillar_d": {"outdoor_power_ratio": _round(outdoor_ratio, 3)},
    }
    return {
        "metrics": metrics,
        "scout_composite_score": composite,
        "wt_u23_percentile": overall,
    }


def _median_weight(wellness: list[WellnessPoint], profile_weight: float | None) -> tuple[float | None, bool]:
    weights = [
        point.weight
        for point in wellness
        if point.weight is not None and math.isfinite(point.weight) and point.weight >= MIN_WEIGHT_KG
    ]
    if weights:
        return float(np.median(weights)), False
    if profile_weight is not None and math.isfinite(profile_weight) and profile_weight >= MIN_WEIGHT_KG:
        return float(profile_weight), True
    return None, False

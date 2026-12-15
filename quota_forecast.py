"""Observed quota usage and projections from the hour ending at the last call."""
import math


MAX_GAP = 30 * 60
HOUR = 3600
HOURS_PER_DAY = 8
_GAP = "采样间隔超过 30 分钟"
_RESET = "重置或周期变更"
_REFILL = "额度回升"


def _metric(sample):
    if sample["remaining_percent"] is not None:
        return sample["remaining_percent"], "%"
    return sample["remaining_amount"], sample["unit"] or ""


def _break(previous, current):
    before, unit = _metric(previous)
    after, new_unit = _metric(current)
    if before is None or after is None or unit != new_unit:
        return "缺值或单位变化"
    reset, next_reset = previous["reset_at"], current["reset_at"]
    if (previous["window_minutes"] != current["window_minutes"] or
            (reset is not None and current["ts"] >= reset) or
            (next_reset is not None and current["ts"] >= next_reset)):
        return _RESET
    if reset != next_reset and (reset is None or next_reset is None or abs(next_reset - reset) > 60):
        # Full Antigravity buckets can report "now + window" until the first use
        # fixes the deadline. Only join readings if that start falls between them.
        span = (current["window_minutes"] or 0) * 60
        if not (previous["remaining_percent"] == 100 and span > 0 and next_reset is not None
                and (reset is None or abs(reset - span - previous["ts"]) <= 60)
                and previous["ts"] - 60 <= next_reset - span <= current["ts"] + 60):
            return _RESET
    if before < after:
        return _REFILL
    if current["ts"] - previous["ts"] > MAX_GAP:
        return _GAP
    return None


def _after_recovery(previous, current, day_start, today):
    """A changed deadline alone does not prove the quota was replenished."""
    before, _ = _metric(previous)
    after, unit = _metric(current)
    reset, next_reset = previous["reset_at"], current["reset_at"]
    if next_reset is not None and next_reset <= current["ts"]:
        return today
    span = (current["window_minutes"] or 0) * 60
    # A new cycle can start early. Its first reading may already include a debit.
    if next_reset is not None and span > 0:
        start = next_reset - span
        if previous["ts"] < start <= current["ts"]:
            reset = start
    if reset is not None and day_start <= reset <= current["ts"] and previous["ts"] < reset:
        return 100 - after if unit == "%" else 0
    return 0 if after > before else today


def calibration_ranges(samples, previous=None, anchor=None):
    """Pair consecutive drops, including all calls while the percentage stayed flat."""
    ranges = []
    for current in samples:
        percent = current["remaining_percent"]
        if (previous is None or percent is None or previous["remaining_percent"] is None
                or _break(previous, current)):
            anchor = None
        elif percent < previous["remaining_percent"]:
            # The first drop may only represent part of a point. Start there.
            if anchor is not None:
                ranges.append((current["window_minutes"], anchor, current["ts"],
                               previous["remaining_percent"] - percent))
            anchor = current["ts"]
        previous = current
    # Carry the boundary across the 48-hour chart retention cutoff.
    return ranges, dict(previous=previous, anchor=anchor)


def describe(quota, samples, cutoff, enabled, day_start, last_call, *, hour_usd=None, usd_per_point=None):
    """Restart today's use on recovery while keeping the last-call hour independent."""
    remaining, unit = _metric(quota)
    hour_start = last_call - HOUR if last_call is not None else None
    # Codex readings are bucketed by minute. Antigravity polls every five minutes.
    report_lag = 300 if quota["provider"] == "antigravity" else 60
    hourly = today = None
    for i in range(1, len(samples)):
        previous, current = samples[i-1], samples[i]
        reason = _break(previous, current)
        after, sample_unit = _metric(current)
        matches = sample_unit == unit and current["window_minutes"] == quota["window_minutes"]
        # Draw across missing time, but keep the gap for usage and attribution.
        if reason and reason != _GAP:
            current["break_before"] = reason
            if (matches and reason in (_RESET, _REFILL) and current["ts"] >= day_start
                    and previous["window_minutes"] == current["window_minutes"]):
                today = _after_recovery(previous, current, day_start, today)
            continue
        used = _metric(previous)[0] - after
        if used > 0 and not reason:
            # Link only continuous intervals. Include a call made exactly at the new reading.
            current["drop_range"] = [math.nextafter(p["ts"], math.inf) for p in (previous, current)]
        if not matches:
            continue
        # For long gaps the delta is knowable only when both readings fit the window.
        if hour_start is not None and current["ts"] > hour_start and (not reason or previous["ts"] >= hour_start):
            # Only the first report straddling the call can include its delayed debit.
            if current["ts"] <= last_call or previous["ts"] < last_call < current["ts"] <= last_call + report_lag:
                hourly = (hourly or 0) + used
        if current["ts"] > day_start and (not reason or previous["ts"] >= day_start):
            today = (today or 0) + used

    result = dict(hour_used=hourly, today_used=today, hour_usd=hour_usd, usd_per_point=usd_per_point)
    if not enabled:
        return dict(result, state="paused")
    if quota["reset_at"] is not None and quota["reset_at"] <= cutoff:
        return dict(result, state="expired")
    if remaining is None or remaining < 0 or not unit:
        return dict(result, state="missing")
    if remaining == 0:
        return dict(result, state="empty")
    if last_call is None:
        return dict(result, state="unobserved")
    if quota["ts"] <= hour_start:
        return dict(result, state="stale")
    if hour_usd and usd_per_point:
        hourly = hour_usd / usd_per_point
        result.update(hour_used=hourly, daily_usd=hour_usd * HOURS_PER_DAY,
                      remaining_usd=remaining * usd_per_point)
    elif not samples or quota["ts"] != samples[-1]["ts"]:
        return dict(result, state="stale")
    elif hourly == 0 and quota["remaining_percent"] is not None and hour_usd != 0:
        # A flat rounded meter is not evidence of free usage.
        return dict(result, state="unobserved", hour_used=None)
    if hourly is None:
        return dict(result, state="unobserved")
    if hourly == 0:
        return dict(result, state="steady")

    # This is a trailing total, not a rate scaled up from a short sample.
    daily = hourly * HOURS_PER_DAY
    if not math.isfinite(daily) or not math.isfinite(remaining / hourly):
        return dict(result, state="unobserved")
    return dict(result, state="projected", daily_use=daily, hours_left=remaining / hourly,
                days_left=remaining / daily)

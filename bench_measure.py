"""Declarative measurements on named, piecewise-linear transient waveforms."""
from bisect import bisect_left, bisect_right
from math import isfinite, sqrt

from bench_io import signal_name


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return value


def crossings(times, values, spec):
    threshold = number(spec["threshold"], "threshold")
    edge = spec.get("edge", "rising")
    if edge not in ("rising", "falling", "either"):
        raise ValueError(f"Unknown edge: {edge}")
    for left, right, before, after in zip(times, times[1:], values, values[1:]):
        if (before < threshold) != (after < threshold) and (edge == "either" or (after > before) == (edge == "rising")):
            yield left + (threshold - before) * (right - left) / (after - before)


def occurrence(events, spec):
    index = spec.get("occurrence", 1)
    if type(index) is not int or index < 1:
        raise ValueError("occurrence must be a positive integer")
    return events[index - 1] if len(events) >= index else None


def markers(plan, times, signals):
    result = {}
    for name, spec in plan.get("markers", {}).items():
        signal_name(name)
        if "time_s" in spec:
            value = number(spec["time_s"], name)
            if not times[0] <= value <= times[-1]:
                raise ValueError(f"Marker {name} is outside the record")
        else:
            value = occurrence(list(crossings(times, signals[spec["signal"]], spec)), spec)
            if value is None:
                raise ValueError(f"Requested edge for marker {name} was not found")
        result[name] = value
    return result


def window(times, values, requested, marker_times):
    if requested is None:
        return times, values
    if not isinstance(requested, list) or len(requested) != 2:
        raise ValueError("A measurement window needs two endpoints")
    lo, hi = (default if bound is None else marker_times[bound] if isinstance(bound, str)
              else number(bound, "window endpoint") for bound, default in zip(requested, (times[0], times[-1])))
    if not times[0] <= lo < hi <= times[-1]:
        raise ValueError("Measurement window must have positive duration within the record")
    first, last = (bisect_left(times, boundary) for boundary in (lo, hi))

    def interpolate(index, boundary):
        if times[index] == boundary:
            return values[index]
        fraction = (boundary - times[index - 1]) / (times[index] - times[index - 1])
        return values[index - 1] + fraction * (values[index] - values[index - 1])

    interior = bisect_right(times, lo)
    return ([lo, *times[interior:last], hi], [interpolate(first, lo), *values[interior:last], interpolate(last, hi)])


def weighted_stat(times, values, rms=False):
    area = 0.0
    for a, b, x, y in zip(times, times[1:], values, values[1:]):
        segment = (x*x + x*y + y*y) / 3 if rms else (x + y) / 2
        area += (b - a) * segment
    average = area / (times[-1] - times[0])
    return sqrt(average) if rms else average


def settled(times, values, target, band, dwell):
    if band <= 0 or dwell <= 0:
        raise ValueError("Settling band and dwell must be positive")
    low, high = target - band, target + band
    i = max((index for index, value in enumerate(values) if not low <= value <= high), default=-1)
    if i == len(values) - 1:
        return None
    start = times[0]
    if i >= 0:
        before, after = values[i:i+2]
        boundary = low if before < low else high
        start = times[i] + (boundary - before) * (times[i+1] - times[i]) / (after - before)
    return start - times[0] if times[-1] - start >= dwell else None


def measure(times, values, spec, marker_times, unit):
    x, y = window(times, values, spec.get("window"), marker_times)
    metric = spec["type"]
    if metric in ("min", "max", "peak_to_peak"):
        value = min(y) if metric == "min" else max(y)
        return (value - min(y) if metric == "peak_to_peak" else value), unit
    if metric in ("mean", "rms"):
        return weighted_stat(x, y, rms=metric == "rms"), unit
    if metric in ("edge_count", "edge_delay", "frequency"):
        if metric == "frequency" and spec.get("edge") == "either":
            raise ValueError("Frequency requires one edge direction")
        events = list(crossings(x, y, spec))
        if metric == "edge_count":
            return len(events), "count"
        if metric == "frequency":
            return (len(events) - 1) / (events[-1] - events[0]) if len(events) > 1 else None, "Hz"
        event = occurrence(events, spec)
        return (event - x[0] if event is not None else None), "s"
    if metric in ("droop", "overshoot", "settling_time"):
        if "target" in spec:
            target = number(spec["target"], "target")
        else:
            target = weighted_stat(*window(times, values, spec["baseline"], marker_times))
        if metric == "droop":
            return max(0.0, target - min(y)), unit
        if metric == "overshoot":
            return max(0.0, max(y) - target), unit
        return settled(x, y, target, number(spec["band"], "band"), number(spec["dwell_s"], "dwell_s")), "s"
    raise ValueError(f"Unknown measurement type: {metric}")


def verdict(value, limits):
    if limits is None:
        return "missing" if value is None else "unrated"
    if not isinstance(limits, dict) or not limits or limits.keys() - {"min", "max"}:
        raise ValueError("limits must contain min and/or max")
    low = number(limits["min"], "minimum limit") if "min" in limits else float("-inf")
    high = number(limits["max"], "maximum limit") if "max" in limits else float("inf")
    if low > high:
        raise ValueError("Measurement limits are reversed")
    return "missing" if value is None else "pass" if low <= value <= high else "fail"


def measurements(plan, times, reference, unit_map, marker_times, simulation=None, native=None):
    results = {}
    simulation, native = simulation or {}, native or {}
    for name, spec in plan.get("measurements", {}).items():
        signal_name(name)
        signal = spec["signal"]
        limits = spec.get("limits")
        result = {"signal": signal, "type": spec["type"]}
        traces = {"reference": (times, reference.get(signal)),
                  "spectre": native.get(signal, (times, simulation.get(signal)))}
        for source, (axis, values) in traces.items():
            if values is not None:
                value, unit = measure(axis, values, spec, marker_times, unit_map.get(signal, ""))
                result.update({source: value, source + "_status": verdict(value, limits), "unit": unit})
        if "unit" not in result:
            raise ValueError(f"No recorded or simulated data for {signal}")
        if limits is not None:
            result["limits"] = limits
        results[name] = result
    return results

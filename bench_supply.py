"""Read measured power-supply data with instrument or host timing."""
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import json
import re
import sys
import time

from bench_io import Scpi, instrument_identity, save_json, signal_name, wave_data
from bench_measure import number


SUPPLIES = (
    ("keysight-e36300", r"(?:KEYSIGHT|AGILENT)(?: TECHNOLOGIES)?,\s*E3631[123]A", ":MEAS:VOLT? (@{channel})", 3),
    ("rigol-dp832", r"RIGOL(?: TECHNOLOGIES)?,\s*DP832A?", ":MEAS:VOLT? CH{channel}", 3),
    ("siglent-spd3303x", r"SIGLENT(?: TECHNOLOGIES)?,\s*SPD3303X(?:-E)?", ":MEAS:VOLT? CH{channel}", 2),
)


def configure_supply(address, path=None, channel=None, points=None, period=None):
    if path is not None:
        if channel is not None:
            raise ValueError("Select the measurement channel in your supply profile")
        profile = json.loads(path.read_bytes().decode("utf-8-sig"))
    else:
        with ExitStack() as stack:
            identity = Scpi({"address": address}, stack).text("*IDN?")
        for name, pattern, query, count in SUPPLIES:
            if re.fullmatch(pattern + r"\s*,[^,]+,[^,]+", identity, flags=re.IGNORECASE):
                selected = 1 if channel is None else channel
                if not 1 <= selected <= count:
                    raise ValueError(f"{name} permits channels 1 to {count}")
                profile = {"test": f"{identity.split(',')[1].strip()} CH{selected}",
                           "expected_id": re.escape(identity), "supply_driver": name, "supply_channel": selected,
                           "mode": "poll", "points": 201, "period_s": .05,
                           "query": query.format(channel=selected), "channels": {"vin_v": {"unit": "V"}}}
                break
        else:
            raise ValueError(f"No built-in supply profile for {identity!r}. Supply a model-specific JSON profile.")
    profile["address"] = address
    overrides = {key: value for key, value in (("points", points), ("period_s", period)) if value is not None}
    if overrides and profile.get("mode") != "poll":
        raise ValueError("Polling options apply to poll profiles")
    profile.update(overrides)
    check_profile(profile)
    return profile


def check_query(query):
    # Permit channel selectors in commands such as FETC:ARR:VOLT? (@1).
    pattern = r"[:*]?[A-Za-z][A-Za-z0-9_:]*\?(?:[ \t]+[A-Za-z0-9_@(),.+ \t-]+)?"
    if not isinstance(query, str) or not re.fullmatch(pattern, query):
        raise ValueError(f"Expected one SCPI measurement query: {query!r}")


def check_profile(profile, electrical_only=True):
    channels = profile.get("channels")
    if not isinstance(channels, dict) or not channels:
        raise ValueError("Supply profile requires named measurement channels")
    for name, spec in channels.items():
        signal_name(name)
        unit = spec.get("unit")
        if not isinstance(unit, str) or not unit.strip() or (electrical_only and unit not in ("V", "A")):
            raise ValueError(f"Choose V or A for supply channel {name}")
        number(spec.get("factor", 1), f"{name} factor")
        if spec.get("factor", 1) == 0:
            raise ValueError(f"{name} factor must be nonzero")
    if len({name.lower() for name in channels}) != len(channels):
        raise ValueError("Supply channel names must be distinct ignoring case")
    re.compile(profile["expected_id"])
    if profile["mode"] == "buffered":
        for spec in channels.values():
            check_query(spec["query"])
        clock = profile.keys() & {"time_query", "interval_query", "interval_s"}
        if len(clock) != 1:
            raise ValueError("Select one time_query, interval_query, or interval_s for the supply buffer")
        if "interval_s" in clock:
            if number(profile["interval_s"], "sample interval") <= 0:
                raise ValueError("Supply sample interval must be positive")
        else:
            check_query(profile[next(iter(clock))])
    elif profile["mode"] == "poll":
        check_query(profile["query"])
        if type(profile["points"]) is not int or not 5 <= profile["points"] <= 100_000:
            raise ValueError("Polling requires 5 to 100000 measurements")
        if number(profile["period_s"], "polling period") <= 0:
            raise ValueError("Polling period must be positive")
    else:
        raise ValueError("Supply mode must be buffered or poll")


def array(instrument, query, path, settings):
    fmt = settings.get("format", "ascii")
    raw = instrument.query(query, binary=fmt != "ascii" or settings.get("ieee_block", False))
    path.write_bytes(raw)
    return wave_data(raw, fmt)


def buffered(instrument, profile, folder, record):
    if "time_query" in profile:
        times = array(instrument, profile["time_query"], folder / "time.raw", {})
        record["time_source"] = "instrument_timestamps"
    else:
        interval = profile.get("interval_s")
        if "interval_query" in profile:
            response = instrument.query(profile["interval_query"])
            (folder / "interval.raw").write_bytes(response)
            interval = float(response)
        if number(interval, "sample interval") <= 0:
            raise ValueError("Supply sample interval must be positive")
        record.update(time_source="instrument_interval" if "interval_query" in profile else "profile_interval",
                      sample_interval_s=interval)
    signals = []
    for name, spec in profile["channels"].items():
        points = array(instrument, spec["query"], folder / f"channel_{name}.raw", spec)
        signals.append([value * spec.get("factor", 1) for value in points])
    if "time_query" not in profile:
        times = [index * interval for index in range(len(signals[0]))]
    if any(len(values) != len(times) for values in signals):
        raise ValueError("Supply measurement arrays have different sample counts")
    return list(zip(times, *signals))


def measured_values(response, channels, fields=None):
    values = wave_data(response, "ascii")
    if fields:
        if len(values) != fields["count"]:
            raise ValueError("Instrument response does not match its configured data format")
        if "zero_status" in fields and values[fields["zero_status"]] != 0:
            raise ValueError(f"Instrument returned measurement status {values[fields['zero_status']]}")
        values = [values[index] for index in fields["indices"]]
    if len(values) != len(channels):
        raise ValueError("Supply polling response does not match the defined channels")
    if any(abs(value) >= 9.9e37 for value in values):
        raise ValueError("Instrument reported an overrange or unavailable measurement")
    return [number(value * spec.get("factor", 1), f"{name} measurement")
            for (name, spec), value in zip(channels.items(), values)]


def preflight_supply(profile):
    report = {"status": "connected", "mode": profile["mode"], "address": profile["address"],
              "units": {name: spec["unit"] for name, spec in profile["channels"].items()}}
    for key in ("supply_driver", "supply_channel"):
        if key in profile:
            report[key] = profile[key]
    with ExitStack() as stack:
        instrument = Scpi(profile, stack)
        report["supply_id"] = instrument_identity(instrument, profile)
        if profile["mode"] == "poll":
            started = time.perf_counter()
            response = instrument.query(profile["query"])
            elapsed = time.perf_counter() - started
            sample = measured_values(response, profile["channels"])
            report.update(status="query_ok", query=profile["query"], response_s=elapsed,
                          measured=dict(zip(profile["channels"], sample)),
                          period_requested_s=profile["period_s"])
    return report


def poll(instrument, profile, folder, record):
    rows = []
    epoch_ns = time.perf_counter_ns()
    period = profile["period_s"]
    record.update(time_source="host_query_midpoint", poll_period_requested_s=period,
                  host_clock_resolution_s=time.get_clock_info("perf_counter").resolution)
    with (folder / "measurement.raw").open("wb") as raw_log, \
            (folder / "query-timing.csv").open("w", encoding="utf-8", newline="") as timing_log:
        writer = csv.writer(timing_log)
        writer.writerow(("send_s", "receive_s"))
        for _ in range(profile["points"]):
            sent_ns = time.perf_counter_ns()
            response = instrument.query(profile["query"])
            received_ns = time.perf_counter_ns()
            sent_s = (sent_ns - epoch_ns) / 1e9
            received_s = (received_ns - epoch_ns) / 1e9
            raw_log.write(response)
            writer.writerow((sent_s, received_s))
            values = measured_values(response, profile["channels"], profile.get("response_fields"))
            timestamp = (sent_s + received_s) / 2
            rows.append((timestamp, *values))
            delay = period - (time.perf_counter_ns() - sent_ns) / 1e9
            if len(rows) < profile["points"] and delay > 0:
                time.sleep(delay)
    return rows


def read_supply(profile, folder):
    channels = profile["channels"]
    record = {"origin": "supply_scpi", "test": profile.get("test", "Supply transient"),
              "started_utc": datetime.now(timezone.utc).isoformat(), "mode": profile["mode"],
              "columns": ["time_s", *channels], "units": {name: spec["unit"] for name, spec in channels.items()}}
    for key in ("supply_driver", "supply_channel"):
        if key in profile:
            record[key] = profile[key]
    folder.mkdir(parents=True)
    save_json(folder / "profile.json", profile)
    try:
        with ExitStack() as stack:
            instrument = Scpi(profile, stack)
            record["supply_id"] = instrument_identity(instrument, profile)
            if record["supply_id"].startswith("ChipStudio Supply Emulator,") or ",TEST-EMULATOR," in record["supply_id"]:
                record["origin"] = "supply_emulator"
            if profile["mode"] == "poll":
                print("Reading power-supply voltage. Start the configured test.", file=sys.stderr, flush=True)
            reader = buffered if profile["mode"] == "buffered" else poll
            rows = reader(instrument, profile, folder, record)
        return rows, record
    except Exception as error:
        save_json(folder / "capture.json", {**record, "status": "failed", "error": str(error)})
        raise

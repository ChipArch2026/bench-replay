"""Read scalar, waveform and sweep data from other bench instruments."""
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import math
import re
import sys
import time

from bench_io import Scpi, instrument_identity, save_json
from bench_measure import number
from bench_supply import array, buffered, check_profile, check_query, measured_values, poll


KEYSIGHT = r"(?:KEYSIGHT|AGILENT)(?: TECHNOLOGIES)?"
RIGOL = r"RIGOL(?: TECHNOLOGIES)?"
DRIVERS = (
    ("function-generator", "keysight-33500", KEYSIGHT, r"335(?:09|10|11|12|19|20|21|22)[AB]"),
    ("multimeter", "keysight-34410", KEYSIGHT, r"3441[01]A"),
    ("multimeter", "rigol-dm3058", RIGOL, r"DM3058E?"),
    ("electronic-load", "rigol-dl3000", RIGOL, r"DL30[23]1A?"),
    ("source-measure-unit", "keithley-2400", r"KEITHLEY(?: INSTRUMENTS(?: INC\.?)?)?", r"(?:MODEL\s+)?24[04]0"),
    ("lcr-meter", "keysight-e4980", KEYSIGHT, r"E4980A(?:L)?"),
    ("network-analyzer", "keysight-pna", KEYSIGHT, r"N52(?:2[1-7]|3[0-5]|4[1-7])[AB]"),
)


def device_model(identity):
    for kind, driver, brand, model in DRIVERS:
        if re.fullmatch(rf"{brand}\s*,\s*{model}\s*,[^,]+,[^,]+", identity, re.I):
            return kind, driver
    return None


def configure_device(args):
    profile_path, address = args.profile, args.device
    if profile_path is not None:
        profile = json.loads(profile_path.read_bytes().decode("utf-8-sig"))
        profile.setdefault("instrument_type", "scpi")
    else:
        with ExitStack() as stack:
            identity = Scpi({"address": address}, stack).text("*IDN?")
        match = device_model(identity)
        if match is None:
            raise ValueError(f"No built-in device profile for {identity!r}. Supply --profile for this model.")
        kind, driver = match
        profile = {"expected_id": re.escape(identity), "instrument_type": kind, "device_driver": driver,
                   "test": identity.split(",")[1].strip()}
        if kind in ("multimeter", "electronic-load"):
            if args.quantity:
                quantity = args.quantity
            else:
                quantity = "current" if kind == "electronic-load" else "voltage"
            token, unit, label = {"voltage": ("VOLT", "V", "measured_v"),
                                  "current": ("CURR", "A", "measured_a")}[quantity]
            if driver == "rigol-dm3058" and quantity != "voltage":
                raise ValueError("The built-in DM3058 profile is for DC voltage")
            query = f":MEAS:{token}?"
            if kind == "multimeter":
                suffix = " DEF,DEF" if driver == "keysight-34410" else ""
                query = f":MEAS:{token}:DC?{suffix}"
            profile.update(mode="poll", points=21, period_s=.1, query=query,
                           channels={label: {"unit": unit}})
        elif kind == "function-generator":
            channel = args.channel or 1
            both = re.fullmatch(r"335(?:10|12|20|22)[AB]", identity.split(",")[1].strip(), re.I)
            if channel > (2 if both else 1):
                raise ValueError("This generator profile has one output channel")
            profile.update(mode="generator", channel=channel, channels={"generator_v": {"unit": "V"}},
                           points=1001, duration_s=.001)
        elif kind == "source-measure-unit":
            profile.update(mode="poll", points=21, period_s=.1, query=":READ?",
                           checks={":FORM:ELEM?": ["VOLT,CURR,RES,TIME,STAT",
                                                   "VOLTAGE,CURRENT,RESISTANCE,TIME,STATUS"]},
                           response_fields={"count": 5, "indices": [0, 1]},
                           channels={"measured_v": {"unit": "V"}, "measured_a": {"unit": "A"}})
        elif kind == "lcr-meter":
            profile.update(mode="poll", points=21, period_s=.1, query=":FETC?",
                           checks={":FUNC:IMP:TYPE?": ["CPD"]},
                           response_fields={"count": 3, "indices": [0, 1], "zero_status": 2},
                           channels={"capacitance": {"unit": "F"}, "dissipation": {"unit": "ratio"}})
        else:
            channel = args.channel or 1
            trace = f":CALC{channel}:MEAS1"
            profile.update(mode="sweep", axis_query=f"{trace}:X?",
                           checks={":FORM?": ["ASC", "ASC,0", "ASCII", "ASCII,0"],
                                   f":SENS{channel}:SWE:TYPE?": ["LIN", "LINEAR", "LOG"],
                                   f"{trace}:FORM?": ["MLOG"]},
                           channels={"magnitude_db": {"unit": "dB", "query": f"{trace}:DATA:FDATA?"}})
    profile["address"] = address
    mode = profile["mode"]
    for query in profile.get("checks", {}):
        check_query(query)
    if args.points is not None:
        profile["points"] = args.points
    if args.period_s is not None:
        if mode != "poll":
            raise ValueError("--period-s applies to poll profiles")
        profile["period_s"] = args.period_s
    if args.duration_s is not None:
        if mode != "generator":
            raise ValueError("--duration-s applies to waveform-generator profiles")
        profile["duration_s"] = args.duration_s
    if mode == "sweep":
        if "axis_query" not in profile:
            check_query(profile["axis_start_query"])
            check_query(profile["axis_stop_query"])
        # Reuse validation of the channel queries and units.
        check_profile({**profile, "mode": "buffered",
                       "time_query": profile.get("axis_query", profile.get("axis_start_query"))},
                      electrical_only=False)
    elif mode == "generator":
        if number(profile["duration_s"], "capture duration") <= 0 or not 5 <= profile["points"] <= 1_000_000:
            raise ValueError("Generator replay needs a positive duration and 5 to 1000000 points")
        if set(profile["channels"]) != {"generator_v"} or profile["channels"]["generator_v"]["unit"] != "V":
            raise ValueError("Generator profile must provide generator_v in volts")
        if profile["channel"] not in (1, 2):
            raise ValueError("Generator channel must be 1 or 2")
    else:
        check_profile(profile, electrical_only=False)
    return profile


def generator_settings(instrument, channel):
    source = f":SOUR{channel}:"
    settings = {
        "function": instrument.text(source + "FUNC?").upper(),
        "offset_v": number(float(instrument.text(source + "VOLT:OFFS?")), "offset"),
        "output": instrument.text(f":OUTP{channel}?"),
        "termination": instrument.text(f":OUTP{channel}:LOAD?"),
    }
    if settings["function"] == "SIN":
        settings.update(frequency_hz=number(float(instrument.text(source + "FREQ?")), "frequency"),
                        amplitude=number(float(instrument.text(source + "VOLT?")), "amplitude"),
                        amplitude_unit=instrument.text(source + "VOLT:UNIT?").upper(),
                        phase_deg=number(float(instrument.text(source + "PHAS?")), "phase"))
        settings["modes"] = {name: instrument.text(source + name + ":STAT?")
                             for name in ("BURS", "SWE", "AM", "FM", "PM", "FSK", "SUM")}
    return settings


def generator_rows(settings, duration, count):
    shape = settings["function"]
    if shape == "DC":
        return [(index * duration / (count - 1), settings["offset_v"]) for index in range(count)]
    if shape != "SIN":
        raise ValueError(f"Waveform {shape!r} requires a measured or exported waveform profile")
    if any(state.upper() not in ("0", "OFF") for state in settings["modes"].values()):
        raise ValueError("Use an unmodulated continuous sine or a measured waveform profile")
    if settings["frequency_hz"] <= 0 or settings["amplitude"] < 0:
        raise ValueError("Invalid sine frequency or amplitude")
    if settings["frequency_hz"] * duration * 16 > count - 1:
        raise ValueError("Increase --points or shorten --duration-s to retain at least 16 points per cycle")
    if settings["amplitude_unit"] not in ("VPP", "VRMS"):
        raise ValueError("Use VPP or VRMS for a sine settings replay")
    multiplier = .5 if settings["amplitude_unit"] == "VPP" else math.sqrt(2)
    amplitude = settings["amplitude"] * multiplier
    phase = math.radians(settings["phase_deg"])
    frequency = 2 * math.pi * settings["frequency_hz"]
    times = (index * duration / (count - 1) for index in range(count))
    return [(t, settings["offset_v"] + amplitude * math.sin(frequency * t + phase)) for t in times]


def checked_settings(instrument, profile):
    settings = {query: instrument.text(query) for query in profile.get("checks", {})}
    for query, observed in settings.items():
        accepted = profile["checks"][query]
        if observed.upper().replace(" ", "").replace('"', "") not in accepted:
            raise ValueError(f"{query} returned {observed!r}, expected one of {accepted}")
    return settings


def sweep_rows(instrument, profile, folder):
    bounds = None
    if "axis_query" in profile:
        axis = array(instrument, profile["axis_query"], folder / "frequency.raw",
                     {"format": profile.get("axis_format", "ascii")})
    else:
        bounds = [instrument.query(profile[key]) for key in ("axis_start_query", "axis_stop_query")]
        (folder / "frequency-start.raw").write_bytes(bounds[0])
        (folder / "frequency-stop.raw").write_bytes(bounds[1])
    signals = []
    for name, spec in profile["channels"].items():
        samples = array(instrument, spec["query"], folder / f"channel_{name}.raw", spec)
        signals.append([value * spec.get("factor", 1) for value in samples])
    if bounds is not None:
        start, stop = [number(float(value), "sweep frequency") for value in bounds]
        count = len(signals[0])
        if count < 2 or stop <= start:
            raise ValueError("A linear frequency sweep needs two or more points and increasing limits")
        axis = [start + (stop - start) * index / (count - 1) for index in range(count)]
    if len(axis) < 2 or axis[0] < 0 or any(len(values) != len(axis) for values in signals):
        raise ValueError("Frequency sweep needs a nonnegative axis with matching traces")
    return list(zip(axis, *signals))


def preflight_device(profile):
    mode = profile["mode"]
    result = {"status": "connected", "mode": mode, "instrument_type": profile["instrument_type"]}
    if "device_driver" in profile:
        result["device_driver"] = profile["device_driver"]
    with ExitStack() as stack:
        instrument = Scpi(profile, stack)
        result["device_id"] = instrument_identity(instrument, profile)
        result["settings"] = checked_settings(instrument, profile)
        if mode == "poll":
            start = time.perf_counter()
            raw = instrument.query(profile["query"])
            result["query_s"] = time.perf_counter() - start
            result["values"] = dict(zip(profile["channels"], measured_values(
                raw, profile["channels"], profile.get("response_fields"))))
        elif mode == "generator":
            result["settings"] = generator_settings(instrument, profile["channel"])
    return result


def read_device(profile, folder):
    mode, channels = profile["mode"], profile["channels"]
    axis = "frequency_hz" if mode == "sweep" else "time_s"
    record = {"origin": "device_scpi", "test": profile.get("test", "Instrument recording"),
              "started_utc": datetime.now(timezone.utc).isoformat(), "mode": mode, "columns": [axis, *channels],
              "instrument_type": profile["instrument_type"],
              "units": {name: spec["unit"] for name, spec in channels.items()}}
    if "device_driver" in profile:
        record["device_driver"] = profile["device_driver"]
    folder.mkdir(parents=True)
    save_json(folder / "profile.json", profile)
    try:
        with ExitStack() as stack:
            instrument = Scpi(profile, stack)
            record["device_id"] = instrument_identity(instrument, profile)
            settings = checked_settings(instrument, profile)
            if settings:
                save_json(folder / "device-settings.json", settings)
            emulated = ",TEST-EMULATOR," in record["device_id"]
            if emulated:
                record["origin"] = "device_emulator"
            if mode == "generator":
                settings = generator_settings(instrument, profile["channel"])
                save_json(folder / "generator-settings.json", settings)
                record["origin"] = "generator_emulator" if emulated else "generator_settings"
                record["time_source"] = "generator_model_time"
                rows = generator_rows(settings, profile["duration_s"], profile["points"])
            elif mode == "sweep":
                record["domain"] = "frequency"
                rows = sweep_rows(instrument, profile, folder)
            elif mode == "poll":
                print("Reading instrument samples.", file=sys.stderr, flush=True)
                rows = poll(instrument, profile, folder, record)
            else:
                rows = buffered(instrument, profile, folder, record)
        return rows, record
    except Exception as error:
        save_json(folder / "capture.json", {**record, "status": "failed", "error": str(error)})
        raise

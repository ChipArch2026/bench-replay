"""Match scope identities to the SCPI commands and waveform readers they use."""
from contextlib import ExitStack
import json
import math
import re

from bench_io import Scpi, rigol_profile, scope_channels, signal_name


RIGOL = r"RIGOL(?: TECHNOLOGIES)?\s*,\s*(?:DS1054Z|(?:DS|MSO)1(?:074|104)Z(?:-S)?(?:\s+PLUS)?)"
KEYSIGHT = r"(?:KEYSIGHT|AGILENT)(?: TECHNOLOGIES)?\s*,\s*(?:DSO|MSO)-?X\s*(?:30[1235][24]|310[24])A"
TEKTRONIX = r"TEKTRONIX\s*,\s*MDO3(?:0[1235]|10)[24]"
SIGLENT = r"SIGLENT(?: TECHNOLOGIES)?\s*,\s*SDS1[12]0[24]X-E"
FAMILIES = (("rigol-ds1000z", RIGOL), ("keysight-3000x", KEYSIGHT),
            ("tektronix-mdo3000", TEKTRONIX), ("siglent-sds1000xe", SIGLENT))


def model_family(identity):
    for driver, pattern in FAMILIES:
        if re.fullmatch(pattern + r"\s*,[^,]+,[^,]+", identity, re.IGNORECASE):
            return driver
    return None


def channel_settings(settings, channels, display, scale, probe=None, unit=None):
    for channel in channels:
        for key, query in (("display", display), ("scale", scale), ("probe", probe), ("unit", unit)):
            if query:
                settings[f"channel_{channel}_{key}"] = query.format(ch=channel)


def keysight(bindings, limit):
    scope = {
        "arm": [":STOP", ":SING"],
        "armed": {"query": ":OPER:COND?", "mask": 40, "matches": ["40"]},
        "completed": {"query": ":RSTATE?", "matches": ["STOP"]},
        "readback": {"sample_rate": ":ACQ:SRAT?", "memory_depth": ":ACQ:POIN?",
                     "trigger_mode": ":TRIG:MODE?", "time_per_div": ":TIM:SCAL?"},
        "preflight_readback": {"trigger_status": ":RSTATE?"},
        "edge_readback": {"edge_source": ":TRIG:EDGE:SOUR?", "edge_slope": ":TRIG:EDGE:SLOP?"},
    }
    channel_settings(scope["readback"], [channel for channel, _, _ in bindings.values()],
                     ":CHAN{ch}:DISP?", ":CHAN{ch}:SCAL?",
                     ":CHAN{ch}:PROB?", ":CHAN{ch}:UNIT?")
    scope["channels"] = {
        label: {"adapter": "keysight-3000x", "max_points": limit, "unit_multiplier": factor, "unit": unit,
                "select": [f":WAV:SOUR CHAN{channel}", ":WAV:FORM BYTE", ":WAV:UNS 1",
                           ":WAV:POIN:MODE RAW", ":WAV:POIN MAX"]}
        for label, (channel, factor, unit) in bindings.items()
    }
    return scope


def tektronix(bindings, limit):
    scope = {
        "response_headers": True,
        "arm": [":ACQ:STATE STOP", ":ACQ:STOPA SEQ", ":ACQ:STATE RUN"],
        "armed": {"query": ":TRIG:STATE?", "matches": ["READY"]},
        "completed": {"query": ":ACQ:STATE?", "matches": ["0", "STOP"]},
        "readback": {"sample_rate": ":HOR:SAMPLER?", "memory_depth": ":HOR:RECO?",
                     "trigger_mode": ":TRIG:A:TYP?", "time_per_div": ":HOR:SCA?"},
        "preflight_readback": {"trigger_status": ":TRIG:STATE?"},
        "edge_readback": {"edge_source": ":TRIG:A:EDGE:SOU?", "edge_slope": ":TRIG:A:EDGE:SLO?"},
    }
    channel_settings(scope["readback"], [channel for channel, _, _ in bindings.values()],
                     ":SEL:CH{ch}?", ":CH{ch}:SCA?")
    scope["channels"] = {}
    for label, (channel, factor, unit) in bindings.items():
        scope["channels"][label] = {
            "max_points": limit, "format": "i16be", "data_query": ":CURVE?", "unit": unit,
            "select": [f":DATA:SOU CH{channel}", ":DATA:ENC RIB", ":DATA:WIDTH 2", ":DATA:START 1"],
            "points_query": ":HOR:RECO?", "stop_command": ":DATA:STOP {points}",
            "unit_query": ":WFMOUTPRE:YUNIT?",
            "scaling": {"x_increment": ":WFMOUTPRE:XINCR?", "x_origin": ":WFMOUTPRE:XZERO?",
                        "x_reference": ":WFMOUTPRE:PT_OFF?", "y_increment": ":WFMOUTPRE:YMULT?",
                        "y_origin": ":WFMOUTPRE:YZERO?", "y_reference": ":WFMOUTPRE:YOFF?",
                        "unit_multiplier": factor},
        }
    return scope


def siglent(bindings, limit):
    scope = {
        "response_headers": True,
        "skip_blank_lines": True,
        "block_prefix": r"C[1-4]:WF DAT2,",
        "arm": ["STOP", "TRMD SINGLE"],
        "armed": {"query": "SAST?", "matches": ["READY"]},
        "completed": {"query": "SAST?", "matches": ["STOP"]},
        "readback": {"sample_rate": "SARA?", "trigger_mode": "TRSE?", "time_per_div": "TDIV?"},
        "preflight_readback": {"trigger_status": "SAST?"},
    }
    channel_settings(scope["readback"], [channel for channel, _, _ in bindings.values()],
                     "C{ch}:TRA?", "C{ch}:VDIV?",
                     "C{ch}:ATTN?", "C{ch}:UNIT?")
    scope["channels"] = {
        label: {"adapter": "siglent-sds1000xe", "channel": channel, "unit": unit,
                "max_points": limit, "unit_multiplier": factor}
        for label, (channel, factor, unit) in bindings.items()
    }
    return scope


def parse_channels(options):
    channels, used = {}, set()
    for option in options:
        parts = option.split(":")
        if len(parts) not in (3, 4):
            raise ValueError("Use --channel NAME:CH:UNIT[:FACTOR]")
        name, number, unit = parts[:3]
        signal_name(name)
        channel, factor = int(number), float(parts[3]) if len(parts) == 4 else 1.0
        if name in channels or channel in used:
            raise ValueError("Channel names and physical channel numbers must be distinct")
        if not (1 <= channel <= 4 and unit.strip() and math.isfinite(factor) and factor > 0):
            raise ValueError("Select channel 1 to 4, a unit, and a positive scaling factor")
        channels[name] = (channel, factor, unit.strip())
        used.add(channel)
    return channels or None


def acquisition_profile(address, voltage, current, multiplier, limit, timeout, load=None, custom=None, channels=None):
    if channels is None and voltage == current:
        raise ValueError("Select two distinct oscilloscope channels")
    if not (math.isfinite(multiplier) and multiplier > 0
            and math.isfinite(timeout) and timeout > 0 and 3 <= limit <= 1_000_000):
        raise ValueError("Set positive current calibration, timeout, and a sample limit from 3 to 1000000")

    if custom is not None:
        if channels is not None:
            raise ValueError("Define named channels inside the supplied scope profile")
        profile = json.loads(custom.read_text(encoding="utf-8-sig"))
        if "scope" not in profile:
            profile = {"scope": profile}
        scope = profile["scope"]
        scope["address"] = address
        profile.setdefault("test", "Configured scope load transient")
        for channel in scope_channels(scope).values():
            channel.setdefault("max_points", limit)
        if "channels" not in scope:
            if "scaling" in scope["current"]:
                scope["current"]["scaling"]["unit_multiplier"] = multiplier
            else:
                scope["current"]["unit_multiplier"] = multiplier
    else:
        with ExitStack() as stack:
            identity = Scpi({"address": address}, stack).text("*IDN?")
        driver = model_family(identity)
        if driver is None:
            raise ValueError(f"No built-in driver for {identity!r}. Supply --scope-profile for this model.")
        if driver == "rigol-ds1000z":
            # The original Rigol driver also supports existing profile.json records.
            profile = rigol_profile(address, voltage, current, multiplier, limit, timeout, channels=channels)
        else:
            builders = {"keysight-3000x": keysight, "tektronix-mdo3000": tektronix,
                        "siglent-sds1000xe": siglent}
            bindings = channels or {"voltage": (voltage, 1.0, "V"), "current": (current, multiplier, "A")}
            scope = builders[driver](bindings, limit)
            scope["required_voltage_channels"] = [channel for channel, _, _ in bindings.values()]
            if channels is None:
                scope.update(scope.pop("channels"))
            profile = {"test": f"{identity.split(',')[1].strip()} load transient", "scope": scope}
        profile["scope"].update(address=address, expected_id=re.escape(identity), driver=driver)

    profile["trigger_timeout_s"] = timeout
    if load:
        profile.pop("actuator", None)
        profile["load"] = load
    return profile

"""Configurable SCPI acquisition for oscilloscope and electronic load."""
from contextlib import ExitStack
from datetime import datetime, timezone
from importlib import import_module
import json
import math
from pathlib import Path
import re
import socket
import struct
import sys
import time


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def signal_name(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)
            or name.lower() == "time_s" or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name, re.I)):
        raise ValueError(f"Invalid signal name: {name!r}")
    return name


def actuator_config(profile):
    if "actuator" in profile and "load" in profile:
        raise ValueError("Specify either actuator or load in the bench profile")
    return profile.get("actuator", profile.get("load"))


def scope_channels(scope):
    if "channels" not in scope:
        return {"current": scope["current"], "voltage": scope["voltage"]}
    channels = scope["channels"]
    if not isinstance(channels, dict) or not channels:
        raise ValueError("Scope channels must be a nonempty map of signal names")
    for name, config in channels.items():
        signal_name(name)
        if not isinstance(config.get("unit"), str) or not config["unit"].strip():
            raise ValueError(f"Specify the physical unit for {name}")
    if len({name.lower() for name in channels}) != len(channels):
        raise ValueError("Signal names must be distinct ignoring case")
    return channels


def exact(stream, count):
    data = stream.read(count)
    if len(data) != count:
        raise ValueError("Incomplete SCPI response")
    return data


def hook(spec):
    module, separator, name = spec.partition(":")
    if not separator or not module or not name:
        raise ValueError("Use module:callable for a Python instrument adapter")
    return getattr(import_module(module), name)


class Scpi:
    """Support SCPI over raw TCP and optional PyVISA resources."""

    def __init__(self, config, stack):
        address = config["address"]
        timeout = float(config.get("timeout_s", 5))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Instrument timeout must be positive")
        self.options = config
        self.backend = None
        if config.get("connector"):
            self.backend = hook(config["connector"])(address, timeout)
            stack.callback(self.backend.close)
            return
        # VISA SOCKET has no end-of-message marker for binary reads. Use the TCP block parser.
        visa_socket = re.fullmatch(r"TCPIP\d*::(.+)::(\d+)::SOCKET", address, re.IGNORECASE)
        if visa_socket:
            address = f"tcp://{visa_socket[1]}:{visa_socket[2]}"
        if address.startswith("tcp://"):
            host, port = address[6:].rsplit(":", 1)
            self.connection = stack.enter_context(socket.create_connection((host, int(port)), timeout))
            self.stream = stack.enter_context(self.connection.makefile("rb"))
            self.visa = None
        else:
            import pyvisa
            manager = pyvisa.ResourceManager()
            stack.callback(manager.close)
            self.visa = manager.open_resource(address)
            stack.callback(self.visa.close)
            self.visa.timeout = int(timeout * 1000)
            self.visa.write_termination = "\n"
            self.visa.read_termination = "\n"

    def send(self, command):
        if not isinstance(command, str) or not command or any(ch in command for ch in "\r\n"):
            raise ValueError("Each SCPI entry must contain one command")
        if self.backend:
            self.backend.send(command)
        elif self.visa:
            self.visa.write(command)
        else:
            self.connection.sendall(command.encode("ascii") + b"\n")

    def query(self, command, binary=False):
        if self.backend:
            return self.backend.query(command, binary=binary)
        self.send(command)
        if self.visa:
            termination = self.visa.read_termination
            try:
                if binary:
                    self.visa.read_termination = None
                return self.visa.read_raw()
            finally:
                self.visa.read_termination = termination
        first = exact(self.stream, 1)
        if self.options.get("skip_blank_lines"):
            while first in (b"\n", b"\r"):
                first = exact(self.stream, 1)
        prefix = b""
        if binary and first != b"#" and self.options.get("block_prefix"):
            while first not in (b"#", b"\n", b"\r") and len(prefix) < 64:
                prefix += first
                first = exact(self.stream, 1)
            if first != b"#" or not re.fullmatch(self.options["block_prefix"].encode("ascii"), prefix):
                raise ValueError(f"Unexpected waveform response prefix: {prefix!r}")
        if first != b"#":
            tail = first if first == b"\n" else first + self.stream.readline(8_000_001)
            if not tail.endswith(b"\n"):
                raise ValueError("Unterminated or overlong SCPI text")
            return tail
        digits = exact(self.stream, 1)
        if digits not in [bytes([x]) for x in range(49, 58)]:
            raise ValueError("Expected a definite-length IEEE 488.2 block")
        size = exact(self.stream, int(digits))
        count = int(size)
        if not 0 < count <= 8_000_000:
            raise ValueError("Invalid SCPI block size")
        payload = exact(self.stream, count)
        ending = exact(self.stream, 1)
        if ending == b"\r":
            ending += exact(self.stream, 1)
        if ending not in (b"\n", b"\r\n"):
            raise ValueError("Missing SCPI block terminator")
        return prefix + b"#" + digits + size + payload + ending

    def text(self, command):
        response = self.query(command).decode("ascii").strip()
        header, space, value = response.partition(" ")
        if command != "*IDN?" and space and self.options.get("response_headers") and re.fullmatch(r":?[A-Za-z][A-Za-z0-9_:]*", header):
            return value.strip()
        return response

    def commands(self, commands):
        for command in commands:
            self.send(command)


def waveform_bytes(raw, prefix=None):
    if prefix and not raw.startswith(b"#"):
        header, separator, tail = raw.partition(b"#")
        if not separator or not re.fullmatch(prefix.encode("ascii"), header):
            raise ValueError("Invalid waveform response prefix")
        raw = b"#" + tail
    if not raw.startswith(b"#"):
        return raw.strip()
    cursor = 2 + int(raw[1:2])
    count = int(raw[2:cursor])
    payload, trailer = raw[cursor:cursor + count], raw[cursor + count:]
    if len(payload) != count or trailer not in (b"", b"\n", b"\r\n", b"\n\n"):
        raise ValueError("Invalid waveform block length")
    return payload


def wave_data(raw, data_format):
    payload = waveform_bytes(raw)
    if data_format == "ascii":
        return [float(value) for value in payload.decode("ascii").strip().split(",")]
    layouts = {"u8": "B", "i8": "b", "i16le": "<h", "i16be": ">h", "f32le": "<f", "f32be": ">f"}
    if data_format not in layouts:
        raise ValueError(f"Unsupported waveform encoding: {data_format}")
    return [item[0] for item in struct.iter_unpack(layouts[data_format], payload)]


def read_ds1000z_channel(scope, config, root, label):
    """Read one stopped acquisition in consecutive Rigol BYTE blocks."""
    channel = config["channel"]
    scope.commands([f":WAV:SOUR CHAN{channel}", ":WAV:MODE RAW", ":WAV:FORM BYTE"])
    raw_preamble = scope.query(":WAV:PRE?")
    (root / f"{label}.preamble.txt").write_bytes(raw_preamble)
    fields = raw_preamble.decode("ascii").strip().split(",")
    if len(fields) != 10:
        raise ValueError(f"{label}: expected a 10-field DS1000Z waveform preamble")
    encoding, mode, points, count, xstep, xorigin, xref, ystep, yorigin, yref = map(float, fields)
    if not all(math.isfinite(value) for value in
               (encoding, mode, points, count, xstep, xorigin, xref, ystep, yorigin, yref)):
        raise ValueError(f"{label}: non-finite waveform preamble")
    if encoding != 0 or mode != 2 or points != int(points) or points < 3 or xstep <= 0 or ystep <= 0:
        raise ValueError(f"{label}: invalid DS1000Z RAW BYTE preamble")
    if points > config["max_points"]:
        raise ValueError(f"{label}: {int(points)} points exceeds --max-points. Reduce scope memory depth or raise the limit.")
    samples = bytearray()
    block_sizes = []
    points = int(points)
    scope.send(":WAV:STAR 1")
    with (root / f"{label}.raw").open("wb") as output:
        # The instrument limits each BYTE read to 250,000 samples.
        for start in range(1, points + 1, 250_000):
            stop = min(points, start + 250_000 - 1)
            # Extend the upper bound first so the new start stays in range.
            scope.commands([f":WAV:STOP {stop}", f":WAV:STAR {start}"])
            raw = scope.query(":WAV:DATA?", binary=True)
            output.write(raw)
            block_sizes.append(len(raw))
            if not raw.startswith(b"#"):
                raise ValueError(f"{label}: expected a DS1000Z binary waveform block")
            payload = waveform_bytes(raw)
            if len(payload) != stop - start + 1:
                raise ValueError(f"{label}: expected {stop - start + 1} bytes for samples {start}-{stop}")
            samples.extend(payload)
    multiplier = config["unit_multiplier"]
    times = [(index-xref)*xstep+xorigin for index in range(len(samples))]
    values = [(sample-yorigin-yref)*ystep*multiplier for sample in samples]
    scale = {"x_increment": xstep, "x_origin": xorigin, "x_reference": xref,
             "y_increment": ystep, "y_origin_counts": yorigin, "y_reference": yref,
             "unit_multiplier": multiplier, "channel": channel, "raw_block_bytes": block_sizes}
    return times, values, scale


def read_channel(scope, config, root, label):
    if config.get("reader"):
        return hook(config["reader"])(scope, config, root, label)
    if config.get("adapter") == "rigol-ds1000z":
        return read_ds1000z_channel(scope, config, root, label)
    scope.commands(config.get("select", []))
    if "unit_query" in config and not volts_unit(scope.text(config["unit_query"])):
        raise ValueError(f"{label}: waveform source must report a voltage unit")
    if config.get("adapter") == "keysight-3000x":
        return read_keysight_channel(scope, config, root, label)
    if config.get("adapter") == "siglent-sds1000xe":
        return read_siglent_channel(scope, config, root, label)
    points = None
    if "points_query" in config:
        points = int(scope.text(config["points_query"]))
        check_points(points, config, label)
        if "stop_command" in config:
            scope.send(config["stop_command"].format(points=points))
    raw = scope.query(config["data_query"], binary=config["format"] != "ascii" or config.get("ieee_block", False))
    (root / f"{label}.raw").write_bytes(raw)
    values = wave_data(raw, config["format"])
    if points is not None and points != len(values):
        raise ValueError(f"{label}: expected {points} samples, received {len(values)}")
    if "max_points" in config:
        check_points(len(values), config, label)
    defaults = {"x_origin": 0, "x_reference": 0, "y_increment": 1, "y_origin": 0,
                "y_reference": 0, "unit_multiplier": 1}
    fields = {**defaults, **config["scaling"]}
    scale = {}
    for key, value in fields.items():
        raw_value = scope.text(value) if isinstance(value, str) else value
        scale[key] = float(raw_value)
    if not (0 < scale["x_increment"] and scale["unit_multiplier"] > 0 and len(values) >= 3
            and scale["y_increment"] != 0 and all(math.isfinite(x) for x in scale.values())):
        raise ValueError(f"Invalid scaling or incomplete record for {label}")
    coordinates = [(i-scale["x_reference"])*scale["x_increment"]+scale["x_origin"] for i in range(len(values))]
    physical = [((x-scale["y_reference"])*scale["y_increment"]+scale["y_origin"])*scale["unit_multiplier"]
                for x in values]
    return coordinates, physical, scale


def check_points(points, config, label):
    if not 3 <= points <= config["max_points"]:
        raise ValueError(f"{label}: {points} points outside the range 3 to {config['max_points']}")


def read_keysight_channel(scope, config, root, label):
    preamble = scope.query(":WAV:PRE?")
    (root / f"{label}.preamble.txt").write_bytes(preamble)
    form, mode, depth, count, dx, x0, xref, dy, y0, yref = map(float, preamble.decode("ascii").split(","))
    fields = (form, mode, depth, count, dx, x0, xref, dy, y0, yref)
    if not all(map(math.isfinite, fields)) or form != 0 or mode not in (0, 2) or depth != int(depth) or dx <= 0 or dy <= 0:
        raise ValueError(f"{label}: invalid Keysight BYTE preamble")
    check_points(int(depth), config, label)
    raw = scope.query(":WAV:DATA?", binary=True)
    (root / f"{label}.raw").write_bytes(raw)
    data = waveform_bytes(raw)
    if not raw.startswith(b"#") or len(data) != depth:
        raise ValueError(f"{label}: waveform data does not match the Keysight preamble")
    multiplier = config["unit_multiplier"]
    times = [(index - xref) * dx + x0 for index in range(len(data))]
    values = [((sample - yref) * dy + y0) * multiplier for sample in data]
    return times, values, {"x_increment": dx, "x_origin": x0, "x_reference": xref, "y_increment": dy,
                           "y_origin": y0, "y_reference": yref, "unit_multiplier": multiplier}


def siglent_number(value):
    # Some firmware echoes the queried channel and appends an SI unit.
    match = re.fullmatch(r"(?:C[1-4],\s*)?([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*(?:[A-Za-z/]+)?", value)
    if match is None:
        raise ValueError(f"Invalid Siglent numeric response: {value!r}")
    return float(match[1])


def read_siglent_channel(scope, config, root, label):
    channel = config["channel"]
    queries = {"sample_rate": "SARA?", "time_per_div": "TDIV?", "delay": "TRDL?",
               "vertical_scale": f"C{channel}:VDIV?", "offset": f"C{channel}:OFST?",
               "points": f"SANU? C{channel}"}
    settings = {key: scope.text(query) for key, query in queries.items()}
    save_json(root / f"{label}.preamble.json", settings)
    rate, tdiv, delay, vdiv, offset, depth = map(siglent_number, settings.values())
    if not all(map(math.isfinite, (rate, tdiv, delay, vdiv, offset, depth))) or min(rate, tdiv, vdiv) <= 0 or depth != int(depth):
        raise ValueError(f"{label}: invalid Siglent waveform settings")
    check_points(int(depth), config, label)
    scope.send(f"WFSU SP,1,NP,{int(depth)},FP,0")
    raw = scope.query(f"C{channel}:WF? DAT2", binary=True)
    (root / f"{label}.raw").write_bytes(raw)
    data = waveform_bytes(raw, rf"C{channel}:WF DAT2,")
    if len(data) != depth:
        raise ValueError(f"{label}: waveform data does not match the Siglent sample count")
    multiplier = config["unit_multiplier"]
    dx, x0, dy = 1 / rate, -delay - 7 * tdiv, vdiv / 25
    times = [index * dx + x0 for index in range(len(data))]
    values = [(code * dy - offset) * multiplier for (code,) in struct.iter_unpack("b", data)]
    return times, values, {"x_increment": dx, "x_origin": x0, "y_increment": dy,
                           "y_origin": -offset, "unit_multiplier": multiplier}


def wait_for(scope, spec, seconds):
    start = time.monotonic()
    while time.monotonic() < start + seconds:
        value = scope.text(spec["query"])
        match_value = str(int(value) & spec["mask"]) if "mask" in spec else value.upper()
        if match_value in (match.upper() for match in spec["matches"]):
            return value
        time.sleep(.05)
    raise TimeoutError(f"Scope did not reach {spec['matches']}")


def instrument_identity(device, config):
    ident = device.text("*IDN?")
    if not re.fullmatch(config["expected_id"], ident):
        raise ValueError(f"Unexpected instrument identity: {ident!r}")
    return ident


def readbacks(device, config):
    return {key: device.text(query) for key, query in config.get("readback", {}).items()}


def volts_unit(value):
    return value.strip('"').upper() in ("V", "VOLT", "VOLTS", "VOLTAGE")


def channel_issues(scope, settings):
    for channel in scope.get("required_voltage_channels", []):
        if settings[f"channel_{channel}_display"].upper() not in ("1", "ON"):
            yield f"Enable scope channel {channel}"
        units = settings.get(f"channel_{channel}_unit")
        if units is not None and not volts_unit(units):
            yield f"Set scope channel {channel} to VOLT for voltage and A/V scaling"


def check_queries(queries):
    if any(not isinstance(query, str) or not re.fullmatch(r"\*?[A-Za-z0-9_:]+\?", query)
           for query in queries):
        raise ValueError("Preflight requires one SCPI query per entry")


def check_load_queries(load):
    if load:
        queries = list(load.get("readback", {}).values())
        if load.get("safe_state"):
            queries.append(load["safe_state"]["query"])
        check_queries(queries)


def preflight(profile):
    """Read the bench settings needed to prepare a first single capture."""
    osc, load = profile["scope"], actuator_config(profile)
    safe_state = load.get("safe_state") if load else None
    scope_check = {**osc.get("readback", {}), **osc.get("preflight_readback", {})}
    edge_check = osc.get("edge_readback", {})
    check_queries([*scope_check.values(), *edge_check.values()])
    check_load_queries(load)
    record = {"checked_utc": datetime.now(timezone.utc).isoformat(), "scope_address": osc["address"]}
    if osc.get("driver"):
        record["scope_driver"] = osc["driver"]
    issues, notes = [], []
    with ExitStack() as stack:
        scope = Scpi(osc, stack)
        record["scope_id"] = instrument_identity(scope, osc)
        settings = {key: scope.text(query) for key, query in scope_check.items()}
        record["scope_settings"] = settings
        if settings.get("trigger_mode", "").upper() == "EDGE":
            settings.update({key: scope.text(query) for key, query in edge_check.items()})
        issues.extend(channel_issues(osc, settings))
        limits = [config["max_points"] for config in scope_channels(osc).values() if "max_points" in config]
        depth, limit = settings.get("memory_depth", ""), min(limits, default=None)
        if limit and depth.isascii() and depth.isdecimal() and int(depth) > limit:
            issues.append(f"Scope memory depth {depth} exceeds the capture limit of {limit} points")
        elif depth == "AUTO":
            notes.append("AUTO memory depth is checked against the actual sample count after triggering")
        if load:
            device = Scpi(load, stack)
            record.update(load_address=load["address"], load_id=instrument_identity(device, load),
                          load_settings=readbacks(device, load))
            if safe_state:
                state = device.text(safe_state["query"])
                record["load_output_state"] = state
                if state not in safe_state["matches"]:
                    issues.append(f"Load returned {state!r}; configured off states are {safe_state['matches']}")
            else:
                notes.append("Load profile has no output-state query")
    record.update(status="check_settings" if issues else "settings_checked", issues=issues, notes=notes)
    return record


def identify(addresses):
    """Read identification from explicit addresses or locally listed VISA resources."""
    if not addresses:
        import pyvisa
        with pyvisa.ResourceManager() as manager:
            addresses = manager.list_resources()
    devices = []
    for address in addresses:
        try:
            with ExitStack() as stack:
                device = Scpi({"address": address, "timeout_s": 2}, stack)
                devices.append({"address": address, "identity": device.text("*IDN?")})
        except Exception as error:
            devices.append({"address": address, "error": str(error)})
    return devices


def rigol_profile(address, voltage, current, amps_per_volt, max_points, timeout, load=None, channels=None):
    if voltage == current:
        raise ValueError("Select two distinct oscilloscope channels")
    if not (math.isfinite(amps_per_volt) and amps_per_volt > 0
            and math.isfinite(timeout) and timeout > 0 and 3 <= max_points <= 1_000_000):
        raise ValueError("Set positive current calibration, timeout, and a sample limit from 3 to 1000000")
    scope = {
        "address": address,
        "expected_id": r"(?i)RIGOL(?: TECHNOLOGIES)?\s*,\s*(?:DS1054Z|(?:DS|MSO)1(?:074|104)Z(?:-S)?(?:\s+PLUS)?)\s*,[^,]+,[^,]+",
        "arm": [":SING"],
        "armed": {"query": ":TRIG:STAT?", "matches": ["WAIT"]},
        "completed": {"query": ":TRIG:STAT?", "matches": ["STOP"]},
        "readback": {"sample_rate": ":ACQ:SRAT?", "memory_depth": ":ACQ:MDEP?",
                     "trigger_mode": ":TRIG:MODE?", "time_per_div": ":TIM:MAIN:SCAL?"},
        "preflight_readback": {"trigger_status": ":TRIG:STAT?"},
        "edge_readback": {"edge_source": ":TRIG:EDGE:SOUR?", "edge_level": ":TRIG:EDGE:LEV?",
                          "edge_slope": ":TRIG:EDGE:SLOP?"},
    }
    bindings = channels or {"voltage": (voltage, 1.0, "V"), "current": (current, amps_per_volt, "A")}
    scope["required_voltage_channels"] = [channel for channel, _, _ in bindings.values()]
    destination = scope.setdefault("channels", {}) if channels is not None else scope
    for label, (channel, multiplier, unit) in bindings.items():
        destination[label] = {"adapter": "rigol-ds1000z", "channel": channel, "unit": unit,
                              "unit_multiplier": multiplier, "max_points": max_points}
        for key, query in (("display", "DISP"), ("scale", "SCAL"), ("probe", "PROB"), ("unit", "UNIT")):
            scope["readback"][f"channel_{channel}_{key}"] = f":CHAN{channel}:{query}?"
    profile = {"test": "DS1000Z load transient", "scope": scope, "trigger_timeout_s": timeout}
    if load:
        profile["load"] = load
    return profile


def capture(profile, session):
    root = Path(session)
    config = profile if isinstance(profile, dict) else json.loads(profile.read_text(encoding="utf-8-sig"))
    osc, load_config = config["scope"], actuator_config(config)
    channels = scope_channels(osc)
    if not osc["arm"] or (load_config and not (load_config["cleanup"] and load_config["trigger"])):
        raise ValueError("The profile must define scope arming and, when present, actuator trigger and cleanup commands")
    root.mkdir(parents=True)
    if isinstance(profile, dict):
        save_json(root / "profile.json", config)
    else:
        (root / "profile.json").write_bytes(profile.read_bytes())
    record = {"origin": "scpi", "test": config["test"], "started_utc": datetime.now(timezone.utc).isoformat(),
              "trigger_mode": "load_command" if load_config else "scope_hardware"}
    if osc.get("driver"):
        record["scope_driver"] = osc["driver"]
    if "channels" in osc:
        record["columns"] = ["time_s", *channels]
        record["units"] = {name: spec["unit"] for name, spec in channels.items()}
    latest = root / "capture.json"
    errors = []
    try:
        with ExitStack() as stack:
            scope = Scpi(osc, stack)
            record["scope_id"] = instrument_identity(scope, osc)
            load = None
            if load_config:
                instrument = Scpi(load_config, stack)
                record["load_id"] = instrument_identity(instrument, load_config)
                load = instrument
            identities = [record["scope_id"]] + ([record["load_id"]] if load else [])
            if all(identity.startswith("ChipStudio Emulator,") for identity in identities):
                record["origin"] = "instrument_emulator"
            try:
                scope.commands(osc.get("configure", []))
                record["scope_settings"] = readbacks(scope, osc)
                issues = list(channel_issues(osc, record["scope_settings"]))
                if issues:
                    raise ValueError(". ".join(issues))
                if load:
                    load.commands(load_config.get("configure", []))
                    record["load_settings"] = readbacks(load, load_config)
                scope.commands(osc["arm"])
                record["armed_state"] = wait_for(scope, osc["armed"], config.get("arm_timeout_s", 5))
                print("Oscilloscope armed.", file=sys.stderr, flush=True)
                if load:
                    record["trigger_command_utc"] = datetime.now(timezone.utc).isoformat()
                    load.commands(load_config["trigger"])
                record["completed_state"] = wait_for(scope, osc["completed"], config.get("trigger_timeout_s", 10))
                record["capture_completed_utc"] = datetime.now(timezone.utc).isoformat()
            finally:
                if load:
                    for command in load_config["cleanup"]:
                        try:
                            load.send(command)
                        except Exception as error:
                            errors.append(str(error))
                    if "safe_state" in load_config:
                        try:
                            state = load.text(load_config["safe_state"]["query"])
                            record["load_final_state"] = state
                            if state not in load_config["safe_state"]["matches"]:
                                errors.append(f"Unexpected load final state: {state}")
                        except Exception as error:
                            errors.append(str(error))
            if errors:
                raise RuntimeError("Load cleanup failed: " + "; ".join(errors))
            axis = axis_interval = None
            values, channel_scales = [], {}
            for name, channel in channels.items():
                times, samples, scaling = read_channel(scope, channel, root, name)
                if len(times) != len(samples):
                    raise ValueError(f"Scope waveform {name} does not match its time axis")
                interval = scaling["x_increment"]
                if not math.isfinite(interval) or interval <= 0:
                    raise ValueError(f"Invalid sample interval for {name}")
                if axis is None:
                    axis, axis_interval = times, interval
                tolerance = min(axis_interval, interval) * .01
                if len(axis) != len(times) or any(abs(a - b) > tolerance for a, b in zip(axis, times)):
                    raise ValueError("Scope channels do not share a time axis")
                values.append(samples)
                channel_scales[name] = scaling
            record["scaling"] = channel_scales
        record["status"] = "acquired"
        save_json(latest, record)
        return list(zip(axis, *values)), record
    except (Exception, KeyboardInterrupt) as error:
        record.update(status="failed", error=str(error), cleanup_errors=errors)
        save_json(latest, record)
        raise

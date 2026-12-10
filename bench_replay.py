#!/usr/bin/env python3
"""Capture named transient signals, measure them, and replay recorded stimuli in Spectre."""
import argparse
from bisect import bisect_right
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys

from bench_drivers import acquisition_profile, model_family, parse_channels
from bench_devices import configure_device, device_model, preflight_device, read_device
from bench_io import actuator_config, capture, check_load_queries, identify, preflight, save_json, signal_name
from bench_measure import markers, measurements
from bench_supply import configure_supply, preflight_supply, read_supply
from report import report, transient_report

COLUMNS = ("time_s", "load_a", "out_v")
VERSION = "0.8.1-preview.1"
LEGACY_UNITS = {"load_a": "A", "out_v": "V"}
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_rows(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or not set(COLUMNS) <= set(reader.fieldnames):
            raise ValueError("CSV must provide time_s, load_a, out_v on a common time axis")
        return [tuple(float(row[col]) for col in COLUMNS) for row in reader]


def parse_waveform(stream, mapping=None):
    reader = csv.DictReader(stream, delimiter=mapping["delimiter"] if mapping else ",", strict=True)
    header = reader.fieldnames
    if not header or len(header) != len(set(header)):
        raise ValueError("CSV must have a header with unique column names")
    rules = mapping["columns"] if mapping is not None else {name: {"source": name, "scale": 1} for name in header}
    if "time_s" not in rules or len(rules) < 2:
        raise ValueError("Expected time_s and at least one signal column. Use --csv-map for other headers.")
    columns = ["time_s", *(signal_name(name) for name in rules if name != "time_s")]
    for name in columns:
        if rules[name]["source"] not in header:
            raise ValueError(f"CSV column {rules[name]['source']!r} mapped to {name!r} is missing")
    rows = []
    for row in reader:
        if None in row or None in row.values():
            raise ValueError(f"Wrong number of CSV fields on line {reader.line_num}")
        values = []
        for name in columns:
            rule = rules[name]
            try:
                value = float(row[rule["source"]]) * rule["scale"]
                if not math.isfinite(value):
                    raise ValueError()
            except ValueError as error:
                raise ValueError(f"Expected a finite number in CSV column {rule['source']!r} on line {reader.line_num}") from error
            values.append(value)
        rows.append(tuple(values))
    validate_rows(rows)
    return columns, rows


def read_waveform(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return parse_waveform(stream)


def read_csv_map(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or config.keys() - {"delimiter", "columns"}:
        raise ValueError("CSV map must specify columns and may specify a delimiter")
    delimiter = config.get("delimiter", ",")
    if delimiter not in (",", ";", "\t"):
        raise ValueError("CSV map delimiter must be comma, semicolon or tab")
    columns = config.get("columns")
    if not isinstance(columns, dict):
        raise ValueError("CSV map columns must be an object")
    rules = {}
    for name, rule in columns.items():
        if not isinstance(rule, dict) or rule.keys() - {"source", "scale"}:
            raise ValueError(f"Map {name!r} with a source header and optional scale")
        source, scale = rule.get("source"), rule.get("scale", 1)
        if not isinstance(source, str) or not source.strip():
            raise ValueError(f"CSV map source for {name!r} must be a header name")
        if (type(scale) not in (int, float) or not math.isfinite(scale)
                or scale == 0 or (name == "time_s" and scale < 0)):
            raise ValueError(f"Invalid CSV scale for {name!r}. Time scale must be positive.")
        rules[name] = {"source": source, "scale": scale}
    return {"delimiter": delimiter, "columns": rules}


def validate_rows(rows, frequency=False):
    if len(rows) < (2 if frequency else 5) or any(not all(math.isfinite(value) for value in row) for row in rows):
        if frequency:
            raise ValueError("Need at least two finite frequency samples")
        raise ValueError("Need at least five finite waveform samples")
    if any(a[0] >= b[0] for a, b in zip(rows, rows[1:])):
        if frequency:
            raise ValueError("Frequencies must be strictly increasing")
        raise ValueError("Timestamps must be strictly increasing")


def seal(folder, rows, record):
    try:
        frequency = record.get("domain") == "frequency"
        validate_rows(rows, frequency)
        waveform = folder / ("sweep.csv" if frequency else "waveform.csv")
        columns = record.get("columns", COLUMNS)
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("Waveform rows do not match their channel names")
        write_rows(waveform, columns, rows)
        names = [file.name for file in folder.iterdir() if file.is_file() and file.name != "capture.json"]
        record["axis_start_hz" if frequency else "seconds_from_capture_start"] = rows[0][0]
        record.update(status="ready", samples=len(rows),
                      input_sha256={name: sha(folder / name) for name in sorted(names)})
        save_json(folder / "capture.json", record)
    except Exception as error:
        record.update(status="failed", error=str(error))
        save_json(folder / "capture.json", record)
        raise


def import_waveform(source, folder, origin, test, csv_map=None):
    original = source.read_bytes()
    mapping = read_csv_map(csv_map) if csv_map is not None else None
    columns, rows = parse_waveform(io.StringIO(original.decode("utf-8-sig"), newline=""), mapping)
    folder.mkdir(parents=True)
    (folder / "original.csv").write_bytes(original)
    if mapping is not None:
        save_json(folder / "csv-map.json", mapping)
    seal(folder, rows, {"origin": origin, "test": test, "source_file": source.name, "columns": columns,
                        "started_utc": datetime.now(timezone.utc).isoformat()})


def threshold_events(times, current, threshold):
    events = []
    for left, right, a, b in zip(times, times[1:], current, current[1:]):
        if (a < threshold) != (b < threshold):
            crossing = left + (threshold-a) * (right-left) / (b-a)
            events.append((crossing, b>a))
    if len(events) != 2 or not events[0][1] or events[1][1]:
        raise ValueError("Expected one rising and one falling load edge at the configured threshold")
    return events[0][0], events[1][0]


def waveform_metrics(times, voltage, rise, fall, band, dwell):
    baseline = [value for t, value in zip(times, voltage) if t < rise]
    during = [value for t, value in zip(times, voltage) if rise <= t <= fall]
    post = [(t, value) for t, value in zip(times, voltage) if t >= fall]
    if len(baseline) < 3 or len(during) < 3 or not post:
        raise ValueError("The record has too few samples before, during or after the load step")
    nominal = median(baseline)
    last_outside = max((i for i, (_, value) in enumerate(post) if abs(value-nominal) > band), default=-1)
    recovered = None
    if last_outside + 1 < len(post):
        start = post[last_outside+1][0]
        if post[-1][0] - start >= dwell:
            recovered = start - fall
    return {"baseline_v": nominal, "minimum_v": min(during), "droop_v": nominal-min(during),
            "unload_overshoot_v": max(0.0, max(value for _, value in post)-nominal),
            "recovered_s": recovered}


def psf_trace(path, signal):
    text = path.read_text(encoding="utf-8")
    if not text.startswith("HEADER\n") or not text.rstrip().endswith("\nEND"):
        raise ValueError("Truncated PSF transient")
    values = text.split("\nVALUE\n",1)[1]
    pattern = re.compile(rf'^"(time|{re.escape(signal)})"\s+({NUMBER})$', re.M)
    points = pattern.findall(values)
    if len(points) < 4 or len(points)%2 or any(
        points[i][0] != "time" or points[i+1][0] != signal for i in range(0,len(points),2)
    ):
        raise ValueError(f"Missing requested PSF signal {signal}")
    rows = [(float(points[i][1]), float(points[i+1][1])) for i in range(0,len(points),2)]
    if any(not math.isfinite(t) or not math.isfinite(v) for t,v in rows) or any(a[0]>=b[0] for a,b in zip(rows,rows[1:])):
        raise ValueError("Nonmonotonic or nonfinite simulated waveform")
    return zip(*rows)


def check_simulation_span(times, sim_t):
    if sim_t[0] > times[0] + 1e-15 or sim_t[-1] < times[-1] - 1e-15:
        raise ValueError("Spectre did not cover the acquired waveform")


def project_trace(times, sim_t, sim_v):
    check_simulation_span(times, sim_t)
    for time in times:
        if time <= sim_t[0]:
            yield sim_v[0]
        elif time >= sim_t[-1]:
            yield sim_v[-1]
        else:
            index = bisect_right(sim_t, time)
            a, b = sim_t[index-1:index+1]
            x, y = sim_v[index-1:index+1]
            yield x + (time-a)/(b-a)*(y-x)


def resolve_includes(text, directory, dependencies, relocate=False):
    """Resolve literal Spectre includes and track all input versions."""
    pattern = re.compile(r'(?m)^([ \t]*(?:include|ahdl_include)[ \t]+)"([^"\r\n]+)"')
    def resolve(match):
        path = (directory / match[2]).resolve()
        if not path.is_file():
            raise ValueError(f"Missing include: {path}")
        if path not in dependencies:
            dependencies[path] = sha(path)
            try:
                nested = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                nested = ""
            resolve_includes(nested, path.parent, dependencies)
        if relocate:
            return match[1] + '"' + path.as_posix() + '"'
        return match[0]
    return pattern.sub(resolve, text)


def prepare(template, folder, times, current, out_node, return_node):
    for node in (out_node, return_node):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_]*", node):
            raise ValueError("Use an unescaped Spectre node name")
    if out_node == return_node:
        raise ValueError("Load nodes must differ")
    text = template.read_text(encoding="utf-8-sig")
    if text.count("@@LOAD_ISOURCE@@") != 1 or "@@STOP_S@@" not in text:
        raise ValueError("Template needs @@LOAD_ISOURCE@@ and @@STOP_S@@")
    dependencies = {template.resolve(): sha(template)}
    text = resolve_includes(text, template.resolve().parent, dependencies, relocate=True)
    deck = folder / "input.scs"
    pwl = folder / "load.pwl"
    with pwl.open("w", encoding="ascii", newline="\n") as stream:
        for t,i in zip(times,current):
            stream.write(f"{t:.17g} {i:.17g}\n")
    load = f'ChStudioLoad ({out_node} {return_node}) isource type=pwl file="load.pwl"'
    deck.write_text(text.replace("@@LOAD_ISOURCE@@", load).replace("@@STOP_S@@", f"{times[-1]:.17g}"),
                    encoding="utf-8")
    return dependencies


def checked_record(root):
    record = json.loads((root / "capture.json").read_text(encoding="utf-8"))
    if record["status"] != "ready":
        raise ValueError("Capture failed or is incomplete")
    if record.get("domain") == "frequency":
        raise ValueError("Frequency sweeps are saved in sweep.csv. Spectre transient replay needs time-domain samples.")
    if "waveform.csv" not in record["input_sha256"]:
        raise ValueError("Capture manifest is missing the waveform hash")
    for name, digest in record["input_sha256"].items():
        if Path(name).name != name or sha(root / name) != digest:
            raise ValueError(f"Capture file changed: {name}")
    return record


def launch_spectre(executable, output, dependencies, deck=None, timeout=120):
    if deck is None:
        deck = output / "input.scs"
        command = [executable, "-64", "-format", "psfascii", "+log", "spectre.log", "-raw", "psf", "input.scs"]
    else:
        output = output.resolve()
        command = [executable, "-64", "-format", "psfascii", "+log", str(output / "spectre.log"),
                   "-raw", str(output / "psf"), deck.name]
    with (output / "console.log").open("wb") as stream:
        completed = subprocess.run(command, cwd=deck.parent, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
    log_path = output / "spectre.log"
    if not log_path.is_file():
        raise RuntimeError(f"Spectre did not write a log, exit code {completed.returncode}. See {output / 'console.log'}")
    log = log_path.read_text(encoding="utf-8", errors="replace")
    if completed.returncode != 0 or not re.search(r"spectre completes with 0 errors?", log):
        raise RuntimeError(f"Spectre replay failed, exit code {completed.returncode}. See {log_path}")
    if any(sha(path) != digest for path, digest in dependencies.items()):
        raise ValueError("A Spectre replay input changed while the simulator was running")
    return command, log


def run_spectre(executable, output, dependencies, analysis):
    launch_spectre(executable, output, dependencies)
    psfs = list((output / "psf").glob("*.tran.tran"))
    if analysis:
        psfs = [path for path in psfs if path.name == analysis + ".tran.tran"]
    if len(psfs) != 1:
        raise ValueError("Expected one Spectre transient output, or select it with --analysis")
    return psfs[0]


def replay(args):
    root = args.session
    record = checked_record(root)
    rows = read_rows(root / "waveform.csv")
    validate_rows(rows)
    time, current, measured = zip(*rows)
    origin = time[0]
    times = [t-origin for t in time]
    rise, fall = threshold_events(times, current, args.trigger_a)
    reference = waveform_metrics(times, measured, rise, fall, args.band_v, args.dwell_s)
    args.output.mkdir(parents=True)
    try:
        dependencies = prepare(args.template, args.output, times, current, args.node, args.return_node)
        psf = run_spectre(args.spectre, args.output, dependencies, args.analysis)
        sim_t, sim_v = psf_trace(psf,args.node)
        simulated = list(project_trace(times,sim_t,sim_v))
        result = waveform_metrics(times,simulated,rise,fall,args.band_v,args.dwell_s)
        errors = [a-b for a,b in zip(measured,simulated)]
        summary = {"status":"complete","test":record["test"],"origin":record["origin"],"samples":len(rows),
                   "capture_sha256":sha(root / "capture.json"),"template_sha256":sha(args.template),
                   "input_sha256": {str(path):digest for path,digest in dependencies.items()},
                   "captured_time_origin_s":origin,"rising_edge_s":rise,"falling_edge_s":fall,
                   "threshold_a":args.trigger_a,"recovery_band_v":args.band_v,"dwell_s":args.dwell_s,
                   "reference":reference,"spectre":result,"peak_abs_error_v":max(map(abs,errors)),
                   "rms_error_v":math.sqrt(sum(e*e for e in errors)/len(errors)),
                   "evidence_sha256": {str(p.relative_to(args.output)):sha(p) for p in
                                       [args.output / name for name in ("input.scs","load.pwl","spectre.log")] + [psf]}}
        comparison = list(zip((t-rise for t in times),current,measured,simulated,errors))
        write_rows(args.output / "comparison.csv",("relative_time_s","load_a","reference_v","spectre_v","delta_v"),comparison)
        report(args.output / "report.html",summary,comparison)
        summary["evidence_sha256"]["comparison.csv"] = sha(args.output / "comparison.csv")
        save_json(args.output / "verification.json",summary)
        print(json.dumps({"status":summary["status"],"samples":len(rows),
                          "peak_abs_error_v":summary["peak_abs_error_v"]}))
    except Exception as error:
        save_json(args.output / "verification.json",{"status":"failed","error":str(error)})
        raise


def prepare_stimuli(template, folder, times, signals, units, stimuli):
    text = template.read_text(encoding="utf-8-sig")
    dependencies = {template.resolve(): sha(template)}
    text = resolve_includes(text, template.resolve().parent, dependencies, relocate=True)
    if "@@STOP_S@@" not in text:
        raise ValueError("Spectre template requires @@STOP_S@@ for the transient stop time")
    text = text.replace("@@STOP_S@@", f"{times[-1]:.17g}")
    files = []
    if not isinstance(stimuli, list) or not stimuli:
        raise ValueError("Replay requires at least one recorded voltage or current stimulus")
    for spec in stimuli:
        name, kind, slot = spec["signal"], spec["kind"], signal_name(spec["slot"])
        node, return_node = spec["nodes"]
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_]*", terminal) for terminal in (node, return_node)):
            raise ValueError("Use unescaped Spectre stimulus node names")
        if node == return_node:
            raise ValueError("Stimulus nodes must differ")
        source, unit = {"voltage": ("vsource", "V"), "current": ("isource", "A")}[kind]
        if units.get(name, unit) != unit:
            raise ValueError(f"{name} must be in {unit} for a {kind} source")
        units.setdefault(name, unit)
        token = f"@@{slot}@@"
        if text.count(token) != 1:
            raise ValueError(f"Expected exactly one {token} in the Spectre template")
        filename = f"stimulus_{slot}.pwl"
        path = folder / filename
        with path.open("w", encoding="ascii", newline="\n") as stream:
            for time, value in zip(times, signals[name]):
                stream.write(f"{time:.17g} {value:.17g}\n")
        files.append(path)
        element = f'ChStudio_{slot} ({node} {return_node}) {source} type=pwl file="{filename}"'
        text = text.replace(token, element)
    if re.search(r"@@[A-Za-z0-9_]+@@", text):
        raise ValueError("Unresolved template placeholder")
    (folder / "input.scs").write_text(text, encoding="utf-8")
    return dependencies, files


def test_run(args):
    root, output = args.session, args.output
    capture_hash = sha(root / "capture.json")
    record = checked_record(root)
    columns, rows = read_waveform(root / "waveform.csv")
    if columns != record.get("columns", columns) or len(rows) != record["samples"]:
        raise ValueError("Waveform does not match the capture manifest")
    time, *waveforms = zip(*rows)
    times = [value - time[0] for value in time]
    signals = dict(zip(columns[1:], waveforms))
    plan_text = args.test_plan.read_bytes()
    plan = json.loads(plan_text.decode("utf-8-sig"))
    if not isinstance(plan, dict):
        raise ValueError("A test plan must be a JSON object")
    replaying = args.command in ("replay", "replay-supply", "replay-device")
    outputs = plan.get("outputs", {}) if replaying else {}
    if replaying:
        if not isinstance(outputs, dict) or not outputs:
            raise ValueError("Map at least one saved Spectre output")
        for name, trace in outputs.items():
            signal_name(name)
            if not isinstance(trace, str) or not trace.strip():
                raise ValueError("Spectre output names must be nonempty text")
    units = {name: unit for name, unit in LEGACY_UNITS.items() if name in signals}
    units.update(record.get("units", {}))
    for name, unit in plan.get("units", {}).items():
        if (name not in signals and name not in outputs) or not isinstance(unit, str) or not unit.strip():
            raise ValueError(f"Invalid unit mapping for {name!r}")
        if name in record.get("units", {}) and units[name] != unit:
            raise ValueError(f"Test-plan unit for {name} differs from the capture")
        units[name] = unit
    event_times = markers(plan, times, signals)
    zero = event_times[plan["align"]] if "align" in plan else 0
    title = plan.get("title", record["test"])
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Test plan title must be text")
    output.mkdir(parents=True)
    try:
        plan_file = output / "test-plan.json"
        plan_file.write_bytes(plan_text)
        files, simulation, native, deviations = [plan_file], {}, {}, {}
        if replaying:
            dependencies, stimuli = prepare_stimuli(args.template, output, times, signals, units, plan.get("stimuli"))
            psf = run_spectre(args.spectre, output, dependencies, args.analysis)
            for name, trace in outputs.items():
                sim_t, sim_v = psf_trace(psf, trace)
                if name in signals:
                    projected = list(project_trace(times, sim_t, sim_v))
                    simulation[name] = projected
                    error = [reference - model for reference, model in zip(signals[name], projected)]
                    deviations[name] = {"peak_abs": max(map(abs, error)),
                                        "rms": math.sqrt(sum(x*x for x in error) / len(error)),
                                        "unit": units.get(name, "")}
                else:
                    check_simulation_span(times, sim_t)
                    native[name] = (sim_t, sim_v)
                    trace_file = output / f"spectre_{name}.csv"
                    write_rows(trace_file, ("relative_time_s", name), ((t - zero, v) for t, v in zip(sim_t, sim_v)))
                    files.append(trace_file)
            files.extend([*stimuli, output / "input.scs", output / "spectre.log", psf])
        results = measurements(plan, times, signals, units, event_times, simulation, native)
        relative_times = [value - zero for value in times]
        if sha(root / "capture.json") != capture_hash or sha(root / "waveform.csv") != record["input_sha256"]["waveform.csv"]:
            raise ValueError("Capture changed during the run")
        summary = {"status": "complete", "test": title, "origin": record["origin"], "samples": len(times),
                   "capture_sha256": capture_hash, "units": units,
                   "markers_s": {name: value - zero for name, value in event_times.items()},
                   "alignment": plan.get("align"), "measurements": results, "differences": deviations}
        if replaying:
            summary["input_sha256"] = {str(path): digest for path, digest in dependencies.items()}
        if "time_source" in record:
            summary["time_source"] = record["time_source"]
        if native:
            summary["spectre_samples"] = {name: len(axis) for name, (axis, _) in native.items()}
        comparison = output / "comparison.csv"
        write_rows(comparison, ["relative_time_s", *[f"reference.{name}" for name in signals],
                                *[f"spectre.{name}" for name in simulation]],
                   zip(relative_times, *signals.values(), *simulation.values()))
        page = output / "report.html"
        native_aligned = {name: ([time - zero for time in axis], values) for name, (axis, values) in native.items()}
        transient_report(page, summary, relative_times, signals, simulation, native_aligned)
        files.extend([comparison, page])
        summary["evidence_sha256"] = {path.relative_to(output).as_posix(): sha(path) for path in files}
        save_json(output / "verification.json", summary)
        print(json.dumps({"status": "complete", "samples": len(times), "measurements": results}))
    except Exception as error:
        save_json(output / "verification.json", {"status": "failed", "error": str(error)})
        raise


def load_profile(path):
    if path is None:
        return None
    load = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(load, dict):
        load = (actuator_config(load) if load.keys() & {"load", "actuator"} else load)
    if not isinstance(load, dict) or not load:
        raise ValueError("Expected a configured electronic load")
    return load


def capture_supply(args, session):
    profile = configure_supply(args.supply, args.profile, args.supply_channel, args.points, args.period_s)
    rows, record = read_supply(profile, session)
    seal(session, rows, record)
    return len(rows)


def device_command(args):
    profile = configure_device(args)
    if args.command == "preflight-device":
        print(json.dumps(preflight_device(profile), indent=2))
        return
    if args.command == "capture-device":
        session = args.session
    else:
        if profile["mode"] == "sweep":
            raise ValueError("Use capture-device for frequency-domain sweeps")
        args.spectre = shutil.which(args.spectre)
        if not args.spectre:
            raise ValueError("Spectre executable not found")
        args.output.mkdir(parents=True)
        session = args.session = args.output / "capture"
        args.output = args.output / "replay"
    rows, record = read_device(profile, session)
    seal(session, rows, record)
    if args.command == "replay-device":
        test_run(args)
    else:
        print(json.dumps({"status": "ready", "samples": len(rows), "session": str(session),
                          "domain": record.get("domain", "time")}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command",required=True)
    parser.add_argument("--version", action="version", version=f"Bench Replay {VERSION}")
    freeze_case = commands.add_parser("freeze-case", help="Archive native Spectre test conditions and inputs")
    freeze_case.add_argument("plan", type=Path)
    freeze_case.add_argument("bundle", type=Path)
    run_case = commands.add_parser("run-case", help="Reproduce frozen Spectre test conditions")
    run_case.add_argument("bundle", type=Path)
    run_case.add_argument("output", type=Path)
    run_case.add_argument("--case", action="append", help="Run named cases from the bundle")
    run_case.add_argument("--spectre", default="spectre")
    run_case.add_argument("--timeout-s", type=float, default=120)
    compare_case = commands.add_parser("compare-case", help="Verify two runs against one frozen bundle")
    compare_case.add_argument("bundle", type=Path)
    compare_case.add_argument("baseline", type=Path)
    compare_case.add_argument("reproduced", type=Path)
    compare_case.add_argument("output", type=Path)
    compare_case.add_argument("--atol", type=float, default=0)
    compare_case.add_argument("--rtol", type=float, default=0)
    discover = commands.add_parser("instruments", help="Read device identities without configuring instruments")
    discover.add_argument("addresses", nargs="*")
    discover.add_argument("--capabilities", action="store_true", help="Report the matched scope driver")
    scope_opts = argparse.ArgumentParser(add_help=False)
    scope_opts.add_argument("--scope", required=True, help="SCPI TCP or VISA resource address")
    scope_opts.add_argument("--scope-profile", type=Path, help="Use a model-specific JSON profile")
    scope_opts.add_argument("--voltage-channel", type=int, choices=range(1, 5), default=1)
    scope_opts.add_argument("--current-channel", type=int, choices=range(1, 5), default=2)
    scope_opts.add_argument("--channel", action="append", default=[], metavar="NAME:CH:UNIT[:FACTOR]",
                            help="Capture a named channel with its physical unit and optional scaling")
    scope_opts.add_argument("--max-points", type=int, default=250000)
    scope_opts.add_argument("--actuator-profile", "--load-profile", dest="load_profile", type=Path,
                            help="Optional SCPI device configuration for triggering the test")
    check = commands.add_parser("preflight", parents=[scope_opts], help="Read bench settings before capture")
    check.set_defaults(amps_per_volt=1, timeout_s=60)
    auto = commands.add_parser("auto-capture", parents=[scope_opts], help="Capture synchronized scope waveforms")
    auto.add_argument("session", type=Path)
    auto.add_argument("--amps-per-volt", type=float)
    auto.add_argument("--timeout-s", type=float, default=60)
    listen = commands.add_parser("capture")
    listen.add_argument("profile",type=Path)
    listen.add_argument("session",type=Path)
    supply_options = argparse.ArgumentParser(add_help=False)
    supply_options.add_argument("profile", type=Path, nargs="?", help="Use an explicit supply profile")
    supply_options.add_argument("--supply", required=True, help="SCPI TCP or VISA resource address")
    supply_options.add_argument("--supply-channel", type=int, help="Physical channel for a built-in supply profile")
    supply_options.add_argument("--points", type=int, help="Number of voltage polls")
    supply_options.add_argument("--period-s", type=float, help="Requested period between voltage polls")
    commands.add_parser("preflight-supply", parents=[supply_options], help="Identify a supply and verify measurement queries")
    supply = commands.add_parser("capture-supply", parents=[supply_options],
                                 help="Read waveform data directly from a power supply")
    supply.add_argument("session", type=Path)
    supply_run = commands.add_parser("replay-supply", parents=[supply_options],
                                     help="Read a power supply and replay its waveform in Spectre")
    supply_run.add_argument("template", type=Path)
    supply_run.add_argument("output", type=Path)
    supply_run.add_argument("--test-plan", type=Path, required=True)
    supply_run.add_argument("--analysis", help="Select a named Spectre transient analysis")
    supply_run.add_argument("--spectre", default="spectre")
    device_options = argparse.ArgumentParser(add_help=False)
    device_options.add_argument("--device", required=True, help="SCPI TCP or VISA resource address")
    device_options.add_argument("--profile", type=Path, help="Use a model-specific JSON profile")
    device_options.add_argument("--device-channel", dest="channel", type=int, choices=range(1, 5))
    device_options.add_argument("--quantity", choices=("voltage", "current"))
    device_options.add_argument("--points", type=int)
    device_options.add_argument("--period-s", type=float)
    device_options.add_argument("--duration-s", type=float)
    commands.add_parser("preflight-device", parents=[device_options], help="Identify and check a bench instrument")
    device = commands.add_parser("capture-device", parents=[device_options], help="Record instrument measurements or settings")
    device.add_argument("session", type=Path)
    device_replay = commands.add_parser("replay-device", parents=[device_options], help="Read an instrument and replay in Spectre")
    device_replay.add_argument("template", type=Path)
    device_replay.add_argument("output", type=Path)
    device_replay.add_argument("--test-plan", type=Path, required=True)
    device_replay.add_argument("--analysis")
    device_replay.add_argument("--spectre", default="spectre")
    imported = commands.add_parser("import-csv")
    imported.add_argument("csv",type=Path)
    imported.add_argument("session",type=Path)
    imported.add_argument("--test",required=True)
    imported.add_argument("--origin",choices=("scope_csv","synthetic"),default="scope_csv")
    imported.add_argument("--csv-map", type=Path, help="Select source headers and convert sample units using a JSON map")
    analyze = commands.add_parser("analyze", help="Apply a test plan to a recording without a simulator")
    analyze.add_argument("session", type=Path)
    analyze.add_argument("output", type=Path)
    analyze.add_argument("--test-plan", type=Path, required=True)
    run = commands.add_parser("replay")
    run.add_argument("session",type=Path)
    run.add_argument("template",type=Path)
    run.add_argument("output",type=Path)
    run.add_argument("--test-plan", type=Path, help="Use named stimuli and measurements from this JSON plan")
    run.add_argument("--trigger-a", type=float)
    run.add_argument("--band-v", type=float)
    run.add_argument("--dwell-s", type=float)
    run.add_argument("--node",default="out")
    run.add_argument("--return-node",default="0")
    run.add_argument("--analysis", help="Select a named Spectre transient analysis")
    run.add_argument("--spectre",default="spectre")
    args = parser.parse_args()
    try:
        if args.command == "freeze-case":
            from bench_cases import freeze
            print(json.dumps(freeze(args.plan, args.bundle), ensure_ascii=False))
        elif args.command == "run-case":
            from bench_cases import execute
            if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
                raise ValueError("Spectre timeout must be positive")
            result = execute(args.bundle, args.output, args.spectre, args.case, args.timeout_s)
            print(json.dumps({key: result[key] for key in
                              ("expected_cases", "complete_cases", "checks_pass", "checks_unmet")}))
            requested = len(set(args.case)) if args.case else result["expected_cases"]
            if result["complete_cases"] != requested:
                return 2
            return int(result["checks_unmet"] > 0)
        elif args.command == "compare-case":
            from bench_compare import compare
            result = compare(args.bundle, args.baseline, args.reproduced, args.output, args.atol, args.rtol)
            print(json.dumps({"status": result["status"], "matched_cases": result["matched_cases"],
                              "expected_cases": len(result["cases"])}))
            return {"matched": 0, "different": 1, "invalid": 2, "incomplete": 2}[result["status"]]
        elif args.command == "instruments":
            devices = identify(args.addresses)
            if args.capabilities:
                for device in devices:
                    if "identity" in device:
                        device["scope_driver"] = model_family(device["identity"])
                        match = device_model(device["identity"])
                        if match is not None:
                            device["instrument_type"], device["device_driver"] = match
            print(json.dumps(devices, indent=2, ensure_ascii=False))
        elif args.command in ("capture", "auto-capture", "preflight"):
            profile = args.profile if args.command == "capture" else None
            if args.command != "capture":
                channels = parse_channels(args.channel)
                if args.amps_per_volt is None and channels is None and not args.scope_profile:
                    raise ValueError("Supply --channel or --amps-per-volt for acquisition")
                load = load_profile(args.load_profile)
                if args.command == "preflight":
                    check_load_queries(load)
                profile = acquisition_profile(args.scope, args.voltage_channel, args.current_channel,
                                              args.amps_per_volt if args.amps_per_volt is not None else 1,
                                              args.max_points, args.timeout_s, load, args.scope_profile, channels)
            if args.command == "preflight":
                result = preflight(profile)
                print(json.dumps(result, indent=2))
                return 2 if result["issues"] else 0
            rows, record = capture(profile, args.session)
            seal(args.session, rows, record)
            print(json.dumps({"status": "ready", "samples": len(rows), "session": str(args.session)}))
        elif args.command == "import-csv":
            import_waveform(args.csv, args.session, args.origin, args.test, args.csv_map)
        elif args.command == "capture-supply":
            count = capture_supply(args, args.session)
            print(json.dumps({"status": "ready", "samples": count, "session": str(args.session)}))
        elif args.command == "preflight-supply":
            profile = configure_supply(args.supply, args.profile, args.supply_channel, args.points, args.period_s)
            print(json.dumps(preflight_supply(profile), indent=2))
        elif args.command in ("preflight-device", "capture-device", "replay-device"):
            device_command(args)
        elif args.command == "analyze":
            test_run(args)
        else:
            if args.test_plan is None and (
                    not all(n is not None and math.isfinite(n) for n in (args.trigger_a, args.band_v, args.dwell_s))
                    or args.band_v <= 0 or args.dwell_s <= 0):
                raise ValueError("Supply --test-plan or set finite legacy step thresholds and positive recovery band and dwell")
            args.spectre = shutil.which(args.spectre)
            if not args.spectre:
                raise ValueError("Spectre executable not found")
            if args.command == "replay-supply":
                args.output.mkdir(parents=True)
                args.session = args.output / "capture"
                args.output = args.output / "replay"
                capture_supply(args, args.session)
                test_run(args)
            elif args.test_plan is None:
                replay(args)
            else:
                test_run(args)
    except ImportError as error:
        parser.exit(2, f"{error}. VISA requires PyVISA and a compatible VISA backend.\n")
    except Exception as error:
        parser.exit(2,f"{error}\n")


if __name__ == "__main__":
    sys.exit(main())

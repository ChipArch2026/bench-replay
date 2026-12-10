#!/usr/bin/env python3
"""Generate and verify the three shipped transient recipes with the public CLI."""
import argparse
import json
import math
from pathlib import Path
import subprocess
import sys

from bench_replay import write_rows
from demo import CURRENT, DT, ROOT, VOLTAGE


def rc_response(target, tau):
    output = [target[0]]
    decay = math.exp(-DT / tau)
    for start, end in zip(target, target[1:]):
        slope = (end - start) / DT
        output.append(end - slope * tau + (output[-1] - start + slope * tau) * decay)
    return output


def ramp(index, start, width):
    return min(1.0, max(0.0, (index - start) / width))


def generate():
    yield "load", "rc-output.scs", ("time_s", "load_a", "out_v"), zip(
        (index * DT for index in range(len(CURRENT))), (value * .0001 for value in CURRENT), VOLTAGE)

    indices = list(range(401))
    vin = [1.2 * ramp(index, 50, 40) for index in indices]
    attenuation = 2e6 / (2e6 + 1e3)
    vout = rc_response([attenuation * value for value in vin], 2e-6 * attenuation)
    yield "startup", "startup.scs", ("time_s", "vin_v", "vout_v", "monitor_v"), zip(
        (index * DT for index in indices), vin, vout, (value * .5 for value in vout))

    indices = list(range(701))
    vin = [1.2 - .025 * (ramp(index, 240, 20) - ramp(index, 500, 20)) for index in indices]
    load = [.01 + .04 * sum(ramp(index, start, 5) - ramp(index, start + 70, 5)
                            for start in (100, 280, 460)) for index in indices]
    vout = rc_response([value - .28 * current for value, current in zip(vin, load)], .28 * 10e-6)
    yield "repeated", "repeated.scs", ("time_s", "vin_v", "load_a", "out_v"), zip(
        (index * DT for index in indices), vin, load, vout)


def cli(*args):
    return subprocess.run([sys.executable, "-B", "-X", "utf8", str(ROOT / "bench_replay.py"), *map(str, args)],
                          check=True, timeout=150)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--case", choices=("load", "startup", "repeated"))
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--spectre", default="spectre")
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    for scenario, template, columns, rows in generate():
        if args.case is not None and args.case != scenario:
            continue
        root = args.output / scenario
        root.mkdir()
        source = root / "source.csv"
        rows = list(rows)
        write_rows(source, columns, rows)
        plan_path = ROOT / "examples" / f"{scenario}-plan.json"
        capture = root / "capture"
        cli("import-csv", source, capture, "--origin", "synthetic", "--test", scenario)
        report = root / "result"
        if args.analyze_only:
            cli("analyze", capture, report, "--test-plan", plan_path)
        else:
            cli("replay", capture, ROOT / "examples" / template, report, "--test-plan", plan_path,
                "--spectre", args.spectre)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for stimulus in plan["stimuli"]:
                pwl = report / f"stimulus_{stimulus['slot']}.pwl"
                points = [tuple(map(float, line.split())) for line in pwl.read_text().splitlines()]
                assert points == [(row[0], row[columns.index(stimulus["signal"])]) for row in rows]
        result = json.loads((report / "verification.json").read_text(encoding="utf-8"))
        assert result["status"] == "complete" and result["samples"] == len(rows)
        if scenario == "repeated":
            assert result["measurements"]["pulses"]["reference"] == 3
            if not args.analyze_only:
                assert result["differences"]["out_v"]["peak_abs"] < 5e-5
        if scenario == "startup":
            assert result["measurements"]["startup_delay"]["reference_status"] == "pass"
            if not args.analyze_only:
                assert result["measurements"]["startup_delay"]["spectre_status"] == "pass"
                assert all(result["differences"][name]["peak_abs"] < 5e-5 for name in ("vout_v", "monitor_v"))
        if scenario == "load":
            assert result["measurements"]["droop"]["reference_status"] == "pass"
            if not args.analyze_only:
                assert result["measurements"]["droop"]["spectre_status"] == "fail"
        print(f"{scenario}: {len(rows)} samples")


if __name__ == "__main__":
    main()

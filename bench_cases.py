"""Freeze native Spectre test conditions and run them with traceable evidence."""
from bisect import bisect_left
import csv
from datetime import datetime, timezone
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from bench_io import save_json, signal_name
from bench_measure import number, verdict


TOKEN = re.compile(r"@@([A-Za-z][A-Za-z0-9_]*)@@")
FILE_REFERENCE = re.compile(
    r'(?im)(^[ \t]*(?:include|ahdl_include|\.include|\.lib)[ \t]+|'
    r'\b(?:file|readns|readforce|valuesfile|loadrunpointsfile)\s*=\s*)"([^"\r\n]+)"'
)


def local(root, name):
    """Resolve one declared relative bundle path, rejecting traversal and links outside."""
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise ValueError(f"Invalid relative bundle path {name!r}")
    relative = Path(name)
    path = (root / relative).resolve()
    if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(root.resolve()):
        raise ValueError(f"Bundle path is outside the bundle: {name}")
    return path


def tree_hashes(root, sha):
    return {path.relative_to(root).as_posix(): sha(path) for path in sorted(root.rglob("*")) if path.is_file()}


def parameter(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.+\-]+", value):
        return value
    return str(number(value, "netlist parameter"))


def freeze(plan_path, target):
    from bench_replay import sha

    plan_path, target = plan_path.resolve(), target.resolve()
    if target.exists():
        raise FileExistsError(f"Condition bundle already exists: {target}")
    source_plan = plan_path.read_bytes()
    plan = json.loads(source_plan.decode("utf-8-sig"))
    source_root = (plan_path.parent / plan.get("root", ".")).resolve()
    source_deck = (source_root / plan["netlist"]).resolve()
    definitions = plan.get("cases", {"default": {}})
    if not isinstance(definitions, dict) or not definitions:
        raise ValueError("Define at least one test case")
    if len({name.lower() for name in definitions}) != len(definitions):
        raise ValueError("Test case names must be unique across platforms")
    native_results = plan.get("native_results", [])
    expected = [*native_results, *(spec["result"] for spec in plan.get("measurements", {}).values())]
    for filename in expected:
        local(target, filename)
    for name in plan.get("measurements", {}):
        signal_name(name)
    generated_files = set(plan.get("generated_files", []))
    for name in generated_files:
        local(target, name)

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        bundle = Path(tmp) / "bundle"
        inputs = bundle / "inputs"
        inputs.mkdir(parents=True)
        copies = {}

        def destination(source):
            if source.is_relative_to(source_root):
                relative = source.relative_to(source_root)
            else:
                prefix = hashlib.sha256(str(source.parent).encode("utf-8")).hexdigest()[:16]
                relative = Path("_external", prefix, source.name)
            return inputs / relative

        def snapshot(source, text_file):
            if source in copies:
                return copies[source]
            dest = destination(source)
            payload = source.read_bytes()
            copies[source] = dest
            if text_file:
                def rewrite(match):
                    command, name = match.groups()
                    include = "=" not in command
                    if not include and name in generated_files:
                        return match[0]
                    base = source.parent if include else source_deck.parent
                    dependency = (base / name).resolve()
                    copied = snapshot(dependency, include)
                    anchor = dest.parent if include else destination(source_deck).parent
                    return command + '"' + Path(os.path.relpath(copied, anchor)).as_posix() + '"'

                text = payload.decode("utf-8-sig")
                lines = []
                for line in text.splitlines(keepends=True):
                    if line.lstrip().startswith(("*", "//")):
                        lines.append(line)
                    else:
                        code, comment, tail = line.partition("//")
                        lines.append(FILE_REFERENCE.sub(rewrite, code) + comment + tail)
                payload = "".join(lines).encode("utf-8")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise ValueError(f"Duplicate archived path {dest.name}")
            dest.write_bytes(payload)
            return dest

        netlist = snapshot(source_deck, True)
        for name in plan.get("attachments", []):
            attachment = (source_root / name).resolve()
            if attachment.is_dir():
                for file in sorted(attachment.rglob("*")):
                    if file.is_file():
                        snapshot(file.resolve(), False)
            else:
                snapshot(attachment, False)
        template = netlist.read_text(encoding="utf-8")
        cases = {}
        (bundle / "cases").mkdir()
        for name, case in definitions.items():
            signal_name(name)
            params = {**plan.get("parameters", {}), **case.get("parameters", {})}
            unused = params.keys() - set(TOKEN.findall(template))
            if unused:
                raise ValueError(f"Test case {name} has unused parameters: {', '.join(sorted(unused))}")
            rendered = TOKEN.sub(lambda match: parameter(params[match[1]]), template)
            (bundle / "cases" / f"{name}.scs").write_text(rendered, encoding="utf-8")
            cases[name] = {"parameters": params,
                           "conditions": {**plan.get("conditions", {}), **case.get("conditions", {})}}

        (bundle / "plan.json").write_bytes(source_plan)
        manifest = {"schema_version": 1, "netlist": netlist.relative_to(inputs).as_posix(), "cases": cases,
                    "frozen_utc": datetime.now(timezone.utc).isoformat(), "files_sha256": tree_hashes(bundle, sha)}
        save_json(bundle / "bundle.json", manifest)
        bundle.rename(target)
    return {"bundle": str(target), "cases": list(cases), "bundle_sha256": sha(target / "bundle.json")}


def native_series(path, axis_name, signal):
    from bench_replay import NUMBER

    pattern = re.compile(
        rf'^"({re.escape(axis_name)}|{re.escape(signal)})"\s+(?:({NUMBER})|\(({NUMBER})\s+({NUMBER})\))\s*$'
    )
    if axis_name == signal:
        raise ValueError("Use distinct axis and signal names")
    values, axes = [], []
    started = complete = False
    with path.open(encoding="utf-8") as stream:
        if stream.readline().strip() != "HEADER":
            raise ValueError(f"Expected Spectre PSF ASCII in {path.name}")
        for line in stream:
            token = line.strip()
            if token == "END":
                complete = True
                break
            if token == "VALUE":
                started = True
                continue
            if not started:
                continue
            match = pattern.fullmatch(token)
            if match is None:
                continue
            name, real, real_part, imag = match.groups()
            if name == axis_name and real and len(axes) == len(values):
                axes.append(float(real))
            elif name == signal and len(axes) == len(values) + 1:
                values.append(float(real) if real else complex(float(real_part), float(imag)))
            else:
                raise ValueError("PSF trace has multiple axes or incomplete samples")
    if not complete or not axes or len(axes) != len(values):
        raise ValueError(f"Missing or truncated PSF trace {signal!r} in {path.name}")
    if not all(map(math.isfinite, axes)) or any(x >= y for x, y in zip(axes, axes[1:])):
        raise ValueError("PSF axis must be finite and strictly increasing")
    return axes, values


def measure(path, spec):
    from bench_measure import measure as waveform_measure

    axes, native = native_series(path, spec["axis"], spec["signal"])
    if any(not (math.isfinite(value.real) and math.isfinite(value.imag)) for value in native):
        raise ValueError("PSF trace contains nonfinite values")
    component = spec.get("component", "real")
    extractors = {"magnitude": abs, "real": lambda x: x.real, "imaginary": lambda x: x.imag,
                  "phase_deg": lambda x: math.degrees(math.atan2(x.imag, x.real)),
                  "db20": lambda x: 20 * math.log10(abs(x))}
    values = [extractors[component](value) for value in native]
    method = spec["type"]
    if method == "at":
        point = number(spec["at"], "measurement axis point")
        if not axes[0] <= point <= axes[-1]:
            raise ValueError("Measurement point is outside the result range")
        right = bisect_left(axes, point)
        if axes[right] == point:
            value = values[right]
        else:
            fraction = (point - axes[right - 1]) / (axes[right] - axes[right - 1])
            value = values[right - 1] + fraction * (values[right] - values[right - 1])
        unit = spec["unit"]
    else:
        value, unit = waveform_measure(axes, values, spec, {}, spec["unit"])
    status = verdict(value, spec.get("limits"))
    return {"value": value, "unit": unit, "status": status, "points": len(values), "limits": spec.get("limits")}


def case_report(output, summary):
    rows = []
    for name, result in summary["cases"].items():
        parameters = ", ".join(f"{key}={value}" for key, value in result.get("parameters", {}).items())
        rows.append((name, "工况", parameters, "", result["status"], ""))
        for metric, reading in result.get("measurements", {}).items():
            value = reading["value"]
            rows.append((name, metric, "—" if value is None else f"{value:.8g}", reading.get("unit", ""),
                         reading["status"], json.dumps(reading.get("limits", ""), ensure_ascii=False)))
        if "error" in result:
            rows.append((name, result["error"], "", "", result["status"], ""))
    with (output / "measurements.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("case", "measurement", "value", "unit", "status", "limits"))
        writer.writerows(rows)
    labels = {"complete": "已完成", "execution_failed": "运行失败", "extraction_failed": "提取失败",
              "pass": "通过", "fail": "超限", "missing": "未取得", "unrated": "未设置限值",
              "not_run": "未运行"}
    headings = ("工况", "测量项", "数值", "单位", "状态", "限值")
    header = "".join(f"<th scope=col>{name}</th>" for name in headings)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(labels.get(value, value)))}</td>" for value in row)
                   + "</tr>" for row in rows)
    title = escape(summary["name"])
    (output / "report.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title}</title><style>body{{font:16px "Microsoft YaHei",sans-serif;max-width:1050px;'
        'margin:32px auto;padding:0 16px;color:#16352c;background:#f1f7f4}'
        'table{border-collapse:collapse;width:100%;background:white}td,th{text-align:left;padding:.6em;'
        'border-bottom:1px solid #c7ded5}main{overflow-x:auto}</style>'
        f'<h1>{title}</h1><p>工况完成 {summary["complete_cases"]}/{summary["expected_cases"]} · '
        f'限值通过 {summary["checks_pass"]} · 超限或缺失 {summary["checks_unmet"]}</p>'
        f'<main><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></main></html>',
        encoding="utf-8")


def checked_bundle(bundle):
    from bench_replay import sha

    lock = bundle / "bundle.json"
    fingerprint = sha(lock)
    manifest = json.loads(lock.read_bytes())
    if manifest["schema_version"] != 1:
        raise ValueError("Unsupported condition bundle version")
    hashes = manifest["files_sha256"]
    for name, digest in hashes.items():
        if sha(local(bundle, name)) != digest:
            raise ValueError(f"Frozen input changed: {name}")
    plan = json.loads(local(bundle, "plan.json").read_text(encoding="utf-8-sig"))
    return manifest, plan, fingerprint


def execute(bundle, output, spectre, selected=None, timeout=120):
    from bench_replay import launch_spectre, sha

    bundle, output = bundle.resolve(), output.resolve()
    manifest, plan, fingerprint = checked_bundle(bundle)
    hashes = manifest["files_sha256"]
    generated_files = plan.get("generated_files", [])
    selections = set(selected or manifest["cases"])
    if selections - manifest["cases"].keys():
        raise ValueError("Unknown selected case")
    executable = shutil.which(spectre)
    if not executable:
        raise ValueError("Spectre executable not found")
    binary_hash = sha(Path(executable).resolve())
    output.mkdir(parents=True)
    summary = {"name": plan.get("name", "Spectre test conditions"), "bundle_sha256": fingerprint,
               "spectre_sha256": binary_hash, "started_utc": datetime.now(timezone.utc).isoformat(),
               "cases": {name: {"status": "not_run"} for name in manifest["cases"]}}
    save_json(output / "run.json", summary)
    for name, settings in manifest["cases"].items():
        if name not in selections:
            continue
        attempt = local(output, name)
        attempt.mkdir()
        inputs = attempt / "inputs"
        deck = local(inputs, manifest["netlist"])
        dependencies = {}
        entry = {**settings, "status": "execution_failed", "execution_status": "failed",
                 "extraction_status": "not_run", "measurements": {}}
        try:
            for path, expected in hashes.items():
                if path.startswith("inputs/"):
                    copied = local(attempt, path)
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(local(bundle, path), copied)
                    if sha(copied) != expected:
                        raise ValueError(f"Input changed during staging: {path}")
                    dependencies[copied] = expected
            rendered = f"cases/{name}.scs"
            shutil.copyfile(local(bundle, rendered), deck)
            if sha(deck) != hashes[rendered]:
                raise ValueError("Frozen rendered netlist changed during staging")
            dependencies[deck] = hashes[rendered]
            argv, log = launch_spectre(executable, attempt, dependencies, deck=deck, timeout=timeout)
            entry.update(status="extraction_failed", execution_status="success", extraction_status="failed",
                         netlist_sha256=hashes[rendered], argv=argv)
            version = re.search(r"(?m)^Version\s+([^\r\n]+)", log)
            if version:
                entry["spectre_version"] = version[1]
            raw = attempt / "psf"
            for result in plan.get("native_results", []):
                if not local(raw, result).is_file():
                    raise ValueError(f"Missing native result: {result}")
            for metric, spec in plan.get("measurements", {}).items():
                entry["measurements"][metric] = measure(local(raw, spec["result"]), spec)
            if generated_files:
                entry["generated_sha256"] = {name: sha(local(deck.parent, name)) for name in generated_files}
            entry.update(status="complete", extraction_status="success")
        except Exception as error:
            entry["error"] = str(error)
        entry["raw_sha256"] = tree_hashes(attempt / "psf", sha)
        for name_with_log in ("spectre.log", "console.log"):
            if (attempt / name_with_log).is_file():
                entry.setdefault("log_sha256", {})[name_with_log] = sha(attempt / name_with_log)
        summary["cases"][name] = entry
        save_json(output / "run.json", summary)
    if sha(bundle / "bundle.json") != fingerprint:
        raise ValueError("Condition bundle changed during execution")
    summary["completed_utc"] = datetime.now(timezone.utc).isoformat()
    summary["complete_cases"] = sum(item["status"] == "complete" for item in summary["cases"].values())
    summary["expected_cases"] = len(summary["cases"])
    summary["checks_pass"] = sum(metric["status"] == "pass" for item in summary["cases"].values()
                                 for metric in item.get("measurements", {}).values())
    summary["checks_unmet"] = sum(metric["status"] in ("missing", "fail") for item in summary["cases"].values()
                                  for metric in item.get("measurements", {}).values())
    case_report(output, summary)
    save_json(output / "run.json", summary)
    return summary

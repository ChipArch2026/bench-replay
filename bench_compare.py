"""Verify the evidence of two Spectre runs and compare declared results."""
import csv
import hashlib
from html import escape
import json
import math
from pathlib import Path

from bench_cases import checked_bundle, local, measure, native_series
from bench_io import save_json
from bench_measure import number


def check_file(root, name, expected, sha):
    path = local(root, name)
    if not path.is_file():
        raise ValueError(f"Missing evidence file: {name}")
    if sha(path) != expected:
        raise ValueError(f"Evidence hash mismatch: {name}")


def verify_attempt(run, case, entry, manifest, plan, sha):
    attempt = local(run, case)
    inputs, raw = attempt / "inputs", attempt / "psf"
    files = manifest["files_sha256"]
    deck_name = manifest["netlist"]
    deck_hash = files[f"cases/{case}.scs"]
    if entry.get("netlist_sha256") != deck_hash:
        raise ValueError("Recorded netlist does not match the frozen case")
    for field, expected in manifest["cases"][case].items():
        if entry.get(field) != expected:
            raise ValueError(f"Recorded {field} differ from the frozen case")
    for name, expected in files.items():
        if name.startswith("inputs/"):
            check_file(attempt, name, deck_hash if name == f"inputs/{deck_name}" else expected, sha)
    raw_files = entry["raw_sha256"]
    required = set(plan.get("native_results", ()))
    required.update(rule["result"] for rule in plan.get("measurements", {}).values())
    if required - raw_files.keys():
        raise ValueError("Missing native result receipts: " + ", ".join(sorted(required - raw_files.keys())))
    for name, digest in raw_files.items():
        check_file(raw, name, digest, sha)
    logs = entry.get("log_sha256", {})
    for name in ("spectre.log", "console.log"):
        check_file(attempt, name, logs.get(name), sha)
    generated = entry.get("generated_sha256", {})
    generated_names = set(plan.get("generated_files", ()))
    if generated.keys() != generated_names:
        raise ValueError("Generated file receipts differ from the frozen plan")
    for name, digest in generated.items():
        check_file(local(inputs, deck_name).parent, name, digest, sha)
    rules = plan.get("measurements", {})
    observations = entry.get("measurements", {})
    if observations.keys() != rules.keys():
        raise ValueError("Recorded measurements differ from the frozen plan")
    for label, rule in rules.items():
        extracted = measure(local(raw, rule["result"]), rule)
        observed = observations[label]
        for field in ("unit", "status", "points", "limits"):
            if observed.get(field) != extracted[field]:
                raise ValueError(f"Recorded measurement {label} differs in {field}")
        left, right = observed["value"], extracted["value"]
        if not equal_number(left, right, 0, 1e-12):
            raise ValueError(f"Recorded measurement {label} does not match the native result")
    return attempt


def equal_number(left, right, absolute, relative):
    if left is None or right is None:
        return left is right
    left, right = number(left, "recorded value"), number(right, "reproduced value")
    return math.isclose(left, right, abs_tol=absolute, rel_tol=relative)


def item(kind, name, equal, detail="", **data):
    return {"kind": kind, "item": name, "status": "matched" if equal else "different", "detail": detail, **data}


def compare_series(baseline, reproduced, rule, absolute, relative):
    axes, values = native_series(baseline, rule["axis"], rule["signal"])
    replay_axes, replay_values = native_series(reproduced, rule["axis"], rule["signal"])
    name = f'{rule["result"]} / {rule["signal"]}'
    if len(axes) != len(replay_axes):
        return item("trace", name, False, "Sample counts differ", reference_points=len(axes),
                    reproduced_points=len(replay_axes))
    for index, (x, y) in enumerate(zip(axes, replay_axes), 1):
        if x != y:
            return item("trace", name, False, f'The {rule["axis"]} axis differs at sample {index}',
                        sample=index, reference_axis=x, reproduced_axis=y, points=len(axes))
    peak, peak_axis, failures = 0.0, axes[0], 0
    for axis, left, right in zip(axes, values, replay_values):
        if not all(math.isfinite(v) for v in (left.real, left.imag, right.real, right.imag)):
            raise ValueError(f"Native trace contains nonfinite values: {name}")
        delta = abs(right - left)
        if not math.isfinite(delta):
            raise ValueError(f"Trace difference exceeds the numeric range: {name}")
        if delta > peak:
            peak, peak_axis = delta, axis
        failures += delta > max(absolute, relative * max(abs(left), abs(right)))
    return item("trace", name, not failures, points=len(axes), axis=rule["axis"], axis_at_peak=peak_axis,
                max_absolute_difference=peak, out_of_tolerance=failures)


def value_section_hash(path, sha):
    """Hash the PSF ASCII VALUE block without simulator timestamps."""
    with path.open("rb") as stream:
        if stream.readline().strip() != b"HEADER":
            return sha(path)
        digest = hashlib.sha256()
        started = False
        for line in stream:
            row = line.strip()
            if row == b"VALUE":
                started = True
            elif started:
                if row == b"END":
                    return digest.hexdigest()
                digest.update(row + b"\n")
    raise ValueError(f"PSF ASCII has no complete VALUE block: {path.name}")


def compare_attempts(baseline, reproduced, left, right, plan, absolute, relative, sha):
    results = [item("environment", "Spectre version", left.get("spectre_version") == right.get("spectre_version"),
                    reference=left.get("spectre_version"), reproduced=right.get("spectre_version"))]
    traces = set()
    for label, rule in plan.get("measurements", {}).items():
        proposed, observed = left["measurements"][label], right["measurements"][label]
        results.append(item("measurement", label,
                            proposed["status"] == observed["status"] and
                            equal_number(proposed["value"], observed["value"], absolute, relative),
                            reference=proposed["value"], reproduced=observed["value"], unit=proposed["unit"],
                            reference_limit_status=proposed["status"], reproduced_limit_status=observed["status"]))
        identity = (rule["result"], rule["axis"], rule["signal"])
        if identity not in traces:
            traces.add(identity)
            results.append(compare_series(local(baseline / "psf", rule["result"]),
                                          local(reproduced / "psf", rule["result"]), rule, absolute, relative))
    for name in plan.get("native_results", ()):
        first = value_section_hash(local(baseline / "psf", name), sha)
        second = value_section_hash(local(reproduced / "psf", name), sha)
        results.append(item("native_result", name, first == second, reference_sha256=first,
                            reproduced_sha256=second))
    for name, first in left.get("generated_sha256", {}).items():
        second = right["generated_sha256"][name]
        results.append(item("generated_file", name, first == second, reference_sha256=first, reproduced_sha256=second))
    return results


def write_reports(output, summary):
    labels = {"matched": "一致", "different": "有差异", "invalid": "证据无效", "incomplete": "工况未完成"}
    columns = ("case", "kind", "item", "status", "reference", "reproduced", "unit", "detail")
    rows = []
    for case, result in summary["cases"].items():
        records = result.get("comparisons") or [result]
        for record in records:
            detail = record.get("detail", "")
            if record["kind"] == "trace" and "max_absolute_difference" in record:
                detail = (f'{record["points"]} 点 · 最大差 {record["max_absolute_difference"]:.8g} · '
                          f'{record["axis"]}={record["axis_at_peak"]:.8g} · 超差 {record["out_of_tolerance"]} 点')
            rows.append((case, record["kind"], record["item"], record["status"], record.get("reference"),
                         record.get("reproduced"), record.get("unit"), detail))
    with (output / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)
    headings = ("工况", "类型", "检查项", "结论", "基准值", "复跑值", "单位", "详情")
    headings_html = "".join(f"<th scope=col>{title}</th>" for title in headings)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(labels.get(value, value)))}</td>" if value is not None
                                   else "<td>—</td>" for value in row) + "</tr>" for row in rows)
    conclusion = labels[summary["status"]]
    (output / "report.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>工况复跑验收</title>'
        '<style>body{font:16px "Microsoft YaHei",sans-serif;background:#f1f7f4;color:#18342a;'
        'max-width:1250px;margin:32px auto;padding:0 16px}main{overflow-x:auto}'
        'table{border-collapse:collapse;background:white;width:100%}td,th{border-bottom:1px solid #c7ded5;'
        'text-align:left;padding:.6em;overflow-wrap:anywhere}</style>'
        f'<h1>工况复跑验收</h1><p>{escape(summary["name"])} · {conclusion}</p>'
        f'<p>一致工况 {summary["matched_cases"]}/{len(summary["cases"])} · '
        f'绝对容差 {summary["absolute_tolerance"]:g} · 相对容差 {summary["relative_tolerance"]:g}</p>'
        f'<main><table><thead><tr>{headings_html}</tr></thead><tbody>{body}</tbody></table></main></html>',
        encoding="utf-8")


def compare(bundle, baseline, reproduced, output, absolute=0, relative=0):
    from bench_replay import sha

    if number(absolute, "absolute tolerance") < 0 or not 0 <= number(relative, "relative tolerance") <= 1:
        raise ValueError("Set nonnegative absolute tolerance and relative tolerance in [0, 1]")
    manifest, plan, fingerprint = checked_bundle(bundle)
    runs = (baseline, reproduced)
    receipts = [json.loads((run / "run.json").read_bytes()) for run in runs]
    if any(receipt.get("bundle_sha256") != fingerprint for receipt in receipts):
        raise ValueError("Both run receipts must refer to this frozen bundle")
    expected = manifest["cases"]
    if any(receipt["cases"].keys() - expected.keys() for receipt in receipts):
        raise ValueError("A run receipt declares an unknown case")
    summary = {"name": plan.get("name", "Spectre test conditions"), "bundle_sha256": fingerprint,
               "run_sha256": [sha(run / "run.json") for run in runs], "cases": {},
               "absolute_tolerance": absolute, "relative_tolerance": relative}
    engines = [receipt.get("spectre_sha256") for receipt in receipts]
    for case in expected:
        left, right = [receipt["cases"].get(case, {}) for receipt in receipts]
        if any(entry.get("status") != "complete" for entry in (left, right)):
            summary["cases"][case] = {"kind": "case", "item": case, "status": "incomplete",
                                      "reference": left.get("status", "missing"),
                                      "reproduced": right.get("status", "missing")}
            continue
        try:
            paths = []
            for label, run, entry in zip(("baseline", "reproduced"), runs, (left, right)):
                try:
                    if entry.get("execution_status") != "success" or entry.get("extraction_status") != "success":
                        raise ValueError("Execution and extraction must both be successful")
                    paths.append(verify_attempt(run, case, entry, manifest, plan, sha))
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise ValueError(f"{label}: {error}") from error
            result = compare_attempts(*paths, left, right, plan, absolute, relative, sha)
            result.append(item("environment", "Spectre SHA-256", all(engines) and engines[0] == engines[1],
                               reference=engines[0], reproduced=engines[1]))
            summary["cases"][case] = {"status": "different" if any(r["status"] == "different" for r in result)
                                     else "matched", "comparisons": result}
        except (OSError, ValueError, KeyError, TypeError) as error:
            summary["cases"][case] = {"kind": "evidence", "item": case, "status": "invalid", "detail": str(error)}
    statuses = [entry["status"] for entry in summary["cases"].values()]
    summary["matched_cases"] = statuses.count("matched")
    summary["status"] = next((status for status in ("invalid", "incomplete", "different") if status in statuses),
                             "matched")
    output.mkdir(parents=True)
    write_reports(output, summary)
    save_json(output / "comparison.json", summary)
    return summary

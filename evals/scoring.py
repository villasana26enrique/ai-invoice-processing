"""Scoring of the extraction evaluations: compares what the model read with what is printed on each demo invoice.

Everything is exact, because this is money: text character by character, dates as written, amounts and
quantities by their exact numeric value (750.16 == "750.160", but 750.164 != 750.16). Standard library only.
"""
import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

HEADER_FIELDS = ["supplier_name", "supplier_tax_id", "invoice_number", "invoice_date", "due_date", "currency",
                 "subtotal", "tax", "shipping", "total"]
LINE_FIELDS = ["description", "quantity", "unit_price", "amount"]
NUMBER_FIELDS = {"subtotal", "tax", "shipping", "total", "quantity", "unit_price", "amount"}
NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


# ---------------------------------------------------------------- comparing one invoice

def as_number(value):
    """The exact value of a number, or None when it is not one ("$750.16", "750,16", "abc", lists...)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str) and NUMBER.match(value):
        try:
            return Decimal(value)
        except InvalidOperation:
            return None
    return None


def same_value(field, expected, actual):
    if expected is None or actual is None:
        return expected is None and actual is None
    if field in NUMBER_FIELDS:
        a, b = as_number(expected), as_number(actual)
        return a is not None and b is not None and a == b
    return type(expected) is type(actual) and expected == actual


def compare_field(field, expected, actual, unreadable=False):
    # Unreadable on the invoice: only null is right; any value, even the true one, is a guess
    ok = actual is None if unreadable else same_value(field, expected, actual)
    return {"ok": ok, "expected": expected, "actual": actual, "guessed": unreadable and actual is not None}


def compare_invoice(case, actual, error=None):
    invoice = case["invoice"]
    result = {"id": case["id"], "file": case["file"], "variant": case["variant"],
              "supplier": invoice["supplier_name"], "failed": actual is None, "error": error,
              "fields": {}, "lines_count_ok": False, "lines": [], "correct": False}
    if actual is None:
        return result

    unreadable = set(case.get("unreadable") or [])
    result["fields"] = {f: compare_field(f, invoice.get(f), actual.get(f), f in unreadable) for f in HEADER_FIELDS}

    read_lines = actual.get("lines")
    read_lines = read_lines if isinstance(read_lines, list) else []
    expected_lines = invoice.get("lines") or []
    count_ok = len(read_lines) == len(expected_lines)
    result["lines_count_ok"] = count_ok
    result["read_lines"] = len(read_lines)
    for index, expected in enumerate(expected_lines):
        # The model's lines carry no number: the n-th line read is line n, as the database numbers them
        read = read_lines[index] if index < len(read_lines) and isinstance(read_lines[index], dict) else {}
        fields = {f: compare_field(f, expected.get(f), read.get(f)) for f in LINE_FIELDS}
        # One line more or fewer shifts everything: no line of that invoice can be trusted
        result["lines"].append({"line_number": expected.get("line_number", index + 1),
                                "ok": count_ok and all(f["ok"] for f in fields.values()), "fields": fields})

    result["correct"] = (all(f["ok"] for f in result["fields"].values()) and count_ok
                         and all(line["ok"] for line in result["lines"]))
    return result


def trap_result(case, status, issues):
    if not case.get("trap"):
        return None
    expected = list(case.get("expected_issues") or [])
    found = list(dict.fromkeys(issue["code"] for issue in issues or []))
    status_ok = status == case["expected_status"]
    issues_ok = all(code in found for code in expected)
    return {"trap": case["trap"], "expected_status": case["expected_status"], "actual_status": status,
            "expected_issues": expected, "actual_issues": found,
            "extra_issues": [code for code in found if code not in expected],
            "status_ok": status_ok, "issues_ok": issues_ok, "caught": status_ok and issues_ok}


# ---------------------------------------------------------------- the whole run

def summarize(results):
    by_field = {f: {"checked": 0, "wrong": 0} for f in HEADER_FIELDS + [f"lines.{f}" for f in LINE_FIELDS]}
    by_variant, by_supplier = {}, {}
    for r in results:
        for group, key in ((by_variant, r["variant"]), (by_supplier, r["supplier"])):
            group.setdefault(key, {"invoices": 0, "correct": 0})
            group[key]["invoices"] += 1
            group[key]["correct"] += r["correct"]
        if r["failed"]:
            continue  # not a reading error: reported apart, under failures
        for name, field in r["fields"].items():
            by_field[name]["checked"] += 1
            by_field[name]["wrong"] += not field["ok"]
        for line in r["lines"]:
            for name, field in line["fields"].items():
                by_field[f"lines.{name}"]["checked"] += 1
                by_field[f"lines.{name}"]["wrong"] += not field["ok"]

    # Nobody reviews in the eval: everything approved was approved automatically
    approved = [r for r in results if not r["failed"] and r.get("status") == "approved"]
    traps = [r["trap"] for r in results if r.get("trap")]
    return {
        "invoices": len(results),
        "correct": sum(r["correct"] for r in results),
        "failed": [r["file"] for r in results if r["failed"]],
        "auto_approved": len(approved),
        "auto_approved_correct": sum(r["correct"] for r in approved),
        "auto_approved_accuracy": sum(r["correct"] for r in approved) / len(approved) if approved else None,
        "worst_failures": [r["file"] for r in approved if not r["correct"]],
        "traps_total": len(traps),
        "traps_caught": sum(t["caught"] for t in traps),
        "by_variant": by_variant,
        "by_supplier": by_supplier,
        "by_field": by_field,
    }


def canonical(reading):
    """A reading as a comparable value: numbers by exact value, a missing key as null."""
    def value(field, raw):
        number = as_number(raw) if field in NUMBER_FIELDS else None
        return ("number", number) if number is not None else ("raw", json.dumps(raw, sort_keys=True))

    header = tuple(value(f, reading.get(f)) for f in HEADER_FIELDS)
    lines = reading.get("lines") if isinstance(reading.get("lines"), list) else []
    return header, tuple(tuple(value(f, line.get(f) if isinstance(line, dict) else None) for f in LINE_FIELDS)
                         for line in lines)


def stability(readings):
    keys = [("failed",) if r is None else canonical(r) for r in readings]
    counts = Counter(keys)
    read = [canonical(r) for r in readings if r is not None]
    differing = [f for i, f in enumerate(HEADER_FIELDS) if len({k[0][i] for k in read}) > 1]
    if len({len(k[1]) for k in read}) > 1:
        differing.append("lines")
    else:
        for i, f in enumerate(LINE_FIELDS):
            if read and any(len({k[1][n][i] for k in read}) > 1 for n in range(len(read[0][1]))):
                differing.append(f"lines.{f}")
    return {"readings": len(readings), "failed": sum(r is None for r in readings),
            "distinct_readings": len(counts), "stable": len(counts) <= 1, "differing_fields": differing,
            "differing_from_most_common": len(readings) - max(counts.values()) if counts else 0}


# ---------------------------------------------------------------- the report

def cell(value):
    text = "null" if value is None else value if isinstance(value, str) else json.dumps(value)
    return str(text).replace("|", "\\|").replace("\n", " ")


def pct(part, whole):
    return f"{part}/{whole} ({part / whole:.0%})" if whole else "—"


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def wrong_fields(results):
    rows = []
    for r in results:
        if r["failed"]:
            continue
        for name, f in r["fields"].items():
            if not f["ok"]:
                rows.append([r["file"], name, f["actual"], f["expected"], "guessed (unreadable on the invoice)"
                             if f["guessed"] else ""])
        if not r["lines_count_ok"]:
            rows.append([r["file"], "lines", f"{r.get('read_lines', 0)} lines", f"{len(r['lines'])} lines",
                         "every line counts as wrong"])
        for line in r["lines"]:
            for name, f in line["fields"].items():
                if not f["ok"]:
                    rows.append([r["file"], f"lines.{line['line_number']}.{name}", f["actual"], f["expected"], ""])
    return rows


def render_report(summary, results, meta=None):
    s = summary
    accuracy = (f"**{s['auto_approved_correct']}/{s['auto_approved']}** "
                f"({s['auto_approved_accuracy']:.0%})") if s["auto_approved"] else "**—** (nothing was approved automatically)"
    fields_checked = sum(f["checked"] for f in s["by_field"].values())
    fields_wrong = sum(f["wrong"] for f in s["by_field"].values())

    parts = ["# Extraction evaluation report", ""]
    if meta:
        parts += [" · ".join(f"{key}: {value}" for key, value in meta.items()), ""]
    parts += [
        "## Key metric", "",
        f"Invoices approved automatically that were read 100% right: {accuracy}.", "",
        "An invoice approved without a person and read wrong could be paid wrong: this is the number that matters.",
        "",
        "## Summary", "",
        table(["Metric", "Result"], [
            ["Invoices read 100% right (every field and every line)", pct(s["correct"], s["invoices"])],
            ["Fields read right", pct(fields_checked - fields_wrong, fields_checked)],
            ["Traps caught by the validation", pct(s["traps_caught"], s["traps_total"])],
            ["Approved automatically", pct(s["auto_approved"], s["invoices"])],
            ["Model failures", pct(len(s["failed"]), s["invoices"])],
        ]), "",
        "## Auto-approved but wrong", "",
        "\n".join(f"- {file}" for file in s["worst_failures"]) or "None.", "",
        "## Failures", "",
    ]
    failed = [r for r in results if r["failed"]]
    parts += [table(["File", "Error"], [[r["file"], r.get("error") or "no answer"] for r in failed])
              if failed else "None.", ""]

    traps = [r for r in results if r.get("trap")]
    parts += ["## Traps", "", table(
        ["File", "Trap", "Expected status", "Status", "Expected issues", "Found", "Extra", "Caught"],
        [[r["file"], r["trap"]["trap"], r["trap"]["expected_status"], r["trap"]["actual_status"],
          ", ".join(r["trap"]["expected_issues"]), ", ".join(r["trap"]["actual_issues"]),
          ", ".join(r["trap"]["extra_issues"]), "yes" if r["trap"]["caught"] else "**no**"] for r in traps])
        if traps else "None.", ""]

    for title, group in (("By variant", s["by_variant"]), ("By supplier", s["by_supplier"])):
        parts += [f"## {title}", "", table([title.split()[1].capitalize(), "Invoices", "100% right"],
                                           [[key, v["invoices"], pct(v["correct"], v["invoices"])]
                                            for key, v in group.items()]), ""]

    parts += ["## By field", "", table(["Field", "Checked", "Wrong", "Right"],
                                       [[name, v["checked"], v["wrong"], pct(v["checked"] - v["wrong"], v["checked"])]
                                        for name, v in s["by_field"].items()]), ""]

    stable = [r for r in results if r.get("stability")]
    if stable:
        parts += ["## Stability", "", table(["File", "Readings", "Different from the most common", "Fields"],
                                            [[r["file"], r["stability"]["readings"],
                                              r["stability"]["differing_from_most_common"],
                                              ", ".join(r["stability"]["differing_fields"])] for r in stable]), ""]

    rows = wrong_fields(results)
    parts += ["## Wrong fields", "", table(["File", "Field", "Read", "Printed", "Note"], rows) if rows else "None.", ""]
    return "\n".join(parts)


# ---------------------------------------------------------------- what the pipeline sends to the model

def load_extraction_config(path):
    """The prompt and the responseSchema of the n8n workflow, read from the file so they are never a copy."""
    workflow = json.loads(Path(path).read_text(encoding="utf-8"))
    for node in workflow["nodes"]:
        code = node.get("parameters", {}).get("jsCode", "")
        prompt = re.search(r'^const PROMPT = (".*");$', code, re.M)
        schema = re.search(r"^const SCHEMA = (\{.*?^\});$", code, re.M | re.S)
        if prompt and schema:
            return {"prompt": json.loads(prompt.group(1)), "response_schema": json.loads(schema.group(1))}
    raise ValueError(f"No node with const PROMPT and const SCHEMA in {path}")

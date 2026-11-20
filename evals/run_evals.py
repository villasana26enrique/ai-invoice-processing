"""Evaluates how well the model reads the demo invoices, and what the database decides with what it read.

For every invoice of demo/build/ground-truth.json it:
  1. sends the file to Gemini exactly as the pipeline does: the prompt, the responseSchema and the models are read
     from n8n/workflows/extract-process-invoice.json (the fallback model is used when the first one errors);
  2. runs the real database functions (register_document, record_extraction) as invoice_app, in one transaction
     that is rolled back: the eval leaves nothing behind. Existing documents are set aside inside that
     transaction only, so an earlier run is not taken for a duplicate;
  3. compares what was read with what is printed (evals/scoring.py: everything exact) and writes
     evals/report.md and evals/results.json.

The eval measures the workflow FILE: after editing the prompt in n8n, run ./scripts/export-workflows.sh first.

Usage (the stack must be running and the demo invoices built):
    python evals/run_evals.py [--only 01,23] [--repeat 3] [--pause 4]

Needs GEMINI_API_KEY in .env. Standard library only.
"""
import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from evals import scoring  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"
WORKFLOW = ROOT / "n8n" / "workflows" / "extract-process-invoice.json"
BUILD = ROOT / "demo" / "build"
PSQL = ["docker", "compose", "exec", "-T", "postgres", "sh", "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -tAq']


def load_env(path: Path) -> dict:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def load_models(path: Path) -> list[str]:
    """The primary and fallback models, from the URLs of the workflow's two Gemini requests."""
    workflow = json.loads(path.read_text(encoding="utf-8"))
    urls = {node["name"]: node["parameters"].get("url", "") for node in workflow["nodes"]}
    order = ["Read with Gemini", "Read with the fallback model"]
    return [re.search(r"models/([^:]+):", urls[name]).group(1) for name in order]


# ---------------------------------------------------------------- the model

def post_json(url: str, body: dict, headers: dict, timeout: int = 180) -> dict:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def read_invoice(path: Path, mime_type: str, config: dict, models: list[str], api_key: str) -> dict:
    """One reading, as the pipeline does it. Returns {output | error, model, duration_ms}."""
    body = {
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(path.read_bytes()).decode()}},
            {"text": config["prompt"]},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": config["response_schema"]},
    }
    started = time.monotonic()
    errors = []
    for model in models:
        # 429 (our pace against the free quota) and 503 (the service is overloaded) say nothing about how the model
        # reads: wait and ask again before falling back
        for attempt in range(3):
            try:
                response = post_json(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                     body, {"x-goog-api-key": api_key})
                break
            except urllib.error.HTTPError as error:
                if error.code in (429, 503) and attempt < 2:
                    time.sleep(30 * (attempt + 1))
                    continue
                errors.append(f"{model}: HTTP {error.code}")
                response = None
                break
            except (urllib.error.URLError, TimeoutError) as error:
                errors.append(f"{model}: {error}")
                response = None
                break
        if response is None:
            continue
        # Same parsing as the "Parse the answer" node: JSON text in the first candidate
        duration = int((time.monotonic() - started) * 1000)
        candidate = (response.get("candidates") or [{}])[0]
        text = "".join(part.get("text", "") for part in candidate.get("content", {}).get("parts", []))
        used = response.get("modelVersion", model)
        try:
            if not text:
                raise ValueError(f"Empty answer (finish reason: {candidate.get('finishReason', 'none')})")
            return {"output": json.loads(text), "model": used, "duration_ms": duration}
        except ValueError as error:
            return {"error": f"The model did not return valid JSON: {error}", "model": used, "duration_ms": duration}
    return {"error": "; ".join(errors), "model": models[-1], "duration_ms": int((time.monotonic() - started) * 1000)}


# ---------------------------------------------------------------- the database

def psql(sql: str) -> str:
    done = subprocess.run(PSQL, input=sql, capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
    if done.returncode != 0:
        raise RuntimeError(f"psql failed: {done.stderr.strip()}")
    return done.stdout


def quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def count_documents() -> int:
    return int(psql("SELECT count(*) FROM invoicing.documents;").strip())


def run_in_database(cases: list[dict], readings: dict, run_id: str) -> dict:
    """Registers and records every invoice, in order, inside one transaction that is rolled back."""
    sql = ["BEGIN;",
           # Only inside this transaction: an earlier run must not count as a duplicate of this one
           "DELETE FROM invoicing.documents;",
           "SET LOCAL ROLE invoice_app;"]
    for case in cases:
        reading = readings[case["id"]]
        sha = hashlib.sha256(f"eval {run_id} {case['file']}".encode()).hexdigest()
        register = (f"(invoicing.register_document('upload', {quote('eval-' + run_id + '-' + case['id'])}, "
                    f"{quote(case['file'])}, {quote(case['mime_type'])}, '{sha}', {quote('eval/' + case['file'])})"
                    "->>'document_id')::bigint")
        if "output" in reading:
            call = (f"invoicing.record_extraction({register}, {quote(reading['model'])}, "
                    f"{quote(json.dumps(reading['output']))}::jsonb, {reading['duration_ms']})")
        else:
            call = (f"invoicing.record_extraction_failure({register}, {quote(reading['model'])}, "
                    f"{quote(reading['error'])}, {reading['duration_ms']})")
        sql.append(f"SELECT {quote(case['id'])} || '\t' || {call}::text;")
    sql.append("ROLLBACK;")
    decisions = {}
    for line in psql("\n".join(sql)).splitlines():
        if "\t" in line:
            case_id, answer = line.split("\t", 1)
            decisions[case_id] = json.loads(answer)
    return decisions


# ---------------------------------------------------------------- the run

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--only", help="comma-separated invoice ids, e.g. 01,23")
    parser.add_argument("--repeat", type=int, default=1, help="readings per invoice, to measure stability")
    parser.add_argument("--pause", type=float, default=4.0, help="seconds between requests (free quota)")
    args = parser.parse_args()

    env = load_env(ROOT / ".env")
    if not env.get("GEMINI_API_KEY"):
        sys.exit("GEMINI_API_KEY is missing in .env")
    truth = json.loads((BUILD / "ground-truth.json").read_text(encoding="utf-8"))
    cases = sorted(truth["invoices"], key=lambda c: c["id"])
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    config = scoring.load_extraction_config(WORKFLOW)
    models = load_models(WORKFLOW)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    readings = {}
    for number, case in enumerate(cases, 1):
        readings[case["id"]] = []
        for _ in range(args.repeat):
            reading = read_invoice(BUILD / "invoices" / case["file"], case["mime_type"], config, models,
                                   env["GEMINI_API_KEY"])
            readings[case["id"]].append(reading)
            print(f"[{number}/{len(cases)}] {case['file']}: "
                  f"{'read' if 'output' in reading else 'FAILED ' + reading['error']} ({reading['duration_ms']} ms)",
                  flush=True)
            time.sleep(args.pause)

    before = count_documents()
    decisions = run_in_database(cases, {cid: r[0] for cid, r in readings.items()}, run_id)
    after = count_documents()
    if before != after:
        sys.exit(f"The eval changed the database: {before} documents before, {after} after")

    results = []
    for case in cases:
        first = readings[case["id"]][0]
        output = first.get("output") if isinstance(first.get("output"), dict) else None
        error = first.get("error") or (None if output is not None else "The model did not return a JSON object.")
        result = scoring.compare_invoice(case, output, error=error)
        decision = decisions.get(case["id"], {})
        result.update(status=decision.get("status"), issues=decision.get("issues") or [],
                      trap=scoring.trap_result(case, decision.get("status"), decision.get("issues") or []),
                      model=first["model"], duration_ms=first["duration_ms"], read=first.get("output"))
        if args.repeat > 1:
            result["stability"] = scoring.stability(
                [r["output"] if isinstance(r.get("output"), dict) else None for r in readings[case["id"]]])
        results.append(result)

    summary = scoring.summarize(results)
    durations = sorted(r["duration_ms"] for r in results)
    meta = {
        "Run": run_id,
        "Invoices": len(cases),
        "Readings per invoice": args.repeat,
        "Models asked": " → ".join(models),
        # The name asked for may be an alias: this is what really read the invoices
        "Answered by": ", ".join(f"{model} ({count})" for model, count in
                                 Counter(r["model"] for r in results).most_common()),
        "Prompt": hashlib.sha256(config["prompt"].encode()).hexdigest()[:12],
        "Median reading time": f"{durations[len(durations) // 2] / 1000:.1f} s",
        "Generated by": "`evals/run_evals.py`",
    }
    (EVALS / "results.json").write_text(json.dumps({"meta": meta, "summary": summary, "results": results},
                                                   indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (EVALS / "report.md").write_text(scoring.render_report(summary, results, meta), encoding="utf-8")

    accuracy = summary["auto_approved_accuracy"]
    print(f"\n100% right: {summary['correct']}/{summary['invoices']} · traps caught: "
          f"{summary['traps_caught']}/{summary['traps_total']} · auto-approved and right: "
          f"{summary['auto_approved_correct']}/{summary['auto_approved']}"
          f"{'' if accuracy is None else f' ({accuracy:.0%})'} · database untouched ({after} documents)")
    print("Report: evals/report.md")


if __name__ == "__main__":
    main()

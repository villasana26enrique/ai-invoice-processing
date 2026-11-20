"""Tests for the pure scoring logic of the extraction evaluations (evals/scoring.py).

Run from the repository root:  python -m unittest discover -s evals/tests -t .

Assumed return shapes (the implementation must follow them):

compare_invoice(case, actual, error=None) -> {
    "id", "file", "variant", "supplier",          # copied from the ground truth (supplier = printed supplier_name)
    "failed": bool,                               # True when actual is None
    "error": str | None,                          # the error keyword, kept as given
    "fields": {name: {"ok", "expected", "actual", "guessed"}},   # the 10 header fields
    "lines_count_ok": bool,
    "lines": [{"line_number", "ok", "fields": {description|quantity|unit_price|amount: {...same...}}}],
    "correct": bool,
}
The model's lines carry no line_number (see the responseSchema): the n-th line answered is line_number n.
Numbers compare by exact value, no rounding. A missing key is the same as null; "lines": null is zero lines.

A per-invoice result for summarize / render_report is compare_invoice(...) plus
    "status" (str | None), "issues" (list of {code, severity, field, message}), "trap" (trap_result(...) or None).

trap_result(case, status, issues) -> None when the case has no trap, else {
    "trap", "expected_status", "actual_status", "expected_issues", "actual_issues" (codes),
    "extra_issues" (codes found but not expected), "status_ok",
    "issues_ok" (every expected code present), "caught" (= status_ok and issues_ok)}

summarize(results) -> {
    "invoices", "correct", "failed" (files), "auto_approved", "auto_approved_correct",
    "auto_approved_accuracy" (0..1, None when nothing was auto-approved), "worst_failures" (files),
    "traps_total", "traps_caught",
    "by_variant" / "by_supplier": {key: {"invoices", "correct"}},
    "by_field": {field: {"checked", "wrong"}}   # header names and "lines.<field>"; failed invoices left out
}

stability(readings) -> {"readings", "failed", "distinct_readings", "stable", "differing_fields",
                        "differing_from_most_common"}   # a None reading is a reading of its own

render_report(summary, results) -> markdown with the sections "## Key metric", "## Auto-approved but wrong",
"## Failures", "## Traps", "## By variant", "## By supplier", "## By field", "## Wrong fields".

load_extraction_config(path) -> {"prompt": str, "response_schema": dict}
"""

import copy
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

try:
    import evals.scoring as scoring
    IMPORT_ERROR = None
except ModuleNotFoundError as error:  # only the missing module itself, not a broken import inside it
    if error.name not in ("evals.scoring",):
        raise
    scoring = None
    IMPORT_ERROR = error

REPO = Path(__file__).resolve().parents[2]
GROUND_TRUTH = REPO / "demo" / "build" / "ground-truth.json"
WORKFLOW = REPO / "n8n" / "workflows" / "extract-process-invoice.json"

HEADER_FIELDS = ["supplier_name", "supplier_tax_id", "invoice_number", "invoice_date", "due_date", "currency",
                 "subtotal", "tax", "shipping", "total"]
LINE_FIELDS = ["description", "quantity", "unit_price", "amount"]


# ---------------------------------------------------------------- fixtures

def make_case(case_id="T01", file=None, variant="pdf", supplier="TEST Dental Supply, Inc.", trap=None,
              expected_status="approved", expected_issues=None, unreadable=None, lines=None, **fields):
    invoice = {
        "supplier_name": supplier,
        "supplier_tax_id": "00-0000001",
        "invoice_number": f"TEST-{case_id}",
        "invoice_date": "2026-10-08",
        "due_date": "2026-11-07",
        "currency": "USD",
        "subtotal": 672.2,
        "tax": 55.46,
        "shipping": 22.5,
        "total": 750.16,
        "lines": lines if lines is not None else [
            {"line_number": 1, "description": "TEST nitrile gloves, medium (box of 200)", "quantity": 20.0,
             "unit_price": 18.4, "amount": 368.0},
            {"line_number": 2, "description": "TEST saliva ejectors (bag of 100)", "quantity": 2.0,
             "unit_price": 6.85, "amount": 13.7},
            {"line_number": 3, "description": "TEST floss samples", "quantity": 5.0,
             "unit_price": 58.1, "amount": 290.5},
        ],
    }
    invoice.update(fields)
    return {
        "id": case_id,
        "file": file or f"{case_id}-test-{variant}.pdf",
        "mime_type": "application/pdf",
        "variant": variant,
        "trap": trap,
        "expected_status": expected_status,
        "expected_issues": expected_issues or [],
        "unreadable": unreadable or [],
        "invoice": invoice,
    }


def perfect_answer(case):
    """What the model returns for a perfect reading: the schema has no line_number; unreadable fields are null."""
    invoice = copy.deepcopy(case["invoice"])
    invoice["lines"] = [{k: v for k, v in line.items() if k != "line_number"} for line in invoice["lines"]]
    for field in case["unreadable"]:
        invoice[field] = None
    return invoice


def issue(code, severity="error", field="total"):
    return {"code": code, "severity": severity, "field": field, "message": f"TEST {code}"}


def section(report, title):
    """Text of a markdown section, from its '## title' heading to the next '## ' heading."""
    match = re.search(r"^## " + re.escape(title) + r"[^\n]*\n(.*?)(?=^## |\Z)", report, re.M | re.S)
    if not match:
        raise AssertionError(f"Section '## {title}' not found in the report:\n{report}")
    return match.group(1)


class ScoringTestCase(unittest.TestCase):
    def setUp(self):
        if scoring is None:
            self.fail(f"evals/scoring.py does not exist yet ({IMPORT_ERROR})")

    def result(self, case, actual, status, issues=None):
        """A per-invoice result as the eval script builds it."""
        issues = issues or []
        r = scoring.compare_invoice(case, actual)
        r.update(status=status, issues=issues, trap=scoring.trap_result(case, status, issues))
        return r


# ---------------------------------------------------------------- R1: field comparison

class CompareFieldsTest(ScoringTestCase):
    def test_perfect_reading_is_correct(self):
        case = make_case()
        r = scoring.compare_invoice(case, perfect_answer(case))
        self.assertTrue(r["correct"])
        self.assertFalse(r["failed"])
        self.assertEqual(set(r["fields"]), set(HEADER_FIELDS))
        for name, f in r["fields"].items():
            self.assertTrue(f["ok"], name)
            self.assertFalse(f["guessed"], name)

    def test_result_carries_invoice_identity_and_breakdown_keys(self):
        case = make_case("T07", variant="photo", supplier="TEST ClearView Lab LLC")
        r = scoring.compare_invoice(case, perfect_answer(case))
        self.assertEqual((r["id"], r["file"], r["variant"], r["supplier"]),
                         ("T07", case["file"], "photo", "TEST ClearView Lab LLC"))

    def test_text_fields_are_exact_no_trim(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["supplier_name"] = case["invoice"]["supplier_name"] + " "
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["supplier_name"]["ok"])
        self.assertFalse(r["correct"])

    def test_text_fields_are_exact_no_case_folding(self):
        for field, value in [("supplier_name", "test dental supply, inc."), ("currency", "usd"),
                             ("invoice_number", "test-T01"), ("supplier_tax_id", "00 0000001")]:
            with self.subTest(field=field):
                case = make_case()
                actual = perfect_answer(case)
                actual[field] = value
                r = scoring.compare_invoice(case, actual)
                self.assertFalse(r["fields"][field]["ok"])
                self.assertEqual(r["fields"][field]["expected"], case["invoice"][field])
                self.assertEqual(r["fields"][field]["actual"], value)
                self.assertFalse(r["correct"])

    def test_dates_are_exact(self):
        for value in ["2026-10-8", "10/08/2026", "2026-10-09", "2026-10-08T00:00:00"]:
            with self.subTest(value=value):
                case = make_case()
                actual = perfect_answer(case)
                actual["invoice_date"] = value
                r = scoring.compare_invoice(case, actual)
                self.assertFalse(r["fields"]["invoice_date"]["ok"])

    def test_amounts_compared_as_numbers_not_text(self):
        for value in [750.16, 750.160, "750.16", "750.160"]:
            with self.subTest(value=value):
                case = make_case()
                actual = perfect_answer(case)
                actual["total"] = value
                r = scoring.compare_invoice(case, actual)
                self.assertTrue(r["fields"]["total"]["ok"])
                self.assertTrue(r["correct"])

    def test_integer_amount_equals_float_amount(self):
        case = make_case(shipping=0.0)
        actual = perfect_answer(case)
        actual["shipping"] = 0
        self.assertTrue(scoring.compare_invoice(case, actual)["fields"]["shipping"]["ok"])

    def test_amount_one_cent_off_is_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["total"] = 750.17
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["total"]["ok"])
        self.assertEqual(r["fields"]["total"]["expected"], 750.16)
        self.assertEqual(r["fields"]["total"]["actual"], 750.17)
        self.assertFalse(r["correct"])

    def test_number_vs_null_is_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["tax"] = None
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["tax"]["ok"])
        self.assertFalse(r["correct"])

    def test_null_expected_and_null_read_is_right(self):
        case = make_case(supplier_tax_id=None, due_date=None)
        r = scoring.compare_invoice(case, perfect_answer(case))
        self.assertTrue(r["fields"]["supplier_tax_id"]["ok"])
        self.assertTrue(r["fields"]["due_date"]["ok"])
        self.assertTrue(r["correct"])

    def test_value_where_nothing_is_printed_is_wrong(self):
        case = make_case(supplier_tax_id=None)
        actual = perfect_answer(case)
        actual["supplier_tax_id"] = "00-1234567"
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["supplier_tax_id"]["ok"])
        self.assertFalse(r["correct"])

    def test_quantities_compared_by_exact_value(self):
        case = make_case()
        for value, ok in [("20.000", True), (20, True), (20.001, False), (20.0004, False), ("20.0004", False)]:
            with self.subTest(value=value):
                actual = perfect_answer(case)
                actual["lines"][0]["quantity"] = value
                r = scoring.compare_invoice(case, actual)
                self.assertIs(r["lines"][0]["fields"]["quantity"]["ok"], ok)
                self.assertIs(r["correct"], ok)

    def test_amounts_are_not_rounded(self):
        for value in [750.164, "750.164", 750.1601, "750.155"]:
            with self.subTest(value=value):
                case = make_case()
                actual = perfect_answer(case)
                actual["total"] = value
                r = scoring.compare_invoice(case, actual)
                self.assertFalse(r["fields"]["total"]["ok"])
                self.assertFalse(r["correct"])

    def test_line_amount_is_not_rounded(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"][1]["amount"] = 13.704
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["lines"][1]["fields"]["amount"]["ok"])
        self.assertFalse(r["correct"])

    def test_garbage_amount_is_wrong_without_crashing(self):
        for value in ["abc", "", "$750.16", "750,16", [], {}]:
            with self.subTest(value=value):
                case = make_case()
                actual = perfect_answer(case)
                actual["total"] = value
                actual["lines"][0]["quantity"] = value
                r = scoring.compare_invoice(case, actual)
                self.assertFalse(r["fields"]["total"]["ok"])
                self.assertEqual(r["fields"]["total"]["actual"], value)
                self.assertFalse(r["lines"][0]["fields"]["quantity"]["ok"])
                self.assertFalse(r["correct"])

    def test_missing_key_counts_as_null(self):
        case = make_case(supplier_tax_id=None)
        actual = perfect_answer(case)
        del actual["supplier_tax_id"]
        r = scoring.compare_invoice(case, actual)
        self.assertTrue(r["fields"]["supplier_tax_id"]["ok"])
        self.assertIsNone(r["fields"]["supplier_tax_id"]["actual"])
        self.assertTrue(r["correct"])

    def test_missing_key_with_printed_value_is_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        del actual["total"]
        del actual["lines"][0]["amount"]
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["total"]["ok"])
        self.assertIsNone(r["fields"]["total"]["actual"])
        self.assertFalse(r["lines"][0]["fields"]["amount"]["ok"])
        self.assertFalse(r["correct"])

    def test_missing_unreadable_key_counts_as_null(self):
        case = make_case(unreadable=["invoice_date"])
        actual = perfect_answer(case)
        del actual["invoice_date"]
        r = scoring.compare_invoice(case, actual)
        self.assertTrue(r["fields"]["invoice_date"]["ok"])
        self.assertFalse(r["fields"]["invoice_date"]["guessed"])
        self.assertTrue(r["correct"])

    def test_result_is_json_serializable(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["total"] = "750.61"
        json.dumps(scoring.compare_invoice(case, actual))


# ---------------------------------------------------------------- R2 / R3: lines

class CompareLinesTest(ScoringTestCase):
    def test_lines_matched_by_position_as_line_number(self):
        case = make_case()
        r = scoring.compare_invoice(case, perfect_answer(case))
        self.assertTrue(r["lines_count_ok"])
        self.assertEqual([l["line_number"] for l in r["lines"]], [1, 2, 3])
        for line in r["lines"]:
            self.assertTrue(line["ok"])
            self.assertEqual(set(line["fields"]), set(LINE_FIELDS))

    def test_one_wrong_line_field_marks_that_line_and_invoice_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"][1]["amount"] = 13.07
        r = scoring.compare_invoice(case, actual)
        self.assertEqual([l["ok"] for l in r["lines"]], [True, False, True])
        self.assertFalse(r["lines"][1]["fields"]["amount"]["ok"])
        self.assertEqual(r["lines"][1]["fields"]["amount"]["expected"], 13.7)
        self.assertEqual(r["lines"][1]["fields"]["amount"]["actual"], 13.07)
        self.assertFalse(r["correct"])

    def test_line_description_is_exact(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"][0]["description"] = "TEST Nitrile gloves, medium (box of 200)"
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["lines"][0]["fields"]["description"]["ok"])
        self.assertFalse(r["lines"][0]["ok"])
        self.assertFalse(r["correct"])

    def test_lines_in_other_order_are_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"][0], actual["lines"][1] = actual["lines"][1], actual["lines"][0]
        r = scoring.compare_invoice(case, actual)
        self.assertEqual([l["ok"] for l in r["lines"]], [False, False, True])
        self.assertFalse(r["correct"])

    def test_missing_line_makes_every_line_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"] = actual["lines"][:2]
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["lines_count_ok"])
        self.assertTrue(r["lines"])
        self.assertTrue(all(l["ok"] is False for l in r["lines"]))
        self.assertFalse(r["correct"])

    def test_extra_line_makes_every_line_wrong(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"].append({"description": "TEST extra", "quantity": 1, "unit_price": 1, "amount": 1})
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["lines_count_ok"])
        self.assertTrue(all(l["ok"] is False for l in r["lines"]))
        self.assertFalse(r["correct"])

    def test_wrong_line_count_does_not_hide_header_results(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"] = actual["lines"][:1]
        r = scoring.compare_invoice(case, actual)
        self.assertTrue(r["fields"]["total"]["ok"])

    def test_header_right_but_one_line_wrong_is_not_correct(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"][2]["unit_price"] = None
        r = scoring.compare_invoice(case, actual)
        self.assertTrue(all(f["ok"] for f in r["fields"].values()))
        self.assertFalse(r["correct"])

    def test_null_lines_count_as_zero_lines(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["lines"] = None
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["failed"])
        self.assertFalse(r["lines_count_ok"])
        self.assertEqual(len(r["lines"]), 3)
        self.assertTrue(all(l["ok"] is False for l in r["lines"]))
        self.assertTrue(r["fields"]["total"]["ok"])
        self.assertFalse(r["correct"])

    def test_missing_lines_key_counts_as_zero_lines(self):
        case = make_case()
        actual = perfect_answer(case)
        del actual["lines"]
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["lines_count_ok"])
        self.assertFalse(r["correct"])


# ---------------------------------------------------------------- R4: unreadable fields

class UnreadableTest(ScoringTestCase):
    def test_unreadable_field_returned_null_is_right(self):
        case = make_case(unreadable=["invoice_date"])
        r = scoring.compare_invoice(case, perfect_answer(case))
        self.assertTrue(r["fields"]["invoice_date"]["ok"])
        self.assertFalse(r["fields"]["invoice_date"]["guessed"])
        self.assertTrue(r["correct"])

    def test_unreadable_field_with_true_value_is_guessed(self):
        case = make_case(unreadable=["invoice_date"])
        actual = perfect_answer(case)
        actual["invoice_date"] = case["invoice"]["invoice_date"]
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["invoice_date"]["ok"])
        self.assertTrue(r["fields"]["invoice_date"]["guessed"])
        self.assertFalse(r["correct"])

    def test_unreadable_field_with_other_value_is_guessed(self):
        case = make_case(unreadable=["invoice_date"])
        actual = perfect_answer(case)
        actual["invoice_date"] = "2026-10-01"
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["invoice_date"]["ok"])
        self.assertTrue(r["fields"]["invoice_date"]["guessed"])

    def test_wrong_readable_field_is_not_guessed(self):
        case = make_case()
        actual = perfect_answer(case)
        actual["invoice_date"] = "2026-10-01"
        r = scoring.compare_invoice(case, actual)
        self.assertFalse(r["fields"]["invoice_date"]["ok"])
        self.assertFalse(r["fields"]["invoice_date"]["guessed"])


# ---------------------------------------------------------------- R7: model failures

class ModelFailureTest(ScoringTestCase):
    def test_no_answer_is_failed_and_not_correct(self):
        r = scoring.compare_invoice(make_case(), None)
        self.assertTrue(r["failed"])
        self.assertFalse(r["correct"])
        self.assertEqual(r["id"], "T01")

    def test_summarize_counts_failure_and_keeps_evaluating(self):
        good, bad = make_case("T01"), make_case("T02")
        results = [self.result(good, perfect_answer(good), "approved"), self.result(bad, None, None)]
        s = scoring.summarize(results)
        self.assertEqual(s["invoices"], 2)
        self.assertEqual(s["correct"], 1)
        self.assertEqual(s["failed"], [bad["file"]])
        self.assertEqual(s["auto_approved"], 1)
        self.assertEqual(s["auto_approved_correct"], 1)

    def test_report_lists_failed_invoice(self):
        good, bad = make_case("T01"), make_case("T02", file="T02-TEST-broken.jpg", variant="photo")
        results = [self.result(good, perfect_answer(good), "approved"), self.result(bad, None, None)]
        report = scoring.render_report(scoring.summarize(results), results)
        self.assertIn("T02-TEST-broken.jpg", section(report, "Failures"))

    def test_error_message_is_kept(self):
        r = scoring.compare_invoice(make_case(), None, error="TEST The model did not return valid JSON")
        self.assertTrue(r["failed"])
        self.assertEqual(r["error"], "TEST The model did not return valid JSON")

    def test_no_error_by_default(self):
        case = make_case()
        self.assertIsNone(scoring.compare_invoice(case, perfect_answer(case))["error"])

    def test_report_shows_error_message_of_failed_invoice(self):
        good, bad = make_case("T01"), make_case("T02", file="T02-TEST-broken.jpg", variant="photo")
        failed = scoring.compare_invoice(bad, None, error="TEST HTTP 503 from the model")
        failed.update(status=None, issues=[], trap=None)
        results = [self.result(good, perfect_answer(good), "approved"), failed]
        rows = section(scoring.render_report(scoring.summarize(results), results), "Failures").splitlines()
        failed_rows = [r for r in rows if "T02-TEST-broken.jpg" in r]
        self.assertTrue(failed_rows, rows)
        self.assertIn("TEST HTTP 503 from the model", failed_rows[0])

    def test_failed_invoice_left_out_of_by_field(self):
        good, bad = make_case("T01"), make_case("T02")
        results = [self.result(good, perfect_answer(good), "approved"), self.result(bad, None, None)]
        s = scoring.summarize(results)
        self.assertEqual(s["by_field"]["total"], {"checked": 1, "wrong": 0})
        self.assertEqual(s["by_field"]["invoice_date"], {"checked": 1, "wrong": 0})
        self.assertEqual(s["by_field"]["lines.amount"]["wrong"], 0)
        self.assertEqual(s["failed"], [bad["file"]])

    def test_failed_invoice_still_counts_in_variant_and_supplier(self):
        good, bad = make_case("T01", variant="pdf"), make_case("T02", variant="photo")
        results = [self.result(good, perfect_answer(good), "approved"), self.result(bad, None, None)]
        s = scoring.summarize(results)
        self.assertEqual(s["by_variant"]["photo"], {"invoices": 1, "correct": 0})


# ---------------------------------------------------------------- R5: traps

class TrapTest(ScoringTestCase):
    def trap_case(self):
        return make_case("T04", trap="wrong_total", expected_status="needs_review",
                         expected_issues=["total_mismatch"])

    def test_no_trap_gives_none(self):
        self.assertIsNone(scoring.trap_result(make_case(), "approved", []))

    def test_trap_caught_with_status_and_codes(self):
        t = scoring.trap_result(self.trap_case(), "needs_review", [issue("total_mismatch")])
        self.assertTrue(t["caught"])
        self.assertTrue(t["status_ok"])
        self.assertTrue(t["issues_ok"])
        self.assertEqual(t["trap"], "wrong_total")
        self.assertEqual(t["actual_issues"], ["total_mismatch"])

    def test_trap_wrong_status_is_not_caught(self):
        t = scoring.trap_result(self.trap_case(), "approved", [issue("total_mismatch")])
        self.assertFalse(t["status_ok"])
        self.assertFalse(t["caught"])

    def test_trap_without_expected_code_is_not_caught(self):
        t = scoring.trap_result(self.trap_case(), "needs_review", [issue("subtotal_mismatch", field="subtotal")])
        self.assertTrue(t["status_ok"])
        self.assertFalse(t["issues_ok"])
        self.assertFalse(t["caught"])

    def test_trap_with_no_issues_is_not_caught(self):
        t = scoring.trap_result(self.trap_case(), "needs_review", [])
        self.assertFalse(t["caught"])

    def test_no_extra_issues_when_only_expected_codes(self):
        t = scoring.trap_result(self.trap_case(), "needs_review", [issue("total_mismatch")])
        self.assertEqual(t["extra_issues"], [])

    def test_extra_codes_do_not_undo_caught_but_are_listed(self):
        t = scoring.trap_result(self.trap_case(), "needs_review",
                                [issue("total_mismatch"), issue("unknown_supplier", "warning", "supplier_name")])
        self.assertTrue(t["issues_ok"])
        self.assertTrue(t["caught"])
        self.assertEqual(t["extra_issues"], ["unknown_supplier"])

    def test_unexpected_code_alone_is_listed_as_extra(self):
        t = scoring.trap_result(self.trap_case(), "needs_review", [issue("subtotal_mismatch", field="subtotal")])
        self.assertFalse(t["caught"])
        self.assertEqual(t["extra_issues"], ["subtotal_mismatch"])

    def test_every_expected_code_must_be_present(self):
        case = make_case("T08", trap="TEST two_codes", expected_status="needs_review",
                         expected_issues=["line_amount_mismatch", "subtotal_mismatch"])
        partial = scoring.trap_result(case, "needs_review", [issue("line_amount_mismatch", field="lines.1.amount")])
        self.assertFalse(partial["issues_ok"])
        self.assertFalse(partial["caught"])
        full = scoring.trap_result(case, "needs_review", [issue("subtotal_mismatch", field="subtotal"),
                                                          issue("line_amount_mismatch", field="lines.1.amount")])
        self.assertTrue(full["caught"])

    def test_same_code_twice_is_not_an_extra(self):
        case = make_case("T08", trap="line_math", expected_status="needs_review",
                         expected_issues=["line_amount_mismatch"])
        t = scoring.trap_result(case, "needs_review", [issue("line_amount_mismatch", field="lines.1.amount"),
                                                       issue("line_amount_mismatch", field="lines.3.amount")])
        self.assertTrue(t["caught"])
        self.assertEqual(t["extra_issues"], [])

    def test_report_shows_extra_issues_of_a_trap(self):
        case = self.trap_case()
        issues = [issue("total_mismatch"), issue("unknown_supplier", "warning", "supplier_name")]
        results = [self.result(case, perfect_answer(case), "needs_review", issues)]
        rows = section(scoring.render_report(scoring.summarize(results), results), "Traps").splitlines()
        trap_rows = [r for r in rows if "wrong_total" in r]
        self.assertTrue(trap_rows, rows)
        self.assertIn("unknown_supplier", trap_rows[0])

    def test_summarize_counts_traps(self):
        caught, missed, plain = self.trap_case(), make_case("T13", trap="old_date", expected_status="needs_review",
                                                            expected_issues=["old_date"]), make_case("T01")
        results = [self.result(caught, perfect_answer(caught), "needs_review", [issue("total_mismatch")]),
                   self.result(missed, perfect_answer(missed), "approved"),
                   self.result(plain, perfect_answer(plain), "approved")]
        s = scoring.summarize(results)
        self.assertEqual(s["traps_total"], 2)
        self.assertEqual(s["traps_caught"], 1)

    def test_report_shows_each_trap(self):
        case = self.trap_case()
        results = [self.result(case, perfect_answer(case), "needs_review", [issue("total_mismatch")])]
        report = scoring.render_report(scoring.summarize(results), results)
        self.assertIn("wrong_total", section(report, "Traps"))


# ---------------------------------------------------------------- R6: key metric

class KeyMetricTest(ScoringTestCase):
    def test_key_metric_counts_only_auto_approved(self):
        a, b, c = make_case("T01"), make_case("T02"), make_case("T03")
        wrong = perfect_answer(c)
        wrong["total"] = 750.61
        results = [self.result(a, perfect_answer(a), "approved"),
                   self.result(b, perfect_answer(b), "needs_review", [issue("unknown_supplier", "warning")]),
                   self.result(c, wrong, "needs_review", [issue("total_mismatch")])]
        s = scoring.summarize(results)
        self.assertEqual(s["auto_approved"], 1)
        self.assertEqual(s["auto_approved_correct"], 1)
        self.assertAlmostEqual(s["auto_approved_accuracy"], 1.0)
        self.assertEqual(s["worst_failures"], [])

    def test_auto_approved_but_wrong_is_worst_failure(self):
        cases = [make_case(f"T{i:02d}") for i in range(1, 11)]
        results = []
        for case in cases[:9]:
            results.append(self.result(case, perfect_answer(case), "approved"))
        wrong = perfect_answer(cases[9])
        wrong["lines"][0]["description"] = "TEST misread"
        results.append(self.result(cases[9], wrong, "approved"))
        s = scoring.summarize(results)
        self.assertEqual(s["auto_approved"], 10)
        self.assertEqual(s["auto_approved_correct"], 9)
        self.assertAlmostEqual(s["auto_approved_accuracy"], 0.9)
        self.assertEqual(s["worst_failures"], [cases[9]["file"]])

    def test_zero_auto_approved_has_no_accuracy(self):
        case = make_case()
        results = [self.result(case, perfect_answer(case), "needs_review", [issue("old_date", "warning")])]
        s = scoring.summarize(results)
        self.assertEqual(s["auto_approved"], 0)
        self.assertIsNone(s["auto_approved_accuracy"])

    def test_report_key_metric(self):
        cases = [make_case(f"T{i:02d}") for i in range(1, 11)]
        results = [self.result(c, perfect_answer(c), "approved") for c in cases[:9]]
        wrong = perfect_answer(cases[9])
        wrong["total"] = 750.61
        results.append(self.result(cases[9], wrong, "approved"))
        report = scoring.render_report(scoring.summarize(results), results)
        self.assertIn("9/10", section(report, "Key metric"))

    def test_report_key_metric_dash_when_zero_auto_approved(self):
        case = make_case()
        results = [self.result(case, perfect_answer(case), "needs_review", [issue("old_date", "warning")])]
        report = scoring.render_report(scoring.summarize(results), results)
        self.assertIn("—", section(report, "Key metric"))

    def test_report_names_worst_failures(self):
        good = make_case("T01", file="T01-TEST-good.pdf")
        bad = make_case("T02", file="T02-TEST-auto-approved-wrong.pdf")
        wrong = perfect_answer(bad)
        wrong["subtotal"] = 627.2
        results = [self.result(good, perfect_answer(good), "approved"), self.result(bad, wrong, "approved")]
        report = scoring.render_report(scoring.summarize(results), results)
        worst = section(report, "Auto-approved but wrong")
        self.assertIn("T02-TEST-auto-approved-wrong.pdf", worst)
        self.assertNotIn("T01-TEST-good.pdf", worst)


# ---------------------------------------------------------------- R8: breakdowns

class BreakdownTest(ScoringTestCase):
    def build(self):
        pdf_ok = make_case("T01", variant="pdf", supplier="TEST Summit Supply")
        photo_bad = make_case("T02", variant="photo", supplier="TEST Summit Supply")
        scan_ok = make_case("T03", variant="scan", supplier="TEST Lakeside Linen")
        wrong = perfect_answer(photo_bad)
        wrong["total"] = 750.61
        wrong["lines"][1]["amount"] = 13.07
        return [self.result(pdf_ok, perfect_answer(pdf_ok), "approved"),
                self.result(photo_bad, wrong, "needs_review", [issue("total_mismatch")]),
                self.result(scan_ok, perfect_answer(scan_ok), "approved")]

    def test_by_variant(self):
        s = scoring.summarize(self.build())
        self.assertEqual(s["by_variant"], {"pdf": {"invoices": 1, "correct": 1},
                                           "photo": {"invoices": 1, "correct": 0},
                                           "scan": {"invoices": 1, "correct": 1}})

    def test_by_supplier(self):
        s = scoring.summarize(self.build())
        self.assertEqual(s["by_supplier"], {"TEST Summit Supply": {"invoices": 2, "correct": 1},
                                            "TEST Lakeside Linen": {"invoices": 1, "correct": 1}})

    def test_by_field(self):
        s = scoring.summarize(self.build())
        self.assertEqual(s["by_field"]["total"], {"checked": 3, "wrong": 1})
        self.assertEqual(s["by_field"]["invoice_number"], {"checked": 3, "wrong": 0})
        self.assertEqual(s["by_field"]["lines.amount"]["wrong"], 1)
        self.assertEqual(s["by_field"]["lines.description"]["wrong"], 0)

    def test_report_breakdowns(self):
        results = self.build()
        report = scoring.render_report(scoring.summarize(results), results)
        by_variant = section(report, "By variant")
        for variant in ("pdf", "photo", "scan"):
            self.assertIn(variant, by_variant)
        by_supplier = section(report, "By supplier")
        self.assertIn("TEST Summit Supply", by_supplier)
        self.assertIn("TEST Lakeside Linen", by_supplier)
        by_field = section(report, "By field")
        self.assertIn("total", by_field)
        self.assertIn("lines.amount", by_field)


# ---------------------------------------------------------------- R9: wrong fields in the report

class WrongFieldsReportTest(ScoringTestCase):
    def test_each_wrong_field_shows_read_vs_printed(self):
        case = make_case("T05", file="T05-TEST-wrong.pdf")
        wrong = perfect_answer(case)
        wrong["total"] = 750.61
        wrong["lines"][1]["description"] = "TEST saliva ejectors (bag of 10)"
        results = [self.result(case, wrong, "needs_review", [issue("total_mismatch")])]
        rows = section(scoring.render_report(scoring.summarize(results), results), "Wrong fields").splitlines()

        total_rows = [r for r in rows if "T05-TEST-wrong.pdf" in r and "total" in r and "750.61" in r]
        self.assertTrue(total_rows, rows)
        self.assertIn("750.16", total_rows[0])

        line_rows = [r for r in rows if "T05-TEST-wrong.pdf" in r and "(bag of 10)" in r]
        self.assertTrue(line_rows, rows)
        self.assertIn("TEST saliva ejectors (bag of 100)", line_rows[0])

    def test_guessed_field_is_marked(self):
        case = make_case("T23", file="T23-TEST-stain.png", variant="scan", unreadable=["invoice_date"])
        guessed = perfect_answer(case)
        guessed["invoice_date"] = "2026-10-07"
        results = [self.result(case, guessed, "approved")]
        rows = section(scoring.render_report(scoring.summarize(results), results), "Wrong fields").splitlines()
        date_rows = [r for r in rows if "T23-TEST-stain.png" in r and "invoice_date" in r]
        self.assertTrue(date_rows, rows)
        self.assertIn("guessed", date_rows[0].lower())


# ---------------------------------------------------------------- R11: stability

class StabilityTest(ScoringTestCase):
    def test_same_reading_every_time_is_stable(self):
        answer = perfect_answer(make_case())
        s = scoring.stability([copy.deepcopy(answer) for _ in range(3)])
        self.assertEqual(s["readings"], 3)
        self.assertEqual(s["distinct_readings"], 1)
        self.assertTrue(s["stable"])
        self.assertEqual(s["differing_fields"], [])

    def test_numbers_compared_as_numbers(self):
        answer = perfect_answer(make_case())
        other = copy.deepcopy(answer)
        other["total"] = "750.160"
        s = scoring.stability([answer, other])
        self.assertTrue(s["stable"])
        self.assertEqual(s["distinct_readings"], 1)

    def test_different_readings_are_counted(self):
        answer = perfect_answer(make_case())
        second, third = copy.deepcopy(answer), copy.deepcopy(answer)
        second["total"] = 750.61
        third["total"] = 750.61
        s = scoring.stability([answer, second, third])
        self.assertFalse(s["stable"])
        self.assertEqual(s["distinct_readings"], 2)
        self.assertIn("total", s["differing_fields"])
        self.assertNotIn("invoice_number", s["differing_fields"])

    def test_failed_reading_is_counted_without_crashing(self):
        answer = perfect_answer(make_case())
        s = scoring.stability([answer, None, copy.deepcopy(answer)])
        self.assertEqual(s["readings"], 3)
        self.assertEqual(s["failed"], 1)

    def test_failed_reading_is_a_different_reading(self):
        answer = perfect_answer(make_case())
        s = scoring.stability([answer, None, copy.deepcopy(answer)])
        self.assertFalse(s["stable"])
        self.assertEqual(s["distinct_readings"], 2)
        self.assertEqual(s["differing_from_most_common"], 1)

    def test_differing_from_most_common(self):
        a = perfect_answer(make_case())
        b, c = copy.deepcopy(a), copy.deepcopy(a)
        b["total"] = 750.61
        c["invoice_number"] = "TEST-T0l"
        for readings, distinct, differing in [([a, a, a], 1, 0), ([a, a, a, b], 2, 1), ([a, b, b], 2, 1),
                                              ([a, a, b, c], 3, 2), ([a, a, None, None, None], 2, 2)]:
            with self.subTest(readings=len(readings), distinct=distinct):
                s = scoring.stability([copy.deepcopy(r) for r in readings])
                self.assertEqual(s["distinct_readings"], distinct)
                self.assertEqual(s["differing_from_most_common"], differing)

    def test_numbers_are_not_rounded(self):
        a = perfect_answer(make_case())
        b = copy.deepcopy(a)
        b["lines"][0]["quantity"] = 20.0004
        s = scoring.stability([a, b])
        self.assertFalse(s["stable"])
        self.assertEqual(s["differing_from_most_common"], 1)

    def test_missing_key_same_as_null(self):
        a = perfect_answer(make_case(supplier_tax_id=None))
        b = copy.deepcopy(a)
        del b["supplier_tax_id"]
        s = scoring.stability([a, b])
        self.assertTrue(s["stable"])
        self.assertEqual(s["differing_from_most_common"], 0)


# ---------------------------------------------------------------- real files

@unittest.skipUnless(GROUND_TRUTH.exists(), "demo/build/ground-truth.json not built")
class RealGroundTruthTest(ScoringTestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c["id"]: c for c in json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))["invoices"]}

    def test_invoice_23_date_is_unreadable(self):
        self.assertIn("invoice_date", self.cases["23"]["unreadable"])

    def test_perfect_reading_of_every_invoice_is_correct(self):
        for case_id, case in self.cases.items():
            with self.subTest(invoice=case_id):
                self.assertTrue(scoring.compare_invoice(case, perfect_answer(case))["correct"])

    def test_invoice_23_with_the_printed_date_is_guessed(self):
        case = self.cases["23"]
        actual = perfect_answer(case)
        actual["invoice_date"] = case["invoice"]["invoice_date"]
        r = scoring.compare_invoice(case, actual)
        self.assertTrue(r["fields"]["invoice_date"]["guessed"])
        self.assertFalse(r["correct"])


class ExtractionConfigTest(ScoringTestCase):
    def test_reads_prompt_and_schema_from_real_workflow(self):
        config = scoring.load_extraction_config(WORKFLOW)
        self.assertIsInstance(config["prompt"], str)
        self.assertTrue(config["prompt"].strip())
        self.assertIn("Extract exactly what is printed", config["prompt"])
        schema = config["response_schema"]
        self.assertEqual(schema["type"], "OBJECT")
        self.assertEqual(schema["required"], HEADER_FIELDS + ["lines"])
        self.assertEqual(set(schema["properties"]["lines"]["items"]["properties"]), set(LINE_FIELDS))

    # The contract is "what is printed": a missing shipping line is null, never an invented 0
    def test_prompt_says_shipping_is_null_without_a_shipping_line(self):
        prompt = scoring.load_extraction_config(WORKFLOW)["prompt"]
        self.assertIn("shipping is null when there is no shipping line", prompt)
        self.assertNotIn("shipping is 0 when there is no shipping line", prompt)

    def test_reads_the_file_not_a_copy(self):
        workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
        node = next(n for n in workflow["nodes"] if "responseSchema" in n["parameters"].get("jsCode", ""))
        code = node["parameters"]["jsCode"]
        changed = code.replace("You are reading a supplier invoice", "TEST prompt. You are reading a supplier invoice", 1)
        changed = changed.replace('"properties": {\n    "supplier_name"',
                                  '"properties": {\n    "test_extra_field": {"type": "STRING"},\n    "supplier_name"', 1)
        self.assertNotEqual(changed, code, "fixture did not change the workflow code")
        node["parameters"]["jsCode"] = changed

        folder = tempfile.mkdtemp(prefix="test-evals-")
        try:
            path = Path(folder) / "TEST-workflow.json"
            path.write_text(json.dumps(workflow), encoding="utf-8")
            config = scoring.load_extraction_config(path)
        finally:
            shutil.rmtree(folder)
        self.assertTrue(config["prompt"].startswith("TEST prompt."))
        self.assertIn("test_extra_field", config["response_schema"]["properties"])


if __name__ == "__main__":
    unittest.main()

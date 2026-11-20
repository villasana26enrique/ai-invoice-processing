"""Tests for the ground truth of the demo invoices: it must say exactly what is printed, nothing inferred.

Run in the demo tools image (it has fpdf2, pymupdf and pillow):
    docker run --rm -v "$PWD/demo:/demo" -w /demo invoice-demo-tools python -m unittest discover -s tests
"""
import random
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import generate_invoices as gen  # noqa: E402

AS_OF = date(2026, 11, 2)


def built_invoices():
    """Every invoice as main() builds it (the duplicate is a copy of 01)."""
    built = {}
    for spec in gen.INVOICES:
        if spec[5] == "duplicate":
            built[spec[0]] = dict(built["01"], id=spec[0], variant=spec[4], trap="duplicate")
        else:
            built[spec[0]] = gen.build_invoice(spec, AS_OF, random.Random(f"invoice-{spec[0]}"))
    return built


class ShippingTest(unittest.TestCase):
    """Not printed means null; printed means its value, also when it is 0.00."""

    def test_shipping_is_null_exactly_when_no_shipping_line_is_printed(self):
        without_line = with_zero_line = 0
        for invoice_id, invoice in built_invoices().items():
            with self.subTest(invoice=invoice_id):
                printed = dict(gen.totals_rows(invoice))
                truth = gen.ground_truth(invoice, "TEST.pdf", "application/pdf")["invoice"]["shipping"]
                if "Shipping & Handling" in printed:
                    self.assertEqual(truth, float(printed["Shipping & Handling"]))
                    with_zero_line += printed["Shipping & Handling"] == 0
                else:
                    self.assertIsNone(truth)
                    without_line += 1
        # Both cases must exist in the demo set, or this test proves nothing
        self.assertGreater(without_line, 0)
        self.assertGreater(with_zero_line, 0)

    def test_totals_rows_end_with_the_total(self):
        invoice = built_invoices()["01"]
        rows = gen.totals_rows(invoice)
        self.assertEqual(rows[0], ("Subtotal", invoice["subtotal"]))
        self.assertEqual(rows[-1][1], invoice["total"])


if __name__ == "__main__":
    unittest.main()

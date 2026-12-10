#!/usr/bin/env python3
"""Unit and HTTP integration tests for printorama cash slips and receipts."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from server import (
    EpsonReceiptPrinter,
    PrinterHTTPServer,
    render_cash_count_slip_lines,
    render_document_lines,
    render_withdrawal_slip_lines,
)


class PrintoramaSlipTests(unittest.TestCase):
    def test_render_withdrawal_slip_contains_required_fields_and_wraps_reason(self):
        payload = {
            "type": "withdrawal",
            "cash_register": "Empfang",
            "user": "Max Muster",
            "timestamp": "10.12.2026 10:35",
            "currency": "CHF",
            "amount": 50.0,
            "reason": "Abschöpfen für den Tresor am Abend nach dem grossen Ansturm",
        }
        rendered = render_withdrawal_slip_lines(payload)
        self.assertTrue(rendered["is_slip"])
        self.assertEqual(rendered["slip_type"], "withdrawal")

        preview = rendered["preview"]
        self.assertIn("GAMEORAMA AG", preview)
        self.assertIn("BARGELD ENTNAHME", preview)
        self.assertIn("Datum:", preview)
        self.assertIn("10.12.2026", preview)
        self.assertIn("Zeit:", preview)
        self.assertIn("10:35", preview)
        self.assertIn("Kasse:", preview)
        self.assertIn("Empfang", preview)
        self.assertIn("Benutzer:", preview)
        self.assertIn("Max Muster", preview)
        self.assertIn("BETRAG CHF", preview)
        self.assertIn("50.00", preview)
        self.assertIn("Grund:", preview)
        self.assertIn("Abschöpfen", preview)
        self.assertIn("Ansturm", preview)
        for line in preview.splitlines():
            self.assertLessEqual(len(line), 42)

    def test_render_withdrawal_slip_requires_amount(self):
        with self.assertRaises(ValueError):
            render_withdrawal_slip_lines({"type": "withdrawal", "reason": "Test"})

    def test_render_cash_count_slip_negative_and_positive_difference(self):
        neg = render_cash_count_slip_lines(
            {
                "type": "cash_count",
                "cash_register": "Cafe",
                "user": "Anna Front",
                "timestamp": "10.12.2026 18:15",
                "currency": "CHF",
                "expected_amount": 250.00,
                "counted_amount": 245.50,
            }
        )
        preview_neg = neg["preview"]
        self.assertIn("KASSENSTURZ DIFFERENZ", preview_neg)
        self.assertIn("10.12.2026", preview_neg)
        self.assertIn("18:15", preview_neg)
        self.assertIn("Cafe", preview_neg)
        self.assertIn("Anna Front", preview_neg)
        self.assertIn("Soll-Bestand:", preview_neg)
        self.assertIn("CHF 250.00", preview_neg)
        self.assertIn("Ist-Bestand:", preview_neg)
        self.assertIn("CHF 245.50", preview_neg)
        self.assertIn("DIFFERENZ CHF", preview_neg)
        self.assertIn("-4.50", preview_neg)
        self.assertIn("Fehlbetrag", preview_neg)

        pos = render_cash_count_slip_lines(
            {
                "type": "cash_count",
                "cash_register": "Cafe",
                "user": "Anna Front",
                "timestamp": "10.12.2026 18:20",
                "expected_amount": 100.00,
                "counted_amount": 112.00,
                "difference": 12.00,
            }
        )
        preview_pos = pos["preview"]
        self.assertIn("+12.00", preview_pos)
        self.assertIn("Überschuss", preview_pos)

    def test_render_document_lines_preserves_standard_sales_receipt(self):
        rendered = render_document_lines(
            {
                "cash_register": "Empfang",
                "cashier": "Admin",
                "payment_method": "cash",
                "items": [{"name": "Espresso", "quantity": 1, "unit_price": 4.5, "tax_code": 8.1}],
            }
        )
        self.assertFalse(rendered.get("is_slip", False))
        self.assertIn("Vielen Dank für Ihren Einkauf!", rendered["preview"])

    def test_render_receipt_supports_invoice_and_rechnung_payment_method(self):
        for pm in ("invoice", "rechnung", "Rechnung"):
            rendered = render_document_lines(
                {
                    "cash_register": "Empfang",
                    "order_name": "Tisch 1",
                    "cashier": "Max Muster",
                    "payment_method": pm,
                    "items": [{"name": "Espresso", "quantity": 2, "unit_price": 4.5, "tax_code": 8.1}],
                }
            )
            preview = rendered["preview"]
            self.assertIn("Zahlungsart", preview)
            self.assertIn("Rechnung", preview)
            self.assertNotIn("Gegeben", preview)
            self.assertNotIn("Rückgeld", preview)

    def test_http_endpoints_print_slips_in_mock_mode(self):
        printer = EpsonReceiptPrinter(default_mock=True)
        server = PrinterHTTPServer(("127.0.0.1", 0), printer=printer)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path, payload, expected_text in [
                (
                    "/print",
                    {
                        "type": "withdrawal",
                        "cash_register": "Empfang",
                        "user": "Max Muster",
                        "timestamp": "10.12.2026 11:00",
                        "amount": 35.50,
                        "reason": "Support",
                    },
                    "BARGELD ENTNAHME",
                ),
                (
                    "/print_slip",
                    {
                        "type": "cash_count",
                        "cash_register": "Cafe",
                        "user": "Anna Front",
                        "timestamp": "10.12.2026 19:00",
                        "expected_amount": 200.00,
                        "counted_amount": 195.00,
                        "difference": -5.00,
                    },
                    "KASSENSTURZ DIFFERENZ",
                ),
            ]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["success"])
                    self.assertEqual(body["status"], "printed")
                    self.assertIn("Beleg", body["result_message"])
                    self.assertIn(expected_text, body["receipt_preview"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()


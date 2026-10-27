from odoo.tests import tagged

from .test_send_wizard import TestSendWizard


@tagged("post_install", "-at_install")
class TestPaymentReference(TestSendWizard):
    """The reminder asks for the OCR number when the invoices have one: that is what the bank and the
    Bankgiro reconciliation match on. Without one it falls back to the invoice number."""

    def _reminder(self, moves):
        return self.env["account.reminder"].create_for(self.partner_a, self.level1, moves, channel="manual")

    def test_one_invoice_with_ocr(self):
        inv = self._invoice(self.partner_a, 20, 1000)
        inv.payment_reference = "203100425"
        self.assertEqual(self._reminder(inv)._payment_reference_text(), "ange OCR-nummer 203100425")

    def test_several_invoices_each_with_ocr(self):
        first, second = self._invoice(self.partner_a, 40, 1000), self._invoice(self.partner_a, 20, 500)
        first.payment_reference, second.payment_reference = "203100425", "203100433"
        text = self._reminder(first | second)._payment_reference_text()
        self.assertIn(f"203100425 ({first.name})", text)
        self.assertIn(f"203100433 ({second.name})", text)
        self.assertTrue(text.startswith("betala varje faktura för sig"))

    def test_missing_ocr_falls_back_to_invoice_number(self):
        first, second = self._invoice(self.partner_a, 40, 1000), self._invoice(self.partner_a, 20, 500)
        first.payment_reference, second.payment_reference = "203100425", False
        self.assertEqual(self._reminder(first | second)._payment_reference_text(), "ange fakturanummer som meddelande")

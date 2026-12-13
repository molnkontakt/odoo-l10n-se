from copy import deepcopy
from unittest import SkipTest
from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestReconcileAmounts(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.wizard = cls.env["account.bankgirot.import.wizard"]
        cls.Statement = cls.env["account.bank.statement.line"]
        if not hasattr(cls.Statement, "_add_account_move_line"):
            raise SkipTest("account_reconcile_oca is not installed")
        cls.company = cls.env["res.company"].create({"name": "Bankgirot fictional test company"})
        cls.env.user.company_ids |= cls.company
        cls.env["account.chart.template"].try_loading(
            "generic_coa", company=cls.company, install_demo=False
        )
        cls.journal = cls.env["account.journal"].search(
            [("type", "=", "bank"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.partner_a, cls.partner_b = cls.env["res.partner"].create(
            [{"name": "Fictional Payer A"}, {"name": "Fictional Payer B"}]
        )

    def _fixture(self, paid, deposit, *, residuals=(60.0, 40.0), same_partner=False):
        invoices = self.env["account.move"]
        for partner, residual in zip(
            (self.partner_a, self.partner_a if same_partner else self.partner_b), residuals, strict=True
        ):
            move = self.env["account.move"].with_company(self.company).create({
                "move_type": "out_invoice",
                "partner_id": partner.id,
                "invoice_date": "2026-09-15",
                "invoice_line_ids": [
                    Command.create({"name": "Fictional dues", "price_unit": residual, "tax_ids": []})
                ],
            })
            move.action_post()
            invoices |= move
        line = self.Statement.with_company(self.company).create({
            "journal_id": self.journal.id,
            "date": "2026-09-15",
            "amount": deposit,
            "payment_ref": "Fictional statement",
            "partner_id": self.partner_a.id if same_partner else False,
        })
        details = [{"amount": amount, "inv": inv} for amount, inv in zip(paid, invoices, strict=True)]
        return line, invoices, details

    def _proposal(self, line, details):
        self.wizard._propose_reconcile(line, details, auto=False)
        self.assertFalse(line.is_reconciled)
        data = line.reconcile_data_info
        self.assertTrue(data["can_reconcile"], "fixture must satisfy the actual OCA widget")
        return data["data"]

    def _state(self, line, invoices):
        receivables = invoices.line_ids.filtered(lambda item: item.account_id.account_type == "asset_receivable")
        domain = ["|", ("debit_move_id", "in", receivables.ids), ("credit_move_id", "in", receivables.ids)]
        return (
            line.is_reconciled, tuple(invoices.mapped("amount_residual")),
            tuple(line.move_id.line_ids.sorted("id").ids),
            self.env["account.partial.reconcile"].search_count(domain),
        )

    def test_equal_total_misallocations_stay_proposed(self):
        for paid in ((40.0, 60.0), (50.0, 50.0)):
            with self.subTest(paid=paid):
                line, invoices, details = self._fixture(paid, 100.0)
                before = self._state(line, invoices)
                lines = self._proposal(line, details)
                self.assertEqual(
                    [-item["amount"] for item in lines if item.get("counterpart_line_ids")],
                    [60.0, 40.0],
                )
                self.wizard._propose_reconcile(line, details, auto=True)
                self.assertEqual(self._state(line, invoices), before)
                self.assertTrue(line.reconcile_data_info["can_reconcile"])

    def test_real_cap_and_partner_suspense_stay_proposed(self):
        for paid, residuals, deposit, same_partner, amounts, suspense in (
            ((900.0, 1000.0), (1000.0, 1000.0), 1900.0, False, [1000.0, 900.0], False),
            ((500.0, 500.0), (1000.0, 1000.0), 1000.0, True, [1000.0, 1000.0], True),
        ):
            with self.subTest(paid=paid):
                line, invoices, details = self._fixture(
                    paid, deposit, residuals=residuals, same_partner=same_partner
                )
                before = self._state(line, invoices)
                lines = self._proposal(line, details)
                self.assertEqual([-item["amount"] for item in lines if item.get("counterpart_line_ids")], amounts)
                self.assertEqual(any(item["kind"] == "suspense" for item in lines), suspense)
                self.wizard._propose_reconcile(line, details, auto=True)
                self.assertEqual(self._state(line, invoices), before)
                self.assertTrue(line.reconcile_data_info["can_reconcile"])

    def test_correct_allocations_confirm_with_currency_rounding(self):
        line, invoices, details = self._fixture((60.001, 39.999), 100.0)
        lines = self._proposal(line, details)
        self.assertEqual([-item["amount"] for item in lines if item.get("counterpart_line_ids")], [60.0, 40.0])
        self.wizard._propose_reconcile(line, details, auto=True)
        self.assertTrue(line.is_reconciled)
        self.assertEqual(invoices.mapped("amount_residual"), [0.0, 0.0])

    def test_detail_total_is_compared_separately_from_each_rounded_amount(self):
        line, invoices, details = self._fixture((60.004, 40.004), 100.0)
        currency = line.currency_id
        self.assertEqual(currency.compare_amounts(details[0]["amount"], 60.0), 0)
        self.assertEqual(currency.compare_amounts(details[1]["amount"], 40.0), 0)
        self.assertNotEqual(currency.compare_amounts(sum(row["amount"] for row in details), 100.0), 0)
        before = self._state(line, invoices)
        self._proposal(line, details)
        self.wizard._propose_reconcile(line, details, auto=True)
        self.assertEqual(self._state(line, invoices), before)
        self.assertTrue(line.reconcile_data_info["can_reconcile"])

    def test_confirmation_requires_the_actual_counterparts_and_no_suspense(self):
        for invalid in ("identity", "amount", "suspense"):
            with self.subTest(invalid=invalid):
                line, invoices, details = self._fixture((60.0, 40.0), 100.0)
                before = self._state(line, invoices)
                real_add = type(line)._add_account_move_line

                def add_with_unverified_proposal(statement, receivable, *, issue=invalid, add=real_add):
                    add(statement, receivable)
                    proposal = deepcopy(statement.reconcile_data_info)
                    counterparts = [row for row in proposal["data"] if row.get("counterpart_line_ids")]
                    if len(counterparts) == 2:
                        if issue == "identity":
                            counterparts[1]["counterpart_line_ids"] = counterparts[0]["counterpart_line_ids"]
                        elif issue == "amount":
                            for row in counterparts:
                                row["amount"] = row["currency_amount"] = -50.0
                        else:
                            proposal["data"].append({"kind": "suspense"})
                        self.assertTrue(proposal["can_reconcile"])
                        statement.reconcile_data_info = proposal

                with (
                    patch.object(type(line), "_add_account_move_line", add_with_unverified_proposal),
                    patch.object(type(line), "reconcile_bank_line", autospec=True) as confirm,
                ):
                    self.wizard._propose_reconcile(line, details, auto=True)
                confirm.assert_not_called()
                self.assertEqual(self._state(line, invoices), before)

    def test_exception_during_confirmation_rolls_back_ledger_and_retains_proposal(self):
        line, invoices, details = self._fixture((60.0, 40.0), 100.0)
        before = self._state(line, invoices)
        real_confirm = type(line).reconcile_bank_line
        calls = []

        def confirm_then_fail(statement):
            real_confirm(statement)
            calls.append(self._state(statement, invoices))
            raise RuntimeError("fictional failure after reconciliation")

        with patch.object(type(line), "reconcile_bank_line", confirm_then_fail):
            self.wizard._propose_reconcile(line, details, auto=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], (True, (0.0, 0.0)))
        self.assertEqual(self._state(line, invoices), before)
        self.assertTrue(line.reconcile_data_info["can_reconcile"])

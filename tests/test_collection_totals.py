# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Footer totals of the collection tables, and the amounts they add up."""

from datetime import date

from lxml import etree

from odoo.fields import Command
from odoo.tests import TransactionCase

from odoo.addons.collection.models.collection_common import privileged

from .test_collection_payment import dummy_customer_partner, ensure_enabled_seller

# (view, embedded list field or None for the view's own list) -> totalled columns.
TOTALLED_COLUMNS = {
    ("view_collection_voucher_list", None): {"collected_amount"},
    # No amount: seller deposits and commissions repeat the customer's cash.
    ("view_collection_sheet_form", "voucher_ids"): set(),
    ("view_collection_sheet_form", "allocation_ids"): {
        "total_debt",
        "total_vouchers",
        "residual",
    },
    ("view_collection_sheet_form", "debt_line_ids"): {
        "invoice_balance",
        "amount_applied",
    },
    # No residual: a debt left unpaid is on the allocation of every later sheet.
    ("view_collection_allocation_list", None): {"total_vouchers", "total_applied"},
    ("view_collection_allocation_form", "voucher_ids"): {"amount"},
    ("view_collection_allocation_form", "line_ids"): {
        "invoice_balance",
        "amount_applied",
    },
    ("view_collection_allocation_form", "receipt_ids"): {
        "total_values",
        "total_applied",
        "amount_on_account",
    },
    ("view_collection_receipt_list", None): {
        "total_values",
        "total_applied",
        "amount_on_account",
    },
    ("view_collection_receipt_form", "value_ids"): {"amount"},
    ("view_collection_receipt_form", "line_ids"): {
        "invoice_amount",
        "invoice_balance",
        "amount_applied",
    },
    ("view_collection_allocation_debt_candidate_list", None): {"invoice_balance"},
    ("view_collection_allocation_debt_picker_form", "selected_ids"): {
        "invoice_balance"
    },
    ("view_collection_sheet_close_wizard_form", "deposit_line_ids"): {"amount"},
}


class TestCollectionTotals(TransactionCase):
    def setUp(self):
        super().setUp()
        seller = ensure_enabled_seller(self.env)
        self.sheet = self.env["collection.sheet"].create({"seller_id": seller.id})
        self.partner = dummy_customer_partner(self.env, customer="TOTALS")

    def _voucher(self, amount, document_type="bank_transfer", **extra):
        vals = {
            "document_type": document_type,
            "seller_id": self.sheet.seller_id.id,
            "sheet_id": self.sheet.id,
            "amount": amount,
            **extra,
        }
        return self.env["collection.voucher"].create(vals)

    def _receipt(self):
        """A receipt of 100 in values with 70 applied."""
        voucher = self._voucher(100.0, partner_id=self.partner.id)
        allocation = self.env["collection.allocation"].create(
            {
                "sheet_id": self.sheet.id,
                "partner_id": self.partner.id,
                "voucher_ids": [Command.set(voucher.ids)],
                "line_ids": [
                    Command.create(
                        {
                            "external_invoice_id": "INV-TOTALS",
                            "invoice_number": "INV-TOTALS",
                            "due_date": date(2026, 1, 31),
                            "invoice_balance": 100.0,
                            "amount_applied": 70.0,
                        }
                    )
                ],
            }
        )
        receipt = allocation._receipt_get_or_create("invoice")
        value = self.env["collection.receipt.value"].create(
            {"receipt_id": receipt.id, "voucher_id": voucher.id, "amount": 100.0}
        )
        return receipt, value

    def test_tables_total_their_money_columns(self):
        for (xmlid, embedded), expected in TOTALLED_COLUMNS.items():
            with self.subTest(view=xmlid, embedded=embedded):
                root = etree.fromstring(self.env.ref(f"collection.{xmlid}").arch)
                if embedded:
                    (table,) = root.xpath(f"//field[@name='{embedded}']/list")
                else:
                    table = root
                totalled = {
                    node.get("name"): node.get("sum")
                    for node in table.xpath("./field[@sum]")
                }
                self.assertEqual(totalled, dict.fromkeys(expected, "Total"))

    def test_sheet_vouchers_show_only_the_amount(self):
        root = etree.fromstring(
            self.env.ref("collection.view_collection_sheet_form").arch
        )
        (table,) = root.xpath("//field[@name='voucher_ids']/list")
        columns = [node.get("name") for node in table.xpath("./field")]
        self.assertIn("amount", columns)
        self.assertNotIn("collected_amount", columns)

    def test_collected_amount_leaves_out_replaced_customer_cash(self):
        """A seller deposit or commission is cash its customer voucher counts."""
        catalog = self.env.ref("collection.document_type_seller_deposit")
        self.env.company.write(
            {"allowed_document_type_ids": [Command.link(catalog.id)]}
        )
        transfer = self._voucher(100.0, partner_id=self.partner.id)
        deposit = self._voucher(
            30.0,
            "seller_deposit",
            voucher_number="SD-TOTALS",
            voucher_date=date(2026, 9, 8),
        )
        with privileged("collection_seller_commission_mint"):
            commission = self._voucher(20.0, "seller_commission")
        self.assertEqual(transfer.collected_amount, 100.0)
        self.assertEqual(deposit.collected_amount, 0.0)
        self.assertEqual(commission.collected_amount, 0.0)

        transfer.amount = 120.0
        [(amount, collected)] = self.env["collection.voucher"]._read_group(
            [("sheet_id", "=", self.sheet.id)],
            aggregates=["amount:sum", "collected_amount:sum"],
        )
        self.assertEqual(amount, 170.0)
        self.assertEqual(collected, 120.0)

    def test_receipt_totals_add_up_by_group(self):
        """Grouped receipts keep their totals, also after the amounts change."""
        receipt, value = self._receipt()

        def grouped():
            [group] = self.env["collection.receipt"]._read_group(
                [("id", "=", receipt.id)],
                ["document_kind"],
                ["total_values:sum", "total_applied:sum", "amount_on_account:sum"],
            )
            return group

        self.assertEqual(grouped(), ("invoice", 100.0, 70.0, 30.0))
        receipt.allocation_id.line_ids.amount_applied = 50.0
        self.assertEqual(grouped(), ("invoice", 100.0, 50.0, 50.0))
        value.amount = 80.0
        self.assertEqual(grouped(), ("invoice", 80.0, 50.0, 30.0))
        receipt.allocation_id.line_ids.document_kind = "quotation"
        self.assertEqual(grouped(), ("invoice", 80.0, 0.0, 80.0))

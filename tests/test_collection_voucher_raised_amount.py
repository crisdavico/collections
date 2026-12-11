# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo.exceptions import UserError
from odoo.tests import TransactionCase

from odoo.addons.collection.models.collection_common import privileged

from .test_collection_receipt import TestCollectionReceipt


class TestCollectionVoucherRaisedAmount(TransactionCase):
    """A raised voucher amount is money paid in advance, on account."""

    _seller = TestCollectionReceipt._seller
    _partner = TestCollectionReceipt._partner
    _create_sheet = TestCollectionReceipt._create_sheet
    _create_voucher = TestCollectionReceipt._create_voucher
    _line_vals = TestCollectionReceipt._line_vals
    _create_allocation = TestCollectionReceipt._create_allocation
    _create_receipt = TestCollectionReceipt._create_receipt
    _create_value = TestCollectionReceipt._create_value

    def setUp(self):
        super().setUp()
        self.sheet = self._create_sheet()
        self.partner = self._partner("RAISE-CUSTOMER")
        # 100 placed on the customer's receipts: 30 invoice, 70 quotation.
        self.voucher = self._create_voucher(
            self.partner, self.sheet, amount=100.0, document_id="RAISE-V"
        )
        self.allocation = self._create_allocation(
            self.sheet,
            self.partner,
            vouchers=self.voucher,
            lines=[
                self._line_vals(
                    amount_applied=30.0,
                    invoice_balance=500.0,
                    external_invoice_id="RAISE-INV",
                ),
                self._line_vals(
                    amount_applied=70.0,
                    invoice_balance=500.0,
                    external_invoice_id="RAISE-QUO",
                    document_kind="quotation",
                ),
            ],
        )
        self.invoice = self._create_receipt(self.allocation, "invoice")
        self.quotation = self._create_receipt(self.allocation, "quotation")
        self._create_value(self.invoice, self.voucher, 30.0)
        self._create_value(self.quotation, self.voucher, 70.0)

    def _voucher_money(self):
        return sorted(
            (value.receipt_id.document_kind, value.amount)
            for value in self.voucher.receipt_value_ids
        )

    def _applied(self):
        return sorted(self.allocation.line_ids.mapped("amount_applied"))

    def test_raised_amount_goes_on_account_to_the_largest_share(self):
        """The raise lands where the voucher holds most; no debt is applied."""
        self.voucher.amount = 160.0
        self.assertEqual(
            self._voucher_money(), [("invoice", 30.0), ("quotation", 130.0)]
        )
        self.assertEqual(self._applied(), [30.0, 70.0])
        self.assertEqual(self.quotation.amount_on_account, 60.0)
        self.assertEqual(self.invoice.amount_on_account, 0.0)
        self.assertEqual(len(self.voucher.receipt_value_ids), 2)

    def test_raised_amount_goes_to_the_only_kind_of_debt(self):
        """Debt of one kind only: the raise goes there, not to the largest share."""
        self.allocation.line_ids.filtered(
            lambda line: line.document_kind == "quotation"
        ).unlink()
        self.voucher.amount = 150.0
        self.assertEqual(
            self._voucher_money(), [("invoice", 80.0), ("quotation", 70.0)]
        )
        self.assertEqual(self._applied(), [30.0])
        self.assertEqual(self.invoice.amount_on_account, 50.0)

    def test_raise_with_seller_validation_goes_on_account(self):
        """Validating and raising in one write still keeps the raise on account."""
        self.voucher.write({"state": "validated_seller", "amount": 160.0})
        self.assertEqual(self.voucher.state, "validated_seller")
        self.assertEqual(
            self._voucher_money(), [("invoice", 30.0), ("quotation", 130.0)]
        )

    def test_raise_after_a_cut_only_places_the_raise(self):
        """Money already off every receipt stays unassigned; only the raise moves."""
        self.quotation.value_ids.amount = 40.0
        self.voucher.amount = 110.0
        self.assertEqual(
            self._voucher_money(), [("invoice", 30.0), ("quotation", 50.0)]
        )

    def test_raise_refused_when_the_receipt_is_issued(self):
        """An issued receipt never takes more money: the raise is refused."""
        with privileged("collection_receipt_issuing"):
            self.quotation.write(
                {"state": "issued", "external_receipt_id": "ERP-RAISE"}
            )
        with self.assertRaises(UserError) as err:
            self.voucher.amount = 160.0
        self.assertIn("issued collection receipt", str(err.exception))
        self.assertEqual(self.voucher.amount, 100.0)
        self.assertEqual(
            self._voucher_money(), [("invoice", 30.0), ("quotation", 70.0)]
        )

    def test_lowered_amount_leaves_receipt_values(self):
        """A cut is not on account: values stay, and none may exceed the amount."""
        self.quotation.value_ids.amount = 40.0
        self.voucher.amount = 70.0
        self.assertEqual(
            self._voucher_money(), [("invoice", 30.0), ("quotation", 40.0)]
        )

    def test_raised_voucher_without_receipt_values_stays_without_them(self):
        """A voucher with no receipt value already counts in full; nothing is added."""
        other = self._create_voucher(
            self.partner, self.sheet, amount=20.0, document_id="RAISE-W"
        )
        other.allocation_id = self.allocation
        other.amount = 45.0
        self.assertFalse(other.receipt_value_ids)

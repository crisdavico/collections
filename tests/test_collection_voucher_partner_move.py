# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo.exceptions import UserError
from odoo.tests import TransactionCase

from odoo.addons.collection.models.collection_common import privileged

from .test_collection_receipt import TestCollectionReceipt


class TestCollectionVoucherPartnerMove(TransactionCase):
    """A voucher's customer change takes its receipt money to the new customer."""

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
        self.old_partner = self._partner("MOVE-OLD")
        self.new_partner = self._partner("MOVE-NEW")
        # 100 split on the old customer: 60 invoice, 40 quotation.
        self.voucher = self._create_voucher(
            self.old_partner, self.sheet, amount=100.0, document_id="MOVE-V"
        )
        self.old_allocation = self._create_allocation(
            self.sheet,
            self.old_partner,
            vouchers=self.voucher,
            lines=[
                self._line_vals(
                    amount_applied=60.0,
                    invoice_balance=60.0,
                    external_invoice_id="OLD-INV",
                ),
                self._line_vals(
                    amount_applied=40.0,
                    invoice_balance=40.0,
                    external_invoice_id="OLD-QUO",
                    document_kind="quotation",
                ),
            ],
        )
        self.old_invoice = self._create_receipt(self.old_allocation, "invoice")
        self.old_quotation = self._create_receipt(self.old_allocation, "quotation")
        self._create_value(self.old_invoice, self.voucher, 60.0)
        self._create_value(self.old_quotation, self.voucher, 40.0)
        # The new customer applies 50 on a quotation; another voucher funds 30.
        self.other_voucher = self._create_voucher(
            self.new_partner, self.sheet, amount=30.0, document_id="MOVE-W"
        )
        self.new_allocation = self._create_allocation(
            self.sheet,
            self.new_partner,
            vouchers=self.other_voucher,
            lines=[
                self._line_vals(
                    amount_applied=50.0,
                    invoice_balance=50.0,
                    external_invoice_id="NEW-QUO",
                    document_kind="quotation",
                )
            ],
        )
        self.new_quotation = self._create_receipt(self.new_allocation, "quotation")
        self._create_value(self.new_quotation, self.other_voucher, 30.0)

    def _voucher_money(self, voucher=None):
        voucher = voucher or self.voucher
        return sorted(
            (
                value.receipt_id.allocation_id.partner_id.name,
                value.receipt_id.document_kind,
                value.amount,
            )
            for value in voucher.receipt_value_ids
        )

    def test_partner_change_moves_receipt_money_to_new_customer(self):
        """Gap first, the rest on the only kind of debt the new customer has."""
        self.voucher.partner_id = self.new_partner
        self.assertEqual(self.voucher.allocation_id, self.new_allocation)
        # 20 fills the quotation gap (50 applied, 30 funded); the other 80 goes
        # on account to the quotation too: the new customer owes no invoice,
        # even though the old customer held most of the voucher on one.
        self.assertEqual(self._voucher_money(), [("MOVE-NEW", "quotation", 100.0)])
        self.assertFalse(self.old_invoice.value_ids)
        self.assertFalse(self.old_quotation.value_ids)
        self.assertEqual(
            self._voucher_money(self.other_voucher), [("MOVE-NEW", "quotation", 30.0)]
        )
        self.assertEqual(
            self.new_allocation.receipt_ids.mapped("document_kind"), ["quotation"]
        )

    def test_partner_change_with_both_debt_kinds_uses_the_old_largest_share(self):
        """Debt of both kinds: the rest goes where the old customer held most."""
        self.new_allocation.line_ids = [
            (
                0,
                0,
                self._line_vals(
                    amount_applied=0.0,
                    invoice_balance=500.0,
                    external_invoice_id="NEW-INV",
                ),
            )
        ]
        self.voucher.partner_id = self.new_partner
        # 20 fills the quotation gap; the other 80 goes on account to an
        # invoice receipt, the kind with the largest old share (60 > 40).
        self.assertEqual(
            self._voucher_money(),
            [("MOVE-NEW", "invoice", 80.0), ("MOVE-NEW", "quotation", 20.0)],
        )

    def test_partner_change_without_allocation_in_sheet_frees_the_money(self):
        """No allocation for the new customer: no values and no allocation."""
        stranger = self._partner("MOVE-STRANGER")
        self.voucher.partner_id = stranger
        self.assertEqual(self.voucher.partner_id, stranger)
        self.assertFalse(self.voucher.allocation_id)
        self.assertFalse(self.voucher.receipt_value_ids)

    def test_partner_change_refused_when_a_receipt_is_issued(self):
        """An issued receipt never loses money: the change is refused."""
        with privileged("collection_receipt_issuing"):
            self.old_invoice.write(
                {"state": "issued", "external_receipt_id": "ERP-MOVE"}
            )
        with self.assertRaises(UserError) as err:
            self.voucher.partner_id = self.new_partner
        self.assertIn("issued collection receipt", str(err.exception))
        self.assertEqual(self.voucher.partner_id, self.old_partner)
        self.assertEqual(
            self._voucher_money(),
            [("MOVE-OLD", "invoice", 60.0), ("MOVE-OLD", "quotation", 40.0)],
        )

    def test_partner_change_refused_when_the_new_receipt_is_issued(self):
        """The new customer's issued receipt never takes money: refused."""
        # No gap left (30 applied, 30 funded): all 100 would land on the
        # issued quotation in one new value, which nothing else would stop.
        self.new_allocation.line_ids.amount_applied = 30.0
        with privileged("collection_receipt_issuing"):
            self.new_quotation.write(
                {"state": "issued", "external_receipt_id": "ERP-MOVE-NEW"}
            )
        with self.assertRaises(UserError) as err:
            self.voucher.partner_id = self.new_partner
        self.assertIn("issued collection receipt", str(err.exception))
        self.assertEqual(self.voucher.partner_id, self.old_partner)
        self.assertEqual(
            self._voucher_money(),
            [("MOVE-OLD", "invoice", 60.0), ("MOVE-OLD", "quotation", 40.0)],
        )
        self.assertEqual(
            self._voucher_money(self.other_voucher), [("MOVE-NEW", "quotation", 30.0)]
        )

    def test_batch_partner_change_moves_each_voucher(self):
        """A batch write moves every voucher's money, one voucher at a time."""
        second = self._create_voucher(
            self.old_partner, self.sheet, amount=10.0, document_id="MOVE-V2"
        )
        self.old_allocation.voucher_ids = [(4, second.id)]
        self._create_value(self.old_invoice, second, 10.0)
        (self.voucher | second).write({"partner_id": self.new_partner.id})
        self.assertEqual(self._voucher_money(), [("MOVE-NEW", "quotation", 100.0)])
        self.assertEqual(self._voucher_money(second), [("MOVE-NEW", "quotation", 10.0)])
        self.assertEqual((self.voucher | second).allocation_id, self.new_allocation)

    def test_partner_change_refused_in_a_cash_swap(self):
        """Swapped cash is undone through its receipts: the change is refused."""
        with privileged("collection_cash_replacement"):
            self.voucher.write({"replaced_amount": 10.0})
        with self.assertRaises(UserError) as err:
            self.voucher.partner_id = self.new_partner
        self.assertIn("cash swap", str(err.exception))
        self.assertEqual(self.voucher.partner_id, self.old_partner)

    def test_allocated_voucher_without_values_still_refuses(self):
        """Previous behavior: no receipt values, so the allocation rule holds."""
        loose = self._create_voucher(
            self.old_partner, self.sheet, amount=15.0, document_id="MOVE-LOOSE"
        )
        self.old_allocation.voucher_ids = [(4, loose.id)]
        with self.assertRaises(UserError) as err:
            loose.partner_id = self.new_partner
        self.assertIn("its allocation have different customers", str(err.exception))
        self.assertEqual(loose.partner_id, self.old_partner)
        self.assertEqual(loose.allocation_id, self.old_allocation)

    def test_partner_change_of_unallocated_voucher_keeps_working(self):
        """Previous behavior: a voucher on no allocation just changes customer."""
        loose = self._create_voucher(
            self.old_partner, self.sheet, amount=15.0, document_id="MOVE-FREE"
        )
        loose.partner_id = self.new_partner
        self.assertEqual(loose.partner_id, self.new_partner)
        self.assertFalse(loose.allocation_id)
        self.assertFalse(loose.receipt_value_ids)

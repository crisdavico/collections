# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from datetime import date

from odoo import fields
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests import TransactionCase

from .test_collection_mcp_cash_declare import TestCollectionMcpCashDeclare
from .test_collection_payment import (
    PNG_B64,
    create_internal_seller,
    ensure_enabled_seller,
)


class TestCollectionSheetCloseCash(TransactionCase):
    """Seller Close declares the cash: a sheet with cash cannot close without it."""

    def setUp(self):
        super().setUp()
        self.seller = create_internal_seller(self.env, "collection_close_cash_ana")
        ensure_enabled_seller(self.env, self.seller)

    def _create_sheet(self, *, seller=None, cash=0.0):
        return TestCollectionMcpCashDeclare._create_sheet(
            self, seller=seller, cash=cash
        )

    def _add_commission(self, sheet, applied=100.0, percent=10.0):
        return TestCollectionMcpCashDeclare._add_commission(
            self, sheet, applied=applied, percent=percent
        )

    def _assert_still_open(self, sheet):
        self.assertEqual(sheet.state, "open")
        self.assertFalse(sheet.cash_declared_at)
        self.assertFalse(sheet.commission_withheld)

    def test_close_with_cash_and_no_declaration_is_refused(self):
        """A sheet with collected cash MUST NOT close before the cash is declared."""
        sheet = self._create_sheet(cash=40.0)
        with self.assertRaises(UserError) as ctx:
            sheet.action_seller_close()
        self.assertIn("commission_withheld", str(ctx.exception))
        self._assert_still_open(sheet)

    def test_state_write_with_cash_and_no_declaration_is_refused(self):
        """Writing state submitted goes through Seller Close and obeys the rule."""
        sheet = self._create_sheet(cash=40.0)
        with self.assertRaises(UserError):
            sheet.write({"state": "submitted"})
        self._assert_still_open(sheet)

    def test_close_declares_the_cash_in_the_same_step(self):
        """Seller Close with commission_withheld MUST submit and declare at once."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        sheet.action_seller_close(commission_withheld=2.25)
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.commission_withheld, 2.25)
        self.assertEqual(sheet.commission_owed, 2.75)
        self.assertEqual(sheet.cash_on_hand, 37.75)
        self.assertTrue(sheet.cash_declared_at)
        self.assertEqual(sheet.cash_declared_by, self.env.user)

    def test_close_declares_zero_kept(self):
        """Keeping nothing is a declaration: zero closes and stamps the sheet."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        sheet.action_seller_close(commission_withheld=0.0)
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.commission_withheld, 0.0)
        self.assertEqual(sheet.cash_on_hand, 40.0)
        self.assertTrue(sheet.cash_declared_at)

    def test_close_keeping_more_than_the_commission_is_refused(self):
        """The cash kept MUST NOT exceed the commission the sheet computes."""
        sheet = self._create_sheet(cash=100.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        with self.assertRaises(UserError) as ctx:
            sheet.action_seller_close(commission_withheld=5.01)
        self.assertIn("seller commission", str(ctx.exception))
        self._assert_still_open(sheet)

    def test_close_keeping_more_than_the_cash_is_refused(self):
        """The cash kept MUST NOT exceed the cash collected minus deposits."""
        sheet = self._create_sheet(cash=3.0)
        self._add_commission(sheet, applied=100.0, percent=10.0)
        with self.assertRaises(UserError) as ctx:
            sheet.action_seller_close(commission_withheld=4.0)
        self.assertIn("cash collected", str(ctx.exception))
        self._assert_still_open(sheet)

    def test_close_keeping_a_negative_amount_is_refused(self):
        """A negative amount kept MUST refuse the close."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        with self.assertRaises(UserError):
            sheet.action_seller_close(commission_withheld=-1.0)
        self._assert_still_open(sheet)

    def test_close_without_cash_needs_no_declaration(self):
        """With no cash collected, Seller Close MUST NOT ask for a declaration."""
        sheet = self._create_sheet()
        sheet.action_seller_close()
        self.assertEqual(sheet.state, "submitted")
        self.assertFalse(sheet.cash_declared_at)

    def test_submitted_sheet_can_still_correct_the_declaration(self):
        """Declare Cash on a submitted sheet MUST still correct the amount kept."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        sheet.action_seller_close(commission_withheld=2.25)
        sheet.action_declare_cash(commission_withheld=5.0)
        self.assertEqual(sheet.commission_withheld, 5.0)
        self.assertEqual(sheet.cash_on_hand, 35.0)

    def test_form_button_without_cash_closes_at_once(self):
        """The Seller Close button MUST close a sheet without cash directly."""
        sheet = self._create_sheet()
        action = sheet.action_open_seller_close()
        self.assertNotIsInstance(action, dict)
        self.assertEqual(sheet.state, "submitted")

    def test_form_button_with_cash_asks_the_cash_kept(self):
        """With cash, the button MUST open a wizard that declares while closing."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        action = sheet.action_open_seller_close()
        self.assertEqual(action["res_model"], "collection.sheet.close.wizard")
        self.assertEqual(action["target"], "new")
        self._assert_still_open(sheet)
        wizard = self.env["collection.sheet.close.wizard"].browse(action["res_id"])
        self.assertEqual(wizard.sheet_id, sheet)
        self.assertEqual(wizard.cash_collected, 40.0)
        self.assertEqual(wizard.commission_amount, 5.0)
        wizard.commission_withheld = 2.25
        wizard.action_seller_close()
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.commission_withheld, 2.25)
        self.assertTrue(sheet.cash_declared_at)

    def test_wizard_keeping_more_than_the_commission_is_refused(self):
        """The wizard MUST apply the same caps and leave the sheet open."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        action = sheet.action_open_seller_close()
        wizard = self.env["collection.sheet.close.wizard"].browse(action["res_id"])
        wizard.commission_withheld = 6.0
        with self.assertRaises(UserError):
            wizard.action_seller_close()
        self._assert_still_open(sheet)

    # Seller deposits declared in the close wizard.

    def _enable_seller_deposit_type(self):
        catalog = self.env.ref("collection.document_type_seller_deposit")
        self.env.company.write(
            {"allowed_document_type_ids": [Command.link(catalog.id)]}
        )

    def _add_deposit(self, sheet, amount):
        """Load a seller deposit before closing, as the agent does."""
        self._enable_seller_deposit_type()
        return self.env["collection.voucher"].create(
            {
                "document_type": "seller_deposit",
                "document_id": f"sd-before-{amount}",
                "seller_id": sheet.seller_id.id,
                "sheet_id": sheet.id,
                "amount": amount,
                "voucher_number": "SD-BEFORE",
                "voucher_date": date(2026, 9, 8),
                "state": "validated_seller",
            }
        )

    def _open_wizard(self, sheet):
        self._enable_seller_deposit_type()
        action = sheet.action_open_seller_close()
        return self.env["collection.sheet.close.wizard"].browse(action["res_id"])

    def _deposit_line(self, amount, number="SD-1", slip=PNG_B64):
        return Command.create(
            {
                "amount": amount,
                "voucher_number": number,
                "voucher_date": date(2026, 9, 9),
                "attachment": slip,
                "attachment_name": "slip.png",
            }
        )

    def _new_deposits(self, sheet):
        return sheet.voucher_ids.filtered(
            lambda voucher: voucher.document_type == "seller_deposit"
            and voucher.voucher_number != "SD-BEFORE"
        )

    def test_wizard_shows_deposited_and_cash_to_administration(self):
        """The wizard MUST show what was deposited and the cash still to hand in."""
        sheet = self._create_sheet(cash=100.0)
        self._add_commission(sheet, applied=100.0, percent=10.0)
        self._add_deposit(sheet, 10.0)
        wizard = self._open_wizard(sheet)
        self.assertEqual(wizard.cash_banked, 10.0)
        self.assertEqual(wizard.cash_to_administration, 90.0)
        wizard.write(
            {"commission_withheld": 5.0, "deposit_line_ids": [self._deposit_line(60.0)]}
        )
        self.assertEqual(wizard.new_deposit_total, 60.0)
        self.assertEqual(wizard.cash_to_administration, 25.0)
        self.assertEqual(wizard.excess_amount, 0.0)

    def test_wizard_splits_cash_between_deposit_and_administration(self):
        """A deposit line MUST become a seller_deposit; the rest goes to admin."""
        sheet = self._create_sheet(cash=100.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 5.0, "deposit_line_ids": [self._deposit_line(60.0)]}
        )
        wizard.action_seller_close()
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.commission_withheld, 5.0)
        self.assertEqual(sheet.cash_banked, 60.0)
        self.assertEqual(sheet.cash_on_hand, 35.0)
        deposit = self._new_deposits(sheet)
        self.assertEqual(len(deposit), 1)
        self.assertEqual(deposit.amount, 60.0)
        self.assertEqual(deposit.voucher_number, "SD-1")
        self.assertEqual(deposit.voucher_date, date(2026, 9, 9))
        self.assertEqual(deposit.seller_id, sheet.seller_id)
        self.assertEqual(deposit.partner_id, sheet.seller_id.partner_id)
        self.assertEqual(deposit.state, "validated_seller")
        self.assertRegex(deposit.document_id, r"\Asd-[0-9a-f]{32}\Z")
        self.assertEqual(
            deposit.message_ids.attachment_ids.mapped("name"), ["slip.png"]
        )

    def test_wizard_closes_with_several_deposits(self):
        """Several deposit lines MUST each become their own seller_deposit."""
        sheet = self._create_sheet(cash=100.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {
                "commission_withheld": 0.0,
                "deposit_line_ids": [
                    self._deposit_line(30.0, "SD-A"),
                    self._deposit_line(70.0, "SD-B"),
                ],
            }
        )
        wizard.action_seller_close()
        self.assertEqual(
            sorted(self._new_deposits(sheet).mapped("voucher_number")),
            ["SD-A", "SD-B"],
        )
        self.assertEqual(sheet.cash_on_hand, 0.0)

    def test_deposit_the_rest_prefills_the_remaining_cash(self):
        """Deposit the rest MUST add a line with the cash still to hand in."""
        sheet = self._create_sheet(cash=100.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        self._add_deposit(sheet, 20.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 5.0, "deposit_line_ids": [self._deposit_line(30.0)]}
        )
        action = wizard.action_deposit_the_rest()
        self.assertEqual(action["res_model"], "collection.sheet.close.wizard")
        self.assertEqual(action["res_id"], wizard.id)
        self.assertEqual(wizard.deposit_line_ids.mapped("amount"), [30.0, 45.0])
        self.assertEqual(
            wizard.deposit_line_ids[-1].voucher_date,
            fields.Date.context_today(wizard),
        )
        self.assertEqual(wizard.cash_to_administration, 0.0)

    def test_deposit_the_rest_with_nothing_left_is_refused(self):
        """Deposit the rest MUST refuse when no cash is left to deposit."""
        sheet = self._create_sheet(cash=40.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 0.0, "deposit_line_ids": [self._deposit_line(40.0)]}
        )
        with self.assertRaises(UserError):
            wizard.action_deposit_the_rest()
        self.assertEqual(len(wizard.deposit_line_ids), 1)

    def test_deposits_above_the_cash_warn_but_close(self):
        """An excess MUST warn, still close, and leave a note on the sheet."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 5.0, "deposit_line_ids": [self._deposit_line(40.0)]}
        )
        self.assertEqual(wizard.cash_to_administration, -5.0)
        self.assertEqual(wizard.excess_amount, 5.0)
        wizard.action_seller_close()
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.cash_on_hand, -5.0)
        notes = sheet.message_ids.filtered(
            lambda message: "exceed" in (message.body or "")
        )
        self.assertEqual(len(notes), 1)
        self.assertIn("5.00", notes.body)

    def test_close_without_excess_leaves_no_note(self):
        """Without an excess, the close MUST NOT post the excess note."""
        sheet = self._create_sheet(cash=40.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 0.0, "deposit_line_ids": [self._deposit_line(40.0)]}
        )
        wizard.action_seller_close()
        self.assertFalse(
            sheet.message_ids.filtered(lambda message: "exceed" in (message.body or ""))
        )

    def test_commission_check_ignores_the_new_deposits(self):
        """The cash-kept cap MUST count only deposits loaded before the wizard."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 5.0, "deposit_line_ids": [self._deposit_line(38.0)]}
        )
        wizard.action_seller_close()
        self.assertEqual(sheet.commission_withheld, 5.0)
        self.assertEqual(sheet.cash_on_hand, -3.0)

    def test_commission_check_still_counts_earlier_deposits(self):
        """Keeping more than collected minus earlier deposits MUST still refuse."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        self._add_deposit(sheet, 38.0)
        wizard = self._open_wizard(sheet)
        wizard.commission_withheld = 5.0
        with self.assertRaises(UserError) as ctx:
            wizard.action_seller_close()
        self.assertIn("cash collected", str(ctx.exception))
        self._assert_still_open(sheet)

    def test_refused_close_saves_no_deposit(self):
        """When the close is refused, the wizard's deposits MUST NOT be saved."""
        sheet = self._create_sheet(cash=40.0)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {"commission_withheld": 6.0, "deposit_line_ids": [self._deposit_line(20.0)]}
        )
        with self.assertRaises(UserError):
            wizard.action_seller_close()
        self._assert_still_open(sheet)
        self.assertFalse(self._new_deposits(sheet))

    def test_deposit_without_slip_is_refused(self):
        """A deposit line MUST carry the slip, or the close is refused."""
        sheet = self._create_sheet(cash=40.0)
        wizard = self._open_wizard(sheet)
        wizard.write(
            {
                "commission_withheld": 0.0,
                "deposit_line_ids": [self._deposit_line(20.0, slip=False)],
            }
        )
        with self.assertRaises(UserError) as ctx:
            wizard.action_seller_close()
        self.assertIn("slip", str(ctx.exception))
        self._assert_still_open(sheet)
        self.assertFalse(self._new_deposits(sheet))

    def test_deposit_without_number_or_amount_is_refused(self):
        """A deposit line MUST have a slip number and an amount above zero."""
        sheet = self._create_sheet(cash=40.0)
        wizard = self._open_wizard(sheet)
        for line in (self._deposit_line(20.0, number=" "), self._deposit_line(0.0)):
            wizard.write(
                {
                    "commission_withheld": 0.0,
                    "deposit_line_ids": [Command.clear(), line],
                }
            )
            with self.assertRaises(UserError):
                wizard.action_seller_close()
            self._assert_still_open(sheet)
        self.assertFalse(self._new_deposits(sheet))

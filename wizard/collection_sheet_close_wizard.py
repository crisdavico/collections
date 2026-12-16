# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import base64
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_amount


class CollectionSheetCloseWizard(models.TransientModel):
    """Seller Close from the form: ask the cash kept and the cash deposited.

    Whatever the deposits and the commission kept do not cover goes to
    administration; that amount is computed, never typed.
    """

    _name = "collection.sheet.close.wizard"
    _description = "Seller Close Cash Declaration"

    sheet_id = fields.Many2one(
        comodel_name="collection.sheet",
        required=True,
        ondelete="cascade",
    )
    currency_id = fields.Many2one(related="sheet_id.currency_id")
    cash_collected = fields.Monetary(
        related="sheet_id.cash_collected",
        currency_field="currency_id",
    )
    cash_banked = fields.Monetary(
        related="sheet_id.cash_banked",
        string="Already Deposited",
        currency_field="currency_id",
    )
    commission_amount = fields.Monetary(
        related="sheet_id.commission_amount",
        currency_field="currency_id",
    )
    commission_withheld = fields.Monetary(
        string="Commission Kept From Cash",
        currency_field="currency_id",
        help="Cash the seller kept as commission, zero if none.",
    )
    deposit_line_ids = fields.One2many(
        comodel_name="collection.sheet.close.wizard.deposit",
        inverse_name="wizard_id",
        string="New Deposits",
    )
    new_deposit_total = fields.Monetary(
        compute="_compute_cash_split",
        currency_field="currency_id",
    )
    cash_to_administration = fields.Monetary(
        compute="_compute_cash_split",
        string="To Administration",
        currency_field="currency_id",
        help="Cash collected minus every deposit and the commission kept.",
    )
    excess_amount = fields.Monetary(
        compute="_compute_cash_split",
        currency_field="currency_id",
        help="How much the deposits and the commission kept exceed the cash.",
    )

    @api.depends(
        "cash_collected",
        "cash_banked",
        "commission_withheld",
        "deposit_line_ids.amount",
    )
    def _compute_cash_split(self):
        for wizard in self:
            currency = wizard.currency_id
            new_total = sum(wizard.deposit_line_ids.mapped("amount"))
            remaining = (
                (wizard.cash_collected or 0.0)
                - (wizard.cash_banked or 0.0)
                - new_total
                - (wizard.commission_withheld or 0.0)
            )
            if currency:
                new_total = currency.round(new_total)
                remaining = currency.round(remaining)
            wizard.new_deposit_total = new_total
            wizard.cash_to_administration = remaining
            wizard.excess_amount = max(-remaining, 0.0)

    def action_deposit_the_rest(self):
        """Add a deposit line for the cash still to hand in, then reopen."""
        self.ensure_one()
        currency = self.currency_id or self.env.company.currency_id
        remaining = self.cash_to_administration
        if currency.compare_amounts(remaining, 0.0) <= 0:
            raise UserError(
                _(
                    "There is no cash left to deposit: the deposits and the "
                    "commission withheld already cover all the cash.\n\n"
                    "Lower one of them if the seller still has cash to hand in."
                )
            )
        self.write({"deposit_line_ids": [fields.Command.create({"amount": remaining})]})
        return {
            "type": "ir.actions.act_window",
            "name": _("Seller Close"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def action_seller_close(self):
        """Close and declare the commission kept, then save the new deposits.

        The close runs first so its commission-kept cap counts only the
        deposits loaded before the wizard; one transaction holds both, so a
        refused close saves no deposit.
        """
        self.ensure_one()
        sheet = self.sheet_id
        if self.deposit_line_ids:
            self.deposit_line_ids._check_ready()
            sheet.company_id._assert_new_work(sheet.seller_id, "seller_deposit")
        sheet.action_seller_close(commission_withheld=self.commission_withheld)
        for line in self.deposit_line_ids:
            line._create_seller_deposit(sheet)
        currency = sheet.currency_id
        if (
            self.deposit_line_ids
            and currency.compare_amounts(sheet.cash_on_hand, 0.0) < 0
        ):
            sheet.message_post(
                body=_(
                    "Seller deposits and the commission kept exceed the cash "
                    "collected by %(amount)s.",
                    amount=format_amount(self.env, -sheet.cash_on_hand, currency),
                ),
                subtype_xmlid="mail.mt_note",
            )
        return {"type": "ir.actions.act_window_close"}


class CollectionSheetCloseWizardDeposit(models.TransientModel):
    """One bank deposit the seller declares while closing."""

    _name = "collection.sheet.close.wizard.deposit"
    _description = "Seller Close Deposit"

    wizard_id = fields.Many2one(
        comodel_name="collection.sheet.close.wizard",
        required=True,
        ondelete="cascade",
    )
    currency_id = fields.Many2one(related="wizard_id.currency_id")
    amount = fields.Monetary(currency_field="currency_id")
    voucher_number = fields.Char(string="Slip Number")
    voucher_date = fields.Date(
        string="Deposit Date",
        default=fields.Date.context_today,
    )
    attachment = fields.Binary(string="Deposit Slip")
    attachment_name = fields.Char()

    @api.private
    def _check_ready(self):
        """Refuse a line without amount, slip number, date or slip file.

        :raise UserError: naming the first missing piece.
        """
        for line in self:
            currency = line.currency_id or self.env.company.currency_id
            if currency.compare_amounts(line.amount, 0.0) <= 0:
                raise UserError(
                    _(
                        "One of the deposits has no amount.\n\n"
                        "Enter an amount greater than zero, or delete the line."
                    )
                )
            if not (line.voucher_number or "").strip():
                raise UserError(
                    _(
                        "One of the deposits has no slip number.\n\n"
                        "Enter the number printed on the deposit slip."
                    )
                )
            if not line.voucher_date:
                raise UserError(
                    _(
                        "One of the deposits has no date.\n\n"
                        "Enter the date printed on the deposit slip."
                    )
                )
            if not line.attachment:
                raise UserError(
                    _(
                        "One of the deposits has no deposit slip, which is needed to "
                        "review it.\n\n"
                        "Attach a photo or a PDF of the slip."
                    )
                )

    @api.private
    def _create_seller_deposit(self, sheet):
        """Create the seller_deposit voucher the same way create_seller_deposit does.

        The slip is a reviewable proof, so the voucher stays
        ``validated_seller`` until Document Review approves it.
        """
        self.ensure_one()
        voucher = self.env["collection.voucher"].create(
            {
                "seller_id": sheet.seller_id.id,
                "company_id": sheet.company_id.id,
                "document_type": "seller_deposit",
                "document_id": f"sd-{uuid.uuid4().hex}",
                "amount": self.amount,
                "voucher_number": self.voucher_number.strip(),
                "voucher_date": self.voucher_date,
                "sheet_id": sheet.id,
                "state": "validated_seller",
            }
        )
        voucher.message_post(
            body=_("Payment proof attached."),
            message_type="notification",
            attachments=[
                (
                    self.attachment_name or _("deposit_slip"),
                    base64.b64decode(self.attachment),
                )
            ],
        )
        return voucher

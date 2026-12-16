# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.tools.translate import _

from odoo.addons.base.models.ir_model import MODULE_UNINSTALL_FLAG

from .collection_common import (
    ADMIN_EDITABLE_SHEET_STATES,
    CONFIRMED_SHEET_STATE,
    DRAFT_SHEET_STATES,
    FROZEN_SHEET_STATES,
    ConnectorDataStaleError,
    is_privileged,
    privileged,
    raise_if_create_vals_frozen,
    sanitize_voucher_commands,
)

_FROZEN_FIELDS = frozenset(
    {"line_ids", "voucher_ids", "receipt_ids", "partner_id", "sheet_id"}
)
# What an agent request wrote; only the allocation tool records it.
_REQUEST_FIELDS = frozenset({"request_id", "content_hash", "request_log"})


class CollectionAllocation(models.Model):
    _name = "collection.allocation"
    _description = "Collection Allocation"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "id desc"

    name = fields.Char(
        string="Reference",
        required=True,
        copy=False,
        readonly=True,
        default="/",
    )
    sheet_id = fields.Many2one(
        comodel_name="collection.sheet",
        string="Collection Sheet",
        required=True,
        ondelete="restrict",
        index=True,
    )
    sheet_state = fields.Selection(related="sheet_id.state", string="Sheet Status")
    partner_id = fields.Many2one(
        comodel_name="res.partner",
        string="Customer",
        required=True,
        tracking=True,
        ondelete="restrict",
        index=True,
    )
    seller_id = fields.Many2one(
        related="sheet_id.seller_id",
        store=True,
    )
    company_id = fields.Many2one(
        related="sheet_id.company_id",
        store=True,
        required=True,
        precompute=True,
        index=True,
    )
    currency_id = fields.Many2one(
        comodel_name="res.currency",
        string="Currency",
        required=True,
        default=lambda self: self.env.company.currency_id,
    )
    state = fields.Selection(
        selection=[
            ("draft", "Draft"),
            ("confirmed", "Confirmed"),
        ],
        default="draft",
        required=True,
        tracking=True,
        copy=False,
        group_expand=True,
    )
    revision = fields.Integer(default=1, required=True)
    voucher_ids = fields.One2many(
        comodel_name="collection.voucher",
        inverse_name="allocation_id",
        string="Vouchers",
    )
    voucher_count = fields.Integer(compute="_compute_voucher_count")
    line_ids = fields.One2many(
        comodel_name="collection.allocation.line",
        inverse_name="allocation_id",
        string="Lines",
    )
    receipt_ids = fields.One2many(
        comodel_name="collection.receipt",
        inverse_name="allocation_id",
        string="Receipts",
    )
    request_id = fields.Char(
        copy=False,
        readonly=True,
        index=True,
        help="The agent request that last wrote this allocation.",
    )
    content_hash = fields.Char(
        copy=False,
        readonly=True,
        help="Hash of the vouchers and receipts that request sent.",
    )
    request_log = fields.Json(
        copy=False,
        readonly=True,
        help="Every agent request that wrote this allocation, by request id: "
        "the revision it made, its content hash and the totals it answered "
        "with, so a retried request gets its first answer back.",
    )
    total_vouchers = fields.Monetary(
        compute="_compute_total_vouchers",
        store=True,
        tracking=True,
        currency_field="currency_id",
        help="Money collected for this customer: the receipt values on its "
        "receipts, plus the full amount of each voucher pointing here whose "
        "money was never placed on a receipt.",
    )
    total_applied = fields.Monetary(
        compute="_compute_totals",
        store=True,
        tracking=True,
        currency_field="currency_id",
    )
    total_debt = fields.Monetary(
        compute="_compute_totals",
        store=True,
        tracking=True,
        currency_field="currency_id",
    )
    total_invoices = fields.Monetary(
        compute="_compute_totals",
        store=True,
        tracking=True,
        currency_field="currency_id",
    )
    total_quotations = fields.Monetary(
        compute="_compute_totals",
        store=True,
        tracking=True,
        currency_field="currency_id",
    )
    residual = fields.Monetary(
        compute="_compute_totals",
        store=True,
        tracking=True,
        currency_field="currency_id",
    )
    reviewed_by = fields.Many2one(
        comodel_name="res.users",
        copy=False,
    )
    reviewed_at = fields.Datetime(copy=False)

    _sheet_partner_uniq = models.Constraint(
        "UNIQUE(sheet_id, partner_id)",
        "This customer already has an allocation on this collection "
        "sheet.\n\n"
        "Open that allocation and add the vouchers or debts there.",
    )
    _request_id_uniq = models.Constraint(
        "UNIQUE(request_id)",
        "Allocation request id must be unique.",
    )

    @api.depends(
        "receipt_ids.value_ids.amount",
        "voucher_ids.amount",
        "voucher_ids.receipt_value_ids",
        "voucher_ids.replaced_amount",
    )
    def _compute_total_vouchers(self):
        """Collected money: where the receipt values put it, else the pointer.

        ``voucher.allocation_id`` names a single owner, so it cannot count a
        voucher split across customers on one sheet, nor a remittance (which
        never gets an owner) placed on a customer's receipt. Receipt values
        can, and cash replacement only swaps the voucher behind a value, so
        the sum is unchanged by it.

        A voucher with no receipt value at all and no replaced cash never
        had its money placed on a receipt: an allocation built in the UI, or
        before receipts exist. Only such a voucher counts, in full, on the
        allocation it points at. A voucher that has values counts only
        through them, so the part left off every receipt is unassigned money
        and nobody's collected money. A cash voucher whose values were all
        replaced counts nowhere: the replacing voucher's values carry it.
        """
        for allocation in self:
            total = sum(
                value.amount or 0.0 for value in allocation.receipt_ids.value_ids
            )
            for voucher in allocation.voucher_ids:
                if voucher.receipt_value_ids or voucher.replaced_amount:
                    continue
                total += voucher.amount or 0.0
            allocation.total_vouchers = total

    @api.depends(
        "line_ids.amount_applied",
        "line_ids.invoice_balance",
        "line_ids.document_kind",
    )
    def _compute_totals(self):
        for allocation in self:
            total_applied = sum(
                line.amount_applied or 0.0 for line in allocation.line_ids
            )
            total_invoices = 0.0
            total_quotations = 0.0
            total_debt = 0.0
            for line in allocation.line_ids:
                balance = line.invoice_balance or 0.0
                total_debt += balance
                if line.document_kind == "quotation":
                    total_quotations += balance
                else:
                    total_invoices += balance
            allocation.total_applied = total_applied
            allocation.total_debt = total_debt
            allocation.total_invoices = total_invoices
            allocation.total_quotations = total_quotations
            allocation.residual = total_debt - total_applied

    @api.depends("voucher_ids")
    def _compute_voucher_count(self):
        for allocation in self:
            allocation.voucher_count = len(allocation.voucher_ids)

    @api.model
    @api.private
    def _fetch_customer_debt(self, sheet, partner):
        """Formatted connector debt of the sheet seller's customer, or None.

        A connector that cannot answer leaves the debt empty, except when its
        data is too old: that error reaches the operator instead of an empty
        list that would read as "nothing owed".
        """
        if not sheet or not partner:
            return None
        company = sheet.company_id or self.env.company
        connector = company.collection_connector_id
        if not connector or not connector.active:
            return None
        binding = self.env["collection.connector.customer.binding"].search(
            [
                ("connector_id", "=", connector.id),
                ("partner_id", "=", partner.id),
            ],
            limit=1,
        )
        if not binding:
            return None
        # The code names this one customer where a DNI two customers share does
        # not; an all-digit code that also ends another code falls back to the
        # identification.
        queries = dict.fromkeys(
            query for query in (binding.customer_code, binding.identification) if query
        )
        for query in queries:
            try:
                return connector.with_company(company).get_customer_debt(
                    sheet.seller_id.id, query
                )
            except ConnectorDataStaleError:
                raise
            except UserError:
                continue
        return None

    @api.model
    @api.private
    def _prepare_customer_debt_lines(self, sheet, partner):
        """Map outstanding ERP invoices to allocation line vals (applied 0)."""
        debt = self._fetch_customer_debt(sheet, partner) or {}
        return [
            self._customer_debt_line_vals(invoice)
            for invoice in debt.get("invoices") or []
        ]

    @api.model
    @api.private
    def _customer_debt_line_vals(self, invoice):
        """Map one ERP invoice dict to allocation line vals (applied 0)."""
        return {
            "external_invoice_id": invoice.get("external_invoice_id") or False,
            "invoice_number": invoice.get("number") or False,
            "issue_date": invoice.get("issue_date") or False,
            "due_date": invoice.get("due_date") or False,
            "invoice_amount": invoice.get("amount") or 0.0,
            "invoice_balance": invoice.get("balance") or 0.0,
            "invoice_amount_untaxed": invoice.get("amount_untaxed") or 0.0,
            "invoice_state": invoice.get("state") or False,
            "amount_applied": 0.0,
            "document_kind": (
                invoice.get("document_kind")
                if invoice.get("document_kind") in ("invoice", "quotation")
                else "invoice"
            ),
        }

    @api.onchange("partner_id", "sheet_id")
    def _onchange_customer_debt_lines(self):
        if self.state == "confirmed":
            return
        line_vals = self._prepare_customer_debt_lines(self.sheet_id, self.partner_id)
        self.line_ids = [Command.clear()] + [Command.create(vals) for vals in line_vals]

    @api.model_create_multi
    def create(self, vals_list):
        raise_if_create_vals_frozen(
            self.env, vals_list, self._frozen_allocation_error_message()
        )
        if any(_REQUEST_FIELDS & set(vals) for vals in vals_list):
            self._raise_unless_request_writer()
        sequence = self.env["ir.sequence"]
        for vals in vals_list:
            if "voucher_ids" in vals:
                vals["voucher_ids"] = sanitize_voucher_commands(vals["voucher_ids"])
            sheet = self.env["collection.sheet"].browse(vals.get("sheet_id") or [])
            if "line_ids" not in vals:
                partner = self.env["res.partner"].browse(vals.get("partner_id") or [])
                line_vals = self._prepare_customer_debt_lines(sheet, partner)
                vals["line_ids"] = [Command.create(item) for item in line_vals]
            if vals.get("name", "/") in (False, "/", "New"):
                company_id = self.env.company.id
                if sheet.company_id:
                    company_id = sheet.company_id.id
                vals["name"] = (
                    sequence.with_company(company_id).next_by_code(
                        "collection.allocation"
                    )
                    or "/"
                )
        return super().create(vals_list)

    def write(self, vals):
        if not self:
            return True
        if _FROZEN_FIELDS & set(vals) and self._membership_is_frozen():
            self._raise_membership_frozen()
        if _REQUEST_FIELDS & set(vals):
            self._raise_unless_request_writer()
        if "voucher_ids" in vals:
            vals = dict(vals)
            vals["voucher_ids"] = sanitize_voucher_commands(vals["voucher_ids"])
        if "state" in vals and not is_privileged("collection_allocation_audited_state"):
            raise UserError(
                _(
                    "The allocation state cannot be changed by hand because it "
                    "follows its collection sheet.\n\n"
                    "Close, cancel or reopen the sheet instead."
                )
            )
        if "line_ids" in vals:
            return self.env["collection.allocation.line"]._write_line_batch(
                self, lambda: super(CollectionAllocation, self).write(vals)
            )
        return super().write(vals)

    @api.model
    @api.private
    def _raise_unless_request_writer(self):
        """Only the agent allocation flow records what a request wrote."""
        if not is_privileged("collection_allocation_request"):
            raise UserError(
                _("Allocation request fields can only be written by the agent flow.")
            )

    @api.model
    @api.private
    def _frozen_allocation_error_message(self):
        return _(
            "The allocations of a closed or cancelled collection sheet "
            "cannot be changed.\n\n"
            "Use the Reset to Open button on the sheet first."
        )

    @api.private
    def _raise_membership_frozen(self):
        """Raise the membership-freeze error that matches why ``self`` is frozen."""
        if any(allocation.state == "confirmed" for allocation in self):
            raise UserError(
                _(
                    "This allocation cannot be changed because it was confirmed "
                    "when its collection sheet was closed.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        raise UserError(self._frozen_allocation_error_message())

    @api.private
    def _membership_is_frozen(self):
        return any(
            allocation.state == "confirmed"
            or allocation.sheet_id.state in FROZEN_SHEET_STATES
            for allocation in self
        )

    def unlink(self):
        if not self:
            return True
        # Refuse before any child is touched. The database does not cascade
        # receipt values, so the children that may go are removed here,
        # through the ORM and their own guards.
        if not self.env.context.get(MODULE_UNINSTALL_FLAG):
            self._unlink_except_frozen_or_issued()
        with privileged("collection_allocation_parent_unlink"):
            vouchers = self.voucher_ids
            if vouchers:
                vouchers.write({"allocation_id": False})
            self.receipt_ids.unlink()
            return super().unlink()

    @api.constrains("partner_id", "voucher_ids")
    def _check_voucher_partners(self):
        for allocation in self:
            if not allocation.voucher_ids:
                continue
            partners = allocation.voucher_ids.partner_id
            if partners != allocation.partner_id:
                raise ValidationError(
                    _(
                        "The allocation has vouchers of another customer.\n\n"
                        "Remove those vouchers from the allocation, or correct their "
                        "customer."
                    )
                )

    @api.constrains("sheet_id", "voucher_ids")
    def _check_voucher_sheets(self):
        for allocation in self:
            if not allocation.voucher_ids:
                continue
            sheets = allocation.voucher_ids.sheet_id
            if sheets != allocation.sheet_id:
                raise ValidationError(
                    _(
                        "The allocation and its vouchers are on different collection "
                        "sheets.\n\n"
                        "Move the voucher to the allocation's sheet, or remove it "
                        "from the allocation."
                    )
                )

    @api.constrains("company_id", "voucher_ids")
    def _check_voucher_companies(self):
        for allocation in self:
            if not allocation.voucher_ids:
                continue
            companies = allocation.voucher_ids.company_id
            if companies != allocation.company_id:
                raise ValidationError(
                    _(
                        "The allocation has vouchers of another company.\n\n"
                        "Remove those vouchers from the allocation."
                    )
                )

    @api.constrains("state", "sheet_id")
    def _check_sheet_state_iff(self):
        # Runs from ``write`` (``_validate_fields``), so a write issued inside
        # the scope is checked while the scope holds; Close/Cancel/Reinstate
        # re-run it after both state writes, outside the scope.
        if is_privileged("collection_allocation_audited_state"):
            return
        for allocation in self:
            sheet = allocation.sheet_id
            if not sheet:
                continue
            if allocation.state == "draft" and sheet.state not in DRAFT_SHEET_STATES:
                raise ValidationError(
                    _(
                        "A draft allocation can only be on an open, submitted, "
                        "proposal or cancelled collection sheet.\n\n"
                        "Choose another sheet, or use the Reset to Open button on "
                        "this one first."
                    )
                )
            if allocation.state == "confirmed" and sheet.state != CONFIRMED_SHEET_STATE:
                raise ValidationError(
                    _(
                        "A confirmed allocation can only be on a closed collection "
                        "sheet.\n\n"
                        "Close the sheet to confirm its allocations."
                    )
                )

    @api.ondelete(at_uninstall=False)
    def _unlink_except_frozen_or_issued(self):
        """Only a draft allocation of an editable sheet goes.

        Proposal, closed and cancelled sheets are frozen (only open sheets
        can be deleted, Document Review stops after submitted). Issued
        receipts were sent to the ERP.
        """
        if any(allocation.state == "confirmed" for allocation in self):
            raise UserError(
                _(
                    "This allocation cannot be deleted because it was confirmed "
                    "when its collection sheet was closed.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        if any(
            allocation.sheet_id.state not in ADMIN_EDITABLE_SHEET_STATES
            for allocation in self
        ):
            raise UserError(
                _(
                    "This allocation cannot be deleted because its collection "
                    "sheet is no longer open or submitted.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        receipts = self.receipt_ids
        if any(
            receipt.state == "issued" or receipt.external_receipt_id
            for receipt in receipts
        ):
            raise UserError(
                _(
                    "This allocation cannot be deleted because it has issued "
                    "collection receipts.\n\n"
                    "Issued receipts are final, so the allocation must stay."
                )
            )

    @api.private
    def _ensure_saved_allocation(self):
        self.ensure_one()
        if isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0:
            raise UserError(
                _(
                    "This action needs a saved collection allocation.\n\n"
                    "Save the changes and try again."
                )
            )

    @api.private
    def _receipt_get_or_create(self, document_kind):
        """Return the receipt of ``document_kind``, creating it when missing."""
        self.ensure_one()
        receipt = self.receipt_ids.filtered(
            lambda row, kind=document_kind: row.document_kind == kind
        )[:1]
        if receipt:
            return receipt
        return self.env["collection.receipt"].create(
            {"allocation_id": self.id, "document_kind": document_kind}
        )

    def action_open_debt_picker(self):
        self.ensure_one()
        self._ensure_writable_debt_picker()
        picker = self.env["collection.allocation.debt.picker"].create(
            {"allocation_id": self.id}
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Add Debt"),
            "res_model": "collection.allocation.debt.picker",
            "res_id": picker.id,
            "view_mode": "form",
            "target": "new",
        }

    @api.private
    def _missing_customer_debt_lines(self, debt=None):
        """Outstanding ERP invoices not already snapshotted on this allocation.

        ``debt`` is a formatted connector answer already fetched by the caller;
        without it the connector is read here.
        """
        self.ensure_one()
        if debt is None:
            debt = self._fetch_customer_debt(self.sheet_id, self.partner_id)
        existing = {
            line.external_invoice_id
            for line in self.line_ids
            if line.external_invoice_id
        }
        return [
            vals
            for vals in (
                self._customer_debt_line_vals(invoice)
                for invoice in (debt or {}).get("invoices") or []
            )
            if vals.get("external_invoice_id") not in existing
        ]

    @api.private
    def _insert_selected_debt_lines(self, invoices):
        """Append selected connector debts as zero-applied snapshots."""
        self.ensure_one()
        self._ensure_writable_debt_picker()
        existing = {
            line.external_invoice_id
            for line in self.line_ids
            if line.external_invoice_id
        }
        commands = []
        for invoice in invoices or []:
            vals = self._customer_debt_line_vals(invoice)
            external_id = vals.get("external_invoice_id")
            if not external_id or external_id in existing:
                continue
            commands.append(Command.create(vals))
            existing.add(external_id)
        if commands:
            self.write({"line_ids": commands})

    @api.private
    def _ensure_writable_debt_picker(self):
        self.ensure_one()
        self._ensure_saved_allocation()
        if self._membership_is_frozen():
            self._raise_membership_frozen()

    def action_open_vouchers(self):
        self.ensure_one()
        self._ensure_saved_allocation()
        return {
            "type": "ir.actions.act_window",
            "name": _("Vouchers"),
            "res_model": "collection.voucher",
            "view_mode": "list,kanban,form",
            "domain": [("allocation_id", "=", self.id)],
            "context": {
                "default_allocation_id": self.id,
                "default_partner_id": self.partner_id.id,
                "default_sheet_id": self.sheet_id.id,
            },
        }

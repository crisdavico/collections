# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import format_amount
from odoo.tools.translate import _

from .collection_common import (
    DOCUMENT_KIND_SELECTION,
    is_privileged,
    privileged,
    raise_if_create_vals_frozen,
    raise_if_sheet_frozen,
    record_id,
)

# Fields that move money between an allocation's receipts.
_RECEIPT_CAP_FIELDS = frozenset({"amount_applied", "document_kind", "allocation_id"})
# Opened by the allocation and sheet writes that save several lines at once:
# their line writes skip the receipt cap and the parent checks the end state.
LINE_BATCH_SCOPE = "collection_allocation_line_batch"


class CollectionAllocationLine(models.Model):
    _name = "collection.allocation.line"
    _description = "Collection Allocation Line"
    _order = "due_date, invoice_number"

    allocation_id = fields.Many2one(
        comodel_name="collection.allocation",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sheet_id = fields.Many2one(
        related="allocation_id.sheet_id",
        store=True,
        index=True,
    )
    partner_id = fields.Many2one(
        related="allocation_id.partner_id",
        string="Customer",
        store=True,
        readonly=True,
    )
    currency_id = fields.Many2one(
        related="allocation_id.currency_id",
        store=True,
    )
    company_id = fields.Many2one(
        related="allocation_id.company_id",
        store=True,
        required=True,
        precompute=True,
        index=True,
    )
    external_invoice_id = fields.Char(required=True)
    document_kind = fields.Selection(
        selection=list(DOCUMENT_KIND_SELECTION),
        default="invoice",
        required=True,
    )
    invoice_number = fields.Char()
    issue_date = fields.Date()
    due_date = fields.Date()
    invoice_amount = fields.Monetary(currency_field="currency_id")
    invoice_balance = fields.Monetary(currency_field="currency_id")
    # Untaxed part of invoice_amount from the connector (the seller commission
    # base); 0 on lines stored before the connector gave it.
    invoice_amount_untaxed = fields.Monetary(currency_field="currency_id")
    invoice_state = fields.Char()
    # ERP balance when this line was created (create defaults it to
    # invoice_balance); an MCP amendment keeps it for a document the
    # allocation already applied. The base of the real open amount
    # (_open_amounts); never refreshed.
    erp_balance_base = fields.Monetary(
        string="ERP Balance Base",
        currency_field="currency_id",
    )
    amount_applied = fields.Monetary(
        required=True,
        default=0.0,
        currency_field="currency_id",
    )

    _amount_applied_positive = models.Constraint(
        "CHECK(amount_applied >= 0)",
        "The applied amount cannot be negative.\n\n"
        "Enter zero to apply nothing to the document.",
    )
    _allocation_invoice_uniq = models.Constraint(
        "UNIQUE(allocation_id, external_invoice_id)",
        "This document is already on the allocation.\n\n"
        "Change the applied amount on its existing line instead of "
        "adding it again.",
    )

    def init(self):
        """Lines stored before the base existed take their snapshot balance."""
        self.env.cr.execute(
            "UPDATE collection_allocation_line SET erp_balance_base = invoice_balance"
            " WHERE erp_balance_base IS NULL"
        )

    @api.model
    @api.private
    def _open_amounts(
        self, balances, company=None, exclude_allocation=False, before_sheet=False
    ):
        """Real open amount per external document, given its ERP balance now.

        ``open = max(0, min(balance, base - applied))`` over the applied lines
        of non-cancelled sheets of ``company``: ``base`` is the largest
        ``erp_balance_base`` among them, ``applied`` their sum. While the ERP
        does not show those applications its balance is still ``base``; once
        it does, it is ``base - applied``. Either way the answer is the same,
        so the "Entered in the ERP" mark and the snapshot refresh time never
        change it. A payment typed into the ERP outside the sheets while a
        sheet's receipt is pending makes it higher than the truth by the
        smaller of the two (accepted limit).

        :param balances: ``{external_invoice_id: ERP balance}``.
        :param exclude_allocation: an allocation id left out (the one amended).
        :param before_sheet: count only sheets with a lower id (the Planilla).
        """
        ids = [external_id for external_id in balances if external_id]
        if not ids:
            return {}
        company = company or self.env.company
        domain = [
            ("external_invoice_id", "in", ids),
            ("company_id", "=", company.id),
            ("sheet_id.state", "!=", "cancelled"),
            ("amount_applied", ">", 0.0),
        ]
        if exclude_allocation:
            domain.append(("allocation_id", "!=", exclude_allocation))
        if before_sheet:
            domain.append(("sheet_id", "<", before_sheet))
        applied = {
            external_id: (total or 0.0, base or 0.0)
            for external_id, total, base in self._read_group(
                domain,
                groupby=["external_invoice_id"],
                aggregates=["amount_applied:sum", "erp_balance_base:max"],
            )
        }
        currency = company.currency_id
        result = {}
        for external_id in ids:
            balance = balances[external_id] or 0.0
            if external_id in applied:
                total, base = applied[external_id]
                balance = min(balance, base - total)
            result[external_id] = currency.round(max(balance, 0.0))
        return result

    @api.model_create_multi
    def create(self, vals_list):
        raise_if_create_vals_frozen(
            self.env,
            vals_list,
            self._frozen_line_error_message(),
            field="allocation_id",
            comodel="collection.allocation",
        )
        for vals in vals_list:
            if "erp_balance_base" not in vals:
                vals["erp_balance_base"] = vals.get("invoice_balance") or 0.0
        if is_privileged(LINE_BATCH_SCOPE):
            return super().create(vals_list)
        allocations = self.env["collection.allocation"].browse(
            {record_id(vals.get("allocation_id")) for vals in vals_list} - {False}
        )
        before = self._receipt_applied_totals(allocations)
        lines = super().create(vals_list)
        self._check_receipts_within_values(allocations, before)
        return lines

    def write(self, vals):
        self._raise_if_sheet_frozen()
        if not _RECEIPT_CAP_FIELDS & set(vals) or is_privileged(LINE_BATCH_SCOPE):
            return super().write(vals)
        allocations = self.allocation_id
        if vals.get("allocation_id"):
            allocations |= allocations.browse(record_id(vals["allocation_id"]))
        before = self._receipt_applied_totals(allocations)
        result = super().write(vals)
        self._check_receipts_within_values(allocations, before)
        return result

    @api.ondelete(at_uninstall=False)
    def _unlink_if_sheet_frozen(self):
        if is_privileged("collection_allocation_parent_unlink"):
            return
        self._raise_if_sheet_frozen()

    @api.model
    @api.private
    def _frozen_line_error_message(self):
        return _(
            "The applied debts of a closed or cancelled collection sheet "
            "cannot be changed.\n\n"
            "Use the Reset to Open button on the sheet first."
        )

    @api.private
    def _raise_if_sheet_frozen(self):
        raise_if_sheet_frozen(self.sheet_id, self._frozen_line_error_message())

    @api.private
    def _invoice_label(self):
        self.ensure_one()
        return self.invoice_number or self.external_invoice_id or ""

    @api.constrains("amount_applied", "invoice_balance")
    def _check_applied_within_invoice_balance(self):
        """A line MUST NOT apply more than the balance it snapshotted."""
        for line in self:
            currency = line.company_id.currency_id
            applied = line.amount_applied or 0.0
            if currency.compare_amounts(applied, 0.0) <= 0:
                continue
            if currency.compare_amounts(applied, line.invoice_balance or 0.0) > 0:
                raise ValidationError(
                    _(
                        "Document %(invoice)s cannot take %(applied)s because its "
                        "invoice balance is %(balance)s.\n\n"
                        "Lower the applied amount to the balance or less.",
                        invoice=line._invoice_label(),
                        applied=format_amount(self.env, applied, currency),
                        balance=format_amount(
                            self.env, line.invoice_balance or 0.0, currency
                        ),
                    )
                )

    @api.constrains("amount_applied", "external_invoice_id", "invoice_balance")
    def _check_invoice_not_over_applied(self):
        """One ERP document MUST NOT be applied above its balance overall.

        Counts every allocation of the company whose sheet is not cancelled
        (draft and confirmed alike, as the MCP tool does), and caps the total
        at the largest balance any of those lines snapshotted. Balances only
        fall as payments land, so the largest is the oldest snapshot, and the
        cap holds whether or not the ERP already registered the earlier
        applications. Cancelled sheets free the document; Reinstate checks
        again. Lines applying nothing are never refused.
        """
        lines = self.filtered(
            lambda line: line.external_invoice_id
            and line.sheet_id.state != "cancelled"
            and line.company_id.currency_id.compare_amounts(
                line.amount_applied or 0.0, 0.0
            )
            > 0
        )
        if not lines:
            return
        groups = self._read_group(
            [
                ("company_id", "in", lines.company_id.ids),
                (
                    "external_invoice_id",
                    "in",
                    list(set(lines.mapped("external_invoice_id"))),
                ),
                ("sheet_id.state", "!=", "cancelled"),
            ],
            groupby=["company_id", "external_invoice_id"],
            aggregates=["amount_applied:sum", "invoice_balance:max"],
        )
        totals = {
            (company.id, external_id): (applied or 0.0, balance or 0.0)
            for company, external_id, applied, balance in groups
        }
        for line in lines:
            applied, balance = totals.get(
                (line.company_id.id, line.external_invoice_id), (0.0, 0.0)
            )
            if line.company_id.currency_id.compare_amounts(applied, balance) > 0:
                raise ValidationError(
                    _(
                        "Document %(invoice)s has %(applied)s applied across all "
                        "collection sheets, more than its available invoice balance "
                        "of %(balance)s.\n\n"
                        "Lower the applied amount here, or on the other sheets that "
                        "pay this document.",
                        invoice=line._invoice_label(),
                        applied=format_amount(
                            self.env, applied, line.company_id.currency_id
                        ),
                        balance=format_amount(
                            self.env, balance, line.company_id.currency_id
                        ),
                    )
                )

    @api.model
    @api.private
    def _write_line_batch(self, allocations, write):
        """Run ``write`` (a parent save of several lines) under one receipt cap.

        A form save sends one command per edited line, so moving an amount
        between two documents would otherwise be judged halfway through.
        The lines keep what the user typed: receipts they raise past their
        values are funded from the allocation's other receipts first.
        """
        before = self._receipt_applied_totals(allocations)
        with privileged(LINE_BATCH_SCOPE):
            result = write()
        self._fund_raised_receipts(allocations, before)
        self._check_receipts_within_values(allocations, before)
        return result

    @api.model
    @api.private
    def _fund_raised_receipts(self, allocations, before):
        """Move spare receipt money onto the receipts a save raised past their values.

        A receipt whose applications rose above its values takes the missing
        money from the money on account of the allocation's other receipts,
        as slices of the same vouchers (invoice before quotation). Only draft
        receipts give or take money, and a voucher in a cash swap never
        moves. Money is never taken from another allocation: what the
        allocation cannot cover is left to ``_check_receipts_within_values``,
        which refuses the save. A circuit without a receipt yet is left to the
        Confirm and Close gate, as before.
        """
        allocations = allocations.exists()
        if not allocations:
            return
        after = self._receipt_applied_totals(allocations)
        for allocation in allocations:
            currency = allocation.currency_id
            drafts = allocation.receipt_ids.filtered(
                lambda receipt: receipt.state == "draft"
            )
            for kind, _label in DOCUMENT_KIND_SELECTION:
                key = (allocation.id, kind)
                applied = after.get(key, 0.0)
                target = drafts.filtered(
                    lambda receipt, current=kind: receipt.document_kind == current
                )[:1]
                if (
                    not target
                    or currency.compare_amounts(applied, before.get(key, 0.0)) <= 0
                ):
                    continue
                shortfall = currency.round(applied - target.total_values)
                for source in drafts - target:
                    spare = currency.round(
                        source.total_values
                        - after.get((allocation.id, source.document_kind), 0.0)
                    )
                    shortfall = self._move_receipt_money(
                        source, target, min(shortfall, spare), shortfall
                    )
                    if currency.compare_amounts(shortfall, 0.0) <= 0:
                        break

    @api.model
    @api.private
    def _move_receipt_money(self, source, target, amount, shortfall):
        """Move up to ``amount`` from ``source`` onto ``target``; return what's missing.

        Vouchers already on ``target`` give first, so their money merges into
        an existing value; then the largest values. The source shrinks before
        the target grows, so no voucher is ever split above its amount.
        """
        currency = target.currency_id
        target_vouchers = target.value_ids.voucher_id
        values = source.value_ids.filtered(
            lambda value: not any(
                currency.compare_amounts(swapped or 0.0, 0.0) > 0
                for swapped in (
                    value.voucher_id.replaced_amount,
                    value.voucher_id.replacing_amount,
                )
            )
        ).sorted(lambda value: (value.voucher_id not in target_vouchers, -value.amount))
        Value = self.env["collection.receipt.value"]
        for value in values:
            if currency.compare_amounts(amount, 0.0) <= 0:
                break
            voucher = value.voucher_id
            moved = value._shrink_or_unlink(min(amount, value.amount))
            if currency.compare_amounts(moved, 0.0) <= 0:
                continue
            Value._grow_voucher_amount(target, voucher, moved)
            amount = currency.round(amount - moved)
            shortfall = currency.round(shortfall - moved)
        return shortfall

    @api.model
    @api.private
    def _receipt_applied_totals(self, allocations):
        """Return ``{(allocation_id, document_kind): applied}`` for ``allocations``."""
        allocations = allocations.exists()
        if not allocations:
            return {}
        groups = self._read_group(
            [("allocation_id", "in", allocations.ids)],
            groupby=["allocation_id", "document_kind"],
            aggregates=["amount_applied:sum"],
        )
        return {
            (allocation.id, kind): applied or 0.0
            for allocation, kind, applied in groups
        }

    @api.model
    @api.private
    def _check_receipts_within_values(self, allocations, before):
        """A receipt MUST NOT apply more than its values fund.

        Only a change that raises a receipt's applications is refused: the
        board shrinks values before it redistributes, so an overdrawn receipt
        may still lower its applications. A circuit without a receipt yet is
        left to the Confirm and Close gate.
        """
        allocations = allocations.exists()
        if not allocations:
            return
        after = self._receipt_applied_totals(allocations)
        labels = dict(self._fields["document_kind"]._description_selection(self.env))
        for receipt in allocations.receipt_ids:
            key = (receipt.allocation_id.id, receipt.document_kind)
            applied = after.get(key, 0.0)
            currency = receipt.company_id.currency_id
            if (
                currency.compare_amounts(applied, receipt.total_values or 0.0) > 0
                and currency.compare_amounts(applied, before.get(key, 0.0)) > 0
            ):
                raise ValidationError(
                    _(
                        "Allocation %(allocation)s applies %(applied)s on its "
                        "%(kind)s receipt, but the vouchers of that receipt only add "
                        "up to %(funded)s.\n\n"
                        "Lower the applied amounts, or add more voucher money to the "
                        "receipt.",
                        allocation=receipt.allocation_id.name,
                        applied=format_amount(self.env, applied, currency),
                        funded=format_amount(
                            self.env, receipt.total_values or 0.0, currency
                        ),
                        kind=labels.get(receipt.document_kind, receipt.document_kind),
                    )
                )

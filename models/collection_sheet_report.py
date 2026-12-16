# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from datetime import date

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.translate import _

from .collection_common import (
    ADVANCE_LABEL,
    FROZEN_SHEET_STATES,
    SELLER_DECLARATION_STATES,
    is_privileged,
)

_VOUCHER_BLOCK_ORDER = ("bank_transfer", "check", "cash_deposit")
_DOCUMENT_KIND_ORDER = ("invoice", "quotation")
# A Factura advance has no invoice to take its untaxed share from: it pays on
# the amount without the 21% VAT.
_INVOICE_ADVANCE_VAT_FACTOR = 1.21
_VOUCHER_BLOCK_LABELS = {
    "bank_transfer": "Transferencia bancaria",
    "check": "Cheque",
    "cash_deposit": "Depósito en efectivo",
}
_SHEET_STATE_LABELS = {
    "open": "Abierta",
    "submitted": "Rendida",
    "proposal": "Propuesta",
    "closed": "Cerrada",
    "cancelled": "Cancelada",
}
_CHECK_TYPE_LABELS = {
    "common": "Común",
    "deferred": "Diferido",
}
_SELLER_DECLARATION_FIELDS = frozenset({"commission_withheld"})
_ADMIN_RATE_FIELDS = frozenset({"commission_percent"})


class CollectionSheetReport(models.Model):
    _inherit = "collection.sheet"

    currency_id = fields.Many2one(
        comodel_name="res.currency",
        related="company_id.currency_id",
        readonly=True,
    )
    commission_percent = fields.Float(
        string="Seller Commission %",
        digits=(16, 2),
        default=0.0,
    )
    cash_on_hand = fields.Monetary(
        string="Cash to Administration",
        currency_field="currency_id",
        compute="_compute_cash_on_hand",
        store=True,
        readonly=True,
        tracking=True,
        copy=False,
    )
    commission_withheld = fields.Monetary(
        currency_field="currency_id",
        tracking=True,
        copy=False,
    )
    commission_amount = fields.Monetary(
        string="Seller Commission",
        currency_field="currency_id",
        compute="_compute_commission_amounts",
        help="Computed from the allocations: each applied amount's untaxed "
        "share, plus the money left on account (a Factura advance without its "
        "21% VAT, a Pre advance in full), times the seller commission %.",
    )
    commission_owed = fields.Monetary(
        string="Commission Owed to Seller",
        currency_field="currency_id",
        compute="_compute_commission_amounts",
        help="Seller commission minus the commission kept from cash.",
    )
    cash_declared_at = fields.Datetime(copy=False, readonly=True)
    cash_declared_by = fields.Many2one(
        comodel_name="res.users",
        copy=False,
        readonly=True,
        ondelete="restrict",
    )
    cash_collected = fields.Monetary(
        compute="_compute_cash_banked_totals",
        currency_field="currency_id",
    )
    cash_banked = fields.Monetary(
        compute="_compute_cash_banked_totals",
        currency_field="currency_id",
    )
    residual_cash_value_total = fields.Monetary(
        string="Residual Cash",
        currency_field="currency_id",
        compute="_compute_residual_cash_value_total",
        store=False,
    )

    _commission_percent_range = models.Constraint(
        "CHECK(commission_percent >= 0 AND commission_percent <= 100)",
        "The seller commission must be a percentage between 0 and 100.",
    )

    @api.model
    @api.private
    def _seller_commission_rates(self, pairs):
        """Map ``(company_id, seller_id)`` to the connector binding percent.

        Fail-soft like ``_prepare_customer_debt_lines``: pairs without an active
        company connector or without a seller binding are simply absent from the
        result, so callers fall back to ``0.0``. One search for the whole batch.
        """
        rates = {}
        wanted = {
            (company_id, seller_id)
            for company_id, seller_id in pairs
            if isinstance(company_id, int)
            and isinstance(seller_id, int)
            and company_id
            and seller_id
        }
        if not wanted:
            return rates
        companies = self.env["res.company"].browse(
            sorted({company_id for company_id, _seller_id in wanted})
        )
        connector_companies = {}
        for company in companies:
            connector = company.collection_connector_id
            if connector and connector.active:
                connector_companies[connector.id] = company.id
        if not connector_companies:
            return rates
        bindings = self.env["collection.connector.seller.binding"].search(
            [
                ("connector_id", "in", list(connector_companies)),
                ("user_id", "in", sorted({seller for _company, seller in wanted})),
            ]
        )
        for binding in bindings:
            key = (connector_companies[binding.connector_id.id], binding.user_id.id)
            if key in wanted:
                rates[key] = binding.commission_percent or 0.0
        return rates

    @api.model
    @api.private
    def _prepare_seller_commission_percent(self, seller, company):
        """Seller rate from the company connector binding; ``0.0`` when unresolved."""
        if not seller or not company:
            return 0.0
        key = (company.id, seller.id)
        return self._seller_commission_rates([key]).get(key, 0.0)

    @api.model_create_multi
    def create(self, vals_list):
        """Seed the reconciliation rate from the seller connector binding.

        Create-time snapshot only: a later Import never rewrites an existing
        sheet, and the value stays editable while the sheet is not frozen. The
        web client posts ``commission_percent`` 0 on every form create, so a
        falsy incoming value counts as "not set".
        """
        if any("cash_on_hand" in vals for vals in vals_list):
            raise UserError(
                _(
                    "Cash to Administration cannot be edited because it is "
                    "computed from the vouchers and the commission withheld.\n\n"
                    "Correct those values instead."
                )
            )
        pending = [
            vals
            for vals in vals_list
            if vals.get("seller_id") and not vals.get("commission_percent")
        ]
        if pending:
            keys = [
                (vals.get("company_id") or self.env.company.id, vals["seller_id"])
                for vals in pending
            ]
            rates = self._seller_commission_rates(keys)
            for vals, key in zip(pending, keys, strict=True):
                rate = rates.get(key)
                if rate:
                    vals["commission_percent"] = rate
        return super().create(vals_list)

    @api.onchange("seller_id")
    def _onchange_seller_commission_percent(self):
        """Show the seller rate as soon as the seller is picked on a new sheet."""
        if self._origin.id:
            return
        self.commission_percent = self._prepare_seller_commission_percent(
            self.seller_id, self.company_id or self.env.company
        )

    def write(self, vals):
        declarations = _SELLER_DECLARATION_FIELDS & set(vals)
        rates = _ADMIN_RATE_FIELDS & set(vals)
        if "cash_on_hand" in vals:
            raise UserError(
                _(
                    "Cash to Administration cannot be edited because it is "
                    "computed from the vouchers and the commission withheld.\n\n"
                    "Correct those values instead."
                )
            )
        if (
            declarations
            and not is_privileged("collection_sheet_reset")
            and any(sheet.state not in SELLER_DECLARATION_STATES for sheet in self)
        ):
            raise UserError(
                _(
                    "The commission withheld can only be changed on a submitted "
                    "collection sheet.\n\n"
                    "If the sheet is past that step, use the Reset to Open "
                    "button and close it again."
                )
            )
        if rates and any(sheet.state in FROZEN_SHEET_STATES for sheet in self):
            raise UserError(
                _(
                    "The commission percentage of a closed or cancelled "
                    "collection sheet cannot be changed.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        result = super().write(vals)
        if declarations:
            # A reinstated sheet already holds the commission voucher Confirm
            # minted; it must follow the new declaration right away.
            for sheet in self:
                sheet._sync_seller_commission_voucher()
        return result

    @api.constrains("commission_withheld")
    def _check_commission_withheld_not_negative(self):
        for sheet in self:
            currency = sheet.currency_id
            if currency.compare_amounts(sheet.commission_withheld or 0.0, 0.0) < 0:
                raise ValidationError(
                    _(
                        "The commission withheld cannot be negative.\n\n"
                        "Enter zero if the seller kept no cash."
                    )
                )

    @api.depends(
        "allocation_ids.line_ids.amount_applied",
        "allocation_ids.line_ids.invoice_amount",
        "allocation_ids.line_ids.invoice_amount_untaxed",
        "allocation_ids.line_ids.document_kind",
        "allocation_ids.total_vouchers",
        "allocation_ids.receipt_ids.document_kind",
        "allocation_ids.receipt_ids.value_ids.amount",
        "commission_percent",
        "commission_withheld",
    )
    def _compute_commission_amounts(self):
        """Sum the Planilla row commissions; owed is what was not kept from cash."""
        for sheet in self:
            currency = sheet._collection_report_currency()
            percent = sheet.commission_percent or 0.0
            amount = sum(
                sheet._collection_line_commission(line, percent, currency)
                for line in sheet.allocation_ids.line_ids
                if (line.document_kind or "invoice") in _DOCUMENT_KIND_ORDER
            )
            amount += sum(
                sheet._collection_advance_commission(kind, advance, percent, currency)
                for allocation in sheet.allocation_ids
                for kind, advance in sheet._collection_allocation_advances(
                    allocation
                ).items()
            )
            owed = amount - (sheet.commission_withheld or 0.0)
            sheet.commission_amount = amount
            sheet.commission_owed = currency.round(owed) if currency else owed

    @api.depends("voucher_ids.document_type", "voucher_ids.amount")
    def _compute_cash_banked_totals(self):
        """Sum cash and seller_deposit voucher amounts."""
        for sheet in self:
            collected = 0.0
            banked = 0.0
            for voucher in sheet.voucher_ids:
                amount = voucher.amount or 0.0
                if voucher.document_type == "cash":
                    collected += amount
                elif voucher.document_type == "seller_deposit":
                    banked += amount
            sheet.cash_collected = collected
            sheet.cash_banked = banked

    @api.depends(
        "voucher_ids.document_type",
        "voucher_ids.amount",
        "commission_withheld",
        "currency_id",
    )
    def _compute_cash_on_hand(self):
        """Cash the seller still owes administration.

        Derived, never declared: collected cash minus what the seller already
        remitted (``seller_deposit``) minus the commission they kept.
        """
        for sheet in self:
            amount = (
                (sheet.cash_collected or 0.0)
                - (sheet.cash_banked or 0.0)
                - (sheet.commission_withheld or 0.0)
            )
            currency = sheet.currency_id
            sheet.cash_on_hand = currency.round(amount) if currency else amount

    @api.depends(
        "allocation_ids.receipt_ids.value_ids.amount",
        "allocation_ids.receipt_ids.value_ids.voucher_id.document_type",
    )
    def _compute_residual_cash_value_total(self):
        """Sum cash receipt values still on the sheet, including issued.

        Residual cash is a warning only: it MUST NOT feed collected, tendered,
        cash_on_hand, or recon, and MUST NOT block any transition.
        """
        for sheet in self:
            total = 0.0
            for value in sheet.allocation_ids.receipt_ids.value_ids:
                if value.voucher_id.document_type == "cash":
                    total += value.amount or 0.0
            currency = sheet.currency_id
            sheet.residual_cash_value_total = (
                currency.round(total) if currency else total
            )

    def _collection_report_data(self):
        """Build the shared Planilla de Cobranza payload (primitives + records)."""
        self.ensure_one()
        self._ensure_saved_sheet()
        currencies = self.allocation_ids.currency_id
        if len(currencies) > 1:
            raise UserError(
                _(
                    "The report cannot be generated because this sheet has "
                    "allocations in different currencies.\n\n"
                    "Keep a single currency on each sheet."
                )
            )
        currency = self._collection_report_currency()
        partners = self.allocation_ids.partner_id | self.voucher_ids.partner_id
        codes = self._collection_report_customer_codes(partners)
        document_blocks = self._collection_report_document_blocks(codes)
        customers = self._collection_report_customers(codes, document_blocks)
        voucher_blocks = self._collection_report_voucher_blocks(codes)
        collected_total = sum(block["subtotal"] for block in voucher_blocks)
        applied_total = sum(block["subtotal_applied"] for block in document_blocks)
        tendered = self._collection_report_tendered()
        recon = self._collection_report_recon(collected_total)
        alloc_collected = sum(
            allocation.total_vouchers or 0.0 for allocation in self.allocation_ids
        )
        mismatch = currency.compare_amounts(alloc_collected, collected_total) != 0
        return {
            "company": self.company_id.name or "",
            "printed_on": fields.Date.context_today(self),
            "reference": self.name or "",
            "state_label": _SHEET_STATE_LABELS.get(self.state) or self.state or "",
            "seller_name": self.seller_id.name or "",
            "currency_name": currency.name or "",
            "date_from": self.date_from or False,
            "date_to": self.date_to or False,
            "customer_count": len(customers),
            "voucher_count": len(self.voucher_ids),
            "commission_percent": self.commission_percent or 0.0,
            "customers": customers,
            "customer_totals": {
                "debt": sum(row["debt"] for row in customers),
                "collected": sum(row["collected"] for row in customers),
                "applied": sum(row["applied"] for row in customers),
                "residual": sum(row["residual"] for row in customers),
            },
            "document_blocks": document_blocks,
            "applied_total": applied_total,
            "voucher_blocks": voucher_blocks,
            "collected_total": collected_total,
            "cash_banked": self.cash_banked or 0.0,
            "tendered": tendered,
            "recon": recon,
            "mismatch": mismatch,
            "allocated_collected": alloc_collected,
            "sheet": self,
            "currency": currency,
        }

    def action_print_xlsx(self):
        """Build Planilla XLSX, store it on the sheet, and return a download URL."""
        self.ensure_one()
        content = self.env["collection.sheet.xlsx"]._render_xlsx(
            self._collection_report_data()
        )
        filename = f"{(self.name or '').replace('/', '-')}.xlsx"
        Attachment = self.env["ir.attachment"]
        Attachment.search(
            [
                ("res_model", "=", self._name),
                ("res_id", "=", self.id),
                ("name", "=", filename),
            ]
        ).unlink()
        attachment = Attachment.create(
            {
                "name": filename,
                "type": "binary",
                "raw": content,
                "mimetype": (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ),
                "res_model": self._name,
                "res_id": self.id,
            }
        )
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{attachment.id}?download=true",
            "target": "download",
        }

    @api.private
    def _collection_report_currency(self):
        """Allocation currency when the sheet has one, else the company currency."""
        self.ensure_one()
        return self.allocation_ids.currency_id[:1] or self.currency_id

    @api.private
    def _collection_report_customer_codes(self, partners):
        """Return `{partner_id: code}` from raw connector bindings (blank if none)."""
        self.ensure_one()
        codes = {partner.id: "" for partner in partners}
        connector = self.company_id.collection_connector_id
        if not connector or not partners:
            return codes
        bindings = self.env["collection.connector.customer.binding"].search(
            [
                ("connector_id", "=", connector.id),
                ("partner_id", "in", partners.ids),
            ]
        )
        for binding in bindings:
            codes[binding.partner_id.id] = binding.customer_code or ""
        return codes

    @api.private
    def _collection_report_customers(self, codes, document_blocks):
        """Customer rows sorted coded-first, then code, then name.

        Saldo Total is the Saldo of the customer's listed documents, the rows
        the XLSX SUMIFs add up, so unapplied debt stays off it too.
        """
        self.ensure_one()
        debts = {}
        for block in document_blocks:
            for row in block["rows"]:
                if not row["advance"]:
                    debts[row["partner_id"]] = (
                        debts.get(row["partner_id"], 0.0) + row["invoice_balance"]
                    )
        rows = []
        for allocation in self.allocation_ids:
            partner = allocation.partner_id
            code = codes.get(partner.id, "") or ""
            debt = debts.get(partner.id, 0.0)
            applied = allocation.total_applied or 0.0
            rows.append(
                (
                    self._collection_report_code_sort(code, partner.name),
                    {
                        "partner_id": partner.id,
                        "code": code,
                        "name": partner.name or "",
                        "debt": debt,
                        "collected": allocation.total_vouchers or 0.0,
                        "applied": applied,
                        "residual": debt - applied,
                    },
                )
            )
        rows.sort(key=lambda item: item[0])
        return [item[1] for item in rows]

    @api.model
    @api.private
    def _collection_commission_base(self, line, applied):
        """What a line's commission is paid on: the untaxed share of ``applied``.

        ``applied × invoice_amount_untaxed / invoice_amount``, so a partly
        collected invoice pays on the untaxed part of what was collected. A line
        with no untaxed amount (0, stored before the connector gave one) or one
        outside (0, invoice_amount] pays on ``applied``, as before.
        """
        amount = line.invoice_amount or 0.0
        untaxed = line.invoice_amount_untaxed or 0.0
        if 0.0 < untaxed < amount:
            return applied * untaxed / amount
        return applied

    @api.model
    @api.private
    def _collection_line_commission(self, line, percent, currency):
        """One Planilla row's commission: its base times ``percent``, rounded."""
        applied = line.amount_applied or 0.0
        return currency.round(
            self._collection_commission_base(line, applied) * percent / 100.0
        )

    @api.model
    @api.private
    def _collection_allocation_advances(self, allocation):
        """``{kind: amount}`` an allocation keeps on account, by document kind.

        A quotation receipt's on-account money is a Pre advance. Everything
        else collected and not applied is a Factura advance, the receipt's
        default kind, which covers an allocation with no receipt at all.
        """
        on_account = max(
            (allocation.total_vouchers or 0.0) - (allocation.total_applied or 0.0),
            0.0,
        )
        quotation = sum(
            max(receipt.amount_on_account or 0.0, 0.0)
            for receipt in allocation.receipt_ids
            if receipt.document_kind == "quotation"
        )
        quotation = min(quotation, on_account)
        return {"invoice": on_account - quotation, "quotation": quotation}

    @api.model
    @api.private
    def _collection_advance_commission(self, kind, advance, percent, currency):
        """An advance's commission: a Factura without its VAT, a Pre in full."""
        base = advance / _INVOICE_ADVANCE_VAT_FACTOR if kind == "invoice" else advance
        return currency.round(base * percent / 100.0)

    @api.private
    def _collection_report_document_blocks(self, codes):
        """Split invoice then quotation blocks; drop empties; round then sum."""
        self.ensure_one()
        currency = self._collection_report_currency()
        percent = self.commission_percent or 0.0
        grouped = {kind: [] for kind in _DOCUMENT_KIND_ORDER}
        # Saldo: what earlier sheets left open on the document, not the gross
        # ERP balance (the real open amount, collection.allocation.line).
        open_before = self.env["collection.allocation.line"]._open_amounts(
            {
                line.external_invoice_id: line.invoice_balance or 0.0
                for line in self.allocation_ids.line_ids
            },
            company=self.company_id,
            before_sheet=self.id,
        )
        for line in self.allocation_ids.line_ids:
            kind = line.document_kind or "invoice"
            if kind not in grouped:
                continue
            applied = line.amount_applied or 0.0
            # The Planilla lists what this sheet paid: open debt with nothing
            # applied stays off it.
            if currency.is_zero(applied):
                continue
            partner = line.allocation_id.partner_id
            code = codes.get(partner.id, "") or ""
            commission = self._collection_line_commission(line, percent, currency)
            grouped[kind].append(
                (
                    self._collection_report_code_sort(code, partner.name)
                    + ((line.due_date or date.max), line.invoice_number or ""),
                    {
                        "partner_id": partner.id,
                        "code": code,
                        "name": partner.name or "",
                        "invoice_number": line.invoice_number or "",
                        "due_date": line.due_date or False,
                        "issue_date": line.issue_date or False,
                        "invoice_balance": open_before.get(
                            line.external_invoice_id, line.invoice_balance or 0.0
                        ),
                        "amount_applied": applied,
                        "commission": commission,
                        "on_account": 0.0,
                        "advance": False,
                    },
                )
            )
        for allocation in self.allocation_ids:
            partner = allocation.partner_id
            code = codes.get(partner.id, "") or ""
            advances = self._collection_allocation_advances(allocation)
            for kind, advance in advances.items():
                if currency.is_zero(advance):
                    continue
                grouped[kind].append(
                    (
                        self._collection_report_code_sort(code, partner.name)
                        + (date.max, ""),
                        {
                            "partner_id": partner.id,
                            "code": code,
                            "name": partner.name or "",
                            # The advance shows in the Aplicado column, but
                            # the Aplicado subtotals stay applied money only:
                            # it is summed apart as subtotal_on_account.
                            "invoice_number": ADVANCE_LABEL,
                            "due_date": False,
                            "issue_date": False,
                            "invoice_balance": 0.0,
                            "amount_applied": advance,
                            "commission": self._collection_advance_commission(
                                kind, advance, percent, currency
                            ),
                            "on_account": advance,
                            "advance": True,
                        },
                    )
                )
        blocks = []
        for kind in _DOCUMENT_KIND_ORDER:
            entries = grouped[kind]
            if not entries:
                continue
            entries.sort(key=lambda item: item[0])
            rows = [item[1] for item in entries]
            blocks.append(
                {
                    "kind": kind,
                    "rows": rows,
                    "subtotal_applied": sum(
                        row["amount_applied"] for row in rows if not row["advance"]
                    ),
                    "subtotal_on_account": sum(row["on_account"] for row in rows),
                    "subtotal_commission": sum(row["commission"] for row in rows),
                }
            )
        return blocks

    @api.private
    def _collection_report_voucher_blocks(self, codes):
        """Group vouchers by catalog code; skip remittance and commission."""
        self.ensure_one()
        labels = {
            row.code: row.name
            for row in self.env["collection.document.type"].search([])
        }
        grouped = {}
        for voucher in self.voucher_ids:
            code = voucher.document_type or ""
            if code in ("seller_deposit", "seller_commission"):
                continue
            partner = voucher.partner_id
            partner_code = codes.get(partner.id, "") or ""
            voucher_date = (
                fields.Date.to_date(voucher.create_date)
                if voucher.create_date
                else date.max
            )
            grouped.setdefault(code, []).append(
                (
                    self._collection_report_code_sort(partner_code, partner.name)
                    + (voucher_date, voucher.name or ""),
                    self._collection_report_voucher_row(voucher, partner_code),
                )
            )
        remaining = sorted(code for code in grouped if code not in _VOUCHER_BLOCK_ORDER)
        blocks = []
        for code in (*_VOUCHER_BLOCK_ORDER, *remaining):
            entries = grouped.get(code)
            if not entries:
                continue
            entries.sort(key=lambda item: item[0])
            rows = [item[1] for item in entries]
            blocks.append(
                {
                    "code": code,
                    "label": (
                        _VOUCHER_BLOCK_LABELS.get(code) or labels.get(code) or code
                    ),
                    "rows": rows,
                    "subtotal": sum(row["amount"] for row in rows),
                }
            )
        return blocks

    @api.private
    def _collection_report_voucher_row(self, voucher, partner_code):
        """Type-specific comprobante number and check details (never sequence name)."""
        is_check = voucher.document_type in voucher._CHECK_DOCUMENT_TYPES
        if is_check:
            number = voucher.check_number or ""
            display_date = voucher.check_issue_date or False
        else:
            number = voucher.voucher_number or ""
            display_date = voucher.voucher_date or (
                fields.Date.to_date(voucher.create_date)
                if voucher.create_date
                else False
            )
        return {
            "partner_id": voucher.partner_id.id,
            "code": partner_code,
            "name": voucher.partner_id.name or "",
            "number": number,
            "date": display_date,
            "amount": voucher.amount or 0.0,
            "state": voucher.state or "",
            "check_bank": (voucher.check_bank or "") if is_check else "",
            "check_type": (
                _CHECK_TYPE_LABELS.get(voucher.check_type) or "" if is_check else ""
            ),
            "check_payment_date": (
                voucher.check_payment_date or False if is_check else False
            ),
        }

    @api.private
    def _collection_report_tendered(self):
        """Cash on hand plus typed voucher totals, including remittance."""
        self.ensure_one()
        deposits = 0.0
        checks = 0.0
        transfers = 0.0
        echecks = 0.0
        retentions = 0.0
        seller_deposits = 0.0
        for voucher in self.voucher_ids:
            amount = voucher.amount or 0.0
            if voucher.document_type == "cash_deposit":
                deposits += amount
            elif voucher.document_type == "check":
                checks += amount
            elif voucher.document_type == "bank_transfer":
                transfers += amount
            elif voucher.document_type == "echeck":
                echecks += amount
            elif voucher.document_type == "retention_certificate":
                retentions += amount
            elif voucher.document_type == "seller_deposit":
                seller_deposits += amount
            elif voucher.document_type == "seller_commission":
                continue
        cash = self.cash_on_hand or 0.0
        return {
            "cash": cash,
            "deposits": deposits,
            "checks": checks,
            "transfers": transfers,
            "echecks": echecks,
            "retentions": retentions,
            "seller_deposits": seller_deposits,
            "total": (
                cash
                + deposits
                + checks
                + transfers
                + echecks
                + retentions
                + seller_deposits
            ),
        }

    @api.private
    def _collection_report_recon(self, collected):
        """Cash the seller hands in, and the commission settled apart."""
        self.ensure_one()
        currency = self._collection_report_currency()
        cash_collected = self.cash_collected or 0.0
        withheld = self.commission_withheld or 0.0
        commission = self.commission_amount or 0.0
        return {
            "collected": collected,
            "cash_collected": cash_collected,
            "cash_banked": self.cash_banked or 0.0,
            "withheld": withheld,
            "cash_due": self.cash_on_hand or 0.0,
            "other_collected": currency.round(collected - cash_collected),
            "commission": commission,
            "commission_owed": currency.round(commission - withheld),
        }

    @api.private
    def _collection_report_code_sort(self, code, partner_name):
        """Sort key: coded customers first, then code, then name."""
        value = code or ""
        return (value == "", value, partner_name or "")

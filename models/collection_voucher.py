# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import binascii
from base64 import b64decode
from datetime import date

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import SQL, format_amount, format_date
from odoo.tools.float_utils import float_compare
from odoo.tools.mimetypes import guess_mimetype
from odoo.tools.translate import _

from odoo.addons.base.models.res_bank import sanitize_account_number

from .collection_common import (
    ADMIN_EDITABLE_SHEET_STATES,
    CASH_REPLACEMENT_TYPES,
    CHECK_TYPE_SELECTION,
    COLLECTION_USER_GROUP,
    CONFIRM_REVIEW_EXEMPT_TYPES,
    DOCUMENT_KIND_SELECTION,
    DOCUMENT_TYPE_SELECTION,
    FROZEN_SHEET_STATES,
    RETENTION_KIND_SELECTION,
    bullet_list,
    check_collection_role,
    is_privileged,
    privileged,
    record_id,
)

# Booked only by the cash replacement flow (``_book_replaced_cash``).
_REPLACED_CASH_FIELDS = frozenset({"replaced_amount", "replacing_amount"})


class CollectionVoucher(models.Model):
    _name = "collection.voucher"
    _description = "Payment Voucher"
    _inherit = ["mail.thread.main.attachment", "mail.activity.mixin"]
    _order = "id desc"
    _check_company_auto = True

    _DOCUMENT_TYPE_SELECTION = DOCUMENT_TYPE_SELECTION
    _RETENTION_KIND_SELECTION = RETENTION_KIND_SELECTION
    # Money the seller hands over or keeps, not a customer's payment: the
    # partner is the seller's own contact, never a customer.
    _SELLER_PARTNER_TYPES = frozenset({"seller_deposit", "seller_commission"})
    # Per-type duplicate-identity knowledge, kept as plain Python dicts/sets
    # here rather than as catalog behaviour flags (follows the
    # ``_TYPE_OWNED_FIELDS`` convention in ``tools/collection_voucher.py``).
    _CHECK_DOCUMENT_TYPES = frozenset({"check", "echeck"})
    _TRANSFER_DUPLICATE_TYPES = frozenset({"bank_transfer", "cash_deposit"})

    name = fields.Char(
        string="Reference",
        required=True,
        copy=False,
        readonly=True,
        default="/",
    )
    partner_id = fields.Many2one(
        comodel_name="res.partner",
        string="Customer",
        required=True,
        tracking=True,
        index=True,
        ondelete="restrict",
    )
    seller_id = fields.Many2one(
        comodel_name="res.users",
        string="Seller",
        required=False,
        domain=[("share", "=", False)],
        tracking=True,
        index=True,
    )
    # The seller domain in views: the web client evaluates a many2one as its
    # bare id, so ``company_id.enabled_seller_ids`` cannot be read there.
    allowed_seller_ids = fields.Many2many(
        related="company_id.enabled_seller_ids",
        string="Allowed Sellers",
    )
    sheet_id = fields.Many2one(
        comodel_name="collection.sheet",
        string="Collection Sheet",
        ondelete="set null",
        tracking=True,
        check_company=True,
        index=True,
    )
    sheet_state = fields.Selection(related="sheet_id.state", string="Sheet Status")
    allocation_id = fields.Many2one(
        comodel_name="collection.allocation",
        string="Allocation",
        ondelete="set null",
        check_company=True,
        index=True,
    )
    receipt_value_ids = fields.One2many(
        comodel_name="collection.receipt.value",
        inverse_name="voucher_id",
        string="Receipt Values",
        readonly=True,
    )
    replaced_amount = fields.Monetary(
        currency_field="currency_id",
        copy=False,
        readonly=True,
        help="Cash of this voucher that an approved seller deposit or "
        "commission currently replaces.",
    )
    replacing_amount = fields.Monetary(
        currency_field="currency_id",
        copy=False,
        readonly=True,
        help="Cash this seller deposit or commission currently replaces.",
    )
    state = fields.Selection(
        selection=[
            ("draft", "Draft"),
            ("validated_seller", "Validated by Seller"),
            ("validated_collections", "Validated by Collections"),
        ],
        default="draft",
        required=True,
        tracking=True,
        copy=False,
        index=True,
    )
    currency_id = fields.Many2one(
        comodel_name="res.currency",
        string="Currency",
        required=True,
        default=lambda self: self.env.company.currency_id,
    )
    company_id = fields.Many2one(
        comodel_name="res.company",
        string="Company",
        required=True,
        index=True,
        default=lambda self: self.env.company,
    )
    # Non-stored: only exists so `to_account_bank_id`'s view domain can
    # restrict picks to the company's own partner without a raw dotted
    # `company_id.partner_id.id` domain expression (unsupported/fragile).
    company_partner_id = fields.Many2one(
        comodel_name="res.partner",
        related="company_id.partner_id",
        string="Company Partner",
    )
    document_id = fields.Char(string="Document ID", index=True)
    document_type = fields.Selection(
        selection="_selection_document_type",
        required=True,
        tracking=True,
    )
    amount = fields.Monetary(tracking=True)
    collected_amount = fields.Monetary(
        string="Collected",
        compute="_compute_collected_amount",
        store=True,
        help="What the customer paid with this voucher. Zero on a seller deposit "
        "or commission: that cash is already counted on the customer's own "
        "voucher.",
    )
    from_account = fields.Char()
    to_account = fields.Char()
    to_account_bank_id = fields.Many2one(
        comodel_name="res.partner.bank",
        string="Destination Bank Account",
        help=(
            "One of the company's own registered bank accounts. Optional; "
            "does not replace the free-text To Account field, which OCR "
            "keeps writing to."
        ),
    )
    to_account_mismatch = fields.Boolean(
        string="Destination Account Mismatch",
        compute="_compute_to_account_mismatch",
        store=True,
        help=(
            "True when the OCR-captured To Account does not match any of "
            "the company's registered bank accounts. Informational only: "
            "it does not block saving, because a single misread CBU digit "
            "must not stop a seller from recording a real payment. Surfaced "
            "to Document Review so a human can check it."
        ),
    )
    voucher_number = fields.Char()
    voucher_date = fields.Date()
    check_number = fields.Char()
    check_bank = fields.Char()
    check_issue_date = fields.Date()
    check_payment_date = fields.Date()
    check_type = fields.Selection(selection=list(CHECK_TYPE_SELECTION))
    retention_kind = fields.Selection(selection=_RETENTION_KIND_SELECTION)
    attachment_rotation = fields.Integer(default=0, copy=False)
    reviewed_by = fields.Many2one(
        comodel_name="res.users",
        copy=False,
    )
    reviewed_at = fields.Datetime(copy=False)
    ocr_document_type = fields.Selection(
        selection=_DOCUMENT_TYPE_SELECTION,
        string="OCR Document Type",
        copy=False,
    )
    ocr_amount = fields.Monetary(
        string="OCR Amount", copy=False, currency_field="currency_id"
    )
    ocr_from_account = fields.Char(string="OCR From Account", copy=False)
    ocr_to_account = fields.Char(string="OCR To Account", copy=False)
    ocr_voucher_number = fields.Char(string="OCR Voucher Number", copy=False)
    ocr_voucher_date = fields.Date(string="OCR Voucher Date", copy=False)
    ocr_check_number = fields.Char(string="OCR Check Number", copy=False)
    ocr_check_bank = fields.Char(string="OCR Check Bank", copy=False)
    ocr_check_issue_date = fields.Date(string="OCR Check Issue Date", copy=False)
    ocr_check_payment_date = fields.Date(string="OCR Check Payment Date", copy=False)
    ocr_check_type = fields.Selection(
        selection=list(CHECK_TYPE_SELECTION),
        string="OCR Check Type",
        copy=False,
    )
    ocr_retention_kind = fields.Selection(
        selection=_RETENTION_KIND_SELECTION,
        string="OCR Retention Kind",
        copy=False,
    )
    seller_document_type = fields.Selection(
        selection=_DOCUMENT_TYPE_SELECTION,
        copy=False,
    )
    seller_amount = fields.Monetary(copy=False, currency_field="currency_id")
    seller_from_account = fields.Char(copy=False)
    seller_to_account = fields.Char(copy=False)
    seller_voucher_number = fields.Char(copy=False)
    seller_voucher_date = fields.Date(copy=False)
    seller_check_number = fields.Char(copy=False)
    seller_check_bank = fields.Char(copy=False)
    seller_check_issue_date = fields.Date(copy=False)
    seller_check_payment_date = fields.Date(copy=False)
    seller_check_type = fields.Selection(
        selection=list(CHECK_TYPE_SELECTION),
        copy=False,
    )
    seller_retention_kind = fields.Selection(
        selection=_RETENTION_KIND_SELECTION,
        copy=False,
    )

    _REVIEW_EDITABLE_FIELD_ORDER = (
        "document_type",
        "amount",
        "from_account",
        "to_account",
        "voucher_number",
        "voucher_date",
        "check_number",
        "check_bank",
        "check_type",
        "check_issue_date",
        "check_payment_date",
        "retention_kind",
    )
    _REVIEW_EDITABLE_FIELDS = frozenset(_REVIEW_EDITABLE_FIELD_ORDER)
    # What an approval vouches for. The review fields are what Document Review
    # checked against the proof; the others decide whose debt
    # the money pays, in which company and currency, and into which account.
    _APPROVED_LOCKED_FIELDS = _REVIEW_EDITABLE_FIELDS | frozenset(
        {"partner_id", "company_id", "currency_id", "to_account_bank_id"}
    )
    _ALLOWED_ROTATIONS = frozenset({0, 90, 180, 270})

    _document_id_uniq = models.Constraint(
        "UNIQUE(document_id)",
        "Another voucher already has this document ID.\n\n"
        "Check whether the voucher was already loaded.",
    )
    _attachment_rotation_valid = models.Constraint(
        "CHECK(attachment_rotation IN (0, 90, 180, 270))",
        "Attachment rotation must be 0, 90, 180, or 270 degrees.",
    )
    _sheet_requires_seller = models.Constraint(
        "CHECK(sheet_id IS NULL OR seller_id IS NOT NULL)",
        "A voucher on a collection sheet needs a seller.\n\n"
        "Choose the seller, or remove the voucher from the sheet.",
    )
    # Race-safety backstops for the duplicate-identity Python constraints
    # below. ``btrim(...)`` (spaces only) mirrors ``_normalize_instrument_number``
    # exactly so a Python "duplicate" and a database "duplicate" always agree.
    # These apply via ``pool.post_constraint``: on a production DB that
    # already has dirty duplicate data, adding the index only logs a warning
    # instead of failing the upgrade; the Python constraints below are what
    # protects every new record either way.
    _check_number_uniq_idx = models.UniqueIndex(
        "(company_id, btrim(check_number)) "
        "WHERE document_type IN ('check', 'echeck') AND btrim(check_number) <> ''",
        "Check number must be unique per company for check and echeck vouchers.",
    )
    _transfer_voucher_number_uniq_idx = models.UniqueIndex(
        "(company_id, document_type, btrim(voucher_number)) "
        "WHERE document_type IN ('bank_transfer', 'cash_deposit') "
        "AND btrim(voucher_number) <> ''",
        "Voucher number must be unique per company and document type for "
        "bank transfer and cash deposit vouchers.",
    )
    _retention_voucher_number_uniq_idx = models.UniqueIndex(
        "(company_id, partner_id, btrim(voucher_number)) "
        "WHERE document_type = 'retention_certificate' "
        "AND btrim(voucher_number) <> ''",
        "Voucher number must be unique per company and customer for "
        "retention certificate vouchers.",
    )

    @api.depends("amount", "document_type")
    def _compute_collected_amount(self):
        for voucher in self:
            voucher.collected_amount = (
                0.0
                if voucher.document_type in self._SELLER_PARTNER_TYPES
                else voucher.amount
            )

    @api.depends(
        "to_account",
        "document_type",
        "company_id",
        "company_id.bank_ids.sanitized_acc_number",
    )
    def _compute_to_account_mismatch(self):
        """Flag (never block) a `to_account` that misses every registered account.

        Opt-in by configuration, exactly like the constraint this replaces:
        while the company has no `res.partner.bank` rows of its own, the flag
        stays False for every voucher -- otherwise every existing transfer/
        deposit voucher would light up the moment this feature ships.
        Comparison uses `sanitized_acc_number` so formatting differences
        (spaces, dashes) never cause a false mismatch.
        """
        for voucher in self:
            mismatch = False
            if voucher.document_type in self._TRANSFER_DUPLICATE_TYPES:
                to_account = (voucher.to_account or "").strip()
                if to_account:
                    company_numbers = {
                        number
                        for number in voucher.company_id.bank_ids.mapped(
                            "sanitized_acc_number"
                        )
                        if number
                    }
                    if company_numbers:
                        mismatch = (
                            sanitize_account_number(to_account) not in company_numbers
                        )
            voucher.to_account_mismatch = mismatch

    @api.model_create_multi
    def create(self, vals_list):
        sequence = self.env["ir.sequence"]
        for vals in vals_list:
            self._apply_seller_partner(vals)
            company = self.env["res.company"].browse(
                vals.get("company_id") or self.env.company.id
            )
            company._assert_new_work(vals.get("seller_id"), vals.get("document_type"))
        self._apply_open_sheet_auto_assign(vals_list)
        for vals in vals_list:
            if vals.get("state") == "validated_collections":
                raise UserError(
                    _(
                        "A voucher cannot be set to Validated by Collections by hand "
                        "because its proof must be reviewed.\n\n"
                        "Approve it in Document Review, from its collection sheet."
                    )
                )
            # Registration time is ORM-owned; callers must not forge create_date.
            vals.pop("create_date", None)
            vals.pop("write_date", None)
            if vals.get("name", "/") in (False, "/", "New"):
                company_id = vals.get("company_id") or self.env.company.id
                vals["name"] = (
                    sequence.with_company(company_id).next_by_code("collection.voucher")
                    or "/"
                )
            if vals.get("sheet_id"):
                self._ensure_sheet_membership_unlocked(vals["sheet_id"])
        self._raise_if_duplicate_identity_in_batch(vals_list)
        return super().create(vals_list)

    @api.private
    def _apply_seller_partner(self, vals):
        """Stamp the seller's own partner; refuse a customer partner."""
        document_type = vals.get("document_type")
        if document_type not in self._SELLER_PARTNER_TYPES:
            return
        if vals.get("customer_identification"):
            if document_type == "seller_deposit":
                raise UserError(
                    _(
                        "A seller deposit cannot have a customer identification "
                        "because it belongs to the seller.\n\n"
                        "Leave the customer identification empty."
                    )
                )
            raise UserError(
                _(
                    "A seller commission cannot have a customer identification "
                    "because it belongs to the seller.\n\n"
                    "Leave the customer identification empty."
                )
            )
        seller = self.env["res.users"].browse(record_id(vals.get("seller_id")))
        if not seller and vals.get("sheet_id"):
            seller = self.env["collection.sheet"].browse(vals["sheet_id"]).seller_id
        if not seller:
            raise UserError(
                _(
                    "A seller is required.\n\n"
                    "Choose one of the company's enabled sellers."
                )
            )
        partner_id = record_id(vals.get("partner_id"))
        if partner_id and partner_id != seller.partner_id.id:
            if document_type == "seller_deposit":
                raise UserError(
                    _(
                        "A seller deposit cannot have a customer because it belongs "
                        "to the seller.\n\n"
                        "Leave the customer empty; it is filled in automatically."
                    )
                )
            raise UserError(
                _(
                    "A seller commission cannot have a customer because it "
                    "belongs to the seller.\n\n"
                    "Leave the customer empty; it is filled in automatically."
                )
            )
        vals["partner_id"] = seller.partner_id.id

    @api.private
    def _write_with_seller_partner(self, vals):
        """Move seller-type vouchers to the new seller's partner with the seller.

        Returns ``(vals, result)``: a mixed batch is written in two parts and
        ``result`` is set; otherwise ``vals`` carries the partner to write.
        """
        if "seller_id" not in vals or "partner_id" in vals:
            return vals, None
        moving = self.filtered(
            lambda voucher: voucher.document_type in self._SELLER_PARTNER_TYPES
        )
        if not moving:
            return vals, None
        if moving != self:
            return vals, (self - moving).write(vals) and moving.write(vals)
        seller = self.env["res.users"].browse(record_id(vals["seller_id"]))
        if not seller:
            # The seller check below refuses it with its own message.
            return vals, None
        return dict(vals, partner_id=seller.partner_id.id), None

    @api.model
    def _collection_move_seller_vouchers_to_seller_partner(self):
        """Repoint legacy seller vouchers to the seller's partner (data update).

        Seller deposits and commissions used to share two seeded partners with
        no company, which a Collections User's company boundary cannot read.
        Raw SQL on purpose: closed sheets and approvals lock ``partner_id``
        against ORM writes, and this is a one-off data correction, not a
        business edit. Idempotent: once moved, nothing matches again.
        """
        legacy = self.env["res.partner"]
        for xmlid in (
            "collection.partner_seller_deposit",
            "collection.partner_seller_commission",
        ):
            legacy |= (
                self.env.ref(xmlid, raise_if_not_found=False) or self.env["res.partner"]
            )
        if not legacy:
            return True
        self.env.flush_all()
        self.env.cr.execute(
            """
            UPDATE collection_voucher AS voucher
               SET partner_id = seller.partner_id
              FROM res_users AS seller
             WHERE seller.id = voucher.seller_id
               AND voucher.partner_id IN %s
               AND voucher.document_type IN %s
            """,
            (tuple(legacy.ids), tuple(self._SELLER_PARTNER_TYPES)),
        )
        self.env.invalidate_all()
        legacy.filtered("active").write({"active": False})
        return True

    def _selection_document_type(self):
        """Allowed company types, plus each record's current value if later dropped.

        Labels come from the ``collection.document.type`` catalog, whose ``name``
        is ``translate=True``. A selection resolved by method never passes through
        ``ir.model.fields.selection``, so ``_description_selection`` hands back the
        constant verbatim -- English in every language. The catalog mirrors
        ``_DOCUMENT_TYPE_SELECTION`` code for code, so reading the label off the
        record keeps en_US byte-identical while giving es_AR a translation.
        """
        allowed = self.env.company.allowed_document_type_ids
        allowed_codes = set(allowed.mapped("code"))
        current_codes = {rec.document_type for rec in self if rec.document_type}
        keep = allowed_codes | current_codes
        catalog = allowed
        missing = current_codes - allowed_codes
        if missing:
            catalog |= self.env["collection.document.type"].search(
                [("code", "in", list(missing))]
            )
        labels = {rec.code: rec.name for rec in catalog}
        return [
            (code, labels.get(code) or label)
            for code, label in self._DOCUMENT_TYPE_SELECTION
            if code in keep
        ]

    @api.private
    def _apply_open_sheet_auto_assign(self, vals_list):
        Sheet = self.env["collection.sheet"]
        resolved_sheet_ids = {}
        for vals in vals_list:
            seller_id = vals.get("seller_id")
            if seller_id and not vals.get("sheet_id"):
                company_id = vals.get("company_id") or self.env.company.id
                company = self.env["res.company"].browse(company_id)
                if not company.auto_create_sheet:
                    continue
                key = (company_id, seller_id)
                if key not in resolved_sheet_ids:
                    resolved_sheet_ids[key] = Sheet._resolve_open_sheet_id_for_create(
                        seller_id, company_id
                    )
                vals["sheet_id"] = resolved_sheet_ids[key]

    def write(self, vals):
        if not self:
            return True
        blocked = {
            f"{prefix}_{name}"
            for prefix in ("ocr", "seller")
            for name in self._REVIEW_EDITABLE_FIELDS
        }
        if blocked & set(vals):
            raise UserError(
                _(
                    "The values read by OCR and confirmed by the seller cannot "
                    "be changed because they are kept as a record.\n\n"
                    "Correct the voucher's own fields instead."
                )
            )
        if _REPLACED_CASH_FIELDS & set(vals) and not is_privileged(
            "collection_cash_replacement"
        ):
            raise UserError(
                _(
                    "The replaced cash cannot be edited because it is computed "
                    "when a seller deposit or commission is validated.\n\n"
                    "Correct that deposit or commission instead."
                )
            )
        self._ensure_sheet_business_fields_unlocked(vals)
        vals, split_result = self._write_with_seller_partner(vals)
        if split_result is not None:
            return split_result
        vals, split_result = self._prepare_partner_reassign_write(vals)
        if split_result is not None:
            return split_result
        vals, receipt_move = self._prepare_partner_receipt_move(vals)
        # After the sheet freeze checks, so a frozen sheet keeps its own error.
        self._ensure_approved_money_fields_unlocked(vals)
        if "sheet_id" in vals:
            new_sheet_id = record_id(vals.get("sheet_id")) or False
            self.filtered(
                lambda voucher: voucher.sheet_id.id != new_sheet_id
            )._raise_if_in_cash_swap()
            self._ensure_sheet_membership_unlocked(vals.get("sheet_id"))
        if "allocation_id" in vals:
            self._ensure_allocation_membership_writable(vals.get("allocation_id"))
        if "seller_id" in vals or "document_type" in vals:
            for voucher in self:
                seller = vals["seller_id"] if "seller_id" in vals else voucher.seller_id
                document_type = (
                    vals["document_type"] if "document_type" in vals else None
                )
                voucher.company_id._assert_new_work(seller, document_type)
        if "message_main_attachment_id" in vals:
            if len(self) > 1:
                return all(rec.write(vals) for rec in self)
            new_id = record_id(vals.get("message_main_attachment_id"))
            self._validate_main_attachment_id(new_id)
            self._ensure_proof_change_allowed(new_id)
            if self.state == "validated_collections" and (
                self._proof_change_reopens_review(new_id)
            ):
                # The replacement belongs to the approval being undone. Give
                # the cash back before the state leaves validated_collections
                # and before an amount in the same write drops under it.
                self._reverse_cash_replacement()
            vals = self._vals_with_review_reset_on_new_attachment(vals)
        intercepted = self._intercept_state_write(vals)
        if intercepted is not None:
            return intercepted
        if {
            "document_type",
            "check_number",
            "voucher_number",
            "company_id",
            "partner_id",
        } & set(vals):
            self._raise_if_duplicate_identity_on_write(vals)
        entering = self._cash_replacers_entering_validated_collections(vals)
        raises = self._amount_raises(vals) if receipt_move is None else {}
        result = super().write(vals)
        self._put_raises_on_account(raises)
        entering._run_cash_replacement()
        if receipt_move is not None:
            self._move_receipt_money_to_partner(receipt_move)
        return result

    def action_validate_seller(self):
        if any(voucher.state != "draft" for voucher in self):
            raise UserError(
                _(
                    "Only draft vouchers can be validated by the seller, and "
                    "some of these are already validated.\n\n"
                    "Leave them out of the selection."
                )
            )
        with privileged("collection_audited_state"):
            return self.write({"state": "validated_seller"})

    def action_back_to_draft(self):
        """Undo the seller or collections validation so the voucher can change.

        Allowed while the sheet is open or submitted, or without a sheet; a
        later sheet is reset to open first. A deposit or commission gives back
        the cash it replaced. Cash still replaced by another voucher waits until
        that voucher goes back to draft, so no swap points at a missing voucher.
        A draft voucher can be edited and deleted.
        """
        check_collection_role(
            self.env,
            COLLECTION_USER_GROUP,
            _(
                "Only Collections Users can send vouchers back to draft.\n\n"
                "Ask a Collections User to do it."
            ),
        )
        if any(voucher.state == "draft" for voucher in self):
            raise UserError(
                _(
                    "Only validated vouchers can go back to draft, and some of "
                    "these are already in draft.\n\n"
                    "Leave them out of the selection."
                )
            )
        if any(self._sheet_is_frozen(voucher.sheet_id) for voucher in self):
            raise UserError(
                _(
                    "The voucher cannot go back to draft because its collection "
                    "sheet is no longer open or submitted.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        self._reverse_cash_replacement()
        replaced = self.filtered(
            lambda voucher: voucher.document_type == "cash"
            and voucher.currency_id.compare_amounts(voucher.replaced_amount, 0.0) > 0
        )
        if replaced:
            raise UserError(
                _(
                    "This cash cannot go back to draft because it is replaced by "
                    "a seller deposit or commission:\n%s\n\n"
                    "Send that deposit or commission back to draft first.",
                    bullet_list(replaced.mapped("name")),
                )
            )
        with privileged("collection_audited_state"):
            self.write({"state": "draft", "reviewed_by": False, "reviewed_at": False})
        for voucher in self:
            voucher.message_post(body=_("Voucher sent back to draft."))
        return True

    def action_remove_from_sheet(self):
        """Take the voucher off its sheet and allocation; the voucher stays.

        Allowed while the sheet is open or submitted. Its receipt values go
        with it, as on delete, so the allocation keeps its applied debt for the
        back office to lower. A voucher in a cash swap stays on its sheet.
        """
        check_collection_role(
            self.env,
            COLLECTION_USER_GROUP,
            _(
                "Only Collections Users can remove vouchers from a sheet.\n\n"
                "Ask a Collections User to do it."
            ),
        )
        loose = self.filtered(lambda voucher: not voucher.sheet_id)
        if loose:
            raise UserError(
                _(
                    "These vouchers are not on a collection sheet, so they "
                    "cannot be removed from one:\n%s\n\n"
                    "Leave them out of the selection.",
                    bullet_list(loose.mapped("name")),
                )
            )
        if any(self._sheet_is_frozen(voucher.sheet_id) for voucher in self):
            raise UserError(
                _(
                    "The voucher cannot be removed because its collection sheet "
                    "is no longer open or submitted.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        self._raise_if_in_cash_swap()
        for voucher in self:
            voucher.sheet_id.message_post(
                body=_("Voucher %s removed from the sheet.", voucher.name)
            )
        self.receipt_value_ids.unlink()
        self.write({"allocation_id": False, "sheet_id": False})
        return True

    def action_create_collection_sheet(self):
        seller = self._seller_for_sheet_action()
        companies = self.mapped("company_id")
        if len(companies) != 1:
            raise UserError(
                _(
                    "The selected vouchers belong to different companies.\n\n"
                    "Select vouchers of a single company."
                )
            )
        company = companies
        Sheet = self.env["collection.sheet"]
        Sheet._raise_if_seller_has_open_sheet(seller, company)
        sheet = Sheet.create({"seller_id": seller.id, "company_id": company.id})
        self.sheet_id = sheet
        return {
            "type": "ir.actions.act_window",
            "name": _("Collection Sheet"),
            "res_model": "collection.sheet",
            "res_id": sheet.id,
            "view_mode": "form",
            "target": "current",
        }

    @api.private
    def _seller_for_sheet_action(self):
        if not self:
            raise UserError(_("Select at least one payment voucher."))
        if any(not voucher.seller_id for voucher in self):
            raise UserError(
                _(
                    "Some of the selected vouchers have no seller, so a sheet "
                    "cannot be created.\n\n"
                    "Set the seller on those vouchers first."
                )
            )
        sellers = self.mapped("seller_id")
        if len(sellers) != 1:
            raise UserError(
                _(
                    "The selected vouchers belong to different sellers, and each "
                    "sheet is for one seller.\n\n"
                    "Select vouchers of a single seller."
                )
            )
        if any(voucher.sheet_id for voucher in self):
            raise UserError(
                _(
                    "Some of the selected vouchers are already on a collection "
                    "sheet.\n\n"
                    "Select only vouchers without a sheet."
                )
            )
        return sellers

    @api.private
    def _prepare_partner_reassign_write(self, vals):
        if "partner_id" not in vals:
            return vals, None
        self._ensure_partner_reassign_unlocked(vals.get("partner_id"))
        if len(self) > 1:
            return vals, all(rec.write(vals) for rec in self)
        return vals, None

    @api.private
    def _prepare_partner_receipt_move(self, vals):
        """Plan taking a customer voucher's receipt money to its new customer.

        Returns ``(vals, plan)``. ``vals`` gains the new customer's allocation
        on the voucher's sheet (or none) unless the write names one. ``plan``
        is None when no receipt value moves; otherwise its ``surplus_kind``
        is the kind the voucher held most of (invoice on a tie), used for the
        money beyond the new customer's unfunded applied debt when that
        customer's debt is of both kinds or of none.

        Only a voucher with receipt values moves: an allocated voucher without
        any still refuses a customer change until it leaves its allocation.
        Seller deposits and commissions follow their seller, never a customer.
        Money on an issued receipt, or in a cash swap, cannot move.
        ``_prepare_partner_reassign_write`` has already split a batch.
        """
        if "partner_id" not in vals or not self:
            return vals, None
        self.ensure_one()
        new_partner_id = record_id(vals.get("partner_id")) or False
        values = self.receipt_value_ids
        if (
            not values
            or self.document_type in self._SELLER_PARTNER_TYPES
            or (self.partner_id.id or False) == new_partner_id
        ):
            return vals, None
        self._raise_if_receipt_money_locked(values)
        if "allocation_id" not in vals and self.sheet_id:
            target = self.env["collection.allocation"]
            if new_partner_id:
                target = target.search(
                    [
                        ("sheet_id", "=", self.sheet_id.id),
                        ("partner_id", "=", new_partner_id),
                    ],
                    limit=1,
                )
            vals = dict(vals, allocation_id=target.id or False)
        return vals, {"surplus_kind": self._largest_share_kind(values)}

    @api.model
    @api.private
    def _largest_share_kind(self, values):
        """The document kind ``values`` hold most money on (invoice on a tie)."""
        shares = {}
        for value in values:
            kind = value.receipt_id.document_kind
            shares[kind] = shares.get(kind, 0.0) + (value.amount or 0.0)
        kinds = [kind for kind, _label in DOCUMENT_KIND_SELECTION]
        return max(kinds, key=lambda kind: (shares.get(kind, 0.0), -kinds.index(kind)))

    @api.model
    @api.private
    def _on_account_kind(self, allocation, surplus_kind):
        """The kind of receipt that keeps money on account on ``allocation``.

        The only kind of debt the allocation has, else ``surplus_kind``.
        """
        debt_kinds = set(allocation.line_ids.mapped("document_kind"))
        return debt_kinds.pop() if len(debt_kinds) == 1 else surplus_kind

    @api.private
    def _raise_if_receipt_money_locked(self, values):
        self.ensure_one()
        if any(value.receipt_id.state == "issued" for value in values):
            raise UserError(
                _(
                    "The customer of voucher %s cannot be changed because its "
                    "money is on an issued collection receipt.\n\n"
                    "Issued receipts are final.",
                    self.name,
                )
            )
        if any(
            self.currency_id.compare_amounts(amount or 0.0, 0.0) > 0
            for amount in (self.replaced_amount, self.replacing_amount)
        ):
            raise UserError(
                _(
                    "The customer of voucher %s cannot be changed because it is "
                    "part of a cash swap.\n\n"
                    "Send the seller deposit or commission back to draft first.",
                    self.name,
                )
            )

    @api.private
    def _move_receipt_money_to_partner(self, plan):
        """Take every receipt value off and fund the new allocation's receipts.

        Each document kind first gets what it applies and no receipt value
        covers yet, invoice before quotation; the rest goes on account to the
        only kind of debt the allocation has, else to the plan's surplus kind.
        Without an allocation the money
        stays free. Only an open or submitted sheet gets here
        (``_ensure_partner_reassign_unlocked``), so no board circuit has to be
        redistributed.
        """
        self.ensure_one()
        self.receipt_value_ids.unlink()
        allocation = self.allocation_id
        currency = self.currency_id
        free = currency.round((self.amount or 0.0) - (self.replaced_amount or 0.0))
        if allocation and currency.compare_amounts(free, 0.0) > 0:
            Value = self.env["collection.receipt.value"]
            for kind, _label in DOCUMENT_KIND_SELECTION:
                applied = sum(
                    allocation.line_ids.filtered(
                        lambda line, current=kind: line.document_kind == current
                    ).mapped("amount_applied")
                )
                funded = sum(
                    allocation.receipt_ids.filtered(
                        lambda receipt, current=kind: receipt.document_kind == current
                    ).value_ids.mapped("amount")
                )
                amount = min(currency.round(applied - funded), free)
                if currency.compare_amounts(amount, 0.0) <= 0:
                    continue
                receipt = self._partner_move_receipt(allocation, kind)
                Value._grow_voucher_amount(receipt, self, amount)
                free = currency.round(free - amount)
            if currency.compare_amounts(free, 0.0) > 0:
                kind = self._on_account_kind(allocation, plan["surplus_kind"])
                receipt = self._partner_move_receipt(allocation, kind)
                Value._grow_voucher_amount(receipt, self, free)

    @api.private
    def _amount_raises(self, vals):
        """``{voucher id: raise}`` for allocated vouchers with receipt values.

        A voucher without receipt values already counts in full on its
        allocation, and one leaving or changing allocation in the same write
        has its money placed by that flow, so neither is listed.
        """
        if "amount" not in vals or "allocation_id" in vals:
            return {}
        raises = {}
        for voucher in self:
            if not voucher.allocation_id or not voucher.receipt_value_ids:
                continue
            currency = voucher.currency_id
            raised = currency.round((vals["amount"] or 0.0) - (voucher.amount or 0.0))
            if currency.compare_amounts(raised, 0.0) > 0:
                raises[voucher.id] = raised
        return raises

    @api.private
    def _put_raises_on_account(self, raises):
        """Keep each raise on account on the voucher's allocation: paid in advance.

        The raise applies no debt. It goes on the receipt of the only kind of
        debt the allocation has, else the kind the voucher holds most of, and
        never beyond the voucher's money left off every receipt. An issued
        receipt never takes it: the raise is refused.
        """
        Value = self.env["collection.receipt.value"]
        for voucher in self.browse(list(raises)):
            currency = voucher.currency_id
            free = currency.round(
                (voucher.amount or 0.0)
                - (voucher.replaced_amount or 0.0)
                - sum(voucher.receipt_value_ids.mapped("amount"))
            )
            amount = min(raises[voucher.id], free)
            if currency.compare_amounts(amount, 0.0) <= 0:
                continue
            allocation = voucher.allocation_id
            kind = self._on_account_kind(
                allocation, self._largest_share_kind(voucher.receipt_value_ids)
            )
            receipt = allocation._receipt_get_or_create(kind)
            if receipt.state == "issued":
                raise UserError(
                    _(
                        "The amount of voucher %s cannot be raised because the extra "
                        "money would go to an issued collection receipt.\n\n"
                        "Issued receipts are final.",
                        voucher.name,
                    )
                )
            Value._grow_voucher_amount(receipt, voucher, amount)

    @api.private
    def _partner_move_receipt(self, allocation, kind):
        """The receipt of ``kind`` that takes moved money; never an issued one.

        A Reset to Open keeps issued receipts, so the new customer's allocation
        may hold one on an open sheet, and creating a value checks no state.
        """
        self.ensure_one()
        receipt = allocation._receipt_get_or_create(kind)
        if receipt.state == "issued":
            raise UserError(
                _(
                    "The customer of voucher %s cannot be changed because its "
                    "money would go to an issued collection receipt of the new "
                    "customer.\n\n"
                    "Issued receipts are final.",
                    self.name,
                )
            )
        return receipt

    @api.private
    def _cash_replacers_entering_validated_collections(self, vals):
        """Return cash-replacing rows whose write is entering validated_collections."""
        if vals.get("state") != "validated_collections":
            return self.browse()
        return self.filtered(
            lambda voucher: voucher.document_type in CASH_REPLACEMENT_TYPES
            and voucher.state != "validated_collections"
        )

    @api.private
    def _run_cash_replacement(self):
        """Replace cash receipt values with this deposit or commission.

        Only the part of the amount the voucher neither holds on a receipt nor
        already replaced is replaced: money a reversal could not take back, or
        that the board assigned from the pool, already counts, and replacing
        the whole amount again would push the voucher's values above it.

        A commission is cash the seller kept, whichever receipt that cash is
        on: what receipts cannot cover comes from the sheet's cash left off
        them, and only a commission above all of it is refused. A deposit's
        excess is dropped silently.
        """
        Value = self.env["collection.receipt.value"]
        for replacer in self.sorted("id"):
            if replacer.document_type not in CASH_REPLACEMENT_TYPES:
                continue
            sheet = replacer.sheet_id
            if not sheet or sheet.state in FROZEN_SHEET_STATES:
                continue
            currency = replacer.currency_id
            covered = max(
                sum(replacer.receipt_value_ids.mapped("amount")),
                replacer.replacing_amount or 0.0,
            )
            remaining = currency.round((replacer.amount or 0.0) - covered)
            for receipt, cash_value in replacer._iter_replaceable_cash_values():
                if currency.compare_amounts(remaining, 0.0) <= 0:
                    break
                if not cash_value.exists():
                    continue
                slice_amount = min(remaining, cash_value.amount or 0.0)
                moved = Value._cash_replace(
                    receipt, cash_value.voucher_id, replacer, slice_amount
                )
                remaining = currency.round(remaining - moved)
            if replacer.document_type != "seller_commission":
                continue
            remaining = replacer._replace_cash_off_receipts(remaining)
            if currency.compare_amounts(remaining, 0.0) > 0:
                raise UserError(
                    _(
                        "The seller commission is higher than the cash left on the "
                        "sheet to cover it.\n\n"
                        "Lower the commission withheld, or check the cash vouchers "
                        "and seller deposits."
                    )
                )

    @api.private
    def _replace_cash_off_receipts(self, remaining):
        """Replace the sheet's cash that is on no receipt, oldest upload first.

        Cash never placed on a receipt still counts in full as its customer's
        money, paid on account. It goes on that customer's invoice receipt
        first, the kind such an advance already counts as, so the swap changes
        neither what the customer paid nor the seller's commission. Any other
        money off the receipts is nobody's collected money: it is swapped on
        the two vouchers alone, and that share of this voucher waits in the
        receipt proposal board's unassigned pool.

        Returns what the cash could not cover.
        """
        self.ensure_one()
        Value = self.env["collection.receipt.value"]
        currency = self.currency_id
        epoch = fields.Datetime.from_string("1970-01-01 00:00:00")
        cash_vouchers = self.sheet_id.voucher_ids.filtered(
            lambda voucher: voucher.document_type == "cash" and voucher.state != "draft"
        ).sorted(lambda voucher: (voucher.create_date or epoch, voucher.id))
        for cash in cash_vouchers:
            if currency.compare_amounts(remaining, 0.0) <= 0:
                break
            free = currency.round(
                (cash.amount or 0.0)
                - (cash.replaced_amount or 0.0)
                - sum(cash.receipt_value_ids.mapped("amount"))
            )
            amount = min(remaining, free)
            if currency.compare_amounts(amount, 0.0) <= 0:
                continue
            receipt = self.env["collection.receipt"]
            if (
                cash.allocation_id
                and not cash.receipt_value_ids
                and not cash.replaced_amount
            ):
                receipt = cash.allocation_id._receipt_get_or_create("invoice")
            if receipt and receipt.state != "issued":
                Value._grow_voucher_amount(receipt, cash, free)
                amount = Value._cash_replace(receipt, cash, self, amount)
            else:
                self._book_replaced_cash(cash, amount)
            remaining = currency.round(remaining - amount)
        return remaining

    @api.model
    @api.private
    def _replacement_fifo_key(self, line):
        """Same shape as satellite `_proposal_fifo_key` (due_date, number)."""
        return (line.due_date or date.max, line.invoice_number or "")

    @api.model
    @api.private
    def _replacement_receipt_fifo_key(self, receipt):
        """Earliest applied-line FIFO key on the receipt; undated applications last."""
        keys = [self._replacement_fifo_key(line) for line in receipt.line_ids]
        return min(keys) if keys else (date.max, "")

    @api.model
    @api.private
    def _replacement_cash_upload_key(self, value):
        """Oldest-uploaded cash first; id breaks equal create_date."""
        uploaded = value.voucher_id.create_date or fields.Datetime.from_string(
            "1970-01-01 00:00:00"
        )
        return (uploaded, value.id)

    @api.private
    def _iter_replaceable_cash_values(self):
        """Yield replaceable cash: skip issued, then quotation then invoice, FIFO."""
        self.ensure_one()
        receipts = self.sheet_id.allocation_ids.receipt_ids.filtered(
            lambda receipt: receipt.state != "issued"
        )
        for kind in ("quotation", "invoice"):
            kind_receipts = receipts.filtered(
                lambda receipt, current=kind: receipt.document_kind == current
            ).sorted(key=self._replacement_receipt_fifo_key)
            for receipt in kind_receipts:
                cash_values = receipt.value_ids.filtered(
                    lambda value: value.voucher_id.document_type == "cash"
                ).sorted(key=self._replacement_cash_upload_key)
                for cash_value in cash_values:
                    yield receipt, cash_value

    @api.private
    def _reverse_cash_replacement(self):
        """Give back the cash these deposits or commissions replaced.

        No ledger is kept: the cash a replacing voucher took is its
        ``replacing_amount``, booked on the cash vouchers as their
        ``replaced_amount``. The undo works from the current receipt values:
        each value the voucher holds on a receipt that is not issued moves
        back to cash vouchers of the sheet that still have replaced cash,
        first the cash already on that receipt, then the receipt customer's
        cash, oldest upload first. Money the board returned to the unassigned
        pool sits on no receipt, so its share is given back on the counters
        alone and the cash holds it as free money. Issued receipts are never
        touched, so what they hold stays replaced. Afterwards a later approval
        replaces again from scratch.

        Every path that leaves ``validated_collections`` for a deposit or a
        commission (a new proof, a commission resync) calls this.
        """
        for voucher in self.sorted("id"):
            voucher._reverse_one_cash_replacement()

    @api.private
    def _reverse_one_cash_replacement(self):
        self.ensure_one()
        if self.document_type not in CASH_REPLACEMENT_TYPES:
            return
        currency = self.currency_id
        owed = currency.round(self.replacing_amount or 0.0)
        if currency.compare_amounts(owed, 0.0) <= 0:
            return
        # Read before any slice moves: what this voucher holds on no receipt.
        unplaced = currency.round(
            (self.amount or 0.0) - sum(self.receipt_value_ids.mapped("amount"))
        )
        Value = self.env["collection.receipt.value"]
        for value in self.receipt_value_ids.sorted("id"):
            receipt = value.receipt_id
            if receipt.state == "issued":
                continue
            held = currency.round(value.amount or 0.0)
            for cash in self._replaced_cash_by_preference(receipt):
                left = min(owed, held, cash.replaced_amount or 0.0)
                if currency.compare_amounts(left, 0.0) <= 0:
                    continue
                moved = Value._cash_reverse(receipt, cash, self, left)
                owed = currency.round(owed - moved)
                held = currency.round(held - moved)
                if currency.compare_amounts(min(owed, held), 0.0) <= 0:
                    break
            if currency.compare_amounts(owed, 0.0) <= 0:
                return
        unreturned = currency.round(min(owed, unplaced))
        for cash in self._replaced_cash_by_preference():
            if currency.compare_amounts(unreturned, 0.0) <= 0:
                break
            share = currency.round(min(unreturned, cash.replaced_amount or 0.0))
            self._book_replaced_cash(cash, -share)
            unreturned = currency.round(unreturned - share)

    @api.private
    def _raise_if_in_cash_swap(self):
        """Refuse moving swapped vouchers off their sheet.

        A swap is undone through the cash of the replacing voucher's sheet, so
        a deposit or commission, or the cash it replaced, that left the sheet
        could never give the cash back nor be deleted.
        """
        swapped = self.filtered(
            lambda voucher: any(
                voucher.currency_id.compare_amounts(amount or 0.0, 0.0) > 0
                for amount in (voucher.replaced_amount, voucher.replacing_amount)
            )
        )
        if swapped:
            raise UserError(
                _(
                    "These vouchers must stay on their collection sheet because "
                    "they are part of a cash swap:\n%s\n\n"
                    "Send the seller deposit or commission back to draft first.",
                    bullet_list(swapped.mapped("name")),
                )
            )

    @api.private
    def _replaced_cash_by_preference(self, receipt=None):
        """Cash vouchers of this sheet with replaced cash, in give-back order.

        Cash already on ``receipt`` first, then the receipt customer's cash,
        then the rest; oldest upload first within each group.
        """
        self.ensure_one()
        cash = self.sheet_id.voucher_ids.filtered(
            lambda voucher: voucher.document_type == "cash"
            and voucher.currency_id.compare_amounts(voucher.replaced_amount, 0.0) > 0
        )
        on_receipt = receipt.value_ids.voucher_id if receipt else self.browse()
        partner = receipt.allocation_id.partner_id if receipt else False
        epoch = fields.Datetime.from_string("1970-01-01 00:00:00")
        return cash.sorted(
            key=lambda voucher: (
                voucher not in on_receipt,
                not partner or voucher.partner_id != partner,
                voucher.create_date or epoch,
                voucher.id,
            )
        )

    @api.private
    def _book_replaced_cash(self, cash, amount):
        """Book ``amount`` of ``cash`` as replaced by this voucher (< 0 gives back)."""
        self.ensure_one()
        currency = self.currency_id
        with privileged("collection_cash_replacement"):
            cash.write(
                {
                    "replaced_amount": currency.round(
                        (cash.replaced_amount or 0.0) + amount
                    )
                }
            )
            self.write(
                {
                    "replacing_amount": currency.round(
                        (self.replacing_amount or 0.0) + amount
                    )
                }
            )

    @api.private
    def _resync_seller_commission(self, amount):
        """Set this commission to ``amount`` and replace cash for it again.

        Returns whether the voucher changed. The old replacement is reversed
        first, so the amount never sits below the values it holds; zero leaves
        a void voucher at zero.
        """
        self.ensure_one()
        currency = self.currency_id
        if currency.compare_amounts(self.amount or 0.0, amount) == 0:
            return False
        self._reverse_cash_replacement()
        with privileged("collection_audited_state"):
            self.write({"amount": amount})
        if currency.compare_amounts(amount, 0.0) > 0:
            self._run_cash_replacement()
        return True

    @api.private
    def _intercept_state_write(self, vals):
        if "state" not in vals or is_privileged("collection_audited_state"):
            return None
        target = vals["state"]
        if target == "validated_collections":
            raise UserError(
                _(
                    "A voucher cannot be set to Validated by Collections by hand "
                    "because its proof must be reviewed.\n\n"
                    "Approve it in Document Review, from its collection sheet."
                )
            )
        if target == "validated_seller":
            if "message_main_attachment_id" in vals:
                return None
            rest = {key: value for key, value in vals.items() if key != "state"}
            if rest:
                raises = self._amount_raises(rest)
                super().write(rest)
                self._put_raises_on_account(raises)
            return self.action_validate_seller()
        if target == "draft":
            # Every way back to draft gives the replaced cash back, so a raw
            # write goes through Back to Draft, proof key or not.
            decided = self.filtered(lambda voucher: voucher.state != "draft")
            if not decided:
                return None
            decided.action_back_to_draft()
            rest = {key: value for key, value in vals.items() if key != "state"}
            return self.write(rest) if rest else True
        return None

    @api.private
    def _closed_membership_user_error(self):
        return UserError(
            _(
                "Vouchers cannot be added or removed because the collection "
                "sheet is no longer open or submitted.\n\n"
                "Use the Reset to Open button on the sheet first."
            )
        )

    @api.private
    def _sheet_is_frozen(self, sheet):
        return bool(sheet) and sheet.state not in ADMIN_EDITABLE_SHEET_STATES

    @api.private
    def _ensure_sheet_membership_unlocked(self, new_sheet_id):
        if is_privileged("collection_sheet_unlinking"):
            return
        target = (
            self.env["collection.sheet"].browse(new_sheet_id)
            if new_sheet_id
            else self.env["collection.sheet"]
        )
        if self._sheet_is_frozen(target):
            raise self._closed_membership_user_error()
        for voucher in self:
            current = voucher.sheet_id
            if self._sheet_is_frozen(current) and current != target:
                raise self._closed_membership_user_error()

    @api.private
    def _ensure_partner_reassign_unlocked(self, new_partner):
        new_id = record_id(new_partner)
        for voucher in self:
            if not self._sheet_is_frozen(voucher.sheet_id):
                continue
            if (voucher.partner_id.id or False) != new_id:
                raise self._closed_membership_user_error()

    @api.private
    def _ensure_sheet_business_fields_unlocked(self, vals):
        if not (self._REVIEW_EDITABLE_FIELDS & set(vals)):
            return
        if any(self._sheet_is_frozen(voucher.sheet_id) for voucher in self):
            raise UserError(
                _(
                    "This voucher cannot be edited because its collection sheet "
                    "is no longer open or submitted.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )

    @api.private
    def _ensure_approved_money_fields_unlocked(self, vals):
        """Refuse edits that would change what Document Review approved.

        Replacing the designated proof is the way back: it reopens the voucher
        to ``validated_seller``, where Document Review corrects and approves it
        again. A write that replaces the proof therefore passes, and so does
        server code inside the audited scope.
        """
        if is_privileged("collection_audited_state"):
            return
        names = self._APPROVED_LOCKED_FIELDS & set(vals)
        touches_proof = "message_main_attachment_id" in vals
        if not names and not touches_proof:
            return
        new_proof = record_id(vals.get("message_main_attachment_id"))
        for voucher in self:
            if voucher.state != "validated_collections":
                continue
            old_proof = voucher.message_main_attachment_id.id
            if touches_proof and voucher._proof_change_reopens_review(new_proof):
                continue
            if touches_proof and old_proof and not new_proof:
                raise UserError(
                    _(
                        "The proof of a validated voucher cannot be removed because "
                        "the validation depends on it.\n\n"
                        "Replace the file instead: the voucher then goes back to "
                        "Document Review."
                    )
                )
            changed = [
                name for name in names if voucher._write_changes_field(name, vals[name])
            ]
            if changed:
                labels = ", ".join(
                    self._fields[name]._description_string(self.env)
                    for name in sorted(changed)
                )
                raise UserError(
                    _(
                        "This voucher is already validated, so these fields cannot "
                        "be changed: %(fields)s.\n\n"
                        "Replace its proof file to send it back to Document Review, "
                        "and correct it there.",
                        fields=labels,
                    )
                )

    @api.private
    def _write_changes_field(self, name, value):
        """Return whether writing ``value`` would change ``name`` on this voucher."""
        self.ensure_one()
        field = self._fields[name]
        new = field.convert_to_record(
            field.convert_to_cache(value, self, validate=False), self
        )
        old = self[name]
        if field.type == "monetary":
            return self.currency_id.compare_amounts(new or 0.0, old or 0.0) != 0
        return (new or False) != (old or False)

    @api.constrains("amount")
    def _check_receipt_values_within_amount(self):
        """A lower amount MUST NOT leave receipt values above it.

        ``collection.receipt.value`` caps the split only when a value row is
        written; this is the same cap seen from the voucher side.
        """
        for voucher in self:
            total = sum(voucher.receipt_value_ids.mapped("amount"))
            if voucher.currency_id.compare_amounts(total, voucher.amount or 0.0) > 0:
                raise ValidationError(
                    _(
                        "Voucher %(voucher)s is worth %(amount)s, but the receipts "
                        "use %(used)s of it.\n\n"
                        "Lower the amounts on the receipts, or correct the voucher "
                        "amount.",
                        voucher=voucher.name,
                        amount=format_amount(
                            self.env, voucher.amount or 0.0, voucher.currency_id
                        ),
                        used=format_amount(self.env, total, voucher.currency_id),
                    )
                )

    @api.constrains("amount", "document_type")
    def _check_amount_positive(self):
        for voucher in self:
            compared = voucher.currency_id.compare_amounts(voucher.amount or 0.0, 0.0)
            if compared > 0 or (compared == 0 and voucher._is_void_seller_commission()):
                continue
            raise ValidationError(_("Amount must be greater than zero."))

    @api.private
    def _collection_payment_label(self):
        """Describe the payment as its proof shows it, never by ``document_id``.

        Type, number, date and amount, for messages a seller reads; a missing
        number or date is left out.
        """
        self.ensure_one()
        is_check = self.document_type in self._CHECK_DOCUMENT_TYPES
        number = self.check_number if is_check else self.voucher_number
        date_shown = self.check_payment_date if is_check else self.voucher_date
        name = dict(self._selection_document_type()).get(
            self.document_type, self.document_type
        )
        if number:
            name = _("%(payment)s No. %(number)s", payment=name, number=number)
        parts = [name]
        if date_shown:
            parts.append(format_date(self.env, date_shown))
        parts.append(format_amount(self.env, self.amount or 0.0, self.currency_id))
        return " · ".join(parts)

    @api.private
    def _is_void_seller_commission(self):
        """A minted commission set to zero by a zero declaration (Declare Cash).

        Confirm mints a commission straight into ``validated_collections`` and
        never at zero, so only a resync can bring it there. Any other
        commission still needs a positive amount.
        """
        self.ensure_one()
        return (
            self.document_type == "seller_commission"
            and self.state == "validated_collections"
        )

    @api.constrains(
        "document_type", "check_type", "check_issue_date", "check_payment_date"
    )
    def _check_check_dates_coherent(self):
        for voucher in self:
            if voucher.document_type not in ("check", "echeck"):
                continue
            issue = voucher.check_issue_date
            payment = voucher.check_payment_date
            if issue and payment and issue > payment:
                raise ValidationError(
                    _(
                        "The check issue date is after its payment date.\n\n"
                        "Correct one of the two dates."
                    )
                )
            if voucher.check_type == "deferred" and (
                not issue or not payment or payment <= issue
            ):
                raise ValidationError(
                    _(
                        "A deferred check needs a payment date later than its issue "
                        "date.\n\n"
                        "Complete both dates, or change the check type."
                    )
                )

    @api.constrains("voucher_date", "check_issue_date")
    def _check_dates_not_in_future(self):
        for voucher in self:
            today = fields.Date.context_today(voucher)
            if voucher.voucher_date and voucher.voucher_date > today:
                raise ValidationError(
                    _(
                        "The voucher date is in the future.\n\n"
                        "Enter today's date or an earlier one."
                    )
                )
            if voucher.check_issue_date and voucher.check_issue_date > today:
                raise ValidationError(
                    _(
                        "The check issue date is in the future.\n\n"
                        "Enter today's date or an earlier one."
                    )
                )

    @api.constrains("partner_id", "allocation_id")
    def _check_voucher_allocation_partner(self):
        for voucher in self:
            allocation = voucher.allocation_id
            if allocation and voucher.partner_id != allocation.partner_id:
                raise UserError(
                    _(
                        "The voucher and its allocation have different customers.\n\n"
                        "Use the same customer on both, or remove the voucher from "
                        "the allocation."
                    )
                )

    @api.constrains("sheet_id", "allocation_id")
    def _check_allocation_sheet(self):
        """An allocated voucher MUST stay on its allocation's sheet.

        Mirrors ``collection.allocation._check_voucher_sheets``: Odoo only runs
        the constraints of the model being written, so moving the voucher is
        checked from this side.
        """
        for voucher in self:
            allocation = voucher.allocation_id
            if allocation and allocation.sheet_id != voucher.sheet_id:
                raise ValidationError(
                    _(
                        "The allocation and its vouchers are on different collection "
                        "sheets.\n\n"
                        "Move the voucher to the allocation's sheet, or remove it "
                        "from the allocation."
                    )
                )

    @api.constrains("sheet_id")
    def _check_receipt_rows_on_sheet(self):
        """Receipt values MUST keep their voucher's sheet.

        Mirrors ``collection.receipt.value._check_same_allocation``, which
        only runs when a value row is written.
        """
        for voucher in self:
            sheets = voucher.receipt_value_ids.receipt_id.sheet_id
            if sheets and sheets != voucher.sheet_id:
                raise ValidationError(
                    _(
                        "The voucher and the receipt that uses it are on different "
                        "collection sheets.\n\n"
                        "Use a voucher of the receipt's sheet, or remove the voucher "
                        "from the receipt first."
                    )
                )

    @api.constrains("sheet_id", "seller_id")
    def _check_sheet_seller(self):
        for voucher in self:
            if not voucher.sheet_id:
                continue
            if not voucher.seller_id:
                raise ValidationError(
                    _(
                        "A voucher on a collection sheet needs a seller.\n\n"
                        "Choose the seller, or remove the voucher from the sheet."
                    )
                )
            if voucher.seller_id != voucher.sheet_id.seller_id:
                raise ValidationError(
                    _(
                        "The voucher and its collection sheet have different "
                        "sellers.\n\n"
                        "Choose a sheet of the voucher's seller, or correct the "
                        "seller of the voucher."
                    )
                )

    @api.model
    @api.private
    def _normalize_instrument_number(self, value):
        """Trim leading/trailing spaces (only), matching the SQL ``btrim()``
        used by the paired ``UniqueIndex``. Restricting this to plain spaces
        (rather than ``str.strip()``'s broader whitespace class) keeps the
        Python and SQL definitions of "same number" bit-for-bit identical.
        """
        return (value or "").strip(" ")

    @api.constrains("document_type", "check_number")
    def _check_check_number_required(self):
        for voucher in self:
            if voucher.document_type not in self._CHECK_DOCUMENT_TYPES:
                continue
            if not self._normalize_instrument_number(voucher.check_number):
                raise ValidationError(
                    _(
                        "Check and e-check vouchers need a check number to detect "
                        "duplicates.\n\n"
                        "Complete the Check Number field."
                    )
                )

    @api.constrains("to_account_bank_id", "company_id")
    def _check_to_account_bank_id_belongs_to_company(self):
        for voucher in self:
            bank = voucher.to_account_bank_id
            if not bank:
                continue
            if bank.partner_id != voucher.company_id.partner_id:
                raise ValidationError(
                    _(
                        "The destination account is not one of the company's bank "
                        "accounts.\n\n"
                        "Choose one of them, or add this one from Bank Accounts in "
                        "Collection Settings."
                    )
                )

    # -- Duplicate-identity checks -------------------------------------
    #
    # Each rule below is enforced twice: once as a value-based helper that
    # both an ``@api.constrains`` method and a proactive create()/write()
    # precheck can call, and once as the paired ``models.UniqueIndex``
    # above. Odoo always performs the physical INSERT/UPDATE *before*
    # running ``@api.constrains`` (see ``_create``/``_validate_fields``),
    # so a same-transaction sequential duplicate hits the SQL index first
    # and would otherwise surface as a raw, unfriendly
    # ``psycopg2.errors.UniqueViolation`` instead of our message. Calling
    # the same helper proactively -- before ``super().create()`` /
    # ``super().write()`` -- gives the ordinary (non-racing) path our
    # friendly ``ValidationError``. The UniqueIndex remains the correctness
    # backstop for a genuine concurrent race that a precheck's
    # ``self.search()`` snapshot cannot see; the ``@api.constrains`` methods
    # stay too, as defense in depth for any write that reaches the table
    # without going through these overrides.

    @api.private
    def _instrument_number_duplicate(self, domain, fname, normalized):
        """The first voucher in ``domain`` whose ``fname`` is ``normalized``.

        The match runs in SQL as ``btrim(<column>) = normalized``, the
        expression of the paired ``UniqueIndex``, so PostgreSQL answers it from
        that index instead of the ORM loading every same-type voucher of the
        company to compare them in Python. ``_search`` still applies the
        record rules, exactly as ``search`` did.
        """
        query = self._search(domain, order=self._order, limit=1)
        column = self._field_to_sql(query.table, fname, query)
        query.add_where(SQL("btrim(%s) <> ''", column))
        query.add_where(SQL("btrim(%s) = %s", column, normalized))
        return self.browse(query)

    @api.private
    def _raise_if_check_number_duplicate(
        self, company_id, check_number, exclude_id=None
    ):
        normalized = self._normalize_instrument_number(check_number)
        if not normalized:
            return
        domain = [
            ("company_id", "=", company_id),
            ("document_type", "in", list(self._CHECK_DOCUMENT_TYPES)),
        ]
        if exclude_id:
            domain.append(("id", "!=", exclude_id))
        duplicate = self._instrument_number_duplicate(
            domain, "check_number", normalized
        )
        if duplicate:
            raise ValidationError(
                _(
                    "Check number %(number)s is already registered on voucher "
                    "%(name)s.\n\n"
                    "Correct the number, or delete this voucher if it was loaded "
                    "twice.",
                    number=check_number,
                    name=duplicate[0].name,
                )
            )

    @api.private
    def _raise_if_transfer_voucher_number_duplicate(
        self, company_id, document_type, voucher_number, exclude_id=None
    ):
        normalized = self._normalize_instrument_number(voucher_number)
        if not normalized:
            return
        domain = [
            ("company_id", "=", company_id),
            ("document_type", "=", document_type),
        ]
        if exclude_id:
            domain.append(("id", "!=", exclude_id))
        duplicate = self._instrument_number_duplicate(
            domain, "voucher_number", normalized
        )
        if duplicate:
            raise ValidationError(
                _(
                    "Voucher number %(number)s is already registered on voucher "
                    "%(name)s.\n\n"
                    "Correct the number, or delete this voucher if it was loaded "
                    "twice.",
                    number=voucher_number,
                    name=duplicate[0].name,
                )
            )

    @api.private
    def _raise_if_retention_voucher_number_duplicate(
        self, company_id, partner_id, voucher_number, exclude_id=None
    ):
        normalized = self._normalize_instrument_number(voucher_number)
        if not normalized:
            return
        domain = [
            ("company_id", "=", company_id),
            ("partner_id", "=", partner_id),
            ("document_type", "=", "retention_certificate"),
        ]
        if exclude_id:
            domain.append(("id", "!=", exclude_id))
        duplicate = self._instrument_number_duplicate(
            domain, "voucher_number", normalized
        )
        if duplicate:
            raise ValidationError(
                _(
                    "Retention certificate %(number)s is already registered on "
                    "voucher %(name)s.\n\n"
                    "Correct the number, or delete this voucher if it was loaded "
                    "twice.",
                    number=voucher_number,
                    name=duplicate[0].name,
                )
            )

    @api.constrains("company_id", "document_type", "check_number")
    def _check_check_number_unique(self):
        for voucher in self:
            if voucher.document_type not in self._CHECK_DOCUMENT_TYPES:
                continue
            self._raise_if_check_number_duplicate(
                voucher.company_id.id, voucher.check_number, exclude_id=voucher.id
            )

    @api.constrains("company_id", "document_type", "voucher_number")
    def _check_transfer_voucher_number_unique(self):
        for voucher in self:
            if voucher.document_type not in self._TRANSFER_DUPLICATE_TYPES:
                continue
            self._raise_if_transfer_voucher_number_duplicate(
                voucher.company_id.id,
                voucher.document_type,
                voucher.voucher_number,
                exclude_id=voucher.id,
            )

    @api.constrains("company_id", "partner_id", "document_type", "voucher_number")
    def _check_retention_certificate_voucher_number_unique(self):
        for voucher in self:
            if voucher.document_type != "retention_certificate":
                continue
            self._raise_if_retention_voucher_number_duplicate(
                voucher.company_id.id,
                voucher.partner_id.id,
                voucher.voucher_number,
                exclude_id=voucher.id,
            )

    @api.private
    def _raise_if_duplicate_identity_in_batch(self, vals_list):
        """Proactive precheck for create(): see the note above this section."""
        seen_check = set()
        seen_transfer = set()
        seen_retention = set()
        for vals in vals_list:
            document_type = vals.get("document_type")
            company_id = vals.get("company_id") or self.env.company.id
            if document_type in self._CHECK_DOCUMENT_TYPES:
                normalized = self._normalize_instrument_number(vals.get("check_number"))
                if normalized:
                    key = (company_id, normalized)
                    if key in seen_check:
                        raise ValidationError(
                            _(
                                "Check number %(number)s is duplicated within "
                                "this request.",
                                number=vals.get("check_number"),
                            )
                        )
                    seen_check.add(key)
                    self._raise_if_check_number_duplicate(
                        company_id, vals.get("check_number")
                    )
            if document_type in self._TRANSFER_DUPLICATE_TYPES:
                normalized = self._normalize_instrument_number(
                    vals.get("voucher_number")
                )
                if normalized:
                    key = (company_id, document_type, normalized)
                    if key in seen_transfer:
                        raise ValidationError(
                            _(
                                "Voucher number %(number)s is duplicated "
                                "within this request.",
                                number=vals.get("voucher_number"),
                            )
                        )
                    seen_transfer.add(key)
                    self._raise_if_transfer_voucher_number_duplicate(
                        company_id, document_type, vals.get("voucher_number")
                    )
            if document_type == "retention_certificate":
                normalized = self._normalize_instrument_number(
                    vals.get("voucher_number")
                )
                if normalized:
                    partner_id = record_id(vals.get("partner_id"))
                    key = (company_id, partner_id, normalized)
                    if key in seen_retention:
                        raise ValidationError(
                            _(
                                "Retention certificate %(number)s is "
                                "duplicated within this request.",
                                number=vals.get("voucher_number"),
                            )
                        )
                    seen_retention.add(key)
                    self._raise_if_retention_voucher_number_duplicate(
                        company_id, partner_id, vals.get("voucher_number")
                    )

    @api.private
    def _raise_if_duplicate_identity_on_write(self, vals):
        """Proactive precheck for write(): see the note above this section."""
        for voucher in self:
            document_type = vals.get("document_type", voucher.document_type)
            company_id = vals.get("company_id", voucher.company_id.id) or (
                self.env.company.id
            )
            if document_type in self._CHECK_DOCUMENT_TYPES:
                check_number = vals.get("check_number", voucher.check_number)
                self._raise_if_check_number_duplicate(
                    company_id, check_number, exclude_id=voucher.id
                )
            if document_type in self._TRANSFER_DUPLICATE_TYPES:
                voucher_number = vals.get("voucher_number", voucher.voucher_number)
                self._raise_if_transfer_voucher_number_duplicate(
                    company_id, document_type, voucher_number, exclude_id=voucher.id
                )
            if document_type == "retention_certificate":
                voucher_number = vals.get("voucher_number", voucher.voucher_number)
                partner_id = (
                    record_id(vals.get("partner_id"))
                    if "partner_id" in vals
                    else voucher.partner_id.id
                )
                self._raise_if_retention_voucher_number_duplicate(
                    company_id, partner_id, voucher_number, exclude_id=voucher.id
                )

    @api.ondelete(at_uninstall=False)
    def _unlink_if_draft(self):
        if any(voucher.state != "draft" for voucher in self):
            raise UserError(
                _(
                    "Only draft vouchers can be deleted.\n\n"
                    "Use the Back to Draft button on the voucher first."
                )
            )
        if any(
            not self._allocation_is_draft_or_unset(voucher.allocation_id)
            for voucher in self
        ):
            raise self._allocation_membership_user_error()
        # Receipt values keep a restrict key on the voucher; a deleted voucher
        # pays nothing, so its values go with it.
        self.receipt_value_ids.unlink()

    @api.private
    def _allocation_membership_user_error(self):
        return UserError(
            _(
                "The voucher cannot enter or leave an allocation that is "
                "already confirmed.\n\n"
                "Use the Reset to Open button on the sheet first."
            )
        )

    @api.private
    def _ensure_allocation_membership_writable(self, new_allocation_id):
        target = self._allocation_from_value(new_allocation_id)
        if not self._allocation_is_draft_or_unset(target) or any(
            not self._allocation_is_draft_or_unset(voucher.allocation_id)
            for voucher in self
        ):
            raise self._allocation_membership_user_error()

    @api.private
    def _allocation_from_value(self, value):
        return self.env["collection.allocation"].browse(record_id(value) or [])

    @api.private
    def _allocation_is_draft_or_unset(self, allocation):
        return not allocation or allocation.state == "draft"

    def _message_set_main_attachment_id(
        self, attachments, force=False, filter_xml=True
    ):
        """Restrict designated proof to image/* and PDF; extras never steal."""
        attachments = attachments.filtered(self._is_designated_proof_mimetype)
        return super()._message_set_main_attachment_id(
            attachments, force=force, filter_xml=filter_xml
        )

    @api.private
    def _is_designated_proof_mimetype(self, attachment):
        mime = attachment.mimetype or ""
        return mime.startswith("image/") or mime == "application/pdf"

    @api.model
    def _validate_attachment_payload(self, attachment):
        """Validate base64 + detected MIME before posting designated proof.

        Returns ``(decoded bytes, detected mimetype)`` so callers do not have to
        decode the payload again, or ``(b"", "")`` when there is nothing to check.
        """
        if not attachment:
            return b"", ""
        raw = attachment
        if isinstance(raw, str):
            raw = raw.encode()
        try:
            decoded = b64decode(raw, validate=True)
        except binascii.Error as err:
            raise UserError(
                self.env._("Attachment content must be valid base64-encoded data.")
            ) from err
        mime = guess_mimetype(decoded) or ""
        if not (mime.startswith("image/") or mime == "application/pdf"):
            raise UserError(
                self.env._(
                    "The file cannot be used as proof because it is not an image "
                    "or a PDF (detected type: %(mimetype)s).\n\n"
                    "Attach a photo or a PDF instead.",
                    mimetype=mime or "unknown",
                )
            )
        return decoded, mime

    @api.constrains("attachment_rotation")
    def _check_attachment_rotation(self):
        for voucher in self:
            if voucher.attachment_rotation not in self._ALLOWED_ROTATIONS:
                raise UserError(
                    self.env._(
                        "Attachment rotation must be 0, 90, 180, or 270 degrees."
                    )
                )

    @api.private
    def _check_document_reviewer(self):
        check_collection_role(
            self.env,
            COLLECTION_USER_GROUP,
            self.env._(
                "Only Collections Users can review documents.\n\n"
                "Ask an administrator to give you the Collections User role."
            ),
        )

    @api.model
    def get_review_queue(self, sheet_id=None):
        self._check_document_reviewer()
        sheet = self._require_review_sheet(sheet_id)
        vouchers = self.search(
            [
                ("state", "=", "validated_seller"),
                ("message_main_attachment_id", "!=", False),
                ("sheet_id", "=", sheet.id),
            ],
            order="id",
        )
        total = len(vouchers)
        return [
            voucher._review_queue_payload(position=index, total=total)
            for index, voucher in enumerate(vouchers, start=1)
        ]

    def action_review_approve(self, sheet_id=None, vals=None):
        self._check_document_reviewer()
        sheet = self._require_review_sheet(sheet_id)
        self.ensure_one()
        self._ensure_review_sheet_member(sheet)
        self._lock_and_ensure_review_eligible()
        extra = self._editable_review_vals(vals)
        if extra:
            self.write(extra)
        self._write_review_decision()
        return True

    def action_review_set_rotation(self, sheet_id=None, degrees=None):
        self._check_document_reviewer()
        sheet = self._require_review_sheet(sheet_id)
        self.ensure_one()
        self._ensure_review_sheet_member(sheet)
        self._ensure_review_eligible()
        self.write(
            {"attachment_rotation": self._normalize_attachment_rotation(degrees)}
        )
        return True

    @api.private
    def _ensure_document_review_enabled(self):
        if not self.env.company._document_review_enabled():
            raise UserError(
                self.env._(
                    "Document Review is turned off for this company.\n\n"
                    "A Collections Manager can enable it in Collection Settings."
                )
            )

    @api.private
    def _require_review_sheet(self, sheet_id):
        self._ensure_document_review_enabled()
        if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id <= 0:
            raise UserError(
                self.env._(
                    "Document Review could not find the collection sheet.\n\n"
                    "Open the sheet and use its Document Review button."
                )
            )
        sheet = self.env["collection.sheet"].browse(sheet_id)
        if not sheet.exists():
            raise UserError(
                self.env._(
                    "Document Review could not find the collection sheet.\n\n"
                    "Open the sheet and use its Document Review button."
                )
            )
        if sheet.state not in ADMIN_EDITABLE_SHEET_STATES:
            raise UserError(
                self.env._(
                    "Document Review is only available while the collection "
                    "sheet is open or submitted.\n\n"
                    "To review its vouchers again, use the Reset to Open button "
                    "on the sheet."
                )
            )
        return sheet

    @api.private
    def _ensure_review_sheet_member(self, sheet):
        self.ensure_one()
        if self.sheet_id != sheet:
            raise UserError(
                self.env._(
                    "This voucher is no longer on the collection sheet under "
                    "review.\n\n"
                    "Reload the page to update the list."
                )
            )

    @api.private
    def _validate_main_attachment_id(self, attachment_id):
        if not attachment_id:
            return
        attachment = self.env["ir.attachment"].browse(attachment_id)
        if not attachment.exists():
            raise UserError(
                self.env._(
                    "The proof file was not found; it may have been deleted.\n\n"
                    "Attach it again."
                )
            )
        if not self._is_designated_proof_mimetype(attachment):
            raise UserError(
                self.env._(
                    "The file cannot be used as proof because it is not an image "
                    "or a PDF (detected type: %(mimetype)s).\n\n"
                    "Attach a photo or a PDF instead.",
                    mimetype=attachment.mimetype or "unknown",
                )
            )

    @api.private
    def _vals_with_review_reset_on_new_attachment(self, vals):
        if "message_main_attachment_id" not in vals:
            return vals
        self.ensure_one()
        new_id = record_id(vals.get("message_main_attachment_id"))
        old_id = self.message_main_attachment_id.id or False
        if old_id == (new_id or False):
            return vals
        vals = dict(vals)
        vals["attachment_rotation"] = 0
        if self._proof_change_reopens_review(new_id):
            vals["state"] = "validated_seller"
            vals["reviewed_by"] = False
            vals["reviewed_at"] = False
        return vals

    @api.private
    def _proof_change_reopens_review(self, new_proof):
        """Whether designating ``new_proof`` sends the voucher back to review.

        Replacing a proof always does. So does a first proof on a reviewed
        voucher of a reviewed type: it lacks one only because its approved
        proof was deleted, and nobody reviewed the new file. Cash and
        commission vouchers carry no proof to review (Confirm exempts them),
        so no file on them -- first or replacement -- reopens anything:
        reopening a commission gave back the cash it replaced, and nothing
        ever replaced it again.
        """
        self.ensure_one()
        old_proof = self.message_main_attachment_id.id or False
        if not new_proof or new_proof == old_proof:
            return False
        if self.document_type in CONFIRM_REVIEW_EXEMPT_TYPES:
            return False
        if old_proof:
            return True
        return self.state == "validated_collections"

    @api.private
    def _ensure_proof_change_allowed(self, new_proof):
        """Refuse a designated-proof change the sheet can no longer take.

        On a closed or cancelled sheet the proof stays as it is: replacing or
        clearing it would reopen review, or drop the evidence, of a frozen
        voucher. A first proof that reopens nothing still posts there, so the
        chatter keeps working. Past submitted, a reviewed voucher cannot go
        back to Document Review either: review only runs on open and
        submitted sheets, so it could never be approved again. For the same
        reason its approved proof cannot be deleted there: no new file could
        be reviewed, so the voucher would stay approved with no evidence.
        """
        self.ensure_one()
        old_proof = self.message_main_attachment_id.id or False
        if old_proof == (new_proof or False):
            return
        reopens = self._proof_change_reopens_review(new_proof)
        sheet = self.sheet_id
        if sheet.state in FROZEN_SHEET_STATES and (old_proof or reopens):
            raise UserError(
                _(
                    "The proof of this voucher cannot be changed because its "
                    "collection sheet is closed or cancelled.\n\n"
                    "Use the Reset to Open button on the sheet first."
                )
            )
        if self.state != "validated_collections" or not self._sheet_is_frozen(sheet):
            return
        if reopens:
            raise UserError(
                _(
                    "The proof cannot be replaced because the collection sheet "
                    "is past Submitted and the new file could not be reviewed.\n\n"
                    "Cancel and reinstate the sheet first."
                )
            )
        if not new_proof and self.document_type not in CONFIRM_REVIEW_EXEMPT_TYPES:
            raise UserError(
                _(
                    "The proof cannot be removed because the voucher is "
                    "validated and its collection sheet is past Submitted.\n\n"
                    "Cancel and reinstate the sheet first."
                )
            )

    @api.private
    def _normalize_attachment_rotation(self, degrees):
        try:
            rotation = int(degrees)
        except (TypeError, ValueError) as err:
            raise UserError(
                self.env._("Attachment rotation must be 0, 90, 180, or 270 degrees.")
            ) from err
        if rotation not in self._ALLOWED_ROTATIONS:
            raise UserError(
                self.env._("Attachment rotation must be 0, 90, 180, or 270 degrees.")
            )
        return rotation

    @api.private
    def _write_review_decision(self):
        with privileged("collection_audited_state"):
            self.write(
                {
                    "state": "validated_collections",
                    "reviewed_by": self.env.user.id,
                    "reviewed_at": fields.Datetime.now(),
                }
            )

    @api.private
    def _editable_review_vals(self, vals):
        """Return current-field corrections allowed on Document Review approve."""
        if not vals:
            return {}
        return {
            name: vals[name]
            for name in self._REVIEW_EDITABLE_FIELD_ORDER
            if name in vals
        }

    @api.private
    def _lock_and_ensure_review_eligible(self):
        self.ensure_one()
        self.env.cr.execute(
            """
            SELECT id FROM collection_voucher
            WHERE id = %s
            FOR UPDATE
            """,
            [self.id],
        )
        self.invalidate_recordset()
        self._ensure_review_eligible()

    @api.private
    def _ensure_review_eligible(self):
        self.ensure_one()
        if not self._is_review_eligible():
            raise UserError(
                self.env._(
                    "This voucher cannot be reviewed because it is not waiting "
                    "for review.\n\n"
                    "Check that it is validated by the seller and has a proof "
                    "file."
                )
            )

    @api.private
    def _is_review_eligible(self):
        self.ensure_one()
        return self.state == "validated_seller" and bool(
            self.message_main_attachment_id
        )

    @api.private
    def _attachment_content_url(self):
        self.ensure_one()
        attachment = self.message_main_attachment_id
        if not attachment:
            return ""
        return f"/web/content/{attachment.id}"

    @api.private
    def _review_queue_payload(self, position, total):
        self.ensure_one()
        attachment = self.message_main_attachment_id
        payload = {
            "id": self.id,
            "voucher_id": self.id,
            "voucher_name": self.name,
            "document_id": self.document_id,
            "position": position,
            "total": total,
            "attachment_filename": attachment.name,
            "mimetype": attachment.mimetype,
            "attachment_url": self._attachment_content_url(),
            "attachment_rotation": self.attachment_rotation,
            "to_account_mismatch": self.to_account_mismatch,
            # The same choices the voucher form offers this record.
            "document_type_options": [
                [code, label] for code, label in self._selection_document_type()
            ],
        }
        for name in self._REVIEW_EDITABLE_FIELD_ORDER:
            payload[name] = self[name]
        for prefix in ("ocr", "seller"):
            for name in self._REVIEW_EDITABLE_FIELDS:
                payload[f"{prefix}_{name}"] = self[f"{prefix}_{name}"]
        payload["seller_changed_fields"] = self._review_seller_changed_fields()
        return payload

    @api.private
    def _review_field_is_empty(self, name, value):
        """Return whether a typed review field value is empty."""
        if value is False or value is None:
            return True
        if name == "amount":
            return float_compare(value, 0.0, precision_digits=2) == 0
        return value == ""

    @api.private
    def _review_fields_equal(self, name, left, right):
        """Return whether two typed review field values compare equal."""
        if name == "amount":
            return float_compare(left, right, precision_digits=2) == 0
        if self._fields[name].type == "date":
            return fields.Date.to_date(left) == fields.Date.to_date(right)
        return left == right

    @api.private
    def _review_seller_raw_value(self, name, value):
        """Return the seller value to expose in seller_changed_fields."""
        if self._review_field_is_empty(name, value):
            return 0.0 if name == "amount" else False
        return value

    @api.private
    def _review_seller_changed_fields(self):
        """Return OCR-vs-seller diffs keyed in ``_REVIEW_EDITABLE_FIELD_ORDER``."""
        self.ensure_one()
        changed = {}
        for name in self._REVIEW_EDITABLE_FIELD_ORDER:
            ocr_value = self[f"ocr_{name}"]
            seller_value = self[f"seller_{name}"]
            ocr_empty = self._review_field_is_empty(name, ocr_value)
            seller_empty = self._review_field_is_empty(name, seller_value)
            if ocr_empty and seller_empty:
                continue
            if (
                not ocr_empty
                and not seller_empty
                and self._review_fields_equal(name, ocr_value, seller_value)
            ):
                continue
            changed[name] = self._review_seller_raw_value(name, seller_value)
        return changed

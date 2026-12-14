# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from __future__ import annotations

from odoo import api, models
from odoo.exceptions import UserError

from odoo.addons.muk_mcp.core.tool import mcp_tool

_RECENT_SHEET_LIMIT = 4

_LIST_COLLECTION_SHEETS_SCHEMA = {
    "type": "object",
    "properties": {
        "seller_id": {
            "type": "integer",
            "minimum": 1,
            "description": "Internal seller user id.",
        },
    },
    "required": ["seller_id"],
}


class CollectionSheetListMcpMixin(models.AbstractModel):
    """MuK MCP read tool listing the seller's most recent collection sheets."""

    _inherit = "muk_mcp.mixin"

    @api.model
    @mcp_tool(
        name="list_collection_sheets",
        description=(
            "List the authenticated seller's 4 most recent collection sheets, "
            "newest first, whatever their state except cancelled: {sheets:[{id,"
            "name,state,seller_id,date_from,date_to,voucher_count,"
            "collected_total}]}. date_from/date_to are the first and last payment "
            "loaded; collected_total is the Planilla's collected total, null when "
            "the Planilla cannot total the sheet. Pass an "
            "id to get_collection_sheet_pdf as sheet. Collections Users only."
        ),
        input_schema=_LIST_COLLECTION_SHEETS_SCHEMA,
        category="read",
        registry="mcp",
    )
    def list_collection_sheets(self, seller_id: int | None = None) -> dict:
        """Return the seller's recent sheets with their Planilla collected total.

        :raise AccessError: when the caller is not a Collections User, or the
            trusted seller header does not verify the seller.
        :raise UserError: when the seller is invalid.
        """
        self._collection_require_collection_user()
        seller = self._collection_mcp_seller(seller_id)
        sheets = self.env["collection.sheet"]._recent_sheets_for_seller(
            seller, self.env.company, limit=_RECENT_SHEET_LIMIT
        )
        sheets.check_access("read")
        return {
            "sheets": [
                {
                    **self._collection_sheet_identity(sheet),
                    "collected_total": self._collection_sheet_collected_total(sheet),
                }
                for sheet in sheets
            ]
        }

    @api.model
    @api.private
    def _collection_sheet_collected_total(self, sheet):
        """Return the Planilla collected total, or None when it cannot be totaled.

        One sheet the Planilla refuses (mixed currencies) must not hide the
        seller's other sheets from the list.
        """
        try:
            return sheet._collection_report_data()["collected_total"]
        except UserError:
            return None

# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from __future__ import annotations

from typing import Any

from odoo import _, api, models
from odoo.exceptions import UserError

from odoo.addons.collection.tools.collection_voucher import (
    _COLLECTION_AMOUNT_SCHEMA,
    _collection_reject_unknown_keys,
)
from odoo.addons.muk_mcp.core.tool import mcp_tool

_DECLARE_COLLECTION_CASH_SCHEMA = {
    "type": "object",
    "properties": {
        "seller_id": {
            "type": "integer",
            "minimum": 1,
            "description": "Internal seller user id.",
        },
        "commission_withheld": dict(_COLLECTION_AMOUNT_SCHEMA),
    },
    "required": ["seller_id", "commission_withheld"],
}


class CollectionCashDeclareMcpMixin(models.AbstractModel):
    """MuK MCP write tool kept only to refuse: submitted sheets are frozen."""

    _inherit = "muk_mcp.mixin"

    @api.model
    @mcp_tool(
        name="declare_collection_cash",
        description=(
            "Always refused: a submitted collection sheet is frozen for the "
            "seller and only the administration changes it. The seller's cash "
            "and commission_withheld are declared when the sheet is closed "
            "with close_collection_sheet. Collections Users only."
        ),
        input_schema=_DECLARE_COLLECTION_CASH_SCHEMA,
        category="write",
        registry="mcp",
    )
    def declare_collection_cash(
        self,
        seller_id: int | None = None,
        commission_withheld: Any = None,
        **kwargs: Any,
    ) -> dict:
        """Refuse the declaration: a seller never writes a submitted sheet.

        The caller and the seller identity are still checked first, so the
        refusal never tells an unverified caller anything about a seller.

        :raise AccessError: when the caller is not a Collections User, or the
            trusted seller header does not verify the seller.
        :raise UserError: always; for unknown keys or an invalid seller first.
        """
        if kwargs:
            _collection_reject_unknown_keys(
                kwargs,
                frozenset(),
                _("declare_collection_cash"),
            )
        self._collection_require_collection_user()
        self._collection_mcp_seller(seller_id)
        raise UserError(
            _(
                "A submitted collection sheet is frozen for the seller: the cash "
                "is declared when the seller closes the sheet."
            )
        )

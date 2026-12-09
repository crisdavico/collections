# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import api, models

from .collection_common import is_company_restricted

# Context key under which a partner's display name leads with its reference
# (the ERP customer code), as the collection views and payloads show it.
COLLECTION_PARTNER_REF = "collection_partner_ref"


class ResPartner(models.Model):
    _inherit = "res.partner"

    @api.depends("ref")
    @api.depends_context(COLLECTION_PARTNER_REF)
    def _compute_display_name(self):
        """Lead with ``[ref]`` inside the collection modules only."""
        res = super()._compute_display_name()
        if self.env.context.get(COLLECTION_PARTNER_REF):
            for partner in self:
                if partner.ref:
                    partner.display_name = f"[{partner.ref}] {partner.display_name}"
        return res

    @api.private
    def _collection_display_name(self):
        """The display name the collection modules show; empty for no partner."""
        return self.with_context(**{COLLECTION_PARTNER_REF: True}).display_name or ""

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        if (
            "company_id" in fields_list
            and "company_id" not in values
            and is_company_restricted(self.env)
        ):
            values["company_id"] = self.env.user.company_id.id
        return values

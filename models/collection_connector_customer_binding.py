# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools.translate import _


class CollectionConnectorCustomerBinding(models.Model):
    _name = "collection.connector.customer.binding"
    _description = "Collection Connector Customer Binding"
    _order = "connector_id, external_customer_id"
    _check_company_auto = True

    connector_id = fields.Many2one(
        comodel_name="collection.connector",
        required=True,
        ondelete="cascade",
        index=True,
        check_company=True,
    )
    external_customer_id = fields.Char(required=True, index=True)
    partner_id = fields.Many2one(
        comodel_name="res.partner",
        required=True,
        ondelete="restrict",
        index=True,
    )
    identification = fields.Char(required=True, index=True)
    customer_code = fields.Char()
    company_id = fields.Many2one(
        related="connector_id.company_id",
        store=True,
        required=True,
        precompute=True,
        index=True,
    )

    _connector_external_uniq = models.Constraint(
        "UNIQUE(connector_id, external_customer_id)",
        "This external customer is already linked to a contact in "
        "this connector.\n\n"
        "Edit the existing link instead of creating another one.",
    )
    _connector_partner_uniq = models.Constraint(
        "UNIQUE(connector_id, partner_id)",
        "This contact is already linked to another external customer "
        "in this connector.\n\n"
        "Choose another contact, or edit the existing link.",
    )

    @api.model
    @api.private
    def _collection_backfill_partner_refs(self):
        """Give bound customers without a reference their customer code.

        Only a partner whose ``ref`` is empty or blank is written, and only
        when every customer binding with a code agrees on one code once
        trimmed (the trimmed code is what is written): a partner
        bound under two different codes is left for a person to decide.
        Returns how many partners were written; a second run writes none.
        """
        self.flush_model(["partner_id", "customer_code"])
        self.env["res.partner"].flush_model(["ref"])
        # Trimmed like str.strip(): every leading and trailing whitespace
        # character (spaces, tabs, newlines), as partner creation trims it.
        self.env.cr.execute(
            r"""
            WITH trimmed AS (
                SELECT partner_id,
                       regexp_replace(customer_code, '^\s+|\s+$', '', 'g') AS code
                  FROM collection_connector_customer_binding
                 WHERE customer_code IS NOT NULL
            ),
            codes AS (
                SELECT partner_id, MIN(code) AS code
                  FROM trimmed
                 WHERE code <> ''
                 GROUP BY partner_id
                HAVING COUNT(DISTINCT code) = 1
            )
            UPDATE res_partner partner
               SET ref = codes.code,
                   write_date = (now() AT TIME ZONE 'UTC')
              FROM codes
             WHERE partner.id = codes.partner_id
               AND COALESCE(partner.ref, '') !~ '\S'
         RETURNING partner.id
            """
        )
        ids = [partner_id for (partner_id,) in self.env.cr.fetchall()]
        self.env["res.partner"].browse(ids).invalidate_recordset(["ref", "write_date"])
        return len(ids)

    @api.model_create_multi
    def create(self, vals_list):
        Connector = self.env["collection.connector"]
        for vals in vals_list:
            connector_id = vals.get("connector_id")
            company_id = vals.get("company_id")
            if connector_id and company_id:
                connector = Connector.browse(connector_id)
                if company_id != connector.company_id.id:
                    raise UserError(
                        _(
                            "The link and its connector belong to different "
                            "companies.\n\n"
                            "Choose a connector of the same company."
                        )
                    )
        return super().create(vals_list)

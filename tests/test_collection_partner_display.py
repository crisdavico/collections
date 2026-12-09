# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from lxml import etree

from odoo.tests import TransactionCase

FLAG = "collection_partner_ref"


class TestCollectionPartnerDisplay(TransactionCase):
    """A customer's reference leads its name only inside the collection modules."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env["res.partner"].create(
            {"name": "Quinteros Hnos", "ref": "C-0042"}
        )
        cls.unreferenced = cls.env["res.partner"].create({"name": "Sin Codigo"})

    def test_collection_context_prefixes_the_reference(self):
        """With the collection flag, the display name MUST be "[ref] Name"."""
        partner = self.partner.with_context(**{FLAG: True})
        self.assertEqual(partner.display_name, "[C-0042] Quinteros Hnos")
        self.assertEqual(partner._collection_display_name(), "[C-0042] Quinteros Hnos")
        self.assertEqual(
            self.partner._collection_display_name(), "[C-0042] Quinteros Hnos"
        )

    def test_partner_without_reference_keeps_its_name(self):
        """A partner without a reference MUST keep its plain display name."""
        partner = self.unreferenced.with_context(**{FLAG: True})
        self.assertEqual(partner.display_name, "Sin Codigo")
        self.assertEqual(self.unreferenced._collection_display_name(), "Sin Codigo")

    def test_rest_of_odoo_keeps_the_plain_name(self):
        """Without the flag, the display name MUST stay as Odoo builds it."""
        self.assertEqual(self.partner.display_name, "Quinteros Hnos")

    def test_reference_change_refreshes_the_display_name(self):
        """Changing the reference MUST change the collection display name."""
        partner = self.partner.with_context(**{FLAG: True})
        self.assertEqual(partner.display_name, "[C-0042] Quinteros Hnos")
        self.partner.ref = "C-0043"
        self.assertEqual(partner.display_name, "[C-0043] Quinteros Hnos")

    def test_collection_views_show_the_reference_on_customer_fields(self):
        """Every customer field in the collection views MUST carry the flag."""
        own_view_ids = (
            self.env["ir.model.data"]
            .search([("module", "=", "collection"), ("model", "=", "ir.ui.view")])
            .mapped("res_id")
        )
        views = self.env["ir.ui.view"].search(
            [
                ("id", "in", own_view_ids),
                ("model", "like", "collection.%"),
                ("type", "!=", "qweb"),
            ]
        )
        missing = []
        checked = 0
        for view in views:
            arch = etree.fromstring(view.arch_db)
            for node in arch.iter("field"):
                if node.get("name") != "partner_id":
                    continue
                checked += 1
                if FLAG not in (node.get("context") or ""):
                    missing.append(f"{view.xml_id or view.name}:{node.sourceline}")
        self.assertGreaterEqual(checked, 12)
        self.assertFalse(missing)

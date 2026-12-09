# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import importlib.util
from pathlib import Path

from odoo.tests import TransactionCase

BINDING = "collection.connector.customer.binding"
MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "19.0.1.2.0"
    / "post-migration.py"
)


class TestCollectionPartnerRefBackfill(TransactionCase):
    """Bound customers without a reference get their customer code as ``ref``."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Connector = cls.env["collection.connector"]
        cls.connector = Connector.create({"name": "Backfill A"})
        cls.other_connector = Connector.create({"name": "Backfill B"})

    def _partner(self, name, **vals):
        return self.env["res.partner"].create({"name": name, **vals})

    def _bind(self, partner, code, connector=None, external=None):
        return self.env[BINDING].create(
            {
                "connector_id": (connector or self.connector).id,
                "external_customer_id": external or f"ext-{partner.id}-{code}",
                "identification": "20123456789",
                "partner_id": partner.id,
                "customer_code": code,
            }
        )

    def _backfill(self):
        return self.env[BINDING]._collection_backfill_partner_refs()

    def test_bound_partner_without_ref_gets_its_code(self):
        """An empty or blank ``ref`` MUST become the binding's customer code."""
        empty = self._partner("Sin Ref")
        blank = self._partner("Ref En Blanco", ref="   ")
        self._bind(empty, "KR0001")
        self._bind(blank, "KR0002")
        self.assertEqual(self._backfill(), 2)
        self.assertEqual(empty.ref, "KR0001")
        self.assertEqual(blank.ref, "KR0002")

    def test_existing_ref_is_never_overwritten(self):
        """A partner that already has a ``ref`` MUST keep it."""
        partner = self._partner("Con Ref", ref="MANUAL-7")
        self._bind(partner, "KR0003")
        self.assertEqual(self._backfill(), 0)
        self.assertEqual(partner.ref, "MANUAL-7")

    def test_binding_without_code_leaves_the_partner_alone(self):
        """A binding without a customer code MUST not touch the partner."""
        partner = self._partner("Sin Codigo")
        self._bind(partner, False)
        self.assertEqual(self._backfill(), 0)
        self.assertFalse(partner.ref)

    def test_conflicting_codes_leave_the_partner_alone(self):
        """Two different codes for one partner MUST leave its ``ref`` empty."""
        partner = self._partner("Dos Codigos")
        self._bind(partner, "KR0004")
        self._bind(partner, "BJ0009", connector=self.other_connector)
        self.assertEqual(self._backfill(), 0)
        self.assertFalse(partner.ref)

    def test_same_code_on_two_connectors_fills_the_ref(self):
        """The same code from every binding MUST still fill the ``ref``."""
        partner = self._partner("Mismo Codigo")
        self._bind(partner, "KR0005")
        self._bind(partner, "KR0005", connector=self.other_connector)
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(partner.ref, "KR0005")

    def test_blank_code_binding_does_not_block_the_real_code(self):
        """A codeless binding MUST not stop another binding's code filling it."""
        partner = self._partner("Codigo Y Vacio")
        self._bind(partner, "KR0008")
        self._bind(partner, "", connector=self.other_connector)
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(partner.ref, "KR0008")

    def test_archived_partner_is_filled_too(self):
        """An archived bound partner MUST get its code as well."""
        partner = self._partner("Archivado")
        self._bind(partner, "KR0009")
        partner.active = False
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(partner.ref, "KR0009")

    def test_padded_code_is_trimmed(self):
        """A padded customer code MUST be written to ``ref`` trimmed."""
        partner = self._partner("Codigo Con Espacios")
        self._bind(partner, " KR0010  ")
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(partner.ref, "KR0010")

    def test_codes_differing_only_by_padding_agree(self):
        """Codes equal once trimmed MUST count as one code."""
        partner = self._partner("Mismo Codigo Con Espacios")
        self._bind(partner, "KR0011")
        self._bind(partner, "KR0011 ", connector=self.other_connector)
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(partner.ref, "KR0011")

    def test_tab_and_newline_padding_is_trimmed(self):
        """Tabs and newlines around a code MUST be trimmed like spaces."""
        partner = self._partner("Codigo Con Tabulacion")
        self._bind(partner, "\tKR0012\n")
        self._bind(partner, "KR0012", connector=self.other_connector)
        tab_only = self._partner("Solo Tabulacion")
        self._bind(tab_only, "\t\n")
        tab_ref = self._partner("Ref Con Tabulacion", ref="\t")
        self._bind(tab_ref, "KR0013")
        self.assertEqual(self._backfill(), 2)
        self.assertEqual(partner.ref, "KR0012")
        self.assertFalse(tab_only.ref)
        self.assertEqual(tab_ref.ref, "KR0013")

    def test_unbound_partner_is_untouched(self):
        """A partner without customer bindings MUST keep its empty ``ref``."""
        partner = self._partner("Sin Vinculo")
        self._backfill()
        self.assertFalse(partner.ref)

    def test_backfill_is_idempotent(self):
        """A second run MUST change nothing."""
        partner = self._partner("Dos Pasadas")
        self._bind(partner, "KR0006")
        self.assertEqual(self._backfill(), 1)
        self.assertEqual(self._backfill(), 0)
        self.assertEqual(partner.ref, "KR0006")

    def test_migration_runs_the_backfill(self):
        """The 19.0.1.2.0 post-migration MUST fill the references."""
        partner = self._partner("Por Migracion")
        self._bind(partner, "KR0007")
        spec = importlib.util.spec_from_file_location("collection_m_1_2_0", MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, "19.0.1.1.0")
        self.assertEqual(partner.ref, "KR0007")

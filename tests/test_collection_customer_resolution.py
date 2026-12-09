# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import inspect
from unittest.mock import patch

from psycopg2.errors import UniqueViolation

from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests import TransactionCase

from .common_connector import (
    TEST_CONNECTOR_TYPE,
    TEST_CUSTOMERS,
    install_test_connector_type,
)
from .test_collection_payment import (
    create_collection_user,
    create_internal_seller,
    ensure_enabled_seller,
)

BINDING = "collection.connector.customer.binding"
CUSTOMER_UNAVAILABLE = "The requested customer is not available."
DOCUMENT_CONFLICT = "Payment document_id conflict could not be resolved."
IDENT = "20-11111111-1"


class TestCollectionCustomerResolution(TransactionCase):
    """resolve_customer_partner gate, fast path, D3 vat, nested UniqueViolation."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        install_test_connector_type(cls)
        cls.seller = create_internal_seller(cls.env, "collection_resolve_seller")
        cls.internal_user = create_collection_user(cls.env, "collection_resolve_user")

    def setUp(self):
        super().setUp()
        install_test_connector_type(self)
        self.connector = self.env["collection.connector"].create(
            {"name": "Resolve Customer Connector", "type": TEST_CONNECTOR_TYPE}
        )
        self.env.company.write({"collection_connector_id": self.connector.id})
        ensure_enabled_seller(self.env, self.seller)
        self.env["collection.connector.seller.binding"].create(
            {
                "connector_id": self.connector.id,
                "external_seller_id": "ext-bound",
                "user_id": self.seller.id,
            }
        )

    def _create_partner(self, name, vat=None, **extra):
        Partner = self.env["res.partner"].with_context(
            tracking_disable=True,
            mail_create_nolog=True,
            mail_notrack=True,
            mail_create_nosubscribe=True,
        )
        vals = {"name": name, **extra}
        if vat:
            vals["vat"] = vat
        if "autopost_bills" in Partner._fields:
            vals["autopost_bills"] = "ask"
            return Partner.create(vals)
        self.env.cr.execute(
            """
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'res_partner' AND column_name = 'autopost_bills'
            """
        )
        if not self.env.cr.fetchone():
            return Partner.create(vals)
        self.env.cr.execute(
            """
            INSERT INTO res_partner (
                name, email, vat, company_id, customer_rank,
                active, complete_name, type, autopost_bills,
                create_uid, write_uid, create_date, write_date
            )
            VALUES (
                %s, %s, %s, %s, %s, true, %s, 'contact', 'ask',
                1, 1, (now() AT TIME ZONE 'UTC'), (now() AT TIME ZONE 'UTC')
            )
            RETURNING id
            """,
            (
                name,
                extra.get("email") or f"{name}@example.com",
                vat or None,
                extra.get("company_id"),
                extra.get("customer_rank") or 0,
                name,
            ),
        )
        partner = Partner.browse(self.env.cr.fetchone()[0])
        partner.invalidate_recordset()
        return partner

    def _create_binding(
        self, partner, identification=IDENT, external_id="cust-bound-active"
    ):
        return self.env[BINDING].create(
            {
                "connector_id": self.connector.id,
                "external_customer_id": external_id,
                "identification": identification,
                "partner_id": partner.id,
                "customer_code": "C-BOUND-1",
            }
        )

    def _resolve(self, identification, seller_id=None, connector=None):
        connector = connector or self.connector
        return connector.resolve_customer_partner(
            seller_id if seller_id is not None else self.seller.id,
            identification,
        )

    def _assert_unavailable(self, func):
        with self.assertRaises(UserError) as ctx:
            func()
        self.assertEqual(str(ctx.exception), CUSTOMER_UNAVAILABLE)
        self.assertNotIn(DOCUMENT_CONFLICT, str(ctx.exception))

    def _partner_rank(self, partner):
        """Return `customer_rank`, or None when `account` is not installed."""
        if "customer_rank" in partner._fields:
            return partner.customer_rank
        self.env.cr.execute(
            """
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'res_partner' AND column_name = 'customer_rank'
            """
        )
        if not self.env.cr.fetchone():
            return None
        self.env.cr.execute(
            "SELECT customer_rank FROM res_partner WHERE id = %s", (partner.id,)
        )
        return self.env.cr.fetchone()[0]

    def _assert_customer_rank_one(self, partner):
        """`customer_rank` belongs to `account`: assert it wherever it exists."""
        rank = self._partner_rank(partner)
        if rank is None:
            self.assertNotIn("customer_rank", partner._fields)
            return
        self.assertEqual(rank, 1)

    def _binding_count(self, identification=IDENT):
        return self.env[BINDING].search_count(
            [
                ("connector_id", "=", self.connector.id),
                ("identification", "=", identification),
            ]
        )

    def _spy_dispatch(self):
        ops = []
        orig = type(self.connector)._dispatch

        def wrapped(this, op, *args):
            ops.append(op)
            return orig(this, op, *args)

        return ops, wrapped

    def test_disabled_or_unbound_seller_raises_before_lookup(self):
        """Enabled Seller gate MUST run before binding lookup or adapter dispatch."""
        self._create_binding(self._create_partner("Already Bound", vat=IDENT))
        ops, wrapped = self._spy_dispatch()
        cases = {
            "not_enabled": lambda: self.env.company.write(
                {"enabled_seller_ids": [Command.unlink(self.seller.id)]}
            ),
            "not_bound": lambda: self.connector.seller_binding_ids.unlink(),
        }
        with patch.object(type(self.connector), "_dispatch", wrapped):
            for label, prepare in cases.items():
                with self.subTest(label=label):
                    prepare()
                    ops.clear()
                    before_partners = self.env["res.partner"].search_count(
                        [("vat", "=", IDENT)]
                    )
                    before_bindings = self._binding_count()
                    with self.assertRaises(UserError) as ctx:
                        self._resolve(IDENT)
                    self.assertNotEqual(str(ctx.exception), DOCUMENT_CONFLICT)
                    self.assertNotIn("list_customers", ops)
                    self.assertEqual(
                        self.env["res.partner"].search_count([("vat", "=", IDENT)]),
                        before_partners,
                    )
                    self.assertEqual(self._binding_count(), before_bindings)
                    ensure_enabled_seller(self.env, self.seller)
                    if not self.connector.seller_binding_ids:
                        self.env["collection.connector.seller.binding"].create(
                            {
                                "connector_id": self.connector.id,
                                "external_seller_id": "ext-bound",
                                "user_id": self.seller.id,
                            }
                        )

    def test_blank_identification_fails_closed_without_adapter(self):
        """Empty identification MUST raise the generic customer error before lookup."""
        ops, wrapped = self._spy_dispatch()
        before = self.env[BINDING].search_count(
            [("connector_id", "=", self.connector.id)]
        )
        with patch.object(type(self.connector), "_dispatch", wrapped):
            for value in (None, "", "   "):
                with self.subTest(value=value):
                    ops.clear()
                    self._assert_unavailable(lambda v=value: self._resolve(v))
                    self.assertNotIn("list_customers", ops)
        self.assertEqual(
            self.env[BINDING].search_count([("connector_id", "=", self.connector.id)]),
            before,
        )

    def test_bound_customer_returns_its_partner(self):
        """A bound customer MUST return its partner and MUST NOT bind again.

        The seller's customer list decides the match, so a DNI that two of the
        seller's customers share never resolves to the one that is bound.
        """
        partner = self._create_partner("Bound Partner", vat=IDENT)
        binding = self._create_binding(partner)
        before = self.env[BINDING].search_count([])
        result = self._resolve(f"  {IDENT}  ")
        self.assertEqual(result, partner)
        self.assertEqual(result, binding.partner_id)
        self.assertEqual(self.env[BINDING].search_count([]), before)

    def test_unique_vat_binds_existing_partner(self):
        """Exactly one vat match MUST bind that partner and MUST NOT create another."""
        existing = self._create_partner("Existing Vat Partner", vat=IDENT)
        before = self.env["res.partner"].search_count([("vat", "=", IDENT)])
        result = self._resolve(IDENT)
        self.assertEqual(result, existing)
        self.assertEqual(
            self.env["res.partner"].search_count([("vat", "=", IDENT)]), before
        )
        binding = self.env[BINDING].search(
            [
                ("connector_id", "=", self.connector.id),
                ("identification", "=", IDENT),
            ]
        )
        self.assertEqual(len(binding), 1)
        self.assertEqual(binding.partner_id, existing)
        self.assertEqual(binding.external_customer_id, "cust-bound-active")
        self.assertEqual(binding.customer_code, "C-BOUND-1")
        self.assertFalse(existing.ref)

    def test_no_vat_match_creates_partner_and_binding(self):
        """Zero vat matches MUST create partner (vat, company, rank 1) and a binding."""
        before_vat = self.env["res.partner"].search_count([("vat", "=", IDENT)])
        result = self._resolve(
            IDENT, connector=self.connector.with_user(self.internal_user)
        )
        self.assertEqual(result.vat, IDENT)
        self.assertEqual(result.name, "Bound Active Customer")
        self.assertEqual(result.company_id, self.connector.company_id)
        self._assert_customer_rank_one(result)
        self.assertFalse(result.category_id)
        self.assertEqual(result.ref, "C-BOUND-1")
        self.assertEqual(
            self.env["res.partner"].search_count([("vat", "=", IDENT)]),
            before_vat + 1,
        )
        binding = self.env[BINDING].search(
            [
                ("connector_id", "=", self.connector.id),
                ("identification", "=", IDENT),
            ]
        )
        self.assertEqual(len(binding), 1)
        self.assertEqual(binding.partner_id, result)
        self.assertEqual(binding.customer_code, "C-BOUND-1")
        self.assertEqual(binding.external_customer_id, "cust-bound-active")
        company_model = type(self.env.company)
        self.assertTrue(hasattr(company_model, "_collection_create_partners"))
        self.assertFalse(hasattr(company_model, "_collection_create_seller_partners"))
        source = inspect.getsource(company_model._collection_create_partners)
        self.assertIn("vat", source)
        self.assertIn("company_id", source)
        self.assertIn("customer_rank", source)
        resolve_source = inspect.getsource(
            type(self.connector).resolve_customer_partner
        )
        self.assertNotIn("sudo()", resolve_source)
        self.assertNotIn(".sudo(", resolve_source)

    def _bind_row(self, code, external_id, identification):
        return self.connector._collection_bind_customer_row(
            {
                "external_customer_id": external_id,
                "identification": identification,
                "name": f"Row {external_id}",
                "customer_code": code,
            }
        )

    def test_created_partner_ref_is_the_trimmed_code(self):
        """A padded customer code MUST become a trimmed ``ref``."""
        partner = self._bind_row("  PAD-01  ", "ext-pad-01", "27999888701")
        self.assertEqual(partner.ref, "PAD-01")

    def test_blank_code_creates_partner_without_ref(self):
        """A whitespace-only customer code MUST leave ``ref`` empty."""
        partner = self._bind_row("   ", "ext-pad-02", "27999888702")
        self.assertFalse(partner.ref)

    def test_cuit_digits_match_whatever_the_stored_format(self):
        """VAT matching MUST compare CUIT digits, not the exact string.

        T28: this database stores both 20-11111111-1 and 20111111111, so the
        exact match created a duplicate customer for every digits-only VAT.
        """
        digits_only = self._create_partner("Digits Vat", vat="20111111111")
        before = self.env["res.partner"].search_count([])
        result = self._resolve(IDENT)
        self.assertEqual(result, digits_only)
        self.assertEqual(self.env["res.partner"].search_count([]), before)

    def test_ambiguous_vat_fails_closed(self):
        """More than one vat match MUST raise the generic error with no writes."""
        first = self._create_partner("Vat Twin A", vat=IDENT)
        second = self._create_partner("Vat Twin B", vat=IDENT)
        self.assertEqual(len(first | second), 2)
        before_bindings = self._binding_count()
        before_partners = self.env["res.partner"].search_count([("vat", "=", IDENT)])
        self._assert_unavailable(lambda: self._resolve(IDENT))
        self.assertEqual(self._binding_count(), before_bindings)
        self.assertEqual(
            self.env["res.partner"].search_count([("vat", "=", IDENT)]),
            before_partners,
        )

    def test_unknown_inactive_other_seller_fails_closed(self):
        """Unknown, inactive, or other-seller identification MUST fail closed."""
        before = self.env[BINDING].search_count(
            [("connector_id", "=", self.connector.id)]
        )
        cases = {
            "unknown": "NO-SUCH-ID",
            "inactive": "20-22222222-2",
            "other_seller": "20-33333333-3",
        }
        for label, identification in cases.items():
            with self.subTest(label=label):
                self._assert_unavailable(
                    lambda ident=identification: self._resolve(ident)
                )
                self.assertEqual(self._binding_count(identification), 0)
        self.assertEqual(
            self.env[BINDING].search_count([("connector_id", "=", self.connector.id)]),
            before,
        )

    def test_nested_unique_violation_converges_without_document_conflict(self):
        """Binding UniqueViolation MUST reuse the winner, not a document_id error."""
        winner = self._create_partner("Race Winner", vat=IDENT)
        winner_binding = self._create_binding(winner)
        BindingModel = type(self.env[BINDING])
        orig_search = BindingModel.search
        searches = {"n": 0}
        creates = {"n": 0}

        def search_wrapper(this, *args, **kwargs):
            searches["n"] += 1
            if searches["n"] == 1:
                return this.browse()
            return orig_search(this, *args, **kwargs)

        def create_wrapper(this, vals_list):
            creates["n"] += 1
            raise UniqueViolation()

        def invoke():
            try:
                return self._resolve(IDENT)
            except UniqueViolation as err:
                raise UserError(DOCUMENT_CONFLICT) from err

        with (
            patch.object(BindingModel, "search", search_wrapper),
            patch.object(BindingModel, "create", create_wrapper),
        ):
            result = invoke()
        self.assertTrue(creates["n"])
        self.assertEqual(result, winner)
        self.assertEqual(result, winner_binding.partner_id)
        self.assertEqual(self._binding_count(), 1)

    def test_unique_violation_without_winner_is_the_generic_error(self):
        """Missing binding after UniqueViolation MUST raise the generic error.

        T28: the raw database error used to escape; it now becomes the module's
        generic "not available" UserError.
        """
        BindingModel = type(self.env[BINDING])

        def create_wrapper(this, vals_list):
            raise UniqueViolation()

        with patch.object(BindingModel, "create", create_wrapper):
            self._assert_unavailable(lambda: self._resolve(IDENT))
        self.assertEqual(self._binding_count(), 0)


SHARED_DNI = "99000001"
TWIN_CUSTOMERS = (
    {
        "id": "TW0001",
        "seller_id": "ext-bound",
        "name": "TWIN CUSTOMER A",
        "identification": SHARED_DNI,
        "customer_code": "TW0001",
        "active": 1,
    },
    {
        "id": "TW-02",
        "seller_id": "ext-bound",
        "name": "TWIN CUSTOMER B",
        "identification": SHARED_DNI,
        "customer_code": "TW-02",
        "active": 1,
    },
)


class TestCollectionCustomerResolutionByCode(TestCollectionCustomerResolution):
    """The write resolves a customer like the reads: by code or a unique id."""

    def setUp(self):
        super().setUp()
        self.connector = self.connector.with_context(
            collection_test_customers=[*TEST_CUSTOMERS, *TWIN_CUSTOMERS]
        )

    def _code_binding(self, external_id):
        return self.env[BINDING].search(
            [
                ("connector_id", "=", self.connector.id),
                ("external_customer_id", "=", external_id),
            ]
        )

    def test_customer_code_resolves_and_binds(self):
        """A code the reads accept MUST resolve and bind that customer."""
        partner = self._resolve("tw0001")
        self.assertEqual(partner.name, "TWIN CUSTOMER A")
        self.assertEqual(partner.vat, SHARED_DNI)
        binding = self._code_binding("TW0001")
        self.assertEqual(binding.partner_id, partner)
        self.assertEqual(binding.customer_code, "TW0001")
        self.assertEqual(binding.identification, SHARED_DNI)

    def test_codes_sharing_an_identification_get_their_own_partner(self):
        """Two codes with one DNI MUST each get a binding and their own partner."""
        first = self._resolve("TW0001")
        second = self._resolve("TW-02")
        self.assertNotEqual(first, second)
        self.assertEqual(set((first | second).mapped("vat")), {SHARED_DNI})
        self.assertEqual(second.name, "TWIN CUSTOMER B")
        self.assertEqual(self._code_binding("TW-02").partner_id, second)
        self.assertEqual(self._binding_count(SHARED_DNI), 2)
        before = self.env["res.partner"].search_count([("vat", "=", SHARED_DNI)])
        self.assertEqual(self._resolve("TW0001"), first)
        self.assertEqual(self._resolve("tw-02"), second)
        self.assertEqual(
            self.env["res.partner"].search_count([("vat", "=", SHARED_DNI)]), before
        )
        self.assertEqual(self._binding_count(SHARED_DNI), 2)

    def test_existing_vat_partner_goes_to_the_first_code_only(self):
        """A unique VAT partner MUST bind the first code; the next gets a new one."""
        existing = self._create_partner("Quinteros Vat Partner", vat=SHARED_DNI)
        self.assertEqual(self._resolve("TW0001"), existing)
        self.assertFalse(existing.ref)
        other = self._resolve("TW-02")
        self.assertNotEqual(other, existing)
        self.assertEqual(other.vat, SHARED_DNI)
        self.assertEqual(other.ref, "TW-02")

    def test_a_shared_identification_stays_ambiguous(self):
        """A query matching two of the seller's customers MUST fail with no writes."""
        before = self.env[BINDING].search_count(
            [("connector_id", "=", self.connector.id)]
        )
        self._assert_unavailable(lambda: self._resolve(SHARED_DNI))
        self._resolve("TW0001")
        self._assert_unavailable(lambda: self._resolve(SHARED_DNI))
        self.assertEqual(
            self.env[BINDING].search_count([("connector_id", "=", self.connector.id)]),
            before + 1,
        )

    def test_existing_binding_resolves_by_code(self):
        """A bound customer MUST resolve by its code without a new binding."""
        partner = self._create_partner("Bound By Code", vat=IDENT)
        self._create_binding(partner)
        before = self.env[BINDING].search_count([])
        self.assertEqual(self._resolve("c-bound-1"), partner)
        self.assertEqual(self.env[BINDING].search_count([]), before)

    def test_lookup_surfaces_connector_errors(self):
        """The lookup MUST raise connector errors; only no-match is no binding.

        Stale data must never read as "this customer has no binding".
        """
        from odoo.addons.collection.models.collection_common import (
            ConnectorDataStaleError,
        )

        partner = self._create_partner("Lookup Partner", vat=IDENT)
        binding = self._create_binding(partner)
        lookup = self.connector._collection_customer_binding
        self.assertEqual(lookup(self.seller.id, "c-bound-1"), binding)
        for query in ("NO-SUCH-ID", SHARED_DNI, "", None):
            with self.subTest(query=query):
                self.assertFalse(lookup(self.seller.id, query))

        def stale(this, external_seller_id):
            raise ConnectorDataStaleError("The connector data is stale.")

        with (
            patch.object(type(self.connector), "_test_list_customers", stale),
            self.assertRaises(ConnectorDataStaleError),
        ):
            lookup(self.seller.id, "C-BOUND-1")

# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import inspect
import json
from pathlib import Path

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import TransactionCase

from odoo.addons.muk_mcp.core.tool import get_tool_index

from .test_collection_acl import TestCollectionAcl
from .test_collection_payment import (
    create_internal_seller,
    dummy_customer_partner,
    ensure_enabled_seller,
)

TOOL_NAME = "declare_collection_cash"
FROZEN_MSG = "A submitted collection sheet is frozen for the seller"
_FORBIDDEN_INPUT_KEYS = ("sheet_id", "model", "domain", "fields", "context", "order")
_SOURCE_PATH = (
    Path(__file__).resolve().parents[1] / "tools" / "collection_cash_declare.py"
)


class TestCollectionMcpCashDeclare(TransactionCase):
    """MCP declare_collection_cash: refused, a submitted sheet is frozen."""

    def setUp(self):
        super().setUp()
        self.tool_model = self.env["muk_mcp.tool"]
        self.internal_user = self._create_user(
            "collection_mcp_cash_declare_internal", "collection.group_collection_user"
        )
        self.portal_user = self._create_user(
            "collection_mcp_cash_declare_portal", "base.group_portal"
        )
        self.public_user = self._create_user(
            "collection_mcp_cash_declare_public", "base.group_public"
        )
        self.seller = create_internal_seller(
            self.env, "collection_mcp_cash_declare_ana"
        )
        ensure_enabled_seller(self.env, self.seller)

    def _partner_has_autopost_bills_column(self):
        return TestCollectionAcl._partner_has_autopost_bills_column.__func__(self)

    def _create_user(self, login, group_xmlid):
        return TestCollectionAcl._create_user.__func__(self, login, group_xmlid)

    def _create_sheet(self, *, seller=None, cash=0.0):
        seller = seller or self.seller
        ensure_enabled_seller(self.env, seller)
        sheet = self.env["collection.sheet"].create({"seller_id": seller.id})
        if cash:
            voucher = self.env["collection.voucher"].create(
                {
                    "partner_id": dummy_customer_partner(
                        self.env, customer="MCP-DECLARE-CASH"
                    ).id,
                    "document_type": "cash",
                    "seller_id": seller.id,
                    "sheet_id": sheet.id,
                    "amount": cash,
                }
            )
            voucher.action_validate_seller()
        return sheet

    def _add_commission(self, sheet, applied=100.0, percent=10.0):
        """Allocate ``applied`` on one untaxed invoice so the sheet earns commission."""
        sheet.write({"commission_percent": percent})
        return self.env["collection.allocation"].create(
            {
                "sheet_id": sheet.id,
                "partner_id": dummy_customer_partner(
                    self.env, customer="MCP-DECLARE-COMMISSION"
                ).id,
                "line_ids": [
                    Command.create(
                        {
                            "external_invoice_id": f"INV-{self._testMethodName}",
                            "invoice_number": "A-1",
                            "invoice_amount": applied,
                            "invoice_balance": applied,
                            "invoice_amount_untaxed": applied,
                            "amount_applied": applied,
                            "document_kind": "invoice",
                        }
                    )
                ],
            }
        )

    def _args(self, **extra):
        payload = {
            "seller_id": self.seller.id,
            "commission_withheld": 2.25,
        }
        payload.update(extra)
        return payload

    def _call(self, arguments=None, user=None):
        if arguments is None:
            arguments = self._args()
        env = self.env(user=user) if user else self.env(user=self.internal_user)
        text, _info = self.tool_model._call(TOOL_NAME, arguments, env)
        return json.loads(text)

    def test_discovered_as_method_write_mcp(self):
        """declare_collection_cash is method-discovered write/mcp; no DB row."""
        by_name = {
            entry["name"]: entry for entry in self.tool_model.get_tools(registry="mcp")
        }
        self.assertIn(TOOL_NAME, by_name)
        entry = get_tool_index(self.env, registry="mcp")[TOOL_NAME]
        self.assertEqual(entry["category"], "write")
        self.assertEqual(entry["registry"], "mcp")
        self.assertEqual(entry["kind"], "method")
        self.assertFalse(
            self.env["muk_mcp.tool"].search([("name", "=", TOOL_NAME)]),
            "declare_collection_cash must not have a DB muk_mcp.tool row",
        )

    def test_input_schema_requires_seller_and_withheld(self):
        """Schema MUST require seller_id plus withheld and MUST omit cash_on_hand."""
        by_name = {
            entry["name"]: entry for entry in self.tool_model.get_tools(registry="mcp")
        }
        schema = by_name[TOOL_NAME]["inputSchema"]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(
            set(schema["required"]),
            {"seller_id", "commission_withheld"},
        )
        self.assertEqual(
            set(schema["properties"]),
            {"seller_id", "commission_withheld"},
        )
        self.assertEqual(schema["properties"]["seller_id"]["type"], "integer")
        self.assertEqual(schema["properties"]["commission_withheld"]["type"], "number")
        self.assertNotIn("cash_on_hand", schema["properties"])
        for key in _FORBIDDEN_INPUT_KEYS:
            self.assertNotIn(key, schema["properties"])

    def _assert_frozen(self, arguments=None):
        before = self.env["collection.sheet"].search_count([])
        with self.assertRaises(UserError) as ctx:
            self._call(arguments)
        self.assertIn(FROZEN_MSG, str(ctx.exception))
        self.assertEqual(self.env["collection.sheet"].search_count([]), before)

    def test_submitted_sheet_is_frozen_for_the_seller(self):
        """Declaring on a submitted sheet MUST be refused, the sheet unchanged."""
        sheet = self._create_sheet(cash=12.75)
        self._add_commission(sheet, applied=50.0, percent=10.0)
        sheet.action_seller_close(commission_withheld=0.0)
        declared_at = sheet.cash_declared_at
        self.assertTrue(declared_at)
        for withheld in (0.0, 2.25, 5.0):
            with self.subTest(withheld=withheld):
                self._assert_frozen(self._args(commission_withheld=withheld))
        sheet.invalidate_recordset()
        self.assertEqual(sheet.state, "submitted")
        self.assertEqual(sheet.cash_declared_at, declared_at)
        self.assertFalse(sheet.commission_withheld)
        self.assertEqual(sheet.cash_on_hand, 12.75)

    def test_two_submitted_sheets_are_both_left_alone(self):
        """With several sheets in review, none of them is written."""
        first = self._create_sheet(cash=5.0)
        first.action_seller_close(commission_withheld=0.0)
        second = self._create_sheet(cash=7.0)
        second.action_seller_close(commission_withheld=0.0)
        stamps = (first.cash_declared_at, second.cash_declared_at)
        self._assert_frozen()
        self.assertEqual((first.cash_declared_at, second.cash_declared_at), stamps)

    def test_open_or_no_sheet_is_refused_without_writes(self):
        """An open sheet declares its cash at close; no sheet is created here."""
        self._assert_frozen()
        sheet = self._create_sheet(cash=3.0)
        self._assert_frozen()
        self.assertEqual(sheet.state, "open")
        self.assertFalse(sheet.cash_declared_at)

    def test_unknown_arguments_are_still_rejected(self):
        """sheet_id or cash_on_hand MUST still be refused as unknown keys."""
        for extra in ({"sheet_id": 1}, {"cash_on_hand": 10.5}):
            with self.subTest(extra=extra):
                with self.assertRaises(UserError) as ctx:
                    self._call(self._args(**extra))
                self.assertNotIn(FROZEN_MSG, str(ctx.exception))

    def test_portal_and_public_callers_denied_access_error(self):
        """Portal and public callers MUST receive AccessError."""
        sheet = self._create_sheet()
        sheet.action_seller_close()
        for user in (self.portal_user, self.public_user):
            with self.subTest(login=user.login):
                with self.assertRaises(AccessError):
                    self._call(user=user)
        self.assertFalse(sheet.cash_declared_at)

    def test_tool_source_never_sudoes_or_returns_error_dict(self):
        """The declare tool MUST NOT sudo() or return {\"error\"."""
        source = _SOURCE_PATH.read_text(encoding="utf-8")
        code = "\n".join(
            line for line in source.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("sudo(", code)
        self.assertNotIn('{"error"', code)
        mixin = self.env["muk_mcp.mixin"]
        method = getattr(type(mixin), TOOL_NAME, None)
        self.assertTrue(callable(method), f"muk_mcp.mixin must expose {TOOL_NAME}")
        method_code = inspect.getsource(method)
        self.assertNotIn(".sudo(", method_code)
        self.assertNotIn("_open_sheets_for_seller", method_code)
        self.assertNotIn("_submitted_sheets_for_seller", method_code)
        self.assertNotIn("action_declare_cash", method_code)

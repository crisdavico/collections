# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import TransactionCase

from odoo.addons.muk_mcp.core.tool import get_tool_index

from .common_connector import advance_sheet_to
from .test_collection_acl import TestCollectionAcl
from .test_collection_payment import (
    create_internal_seller,
    dummy_customer_partner,
    ensure_enabled_seller,
)

TOOL_NAME = "list_collection_sheets"
_SHEET_KEYS = {
    "id",
    "name",
    "state",
    "seller_id",
    "date_from",
    "date_to",
    "voucher_count",
    "collected_total",
}


class TestCollectionMcpSheetList(TransactionCase):
    """MCP list_collection_sheets: the seller's last 4 sheets, newest first."""

    def setUp(self):
        super().setUp()
        self._doc_seq = 0
        self.tool_model = self.env["muk_mcp.tool"]
        self.internal_user = self._create_user(
            "collection_mcp_sheet_list_internal", "collection.group_collection_user"
        )
        self.portal_user = self._create_user(
            "collection_mcp_sheet_list_portal", "base.group_portal"
        )
        self.seller = create_internal_seller(self.env, "collection_mcp_sheet_list_ana")
        ensure_enabled_seller(self.env, self.seller)

    def _create_user(self, login, group_xmlid):
        return TestCollectionAcl._create_user.__func__(self, login, group_xmlid)

    def _partner_has_autopost_bills_column(self):
        return TestCollectionAcl._partner_has_autopost_bills_column.__func__(self)

    def _create_company(self, name):
        return TestCollectionAcl._create_company(self, name)

    def _create_sheet(self, *, seller=None, company=None):
        seller = seller or self.seller
        company = company or self.env.company
        ensure_enabled_seller(self.env, seller, company=company)
        return (
            self.env["collection.sheet"]
            .with_company(company)
            .create({"seller_id": seller.id, "company_id": company.id})
        )

    def _populate(self, sheet, amount):
        self._doc_seq += 1
        partner = dummy_customer_partner(
            self.env, customer=f"Cliente Lista {self._doc_seq}"
        )
        voucher = self.env["collection.voucher"].create(
            {
                "partner_id": partner.id,
                "document_type": "bank_transfer",
                "document_id": f"LIST-{self._testMethodName}-{self._doc_seq}",
                "seller_id": sheet.seller_id.id,
                "sheet_id": sheet.id,
                "amount": amount,
            }
        )
        self.env["collection.allocation"].create(
            {
                "sheet_id": sheet.id,
                "partner_id": partner.id,
                "voucher_ids": [Command.set(voucher.ids)],
                "line_ids": [
                    Command.create(
                        {
                            "external_invoice_id": f"INV-LIST-{self._doc_seq}",
                            "invoice_number": f"FAC-{self._doc_seq}",
                            "issue_date": date(2026, 1, 1),
                            "due_date": date(2026, 1, 31),
                            "invoice_amount": amount,
                            "invoice_balance": amount,
                            "invoice_state": "open",
                            "amount_applied": amount,
                            "document_kind": "invoice",
                        }
                    )
                ],
            }
        )

    def _sheet_in(self, target, amount=100.0):
        sheet = self._create_sheet()
        self._populate(sheet, amount)
        return advance_sheet_to(sheet, target)

    def _call(self, arguments=None, user=None):
        if arguments is None:
            arguments = {"seller_id": self.seller.id}
        env = self.env(user=user) if user else self.env(user=self.internal_user)
        text, _info = self.tool_model._call(TOOL_NAME, arguments, env)
        return json.loads(text)

    def test_discovered_as_method_read_mcp(self):
        """list_collection_sheets is method-discovered read/mcp; no DB row."""
        entry = get_tool_index(self.env, registry="mcp")[TOOL_NAME]
        self.assertEqual(entry["category"], "read")
        self.assertEqual(entry["registry"], "mcp")
        self.assertEqual(entry["kind"], "method")
        by_name = {
            item["name"]: item for item in self.tool_model.get_tools(registry="mcp")
        }
        schema = by_name[TOOL_NAME]["inputSchema"]
        self.assertEqual(list(schema["required"]), ["seller_id"])
        self.assertEqual(set(schema["properties"]), {"seller_id"})

    def test_no_sheet_returns_an_empty_list(self):
        """A seller without sheets MUST get {sheets: []}."""
        self.assertEqual(self._call(), {"sheets": []})

    def test_last_four_sheets_newest_first_whatever_their_state(self):
        """The 4 newest non-cancelled sheets come back, newest first, with totals."""
        oldest = self._sheet_in("closed", 10.0)
        closed = self._sheet_in("closed", 20.0)
        proposal = self._sheet_in("proposal", 30.0)
        submitted = self._sheet_in("submitted", 40.0)
        cancelled = self._sheet_in("cancelled", 50.0)
        current = self._sheet_in("open", 60.0)
        result = self._call()
        self.assertEqual(set(result), {"sheets"})
        rows = result["sheets"]
        self.assertEqual(
            [row["id"] for row in rows],
            [current.id, submitted.id, proposal.id, closed.id],
        )
        self.assertNotIn(cancelled.id, [row["id"] for row in rows])
        self.assertNotIn(oldest.id, [row["id"] for row in rows])
        for row in rows:
            self.assertEqual(set(row), _SHEET_KEYS)
        self.assertEqual(
            [row["state"] for row in rows], ["open", "submitted", "proposal", "closed"]
        )
        self.assertEqual(
            [row["collected_total"] for row in rows], [60.0, 40.0, 30.0, 20.0]
        )
        self.assertEqual(rows[0]["name"], current.name)
        self.assertEqual(rows[0]["seller_id"], self.seller.id)
        self.assertEqual(rows[0]["voucher_count"], 1)
        self.assertEqual(
            rows[0]["date_from"], current.date_from and str(current.date_from)
        )

    def test_a_sheet_whose_totals_fail_is_listed_without_total(self):
        """One sheet the Planilla cannot total MUST NOT hide the others."""
        good = self._sheet_in("submitted", 40.0)
        bad = self._sheet_in("open", 60.0)
        sheet_class = type(self.env["collection.sheet"])
        original = sheet_class._collection_report_data

        def _report_data(sheet):
            if sheet.id == bad.id:
                raise UserError(self.env._("This sheet mixes currencies."))
            return original(sheet)

        with patch.object(sheet_class, "_collection_report_data", _report_data):
            rows = self._call()["sheets"]
        self.assertEqual([row["id"] for row in rows], [bad.id, good.id])
        self.assertIsNone(rows[0]["collected_total"])
        self.assertEqual(rows[1]["collected_total"], 40.0)

    def test_other_sellers_and_companies_are_not_listed(self):
        """Only the seller's own sheets in the current company are listed."""
        other = create_internal_seller(self.env, "collection_mcp_sheet_list_beto")
        ensure_enabled_seller(self.env, other)
        self._create_sheet(seller=other)
        company_b = self._create_company("Sheet List Hidden Co B")
        self._create_sheet(company=company_b)
        mine = self._create_sheet()
        self.assertEqual([row["id"] for row in self._call()["sheets"]], [mine.id])

    def test_portal_caller_denied_access_error(self):
        """Portal callers MUST receive AccessError."""
        with self.assertRaises(AccessError):
            self._call(user=self.portal_user)

    def test_tool_source_never_sudoes_or_writes(self):
        """The tool module MUST NOT sudo() and MUST NOT write."""
        source = (
            Path(__file__).resolve().parents[1] / "tools" / "collection_sheet_list.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("sudo(", source)
        self.assertNotIn(".write(", source)
        self.assertNotIn(".create(", source)

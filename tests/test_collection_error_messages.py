# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..models.collection_common import bullet_list


@tagged("post_install", "-at_install")
class TestCollectionErrorMessages(TransactionCase):
    """Errors name the records involved, one per line, and how to solve them."""

    def test_bullet_list_shows_one_name_per_line(self):
        self.assertEqual(bullet_list(["A", "B"]), "- A\n- B")

    def test_bullet_list_counts_the_names_past_the_limit(self):
        self.assertEqual(bullet_list("ABCDE", limit=2), "- A\n- B\n- … (+3)")

    def test_seller_rows_errors_name_the_seller(self):
        """An import error names the row to correct in the connected system."""
        ana = {
            "external_seller_id": "A1",
            "name": "Ana",
            "commission_percent": 5,
            "mobile": "1188810001",
        }
        cases = {
            "repeated": ([ana, dict(ana)], ["Ana (A1) more than once"]),
            "rate": ([dict(ana, commission_percent=101)], ["Ana (A1)"]),
            "no id": ([dict(ana, external_seller_id="")], ["Ana", "without an id"]),
            "phone": (
                [ana, dict(ana, external_seller_id="B2", name="Bruno")],
                ["Ana (A1)", "Bruno (B2)", "same phone"],
            ),
        }
        for label, (rows, expected) in cases.items():
            with self.subTest(label), self.assertRaises(UserError) as error:
                self.env.company._collection_validate_connector_seller_rows(
                    rows, lambda mobile: mobile
                )
            for text in expected:
                self.assertIn(text, str(error.exception))
            self.assertIn("\n\n", str(error.exception))

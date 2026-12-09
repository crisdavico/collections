# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Give customers bound before 19.0.1.2.0 their customer code as ``ref``.

New customer partners get it when they are created; this fills the ones
that already exist, never overwriting a reference a partner already has.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Binding = env["collection.connector.customer.binding"]
    count = Binding._collection_backfill_partner_refs()
    _logger.info("collection: set the customer code as ref on %s partners", count)

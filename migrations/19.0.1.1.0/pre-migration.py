# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Let two ERP customers that share a DNI each have their own binding.

The binding is keyed by ``external_customer_id``; ``UNIQUE(connector_id,
identification)`` goes. Odoo truncates long constraint names, so it is found
by its columns.
"""

from odoo.tools import SQL


def migrate(cr, version):
    cr.execute(
        """
        SELECT con.conname
          FROM pg_constraint con
         WHERE con.conrelid = 'collection_connector_customer_binding'::regclass
           AND con.contype = 'u'
           AND ARRAY(
                SELECT att.attname::text
                  FROM pg_attribute att
                 WHERE att.attrelid = con.conrelid
                   AND att.attnum = ANY (con.conkey)
                 ORDER BY att.attname
               ) = ARRAY['connector_id', 'identification']
        """
    )
    for (name,) in cr.fetchall():
        cr.execute(
            SQL(
                "ALTER TABLE collection_connector_customer_binding "
                "DROP CONSTRAINT IF EXISTS %s",
                SQL.identifier(name),
            )
        )

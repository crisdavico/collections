# Copyright 2026 Seedian
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Shared constants and plain helpers for the collection models.

Kept free of Odoo model definitions so any model module can import it without
creating a registry load-order dependency.
"""

import contextlib
import contextvars

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

# Workflow guards (audited state writes, gated creates, cascade unlinks) open
# only inside ``privileged(...)``. They MUST NOT read ``env.context``: JSON-RPC
# ``call_kw`` and muk_mcp tool calls both merge a caller-supplied ``context``
# into the environment, so any context key is client-settable. A context
# variable is set only by server code in the same thread, around the exact
# call that needs it, and is never part of a request payload.
_PRIVILEGED_SCOPES = contextvars.ContextVar(
    "collection_privileged_scopes", default=frozenset()
)


@contextlib.contextmanager
def privileged(*scopes):
    """Open ``scopes`` for the calls made inside the ``with`` block.

    Nesting adds scopes; leaving a block restores the outer set even when the
    block raises. Guards evaluate synchronously inside the ORM override, so a
    write or unlink issued inside the block is checked while the scope holds.
    Never ``yield`` from a generator inside the block: the scope would leak to
    the consumer.
    """
    token = _PRIVILEGED_SCOPES.set(_PRIVILEGED_SCOPES.get() | frozenset(scopes))
    try:
        yield
    finally:
        _PRIVILEGED_SCOPES.reset(token)


def is_privileged(scope):
    """Return whether server code opened ``scope`` around the current call."""
    return scope in _PRIVILEGED_SCOPES.get()


class ConnectorDataStaleError(UserError):
    """The connector's copy of the ERP is too old to be served.

    A connector raises it instead of answering with stale figures. Callers that
    turn other connector errors into "no debt" let this one through, so the
    operator or agent sees why nothing can be offered.
    """


# Users + Managers role model. Back-office operators and the MCP API user are
# Collections Users; Close, Cancel, Reinstate and configuration need a Manager.
# Seller identity users are plain internal users and get no collection group.
COLLECTION_USER_GROUP = "collection.group_collection_user"
COLLECTION_MANAGER_GROUP = "collection.group_collection_manager"


def is_company_restricted(env):
    """Collections roles have a fixed company boundary; system admins do not."""
    return (
        not env.su
        and env.user.has_group(COLLECTION_USER_GROUP)
        and not env.user.has_group("base.group_system")
    )


def default_record_company(env):
    """Keep native sudo-created events/channels in their operator's company."""
    if env.user.has_group(COLLECTION_USER_GROUP) and not env.user.has_group(
        "base.group_system"
    ):
        return env.user.company_id
    return env.company


# Catalog codes, mirrored by ``data/collection_document_type_data.xml`` and by
# ``collection.voucher`` selections.
DOCUMENT_TYPE_SELECTION = (
    ("bank_transfer", "Bank Transfer"),
    ("check", "Check"),
    ("cash_deposit", "Cash Deposit"),
    ("echeck", "Echeck"),
    ("cash", "Cash"),
    ("retention_certificate", "Retention Certificate"),
    ("seller_deposit", "Seller Deposit"),
    ("seller_commission", "Seller Commission"),
)
DOCUMENT_TYPE_CODES = tuple(code for code, _label in DOCUMENT_TYPE_SELECTION)
CHECK_TYPE_SELECTION = (
    ("common", "Common"),
    ("deferred", "Deferred"),
)
RETENTION_KIND_SELECTION = (
    ("iva", "IVA"),
    ("ganancias", "Ganancias"),
    ("iibb", "IIBB"),
    ("suss", "SUSS"),
    ("other", "Other"),
)
DOCUMENT_KIND_SELECTION = (
    ("invoice", "Invoice"),
    ("quotation", "Quotation"),
)

# Types that carry no designated proof to review, so Document Review never
# reaches them and Confirm MUST NOT demand ``validated_collections`` of them.
# ``seller_deposit`` is deliberately absent: its remittance slip is reviewed.
CONFIRM_REVIEW_EXEMPT_TYPES = frozenset({"cash", "seller_commission"})

# Types that replace cash receipt values when they enter validated_collections.
CASH_REPLACEMENT_TYPES = frozenset({"seller_deposit", "seller_commission"})

# Sheet states that gate seller write, admin edit, and allocation pairing.
SELLER_SHEET_STATES = frozenset({"open"})
ADMIN_EDITABLE_SHEET_STATES = frozenset({"open", "submitted"})
SELLER_DECLARATION_STATES = frozenset({"submitted"})
DRAFT_SHEET_STATES = frozenset({"open", "submitted", "proposal", "cancelled"})
CONFIRMED_SHEET_STATE = "closed"
FROZEN_SHEET_STATES = frozenset({"closed", "cancelled"})
# Documento label of a Planilla advance row; the XLSX subtotals match it to
# sum advances apart from applied money.
ADVANCE_LABEL = "A cuenta"
# Callers MAY skip ``raise_if_sheet_frozen`` only under these privileged
# scopes. Chatter ``message_post`` is not a bypass.
FROZEN_SHEET_BYPASS_SCOPES = frozenset(
    {
        "collection_sheet_audited_state",
        "collection_allocation_audited_state",
        "collection_receipt_audited_state",
        "collection_allocation_parent_unlink",
        "collection_sheet_unlinking",
    }
)


def check_collection_role(env, group_xmlid, message):
    """Raise ``AccessError(message)`` unless the user has the collection role.

    Action methods are callable over RPC, so a ``groups`` attribute on the
    button is not enough: the server checks the role itself. Superuser
    environments (crons, internal elevation) pass.
    """
    if env.su or env.user.has_group(group_xmlid):
        return
    raise AccessError(message)


def bullet_list(names, limit=10):
    """Return one ``- name`` line per record name, for error messages.

    Past ``limit`` only the number left out is shown, so a large selection
    never fills the screen.
    """
    names = list(names)
    lines = [f"- {name}" for name in names[:limit]]
    if len(names) > limit:
        lines.append(f"- … (+{len(names) - limit})")
    return "\n".join(lines)


def record_id(value):
    """Return a database id from a recordset, an int, or a falsy value."""
    if not value:
        return False
    if hasattr(value, "_name"):
        return value[:1].id or False
    return int(value)


def sanitize_voucher_commands(commands):
    """Turn ``Command.delete`` into ``Command.unlink`` on voucher one2manys.

    Vouchers outlive the sheet or allocation that groups them: dropping one
    from the relation must detach it, never delete the record.
    """
    return [
        Command.unlink(command[1])
        if command and command[0] == Command.DELETE
        else command
        for command in commands or []
    ]


def raise_if_sheet_frozen(sheets, message):
    """Raise ``UserError(message)`` when any of ``sheets`` is closed/cancelled.

    This helper checks no scope itself. Callers skip it only under a
    ``FROZEN_SHEET_BYPASS_SCOPES`` privileged scope (audited
    sheet/allocation/receipt state, ``collection_allocation_parent_unlink``,
    ``collection_sheet_unlinking``). ``message_post`` is not a bypass.
    """
    if any(sheet.state in FROZEN_SHEET_STATES for sheet in sheets):
        raise UserError(message)


def raise_if_create_vals_frozen(
    env, vals_list, message, *, field="sheet_id", comodel="collection.sheet"
):
    """Refuse create when the sheet reached from ``vals_list`` is frozen."""
    ids = []
    for vals in vals_list:
        identifier = record_id(vals.get(field))
        if identifier:
            ids.append(identifier)
    records = env[comodel].browse(ids)
    sheets = records if comodel == "collection.sheet" else records.mapped("sheet_id")
    raise_if_sheet_frozen(sheets, message)

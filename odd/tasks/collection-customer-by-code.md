# Collection: resolve the write's customer by customer code

Objective: `create_collection_allocation` (and the lookups tied to it) resolve the customer the same way the read tools do, by customer code or a unique DNI/CUIT, and two ERP customers sharing one DNI each get their own Odoo partner.
Repo: `crisdavico/collections` (addon `collection`). Branch: `fix/resolve-customer-by-code` from `main` (a083bf7). Delivery: ask-on-risk. Tests: Odoo `--test-enable --test-tags /collection` on a scratch database (never `invoke test`, which rewrites the devel dbfilter).

## Specs

- **S1** — Prod case (a kras-collection-agent trace): the seller read customer `TW0001` ("TWIN CUSTOMER A") with `list_collection_customers`, `customer_debt` and `propose_allocation`, but `create_collection_allocation(customer_identification="TW0001")` answered "El cliente solicitado no está disponible." The user: "i think that is reaching the customer but it can not create a collection". A write with a customer code the seller's reads accept MUST resolve that customer: `resolve_customer_partner` matches with `matches_customer_query` (code, CUIT, DNI, numeric code tail), seller-scoped, exactly one row, like `customer_debt`.
- **S2** — Two ERP customers of the seller sharing one identification (TW0001 and TW-02, DNI 99000001) MUST each be writable by code, each with its own binding and its own partner, so their allocations never merge (allocation is UNIQUE(sheet, partner)). A query that matches both (the shared DNI) stays "not available".
- **S3** — The binding is keyed by `external_customer_id`; `UNIQUE(connector_id, identification)` is dropped, with a migration for existing databases. `UNIQUE(connector_id, external_customer_id)` and `UNIQUE(connector_id, partner_id)` stay.
- **S4** — Every lookup tied to the write follows S1: `get_collection_allocation`, the write's voucher-customer and bound-partner checks, the replay check, and `_fetch_customer_debt` (reads the debt by the binding's customer code).
- **S5** — Existing behavior stays: an existing binding is reused, a unique VAT partner not bound on the connector is reused, ambiguous unbound VAT partners fail closed, seller gate runs before any lookup, blank/unknown/inactive/other-seller fail closed with the generic error.

## Tasks

| ID | Specs | Route | Status | Evidence |
|----|-------|-------|--------|----------|
| T1 | S1, S2, S3, S5 | inline | done | `fix(collection): resolve the write's customer by code` |
| T2 | S4 | inline | done | same commit (one behavior) |

## Log

- **L1** (2026-12-01) User request, verbatim: "yes, implement it in Odoo" — answering: "Arreglo que propongo (en Odoo): resolver el cliente de la escritura por código de cliente (`external_customer_id`) cuando llega un código, y crear el binding atado a ese código y no solo a la identificación. Así funcionan TW0001 y todos los DNI repetidos."
- **L2** Design from the read-only map: one partner per code (allocation, voucher and binding are keyed by partner), resolution reuses `collection/customer_match.py`, the test connector's debt read is aligned with the real adapters' matcher. No receipt export to the ERP exists yet. Route inline: one behavior, no Writer-trigger reason. Risk: item 1 (drops a DB constraint) and item 3 (MCP tools resolve customers differently).
- **L3** Engram mirror pending: no memory tools in this session.
- **L4** RED observed (9 new/changed tests, 8 failing): "The requested customer is not available." (6), the identification UNIQUE violation (1), debt read by DNI `[] != ['inv-TW0001']` (1).
- **L5** Design change accepted in tests: resolution always reads the seller's customer list (no identification fast path: a DNI two customers share must never resolve to the bound one), so `test_binding_fast_path_skips_adapter` became `test_bound_customer_returns_its_partner`; a VAT partner bound to another ERP customer now gets a new partner instead of the generic error (`test_other_binding_conflict_is_the_generic_error` became `test_partner_bound_to_another_customer_is_not_shared`); the test connector's debt read uses `matches_customer_query` like the real adapters; `test_prepare_customer_debt_lines_swallows_erp_usererror` now also uses an unknown code. MCP schema descriptions of `customer_identification` (write and lookup) now match `customer_debt`.
- **L6** Known environmental failures, reproduced on the base without this change: `TestCollectionSettingsHttp.test_manager_configuration_navigation_and_save`, `TestCollectionUserScopeHttp.test_allowed_apps_initialize`.
- **L7** The working tree also holds the user's own uncommitted work (voucher collage report, sheet report, i18n, README, `pypdfium2` in the manifest); commits stage only this feature's files and the manifest version line.
- **L8** GREEN: `/collection` 1396 tests, 0 failed, 2 errors (the L6 environmental ones); `/collection_connector_sqlite` 37 tests, 0 failed. Migration checked on the scratch DB: `Running upgrade [>19.0.1.1.0] pre-migration` dropped `UNIQUE(connector_id, identification)`, kept the external-id and partner constraints, and Odoo removed its `ir_model_constraint` row. Not run: the agent against devel (devel's `collection_connector_bejerman` is behind its code: missing column `enabled`).

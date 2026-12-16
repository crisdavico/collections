## Manual payment vouchers for cobranzas

Backend app to register one payment voucher per proof (bank transfer, check, echeck,
cash deposit, retention certificate, cash, seller deposit, or seller commission). Each
voucher owns sequence, chatter, optional image/PDF designated proof
(`message_main_attachment_id` on chatter `ir.attachment`; no Binary `attachment` field),
a required Customer (`partner_id` on `res.partner`; Char identification is gone;
`seller_deposit` and `seller_commission` stamp the seller's own partner), and a `draft`
→ `validated_seller` → `validated_collections` lifecycle (ORM/UI default `draft`; MCP
stamps `validated_seller`; Collections only via Document Review Approve; no Reject). A
Collections User can send a voucher Back to Draft while its sheet is open or submitted:
a deposit or commission gives back the cash it replaced, and a draft voucher can be
edited or deleted. In the same sheet states a Collections User can Remove a voucher from
its sheet (voucher form or the sheet's Vouchers tab): it leaves the sheet and allocation
with its receipt values and stays as a voucher, the allocation keeps its applied debt to
lower by hand, and a voucher in a cash swap stays. Changing the customer of a voucher
that holds receipt values, in those states, takes its money along: the values are
removed, the voucher joins the new customer's allocation on the sheet, and that
allocation's receipts get the money, first what each kind applies without receipt money
(invoice, then quotation), the rest on account to the only kind of debt the new customer
has, or, with debt of both kinds or none, to the kind the voucher held most of. Without
an allocation for the new customer the money stays free; money on an issued receipt, an
issued receipt of the new customer that would take it, or a cash swap refuses the
change, and an allocated voucher without receipt values still has to leave its
allocation first. Raising the amount of a voucher that holds receipt values keeps the
raise on account, paid in advance: it applies no debt and goes on the allocation's
receipt of its only kind of debt, or, with debt of both kinds or none, of the kind the
voucher holds most of; an issued receipt that would take it refuses the raise, and a
lower amount moves no money. Collection sheets group a seller's vouchers through `open`
→ Seller Close → `submitted` (Submitted by Seller; PDF Rendida) → Confirm → `proposal` →
Close → `closed`. Submitted, Proposal, or Closed sheets may Cancel to `cancelled`;
Reinstate brings a `cancelled` sheet back to `submitted`. A Collections User can Reset
to Open from any later state: receipts and allocations go back to draft, the ERP mark is
cleared, the seller commission is removed and the declaration cleared, so the sheet can
be corrected, amended by the agent or deleted. It is refused while the seller has
another open sheet, and on a sheet marked Entered in the ERP it needs a Collections
Manager. Sheets have their own chatter and activities. The sheet form notebook is
Allocations, Vouchers, and Debt. Operators print a Planilla de Cobranza from a sheet:
bound Print PDF (`qweb-pdf`, A4 portrait, no company letterhead or printed date) and
header Collection Sheet XLSX share `_collection_report_data()`; the workbook never turns
typed text into a formula or a link. Its Saldo column is what earlier sheets left open
on each document (the real open amount below, over sheets with a lower id), not the
gross ERP balance. Sheet recon inputs are `commission_percent` (0–100) and
`commission_withheld` (frozen while closed or cancelled; never negative); `cash_on_hand`
(Cash to Administration) is derived, not typed: cash vouchers minus `seller_deposit`
vouchers minus `commission_withheld`. Allocation lines carry required `document_kind`
(`invoice` / `quotation`, default `invoice`). Print includes draft allocations and
vouchers; `mismatch` flags when voucher totals disagree with allocation
`total_vouchers`. Each row's seller commission is `commission_percent` of the untaxed
share of what was applied (`amount_applied × invoice_amount_untaxed / invoice_amount`);
the connector gives `amount_untaxed` per invoice (its total when it has none, and always
for a quotation), lines keep it, and lines with none pay on `amount_applied`.
`customer_debt` (MCP) does not return it. Money a customer keeps on account also pays
commission: a quotation receipt's on-account money (a Pre advance) on its full amount,
every other unapplied collected amount (a Factura advance) on that amount / 1.21; the
Planilla shows each as an "A cuenta" row with its amount in Aplicado and its commission;
the Aplicado subtotals and Total Aplicado stay applied money, and each block's Subtotal
a cuenta sums its advances. Documents with nothing applied stay off the Planilla, and a
customer's Saldo Total and Deuda sin cobrar count only the documents it lists. The sheet
computes the seller's commission as the sum of those rows (Seller Commission,
`commission_amount`); Commission Owed to Seller (`commission_owed`) is that commission
minus the part kept from cash (`commission_withheld`), printed as Comisión a Pagar al
Vendedor.

Money rules. An allocation's collected money (`total_vouchers`) is the receipt values on
its own receipts plus the full amount of each voucher pointing at it whose money was
never placed on a receipt, so a voucher split across customers counts once, where its
values are. A line cannot apply more than the invoice balance it snapshotted; one ERP
document cannot be applied above its largest snapshotted balance across the company's
non-cancelled sheets; a receipt cannot apply more than its values. An approved
(`validated_collections`) voucher keeps its amount, payment details, customer, company,
currency, and destination account: replacing its designated proof sends it back to
Document Review (giving back any cash it replaced), and on closed or cancelled sheets
the proof cannot change at all. A draft allocation can be deleted only while its sheet
is open or submitted and it has no issued receipt. The agent tells the seller their
commission. A sheet with collected cash cannot close until the seller says how much of
it they kept from the cash: `get_collection_summary` gives the agent the open sheet's
Planilla totals beforehand, including the cash collected, and `close_collection_sheet`
(and the form's Seller Close wizard) takes that amount, records it in Commission
Withheld in the same step, and refuses more than the commission or than the cash
collected minus seller deposits. A submitted sheet is frozen for the seller, so MCP
`declare_collection_cash` always refuses. A deposit the seller made is loaded with
`create_seller_deposit` on the open sheet before closing (never on a submitted sheet:
with no open sheet the deposit opens one); the rest is handed in, and the close reply
returns both (`cash.banked`, `cash.to_administration`). The form's Seller Close wizard
can also take deposits while closing: each line (amount, slip number, date, slip file)
becomes a `seller_deposit` that waits for Document Review, Deposit the rest adds a line
with the cash still owed, and To Administration shows what is left to hand in. Its
cash-kept cap counts only the deposits loaded before the wizard; deposits above the cash
only warn, and the close leaves a note on the sheet with the excess. On a submitted
sheet, the form's Declare Cash button declares the amount typed in Commission Withheld
without that cap, so Collections can correct it. The commission voucher Confirm mints
stays in step with the declared commission after a Cancel and Reinstate. An allocation
made in the back office, without the agent, only applies debt and lists its vouchers.
When the seller kept commission from the cash, Confirm funds each receipt with what its
documents apply and it does not hold yet, cash first, and runs the approved seller
deposits' cash replacement again before it mints the commission. That covers a seller
who cannot use the agent, and cash the back office adds to a customer the agent already
loaded. The commission then replaces the cash on the receipts and, if that is not
enough, the sheet's other cash: an unapplied cash voucher goes on account on its
customer's invoice receipt, and money already off the receipts is swapped without one,
so that share of the commission waits in the board's unassigned pool. Confirm refuses
only a commission above all of the sheet's replaceable cash. Without a commission, the
receipt proposal board builds the receipts.

Per-company Collection Settings (`res.company` + related `res.config.settings`; XMLID
`collection.action_collection_config_settings`) control enabled sellers (empty = none
for new work), auto-create sheet (default ON), allowed document types, Document Review,
and the active `collection.connector`. Administrators, and Collections Managers from
Company Collection Settings, can Import sellers from that connector: it creates,
matches, and binds users inside the company only, adds them to the enabled list, refuses
an empty answer, and keeps enabled sellers missing from the answer (they are named in a
warning for a manager to disable). Voucher (`COL/`) and sheet (`CS/`) sequences are per
company. Customer bindings (`collection.connector.customer.binding`) map an external
customer to a partner; Collections Users may create them (`1,0,1,0`) and MUST never
`sudo()`.

Access follows two roles. **Collections User** (`collection.group_collection_user`) is
for back-office operators and the MCP API user: Document Review, allocations, the
receipt proposal board, Confirm, Close, Cancel, and Reset to Open. It may create
contacts (no edit or delete) so new customers can be bound without
`base.group_partner_manager`. Plain internal users (CRM users, and the password-less
seller identities that Import creates) get no access to collection data; sellers act
only through the agent. Reinstate, and Cancel or Reset to Open on a sheet marked Entered
in the ERP, need a Collections Manager, and the server checks the role, not only the
button. The **Collections Manager** group (`collection.group_collection_manager`)
implies Collections User and grants collection configuration without system
administration; the administrator is a manager on install. Under Collections →
Configuration, **Company Collection Settings** edits only the current company's
collection options and imports sellers within that company. **Configure Connection**
opens the same connector form used by **Manage Connectors and Mappings**, with
company-scoped CRUD, SQLite/Bejerman settings, connection testing, and Bejerman snapshot
refresh. Use the form's native **Save** and **Discard** controls; there is no separate
connector settings dialog. Credentials, the web service URL, TLS options, the CA bundle,
and the SQLite path are shown and written only for administrators. Connector operations
are server-side only (`@api.private`); Test Connection checks for an administrator or a
Collections Manager. **Company Bank Accounts** manages only bank accounts belonging to
the user's allowed companies. Company record rules continue to apply to vouchers,
sheets, allocations, receipts, and connector bindings. Privileged configuration writes
use fixed field lists after checking the caller's manager group and company access;
collection operations and MCP tools never elevate. Workflow guards are internal
server-side scopes: a context key sent over RPC or by an MCP tool cannot open them.
Creating a company or user is an explicit database setup step, so installing the module
does not create business companies or login credentials.

Receipts are typed into the ERP by hand. Close marks a sheet **Entered in the ERP**; a
Collections Manager may undo the mark and set it again (Cancel clears it), and the
filter **Pending ERP entry** lists closed sheets still unmarked. The mark is back-office
tracking only. A document applied on a sheet that is not cancelled shows its real open
amount, whether or not its receipt is in the ERP yet and whenever the connector last
refreshed: `max(0, min(ERP balance, base - applied))`, where `base` is the ERP balance
when a sheet first applied the document (`erp_balance_base` on the allocation line) and
`applied` is what the non-cancelled sheets applied. A payment typed into the ERP outside
the sheets while a sheet's receipt is pending makes it higher than the truth by the
smaller of the two.

MCP `create_collection_allocation` takes a top-level `customer_identification`, the
payments, and the receipts that split them, and returns the sheet, the vouchers, and the
draft allocation. On all-new create only, the server lazily resolves the identification
into `partner_id`: it selects exactly one of the seller's customers as `customer_debt`
does (customer code, CUIT or DNI) and reuses that customer's binding; an unbound
customer is bound to the one commercial partner with those CUIT digits that no other
customer is bound to, or to a new `res.partner` whose `ref` is the ERP customer code
(the 19.0.1.2.0 migration gave partners bound earlier their code where `ref` was empty
and their bindings agree on one code). Each ERP customer has its own partner, so two
customers that share a DNI never share an allocation. Inside the collection modules
(their views, the receipt proposal board, and their messages) a customer with a `ref` is
shown as `[ref] Name`, through the `collection_partner_ref` context key; the rest of
Odoo keeps the plain name. A replay answers only the seller that wrote it and only with
the same content: a reused `request_id` needs the same payments, receipts and customer,
and a reused `document_id` the same seller and payment fields; anything else is a
generic conflict. Each payment may nest `raw_ocr` and `seller_confirmed` (typed review
fields; both omitted leaves empty provenance). MCP `get_seller_id` resolves
`{seller_id}` from a WhatsApp/mobile among the company's enabled sellers. MCP
`list_collection_customers` and `customer_debt` MUST NOT create partners.
`list_collection_customers` returns `{customers}`; with an optional `query` (a name,
CUIT, or customer code, whole or in part) it returns at most 10 matches as
`{customers, total_matches, truncated}`, each tagged `match` `exact`, `partial`, or
`similar`. `customer_debt` returns `{customer, summary, invoices, as_of}`: `as_of` says
when the connector's copy of the ERP was taken, and a copy older than the connector
allows is refused. The summary's `total_balance` is net of open credit notes
(`gross_total`, `credit_total`, `net_total`), with `overdue_balance` and `open_balance`;
invoice rows keep their gross `balance` and add `allocatable_balance` (the real open
amount described above) and `in_collection` (`balance - allocatable_balance`), with
summary `total_allocatable_balance`, `open_allocatable_balance`,
`overdue_allocatable_balance`, `in_collection_total`, and `pending_total`
(`net_total - in_collection_total`: what the customer still owes). MCP
`get_collection_sheet_pdf` takes `seller_id` and an optional `sheet` id. Without `sheet`
it returns the seller's open Planilla de Cobranza, else their latest one, as
`{sheet, filename, mimetype, content_base64}`, or `{sheet: null}` when they have none;
with `sheet` it returns that sheet when it is one of the seller's own, not cancelled.
MCP `list_collection_sheets` returns the seller's 4 most recent sheets (cancelled ones
left out), newest first, with their state, dates and collected total, so the agent can
offer an earlier Planilla. A seller keeps working on a new open sheet while the
administration processes the submitted ones. Every tool requires a Collections User
caller and can be bound to a trusted seller header (see Configure).

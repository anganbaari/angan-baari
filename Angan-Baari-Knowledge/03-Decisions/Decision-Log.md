# Decision Log

Dated entries, newest first. For the standing list of already-settled architecture decisions (not dated, treated as constant), see [[Architecture-Decisions]].

## Promotion rule (how something ends up here vs. elsewhere)

```
Temporary/session detail          → claude-mem (automatic, local, ~/.claude-mem)
Repeatedly useful project knowledge → this vault (Obsidian)
Stable instruction/constraint      → CLAUDE.md
```

Before adding something to `CLAUDE.md`, ask: *"Would this still be useful and correct for Claude in most future sessions?"* If no, it belongs here or in claude-mem instead. `CLAUDE.md` stays short and operational — it is not a dumping ground for session history.

---

## 2026-12-01 — Over-stock entry is refused with a message, not clamped down

The stock-limit feature below originally clamped a typed/nudged weight or
quantity down to the available amount, then added the clamped value — so
typing "3" against 2kg in stock silently added 2kg with no indication
anything was reduced. Reversed: typing is never altered (the cashier sees
exactly what they typed), but going over the ceiling shows a red in-modal
message ("Only 2 kg in stock") plus a toast, and disables Confirm — nothing
is added, and editing an existing line leaves it unchanged
(`isOverLimit()`/`limitMessage()` replace the old `clampToMax()`,
`templates/pos.html`). Nudging and unit-switching refuse outright the same
way (no snap-to-max either) rather than being allowed to silently round up
to the ceiling. `POS_SHELL_CACHE` bumped to `v29`.

## 2026-11-29 — POS cart blocks quantities above stock, client-side only

A cashier could previously add e.g. 3 kg of a product with only 2 kg in
stock, and only find out at Complete Sale. `templates/pos.html` now checks
every add/edit against the same `/api/v1/pos/stock/` data the C/S badge
already loads (`cartQuantityInStock()`, summed across all of a product's
existing cart lines in base units), blocking and showing the available
amount in the weight/qty keypad instead of only failing after Complete
Sale (see the 2026-12-01 entry above for how "blocking" itself works —
this originally clamped the value down, since reversed to a refusal).
fixed_weight animals get their own check (can't add the same animal
twice); combos pre-flight every component before adding any line.
Deliberately a client-side convenience only — `create_pos_sale()`'s own
`InventoryMovement.clean()` check is untouched and stays the real
authority, so a race between two terminals is still caught server-side
exactly as before. If `stockData` has no entry for a product (never loaded
offline-cold-start, or genuinely missing), nothing is blocked — same "let
the server decide" rule as everywhere else this distinction already
mattered (see the POS-PWA offline-sale-queue entries above). See [[POS]] /
CLAUDE.md's "Cart stock limit (client-side)" section.

## 2026-11-03 — X-Frame-Options SAMEORIGIN exemption extended to the refund slip view

`pos_refund_slip_view` now carries `@xframe_options_sameorigin`, the same
scoped override `pos_receipt_view` already had — needed because the
refund slip now prints silently through a hidden same-origin `<iframe>`
(`printRefundSlipViaIframe()`, `templates/pos_refund.html`), copied from
the sale receipt's already-proven approach rather than refactored into
shared JS. The site-wide `X-Frame-Options: DENY` is otherwise unchanged;
these are now the only two views with this exemption. See
[[Thermal-Printing]].

## 2026-11-02 — Cash received is derived from the cash payment line, not a separate input

The "cash received and change due" feature's first version added a
dedicated "Cash received" input to the payment panel. Removed once in
real use: the cashier already types the amount handed over into the
Cash payment keypad, so a second input meant typing the same figure
twice. `cash_tendered` is now derived automatically
(`derivedCashTenderedCents()`, `templates/pos.html`) from the cash
payment line(s) as typed. `POSSale.cash_tendered`/`change_given` still
exist as real stored fields — the point of storing them was always so a
reprint could show "Change to return" later, which is unaffected by
where the number comes from on the way in. See
[[Receipts-and-Pricing]].

## 2026-11-01 — Silent printing via Chrome `--kiosk-printing`, not a print server or WebUSB/ESC-POS

"Print bill" needs to print a receipt with no dialog and no cashier
interaction, on a real thermal printer (Zy-Q821/"POS-80C") now confirmed
working. Chosen approach: run the POS in Chrome launched with
`--kiosk-printing`, which prints straight to the Windows default
printer — no new software, no new dependency, nothing added to this
Django project at all. Alternatives considered and rejected: a local
print-server/agent process, or driving the printer directly over
WebUSB/ESC-POS from the browser — both would add a new piece of software
to install and maintain on every shop computer, for a problem
`--kiosk-printing` already solves with a Chrome flag. The accepted cost:
this depends on OS-level setup done correctly on each machine (POS-80C
set as the Windows default printer, "Let Windows manage my default
printer" off, and a dedicated `--user-data-dir` shortcut, since the flag
is ignored if Chrome is already running under that profile) — see
[[Thermal-Printing]] for the full checklist. `pos_receipt_view` also
needed `@xframe_options_sameorigin` (scoped to that one view) so the
hidden same-origin iframe "Print bill" prints through isn't blocked by
the site-wide `X-Frame-Options: DENY`.

## 2026-10-25 — The server is the only price authority

`POST /api/v1/cart/quote/` and `POST /api/v1/orders/` price every line
themselves with `quote_cart_line()` (which reuses `price_pos_cart_line()`)
and ignore any price the client sends; the legacy session cart's
`add_to_cart_offer()` was changed the same way. Alternative considered
and rejected: let the storefront compute and send prices — it can't be
trusted (a tampered request would set its own price), and it would let
the website drift from the POS's rounding. Reusing the POS function means
one rounding rule everywhere. Each order line stores its own
normal/final/discount in `cart_snapshot`, so what the customer was
charged is recorded. See [[Offers-and-Cart-Quote]], [[Orders-and-Profile]].

## 2026-10-25 — Offers visible to everyone, priced only for logged-in customers

The owner's rule: anyone can **see** current offers (`GET /api/v1/offers/`
is public), but only an authenticated customer **gets** the offer price in
the cart and on orders. A guest is quoted the normal price plus a
`login_required_for_offers` flag so the storefront can invite them to log
in. Among several live offers the lowest resulting price wins
(`resolve_automatic_offer()`) — offers are automatic, nobody picks one.
Combo bundles stay display-only (WhatsApp). POS offers are unaffected and
stay operator-chosen. See [[Offers-and-Cart-Quote]].

## 2026-10-25 — "Remove from history" hides an order, it never deletes it

Customers can remove Delivered or Cancelled orders from their profile
list, but this only sets `ProductOrder.hidden_by_customer` (migration
0051). The order, its inventory movements and its admin/report presence
are untouched. Alternative rejected: deleting the order — it would erase
the ledger link behind `InventoryMovement.related_order`, the sales
records and anything the owner needs for a dispute. Pending and Confirmed
orders cannot be hidden (the API returns 400), so a customer can't lose
sight of an order they're still waiting on. See [[Orders-and-Profile]].

## 2026-10-25 — Orders are linked to accounts by `user`, not by email

`ProductOrder.user` (nullable FK, migration 0051) is set only when
`POST /api/v1/orders/` carries a valid token. Profile orders, cancel and
reorder match by `user` alone. Matching by email was rejected: the project
has no email verification, so anyone could type another person's email
into checkout and the real owner would then see (and be able to cancel)
that order — or an attacker could register with a victim's email and read
their history. The cost: guest orders and orders from before the field
existed have `user=None` and never appear in a profile unless an admin
links them by hand. See [[Orders-and-Profile]].

## 2026-10-23 — On-demand backups instead of a scheduled task

PythonAnywhere's free tier has no scheduled-task feature, so the daily
`backup_db` run is triggered opportunistically by
`shop/middleware.py`'s `OnDemandBackupMiddleware` from inside an
ordinary staff `/pos/` or `/admin/` request, instead of a cron job.
Deliberately synchronous, not a background thread — uwsgi on the free
tier may not run threads reliably, so "the one triggering request runs a
little slower" was accepted over any approach that depends on
background execution. Throttled (10 min/process), lock-filed (mutex
across simultaneous requests), and size-capped (100MB, since an
in-request backup past that size would be too slow/risky) — see
[[Backups]] for the full mechanics and the accepted consequence: the
backup depends on a staff member opening a staff page at least once a
day.

## 2026-10-22/23 — Database-driven home page category sections

`templates/index.html`'s category sections (Fruits/Honey/Pickles/
Vegetables hand-written, everything else generated from `Category` rows)
were built to join the **same** shared tab/card grid rather than form a
separate section, after discovering `static/script.js`'s filtering is
one page-wide system, not scoped per section — see
[[Home-Page-Sections]] for the full reasoning. Alongside this,
`Product.tagline` (migration `0050_product_tagline`) was added and every
card's price was replaced with a one-line punchline (tagline, or a
trimmed first sentence of the description) — a deliberate content
change, not a side effect of the database-driven work.

## 2026-10-21 — Storefront links switch (Phase 1, links only, no redirects)

Rather than redirect Django pages to the new Next.js storefront on
Vercel outright, `STOREFRONT_URL` + `{% storefront_link %}`
(`shop/templatetags/storefront_tags.py`) only change the **destination
of specific links** on specific Django pages (Shop/Cart/Checkout/Login/
Signup/Profile/product links), leaving every Django page itself fully
functional either way. Chosen so the switch could be tested and rolled
out incrementally, link by link, without a hard cutover moment where the
old pages stop working. Offers, POS, admin, the dashboard, and two
token-specific routes (`/cancel/<token>/`, the legacy password-reset
flow) were excluded because Vercel has no equivalent for any of them —
see [[Storefront-and-Vercel]] for the full routing table.

## 2026-10-23 — Staying on SQLite; Supabase specifically re-evaluated and rejected

Revisited the standing "Postgres deferred until concurrent writes are
needed" decision specifically against Supabase (free-tier managed
Postgres), since it's a common reason to reconsider. Still rejected, for
two independent reasons: PythonAnywhere's **free tier cannot reach an
external Postgres host at all**, so this would also force a paid-tier
upgrade; and even on a paid tier, a Supabase database physically distant
from the PythonAnywhere server would add network latency to **every**
query, which is a straightforward regression, not a tradeoff, for an app
that currently pays zero network cost per query (SQLite is a local
file). The decision going forward: revisit Postgres only together with
moving Django itself to a host in the same region as the database
(Singapore or Mumbai) — a Postgres migration and a hosting migration
bundled as one decision, not two independent ones.

## 2026-10-20 — Whole-rupee POS line pricing (line-level rounding, "Option B")

Variable-weight POS cart lines now round to the nearest whole rupee
(`ROUND_HALF_UP`) at the LINE level, inside `price_pos_cart_line()`
(`shop/views.py`) — after any offer discount, before a combo override —
instead of only ever rounding the sale's total at the very end. The
alternative considered (keep rounding order-level only) was rejected
because it left an ordinary single-line sale needing a few paisa of
"round off" absorbed at checkout for no real reason, and made the
printed receipt's own round-off-hiding logic do more work than
necessary. `templates/pos.html`'s JS mirrors this with integer
(paisa × milli-kg) arithmetic specifically to keep the browser and server
in exact agreement — see [[Receipts-and-Pricing]] for the full picture,
including the one path that can still produce a fractional total
afterward (a percentage coupon on an already-whole-rupee subtotal).

## 2026-10-20 — No barcode on the refund slip

The refund slip (`templates/pos_refund_slip.html`) deliberately has no
barcode, unlike the sale receipt. Explicitly asked for as a scope
boundary when the slip was built, not an oversight — a refund slip isn't
re-scanned at a later till the way a sale receipt's barcode might be.
See [[Receipts-and-Pricing]].

## 2026-10-20 — Round-off row hidden on the printed receipt

The printed sale receipt never shows a "Round off" row — it shows what
the customer actually paid (Subtotal/कर स. मूल्य/Total all made to agree
exactly) rather than the pre-rounding arithmetic that produced that
figure. This predates the whole-rupee line-pricing rule above and was
its own deliberate choice; the line-pricing rule just means the gap this
logic has to paper over is usually zero now instead of a few paisa. See
[[Receipts-and-Pricing]].

## 2026-09-27 — Set up long-term knowledge system

Installed `claude-mem` v13.27.1 (local-only, `--provider host` pointed at an already-running local Ollama instance — no cloud account, no data leaves the machine) and created this Obsidian-compatible knowledge vault. `CLAUDE.md` was read in full and left unmodified in content; durable knowledge from it was reorganized (not copied verbatim) into this vault's sections. See the project's own conversation history for full rationale if needed — this entry exists so the *decision* (not the play-by-play) is captured here.

# aws-marketplace-seller-ops

AWS Marketplace seller notifications for the seller account (`us-east-1`),
posted to the configured Slack channel (`#aws-marketplace`) as **AWS Marketplace** / `:tibica_aws:`.

## Four stacks

| Stack | Template | What it owns |
| :--- | :--- | :--- |
| `perfsys-aws-seller-marketplace` | `template.yaml` | EventBridge rules → events Lambda + event log group |
| `…-data-feeds-consumer` | `data-feeds/consumer/template.yaml` | SNS → feed Lambda, DynamoDB watermark table |
| `…-commerce-analytics-customer-data` | `data-feeds/infra/template.yaml` | S3 bucket + KMS key + SNS topic (adopted in place) |
| `…-data-feeds-catalog` | `data-feeds/catalog/template.yaml` | Glue database + CSV classifier + crawler + Athena workgroup |

The bucket named `commerce-analytics-customer-data` holds **Data Feeds**, not the legacy
Commerce Analytics product. The name is historical; renaming would mean re-subscribing and
re-backfilling 10+ years. Its service principal is `reports.marketplace.amazonaws.com`, which
does **not** pass `aws:SourceAccount` — adding that condition breaks every delivery with
AccessDenied. Use `aws:SourceArn` only.

## Two pipelines, one channel

Notifications come from two unrelated sources with wildly different latency. This distinction
drives most design decisions here.

```
① Data Feeds (daily batch)              ② EventBridge (near real time)
   AWS appends a CSV in S3                 ├─ …-business-events-rule
   ↓ then notifies SNS                     └─ …-cloudtrail-write-rule (readOnly=false)
   …-data-feed-handler                     …-events-handler
   (reads the CSV back out of S3)          (the event itself is the news)
   └────────────→ #aws-marketplace ←───────────┘
```

② is always seconds. ① is **15–32 h**, and which end you land on is luck. Two measured cases:

| | Fast case | Slow case |
| :--- | :--- | :--- |
| Business event | `2026-08-07 10:07:34` | `2026-08-09 17:14:18` |
| ② EventBridge → Slack | `10:07:47` — **13 s** | `17:14:18` — **seconds** |
| Row's `insert_date` | `2026-08-07 21:20:39` (+11.2 h) | `2026-08-10 01:14:49` (+8 h) |
| Delivery window that caught it | `2026-08-08 00:48` | `2026-08-11 00:47` |
| ① Data Feeds → Slack | **~14.7 h** | **~31.5 h** |

The slow case missed its window by **27 minutes** — the Aug 10 delivery ran at `00:47` and the
row appeared at `01:14`, so it waited a full extra day. Three lags stack: AWS takes 3–11 h to
materialise a row into the monthly CSV, the row has to beat the nightly cutoff, then the feed's
own slot in the window. Rows for one purchase are not even ordered consistently — in the fast
case the charge row landed 8 h *before* the agreement row.

Consequences to design around:

- **② is the only actionable path.** A failed change set or a new sale must be legible here.
- **① is the only source of money.** EventBridge events carry no amounts at all; revenue, tax
  and disbursements exist only in the feeds. A 15 h lag is acceptable for reconciliation.
- **The same fact is reported twice**, hours apart, by both pipelines. No watermark can dedupe
  that — the two arrive from different systems. Fixing it means routing them to separate
  channels, or correlating on `agreement_id`. Neither is done.

Delivery windows: most feeds arrive `00:18–02:10 UTC`, roughly one every 10 minutes.
`AddressFeed_V1` is on its own schedule around `05:56 UTC`.

## Code layout

Four modules are shared by both stacks and live in `shared/python/`, packaged as a Lambda
layer (mounted at `/opt/python`, so they import by plain name):

| Module | Responsibility |
| :--- | :--- |
| `feeds.py` | S3 reads, `s3://` vs bare-key handling, partition discovery, `latest_per_entity()` |
| `lookups.py` | id → name joins, per-invocation cache |
| `formatting.py` | money/date/humanize helpers, Block Kit builders |
| `event_cards.py` | `kind#id` → Slack `ts` of the card that announced it, so a later feed card can thread under it |
| `hubspot.py` | find-or-create the buyer's HubSpot Company, and merge the lifecycle facts into it |
| `settings.py` | operator configuration: the SSM document, then the environment, plus the two tokens from Secrets Manager |

Stack-specific code:

| File | Responsibility |
| :--- | :--- |
| `src/handler.py` | events Lambda: one formatter per `detail-type`, name resolution, `actor()` |
| `src/notify.py` | the events stack's Slack client, `post()`, `lines()`, `id_tag()` |
| `src/change_sets.py` | change set product/error context, the submission-card pointer table, stall detection |
| `src/sweep.py` | scheduled Lambda: reports change sets that stalled, which AWS never does |
| `data-feeds/consumer/src/handler.py` | watermark diff, deciding whether to post at all, assembly |
| `data-feeds/consumer/src/cards.py` | one renderer per feed type, plus the three content hooks |
| `data-feeds/consumer/src/watermark.py` | DynamoDB marks, conditional forward-only writes |
| `data-feeds/consumer/src/announce.py` | the consumer's Slack client, `post()`, `upload()` |
| `data-feeds/consumer/src/month_end.py` | scheduled Lambda: last month's invoices, both sides, with the PDFs |
| `data-feeds/consumer/src/sales_invoice.py` | our invoice *to* AWS for a payout: the sale as the total, what AWS withheld in the settlement block |
| `data-feeds/consumer/src/fee_invoice.py` | AWS's listing fee restated as a purchase invoice, for the pack |
| `data-feeds/consumer/src/pdf.py` | a dependency-free one-page PDF writer, base-14 Helvetica |

Everything outside the two stacks:

| Path | Responsibility |
| :--- | :--- |
| `tests/` | pytest suite, offline; `conftest.py` holds the import aliases and every fixture |
| `.github/workflows/ci.yml` | tests, template lint, both builds — no AWS credentials |
| `.github/workflows/deploy.yml` | the only path to production, four stacks, two approval gates |
| `.github/deploy-role.yaml` | the OIDC deploy role. Bootstrap by hand, once |
| `data-feeds/catalog/fix_table_schemas.py` | post-crawl schema repair, run by the catalog deploy |
| `scripts/configure.py` | `config.toml` → SSM Parameter Store, and back with `pull` |
| `scripts/smoke_test.py` | verifies a deployment: config, secrets, both APIs, feeds, tables, roles |
| `docs/setup.md` | the operator setup guide: Slack app, secrets, configuration, deploy |

**Each stack declares its own `SharedLookupsLayer` from the same `shared/` directory.** That is
deliberate: a single layer owned by one stack would force a deploy order between two otherwise
independent stacks. One source of truth, two layer versions, no coupling. `sam build` does not
build layers without a `BuildMethod` — it rewrites `ContentUri` to a path relative to
`.aws-sam/build/` and zips the directory at package time, which is why `shared/python/` (not
`shared/`) holds the modules.

No in-method imports anywhere — all imports at module top.

## Data feed mechanics

**Feed CSVs are cumulative month snapshots**, at `<feed>/year=YYYY/month=MM/data.csv`. A
delivery re-states every row inserted that month, so a delivered file is *not* a change set.
This is the single most important fact about this system: the original consumer showed "the
latest 5 rows" of whatever it was handed and therefore reposted identical records for days
(`TaxItemFeed_V1` sent the same four rows on 5, 6, 7 and 8 Aug 2026).

Backfill (2010-01-01 → 2020-04-30) lives entirely in `year=2010/month=01/`.

**Left to itself the Glue crawler parses these CSVs wrongly, and its type inference is worse
than useless.** AWS documents the feeds as RFC 4180 with *"Fields are escaped by double quotation
marks"*, but the crawler sets `areColumnsQuoted=false` on all 13 tables and picks
`LazySimpleSerDe`, which cannot see a quote: values keep their literal quotes (`"US"`, so an
`address_id` join silently matches nothing) and rows split on commas *inside* quoted fields —
64 of 322 rows in `AgreementTermFeed_V1`, 4 of 101 in `AddressFeed_V1`.

**The crawler cannot be configured into correctness, so a post-crawl script owns it.** One CSV
classifier with `QuoteSymbol` is attached to the one crawler, but a Glue CSV classifier only
claims a file when quoting is *pervasive*, and AWS quotes only the fields that need it —
AddressFeed 98.6% of fields, AgreementTermFeed 8.8%, AgreementFeed 1.5%, the other ten 0%. Only
AddressFeed is claimed, so the worst-corrupted feed is the one the classifier declines.
`data-feeds/catalog/fix_table_schemas.py` closes both gaps afterwards: it swaps the SerDe on the
two partially-quoted feeds and forces every column to `string` everywhere. Run it after any crawl
that creates a table. It patches **partitions as well as tables** — a partition carries its own
`StorageDescriptor` and Athena reads that one, so patching only the table looks like it worked
and changes nothing — and it is idempotent.

Every column is `string` because inference was producing wrong data, not convenience:
`aws_account_id` came back `bigint`
and 4 of 57 buyer ids start with a zero, so Athena returned 11-digit numbers
(`012345678901` → `12345678901`) that neither paste nor join; `agreementfeed_v1.license_ids`
claimed `array<string>` but held one element containing the raw quoted text, so `cardinality()`
was always 1; `agreementtermfeed_v1.term_configuration` claimed a `struct` whose `selectorValue`
held the fragment `"{""selectorValue"":""P1M""`, truncated at the comma inside its own JSON, with
`enableAutoRenew` null on all 794 rows. Losing `array`/`struct` to `OpenCSVSerde` therefore costs
nothing real. Money needs `CAST(amount AS double)`; that is the whole price.

**Athena only** — the Lambdas use `csv.DictReader`, which is correct, so no card or lookup was
ever wrong. A classifier applies only at table *creation*, so changing it means dropping every
table and re-crawling; see `data-feeds/README.md` for the loop.

Bi-temporal columns on every feed: `valid_from`, `insert_date`, `update_date`, `delete_date`
(always blank). `valid_to` exists only on `addressfeed_v1`.

**Watermarks.** `perfsys-aws-seller-marketplace-data-feeds-watermarks`, partition key
`feed_type`, holding `last_insert_date` + `last_row_count` + `updated_at` — 13 items of ~100
bytes. Only rows past the mark are announced. Writes are conditional so a mark never moves
backwards (a redelivered older execution cannot resurrect announced records).

- **No TTL, deliberately.** An expired item is indistinguishable from a never-seen feed, so it
  would silently swallow a day of real records. The table is `DeletionPolicy: Retain` for the
  same reason.
- **First sighting of a feed posts nothing** — it seeds the mark, because on day one every row
  in a cumulative snapshot is pre-existing state. Expect a quiet channel for ~24 h after a
  fresh deploy. `aws dynamodb delete-item` on one `feed_type` re-announces that feed's tail.
- Watermarks advance **only after Slack accepts the message**, so a failed post retries
  tomorrow rather than losing rows.

**Silence is the default.** `SKIPPED`, `COMPLETED` with no files, and `COMPLETED` with no new
rows are logged and nothing more. Only `FAILED` (and an unreadably large file) posts.

**A watermark diff is not enough — the feeds are bi-temporal.** Changing an entity appends
another row version, so one delivery carried an agreement twice, `SUPERSEDED` and `CANCELLED`,
and posted both. `feeds.latest_per_entity()` keeps the newest version per business key
(`feeds.BUSINESS_KEYS`) before anything is counted or rendered — the same "current truth"
pattern the Athena queries use. Add a key entry when a new feed appears; a feed with no entry
passes through unchanged.

**Not every row is news.** Three hooks in `cards.py`, all applied before counting:

- `ROW_FILTERS` drops rows outright — offers still carrying AWS's placeholder name are drafts
  mid-edit, not announcements, and tax rows with no tax, no taxable base and no legal amount say
  nothing at all (14 of 21 rows in one August delivery). Note `formatting.money("0.00000…", "")`
  is truthy and renders a bare `0.00`, which is how `*Tax item on 0.00*` reached the channel;
  `cards._money_if_nonzero()` is the guard. A tax row may also carry only a local-currency
  `legal_amount` and no `tax_amount` — that is not the tax, so it is labelled, never presented
  as one.
- `AGGREGATORS` renders a feed as a whole instead of row by row. `AgreementTermFeed_V1` became
  one card per agreement listing its term types; 19 rows of Support / Legal / Renewal plumbing
  was the largest and least actionable message in the channel. `BillingEventFeed_V1` groups a
  payout with the lines that make it up (below), then the rest by invoice stage. An aggregator
  that raises falls back to row cards — a summary is a nicety, the records are the notification.
- `SILENT_FEEDS` marks a feed as lookup-only: the watermark advances and the delivery is logged,
  but nothing posts. `AccountFeed_V1` is here because an account row carries no name at all, only
  hashed ids and a pointer at the address that does. **`AddressFeed_V1` was here and is not any
  more** — see "Identifying a customer after the fact" below; an address landing turned out to be
  the *only* moment we ever learn who a new customer is.
  `OfferProductFeed_V1` and `OfferTargetFeed_V1` are here because products
  and targets are *attributes of an offer*, not events. AWS delivers the three feeds in separate
  slots, so one new offer arrived as three messages 30 minutes apart; `cards.offer()` now folds
  products and buyers into the offer card via `lookups.offer_products()` / `offer_targets()`.
  Those lookups honour `offer_revision` — editing an offer appends rows, so earlier revisions
  list stale products and targets. A target added later bumps the revision, which arrives as a
  new `OfferFeed` row, so changes still surface.

**`AddressFeed_V1` arrives ~5 h after the feeds that depend on it** (≈05:56 UTC vs ≈00:37 for
accounts and ≈00:47 for agreements). A brand-new customer therefore has *no resolvable name* on
the night they first appear, and shows as `Unnamed customer` or a bare account id even though
the name resolves fine the next day. Nothing to fix in code — but any digest should run after
06:00 UTC, when every name is available.

Measured end to end on one new subscription: the EventBridge card posted at `13:09:47`, the
account row reached S3 at `00:37` the next day (**+11 h 28 m**) and the address row at `06:04`
(**+16 h 55 m**). So an EventBridge card for a first-time buyer can name nobody — the event
carries only `acceptor.accountId`, with no buyer name and no domain anywhere in the payload. That
is AWS's design, not a gap on our side, and no ordering of our own work can improve it. It also
means ① is the *only* pipeline that can ever name a new customer, and it does so a day late.

`DailyUsageFeed_V1` has no S3 prefix at all and always notifies with `Files: 0`;
`LegacyIdMappingFeed_V1` is nearly always empty. `AgreementDetailsReport_V1` exists in the
bucket but never notifies.

## Identifying a customer after the fact

A first-time buyer's EventBridge card can only show a bare account id, and no code change can fix
that: the payload carries no name and no domain, and the address that would name them lands ~17 h
later. So the identification is delivered as a **threaded reply to that card**, the next morning.

```
🎉 New subscription            13:09  ← EventBridge, seconds after the sale
   Customer: 012345678901
   Product: …
└─ 🪪 Customer identified      06:04  ← AddressFeed, +16 h 55 m, also sent to the channel
      `012345678901` · example.com · Springfield, IL, US
```

**`shared/python/event_cards.py` is how the two stacks meet.** The events stack writes
`account_id → thread_ts` after each card is accepted; the consumer reads it when AddressFeed
lands. Both address the table **by name** (`EventCardTableName`, defaulting to
`…-event-cards`), never `!ImportValue`, so neither stack gates the other's deploy — the same
reasoning that keeps the shared layer duplicated.

- **This table has a TTL and the watermark table does not, deliberately.** An expired watermark
  is indistinguishable from a never-seen feed and would silently swallow a day of records. An
  expired card pointer just means "post nothing", which is safe, and a thread hanging off a
  months-old message helps nobody. 30 days, against a ~17 h requirement.
- **No stored card means no message at all.** An identification answers a card the reader has
  already seen; with no card there is no question, and an address on its own is exactly the noise
  this feed was silenced for. Unknown account, expired pointer and never-in-channel all stay
  silent.
- **AddressFeed does not use the one-message-per-delivery path**, because each identification
  threads under a different parent. `handler.post_identifications()` posts one message per
  customer. Only safe because the volume is trivial: 102 rows in the feed's entire history, ~1.6
  on an active day, and roughly one message every two to three weeks after filtering.
- **It is threaded *and* broadcast**, like every threaded message here — `post()` sets
  `reply_broadcast` whenever a `thread_ts` is given. A reply visible only inside the thread
  reaches nobody: the card it answers is a day old, because the address lands ~17 h after the
  agreement event, and no reader scrolls back to open yesterday's thread. Slack keeps the link
  to the parent, so the channel gets the name and the thread keeps the context.
- **The watermark is saved *before* posting here**, breaking this stack's usual rule. These are
  replies to messages already in the channel, so replaying a delivery would duplicate the
  identifications that succeeded. Dropping one is the better failure: the subscription card is
  still there and the name stays recoverable from the feed.

**`cards._is_first_identification()` keeps only the row that first names an account.** Two traps
it exists to survive, both found by running it over all 102 historical rows:

- **Ties.** A plain `insert_date <` test looks right and keeps *everything* when timestamps
  match — the backfill inserted six addresses for one account at the same instant and all six
  passed as "the first". The key includes `address_id` so the minimum is unique.
- **An account is not one row.** The feeds are bi-temporal, so revisions of one account point at
  different addresses. Resolving through a single `AccountFeed` row made two addresses of one
  customer look like two customers; three accounts each produced several cards.
  `lookups.account_address_ids()` therefore gathers across *every* row sharing an
  `account_id`/`aws_account_id`. The invariant to test is **at most one identification per
  account**.

`lookups.account_for_address()` runs the join backwards — address rows carry no account reference,
the pointer lives on `AccountFeed.mailing_address_id`/`tax_address_id`. Safe on an AddressFeed
delivery because accounts land ≈00:37 and addresses ≈05:56, so the account row is always there
already.

## Resolving ids to names

Transactional feeds carry only identifiers, and account ids are **hashed** (`20ae33b929df…`),
so a message built straight from a row names nobody. The join chain:

```
AgreementFeed.acceptor_account_id          (hashed)
  → AccountFeed.account_id                 also indexed by plain aws_account_id
  → AccountFeed.mailing_address_id | tax_address_id
  → AddressFeed.address_id
  → company_name, else email_domain
```

`lookups.py` owns this. Five dimension feeds are loaded in full (`feeds.read_history`) because
their entire history is tiny: AccountFeed 16 KB, AddressFeed 26 KB, OfferFeed 30 KB,
ProductFeed 8 KB, AgreementFeed 183 KB. Never do this for `BillingEventFeed_V1` — single
monthly partitions reach 445 KB.

Caches are cleared per invocation (`lookups.reset()` at the top of the handler), so a warm
container never serves yesterday's names. A lookup feed that cannot be read logs and degrades
to raw ids — name resolution must never cost us the notification.

`AgreementChargeFeed` and `AgreementTermFeed` carry only `agreement_id`, hence
`lookups.agreement_label()` which goes through AgreementFeed to reach a customer.

## Reconciling a bank payout

A payout arrives as a `DISBURSEMENT` row in `BillingEventFeed_V1` carrying **no agreement and no
customer** — only `disbursement_reference_number`, `bank_trace_id` and `broker_id`. Its component
lines point back at it through `disbursement_billing_event_id` = the payout's own
`billing_event_id`, and *those* carry `agreement_id`, `end_user_account_id`, `invoice_id` and the
service period in `usage_period_start_date` / `usage_period_end_date`.

Reported row by row this is unattributable: a USD 385.12 deposit posted as a bare "disbursement
to bank" while the customer it belonged to sat three lines away in the same message.
`cards.aggregate_billing_events()` walks that pointer and renders one card per payout.

**Every one of those lines carries the agreement, so the sale line is chosen by transaction
type.** `cards.sale_line()` selects `SELLER_REV_SHARE`, because that is the row carrying the
*sale's* invoice id — the fee rows carry the listing-fee invoice instead. Taking "the first row
with an `agreement_id`" reads whichever row AWS wrote first, and AWS fixes no order: on the
2026-10-02 payout the fee row came first and the card announced `EUINEE26-00001`, the
listing-fee invoice, where `EUMPINXX26-0001` belonged. The payout beside it in the same delivery
rendered correctly only because its revenue row happened to come first. `sales_invoice.py` reads
the same helper, so an invoice cannot cite a fee document as the sale either.

**The payout card is the only place a bank reconciliation can start, and that is a property of
the data, not a choice.** Measured over all 1,027 unique billing events: a `COLLECTED` row (271)
and an `INVOICED` row (360) carry **no disbursement field whatsoever** — no reference number, no
`disbursement_billing_event_id`, no `bank_trace_id`. AWS assigns those at disbursement. Nor can
the reference be borrowed from a later row at announce time: for 124 collected seller-revenue
rows a payout reference existed in the feed on the same day only **3 times (2%)**, though 98% get
one eventually, in a later delivery. So a "put the reference on the Collected card" request
cannot be satisfied — and `COLLECTED` means AWS collected from the *buyer*, not that you were
paid, so it is the wrong card for the question anyway.

The card therefore carries **both** identifiers, in code spans so either copies with one
double-click:

| Field | Coverage | Shape | Use |
| :--- | :--- | :--- | :--- |
| `bank_trace_id` | 112 of 112 **settled** payouts, but blank on the newest | `6000000K0000`, `IA000000000000` | matches the bank statement line |
| `disbursement_reference_number` | 91 of 112 | `DAS0000000000000` | AWS's own reference |

The 21 payouts with no reference number all predate 2025-09; every payout from 2025-09-10 onward
carries a reference. Prefer `bank_trace_id` when only one can be shown.

**But `bank_trace_id` is not available when the row first lands.** AWS fills it in once the
transfer settles, which is after the row is written — the two most recent payouts in the feed
carry an empty one. The "112 of 112" above was measured over settled history and is not a
guarantee at announce time. Anything computed *from* a payout as it arrives must therefore use
`disbursement_reference_number`, which is present from 2025-09 onward; see
`sales_invoice.py`, whose invoice numbers would otherwise be unbuildable for the newest payouts.

Two related traps:

- **`AgreementChargeFeed_V1` is not a general money source.** It only carries payment schedules
  for private offers. Auto-renewing self-service subscriptions leave it empty, so an absence
  there does not mean nothing was billed — `BillingEventFeed_V1` is the authority.
- **Auto-renew mints a new `agreement_id` every month.** One customer on a monthly renewing offer
  produced 12 agreement ids in a year, all on the same offer. The agreement id is therefore not a
  stable customer key; customer + offer is. Anything that groups history must not assume
  otherwise.

Rows are re-emitted across monthly partitions (2,906 rows → 968 unique `billing_event_id`, some
appearing 7 times). Harmless here — a delivery only reads the partitions named in its own
`processedFiles`, `feeds.latest_per_entity()` collapses repeats by key, and a re-emitted row keeps
its original `insert_date` so the watermark will not re-announce it. It *would* break any
cross-partition aggregation, which matters if a digest is ever built.

Fallback order for a customer label (`lookups.customer()`): `company_name` → `tax_legal_name` →
`aws_account_id`. **There is no domain-derived step** — deriving one is forbidden, see the Slack
rules below. The domain is offered separately by `lookups.customer_domain()`, for a details line
only.

**A bare account id usually means AWS has no company name for that buyer, not that the feed is
late.** Measured over the whole account feed: 30 of 57 accounts resolve to a name, 26 fall back
to the id but do have a domain, and 1 has nothing at all. So ~47% display as an id *permanently*,
and waiting changes nothing — 43 of 102 address rows carry an empty `company_name`.
`AWSMarketplace-aws-eusc` accounts are one cause; a plain buyer who never entered a company name
is the commoner one.

## Two AWS invoicing entities, two VAT treatments

`broker_id` on a billing row names the AWS legal entity behind the transaction, and it decides
the VAT treatment of the listing fee. **Both entities are active in the same month**, so this is
not a cutover you can handle one period at a time.

| `broker_id` | Entity | Fee invoice ids | VAT on the fee |
| :--- | :--- | :--- | :--- |
| `AWS_EUROPE` | Amazon Web Services EMEA SARL, Eesti filiaal (`EE102528066`) | `EUINEE26-*` | **24% Estonian VAT**, `balance_impacting=1` |
| `AWS_INC` | Amazon Web Services, Inc. | numeric, `IINEE26-*` | **none** |

Because the EU fee invoices come from an Estonian branch billing an Estonian VAT-registered
seller (`Perfsys OÜ`, the seller's VAT number), it is a domestic supply carrying local VAT — deductible
input VAT, not a sunk cost. AWS Inc. is a non-EU supplier, so no VAT is charged and the fee is
self-accounted under reverse charge. Measured over all history: 102 AWS Inc. fee lines carry
zero tax, 28 of 29 AWS Europe lines carry exactly 24% (the 29th is a `EUCNEE26-*` credit note
for 0.00). AWS documents the rule — the operator must charge the seller VAT on the listing fee
when a subscription transacts through the EMEA SARL, Japan or Australia entity.

Which entity handles a sale follows the **buyer's** tax jurisdiction, which we do not control.
Two customers on the same product can therefore produce different VAT treatment in one month.

**A `tax on AWS fee` line attaches its own invoice PDF.** `cards.fee_tax_invoices()` finds those
rows in a `BillingEventFeed_V1` delivery and `handler.post_vat_invoices()` fetches the
tax-compliant document through `invoicing:GetInvoicePDF`, then uploads it into the billing card's
thread mentioning `slack.vat_mention` (a single user). About four a month.

- **Fetching at delivery time is safe because the invoice long predates the row.** Measured over
  every taxed fee invoice in the account, the PDF was issued 6.9 h ahead of the row's
  `insert_date` at the closest, ~11 h typically, with zero exceptions. The feed lag works for us
  here.
- **It runs last, after the watermark is saved**, and every failure inside it is swallowed. A
  document must never cost us a billing notification or replay a delivery. `invoices.py` even
  survives a botocore with no `invoicing` model by degrading to no attachment.
- **The detector needs all four conditions** — tax transaction type, `charge_side=BUYING`,
  `balance_impacting=1`, non-zero amount. Verified against history: 28 invoices matched, and none
  of the 68 buyer-VAT (`SELLING`) rows or the zero-value credit note did.
- **`boto3` is pinned in `requirements.txt`** rather than taken from the runtime, because
  `invoicing` only exists from botocore 1.35.71 and an older runtime fails at client
  construction, not at deploy. Costs 29 MB unzipped / 16 MB zipped.
- Amounts on the attachment come from `TaxCurrencyAmount`, not the feed, and fall back to the
  feed amount labelled as such. The feed is usually USD while the VAT is EUR.

`month_end.py` renders the monthly schedule — see "The month-end accounting pack" below. Two
traps it exists to avoid: the feed's currency is often USD while the VAT is assessed in EUR (take the filing
figures from `invoicing:ListInvoiceSummaries`' `TaxCurrencyAmount`, which is what the PDF shows),
and the buyer-side tax is **not always VAT** — a US-domiciled buyer produces
`tax_type_code = Sales`/`SellerUse`, so `cards._billing_label()` calling every
`AWS_TAX_SHARE`/`SELLING` row "buyer VAT" is wrong for those. `TaxItemFeed_V1` holds the real
label, in a different feed.

Invoice PDFs come from `invoicing:GetInvoicePDF` (a presigned URL, 15 min) or Partner Central →
**Tax details** → **Listing fee invoices**. Both only reach back to **1 June 2025**, and both
serve only documents **addressed to this account** — a buyer's sales invoice is not one of them,
whatever id you hold. See the month-end pack below.

## Slack formatting rules learned the hard way

- **Slack linkifies anything domain-shaped, even inside a code span.** Backticks do *not*
  help: `` `perfsys.com` `` posts as `` `<http://perfsys.com|perfsys.com>` ``. So a domain
  never goes in a *name* position — it belongs on a details line, where a link reads as a hint.
- **Never derive a company name from a domain.** Capitalising the first label
  (`perfsys.com` → `Perfsys`) was tried and reverted: account `000000000099` has no
  `company_name` and an `amazon.com` address, so a test subscription posted as **`*Amazon*`**,
  which reads as though Amazon bought the product. Only `company_name` is a name; otherwise
  fall back to `tax_legal_name`, then the AWS account id, and put the domain in the details.
  A guess presented as a fact is worse than an ugly identifier.
- **Never print an account id where a name should be.** `lookups.customer()` falls back to the
  account id, so `named_customer()` rendered `012345678901 (`012345678901`)` and
  `with_customer()` put the same id in the headline as though it were a company. Both now detect
  `name == account_id` and show the id once, in a code span, with the headline left clean.
  `cards.account()` had this guard from the start; the events handler did not, and neither did
  **every other consumer renderer** — `cards.agreement()` led with `*012345678901*` in bold, and
  `offer_target()` rendered `012345678901 (`012345678901`)`, the same double print.
- **Dropping the id for a placeholder is the opposite mistake, and it was made while fixing the
  first one.** "Unnamed customer" alone is correct about what the number is not, and useless:
  ~47% of buyers have no `company_name` and never will, so every one of those cards reads
  identically in the one line the channel is scanned by, and the id is the only thing that tells
  two of them apart. `cards._customer_label()` emits **both** —
  `` *Unnamed customer `012345678901` — Offer* `` — and the backticks carry the whole
  distinction: a code span is an identifier, bold text is a name. `named_customer()` in the
  events stack draws it the same way. The id still appears exactly once per card.
- **`lookups.company_name()` is what every name position calls, never `customer()`**, because it
  returns `""` rather than the fallback. `customer()` is for a details line and for a report
  column. `lookups.agreement_parties()` hands back the acceptor and the offer rather than a
  finished label, so `cards` can compose the Slack form while `lookups` stays free of markup —
  the CRM sync and the reports read the same module. `lookups.aws_account_id()` mirrors
  `hashed_account_id()` and supplies the id a headline has declined to use as a name.
- **Year 9999 means perpetual.** `9999-01-01T00:00:00Z` renders as `no end date`.
- **Unnamed draft offers** are named `Offer created on <timestamp>` by AWS. Treat that prefix
  as absent (`lookups.PLACEHOLDER_OFFER_PREFIX`) and show `Unnamed draft offer`.
- **Drop opaque hashes.** `billing_event_id`, `tax_item_id`, `term_id`, `address_id` are not
  actionable. Show `agmt-…`, `offer-…`, `prod-…` and AWS account ids **in full** — truncated
  ids cannot be pasted anywhere.
- **Money**: 2 decimals with separators (`$1,200.00`), never the feed's raw
  `1200.000000` / `10.40437200000`.
- **A billing line's meaning needs `charge_side` and `balance_impacting`, not just
  `transaction_type`.** `AWS_TAX_SHARE` with `charge_side=BUYING` is tax *we* pay on the AWS
  fee; with `SELLING` it is VAT charged to the buyer, and that one carries
  `balance_impacting=0` — it never touches our balance. Labelling both "AWS tax share"
  overstated one invoice by the VAT amount in the channel. `cards._billing_label()` owns this.
- **Signs are relative to the AWS balance, not to your bank.** Revenue is `+400` when invoiced
  and `-400` when disbursed (leaving the balance for your account); the fee mirrors it. Cash
  received is the *negation* of the `DISBURSEMENT` amount, which is why
  `cards._billing_amounts(negate=True)` exists for payout cards.
- Identical rendered cards are collapsed into one with `× N identical records`
  (`handler.collapse`) — tax and term rows repeat verbatim.
- Limits in play: `MAX_CARDS = 10` unique cards, `MAX_ROWS_RENDER = 50` rows rendered before
  collapsing, `MAX_FILES_PER_DELIVERY = 5`, `MAX_CSV_BYTES = 5 MB`, Slack's own 50 blocks /
  150-char header / 3000-char section.
- **Every threaded message sets `reply_broadcast`** — Slack's "Also send to #channel". This is
  a property of `post()` in both stacks, not an argument callers pass, and `post()` has no
  parameter to opt out. A reply is invisible unless the reader opens the thread, and every
  thread here hangs off a card 8–17 h old, because that is how far ① lags ②. A renderer that
  forgot the flag would publish to an empty room. Note `reply_broadcast` means nothing without
  `thread_ts`, so it is sent as `None` rather than `False` and stays out of every top-level
  payload.
- **`files_upload_v2` has no `reply_broadcast`.** Slack offers no way to tick that box on a
  file, so the VAT invoice's actionable comment is posted through `post()` — which broadcasts —
  and the PDF is attached under it. It used to ride along as the upload's `initial_comment`,
  which buried the one line anybody had to act on inside a thread.
- Only genuine faults mention the channel, via `SLACK_ALERT_MENTION` (default `<!here>`; a
  group such as `<!subteam^S…>` is better). Applied to feed `FAILED` and `Change Set Failed`,
  nothing else — the stall warning was in this tier and left it once measurement showed every
  change set resolves on its own; see "Change sets" below. `License Deprovisioned` was in this tier for one day and paged twice in an
  evening for a routine subscribe/cancel cycle — deprovisioning is the normal consequence of a
  cancellation, so it keeps the ⚠️ and loses the mention. Before adding anything to the loud
  tier, ask whether it can fire on a *successful* everyday flow.

## EventBridge event catalog

Both rules match the same 8 sources and split on `detail-type`; both also fan out to
`/aws/events/…-events` (30-day retention), which is the authoritative record of what actually
arrives. Observed mapping:

| Source | detail-type | Rendered as |
| :--- | :--- | :--- |
| `aws.agreement-marketplace` | `Purchase Agreement Created - Proposer` | `🎉 New subscription` / `🔄 Subscription renewed` when `intent=RENEW` |
| `aws.agreement-marketplace` | `Purchase Agreement Ended - Proposer` | `🔄 Term ended and renewed` / `⌛ Subscription expired` / `❌ Subscription terminated` |
| `aws.agreement-marketplace` | `License Updated - Manufacturer` | `🔑 License updated` |
| `aws.agreement-marketplace` | `License Deprovisioned - Manufacturer` | `⚠️ License deprovisioned` |
| `aws.marketplacecatalog` | `Change Set Succeeded` / `Change Set Failed` | `✅` / `❌` + mention, threaded under the submission card |
| `aws.agreement-marketplace` | `Purchase Agreement Ending - Proposer` | `⏳ Customer subscription ending soon` |
| `aws.agreement-marketplace` | `Purchase Agreement Ending - Acceptor` | `⏳ Our own subscription ending soon` |
| `aws.marketplacecatalog` | `Offer Released` | `🏷️ Offer released` |
| `aws.discovery-marketplace` | `Private Offer Available` | `📬 Private offer available to us` — we are the *buyer* |
| `aws.discovery-marketplace` | `Listing Available` | **nothing** — `SILENT_DETAIL_TYPES`, the twin above carries more |
| `aws.agreement-marketplace` | `Purchase Agreement Buyer Eligibility Updated - Manufacturer` | **nothing** — `SILENT_DETAIL_TYPES`, see below |
| `aws.discovery-marketplace` | `AI Insight Published` | `ℹ️` generic — carries no useful detail |
| `aws.marketplacecatalog`, `aws.metering-marketplace`, `aws.agreement-marketplace` | `AWS API Call via CloudTrail` | `🛠 Marketplace API write: <name>` |

Events carry only identifiers, so the handler resolves them through the shared layer:
`acceptor.accountId` → company, `offer.id` → offer name, with the resolved company also appended
to the headline. Resolution is best effort — an unreachable feed logs and the event still posts
with raw ids, because the notification matters more than the name. Events carry **no money at
all**; amounts only ever come from ①.

**The product arrives in two different shapes, and one of them is new.** License and CloudTrail
events carry `product.code`, which needs a `ProductFeed` lookup to become a title. Agreement
events instead carry `product.title` and `product.id` outright — no lookup, nothing that can lag.
`handler.event_product()` takes the payload's own title first, then falls back to the code lookup,
then to a bare id. Reading only `product.code` (as the handler did) silently printed no product
line at all on the one event that matters most, because `named_product("")` returns `""` and
`lines()` drops empty pairs.

AWS **started sending `product` on `Purchase Agreement Created` on 2026-09-07**: all 12 logged
events from 9–23 Aug have no `product` key, all 4 from 7 Sep onwards have `id` + `title`.
`Purchase Agreement Ended` still carries none, so that card correctly shows no product. Expect
more of this — re-check the log group when a card looks thinner than the payload.

**A product arrives as an id alone often enough to matter, and the lookup handles that
already.** `lookups.product_title()` indexes `ProductFeed_V1` by `product_id` *as well as* by
`product_code`, so a `prod-…` resolves exactly as a code does — but `event_product()` passed
only the code, so an event carrying `product.id` and nothing else printed a bare `prod-…` next
to a sale card naming the same product in the same second. Try the title, then the code, then
the id.

### One agreement, one thread

**A purchase is a burst, and the channel used to show it as unrelated top-level cards.** The
sale, the buyer's eligibility level, the licence that provisions it and an `Ending` warning a
day later all name one `agreement_id`. The pointer table that fixes it has existed since the
cross-pipeline work — the events stack wrote `event_cards` on every card and then never read
its own table. It does now: a card replies to whatever already announced its agreement.

Measured over all 131 events in `/aws/events/…-events`:

| | |
| :--- | :--- |
| events carrying an agreement id | 88 of 131, across 32 agreements |
| agreements emitting more than one event | 24 |
| gaps inside a burst | 1–80 s, two bursts reaching 25 h |
| replayed through the handler | **131 events → 74 top-level messages**, 52 threaded, 5 withheld |

- **Four of those 24 bursts contain a same-second pair and cannot be threaded.** Two
  invocations both read the pointer before either writes it, so both post top-level. Ordering
  them means claiming the thread *before* posting and making the loser poll DynamoDB for the
  winner's `ts` — a wait in front of a notification, for a residue that is twin
  `Created - Proposer`/`- Acceptor` cards restating each other. Not built, deliberately.
- **The pointer records the thread's root, never the reply's own `ts`.** `anchor = thread_ts or
  ts` in the handler. Pointing at a reply would make the next card in the burst a reply to a
  reply, and would leave the next morning's feed rows hanging off the licence update instead of
  off the sale a reader remembers.
- **An agreement pointer is last-write-wins; an account or offer pointer moves forward only.**
  An agreement key belongs to one story, so the newest card in it is the one to answer. The
  other two are written by *several* agreements — one buyer purchases repeatedly, and auto-renew
  mints a fresh agreement every month — and each card knows only its own thread, so
  last-write-wins lets whichever invocation finishes last decide, which is not the same as the
  newest. Review on the pull request that added threading found three faces of that one bug: a
  day-old `Ending` card dragging a buyer's next identification into a stale thread; storing the
  reply's own `ts` instead, which fixes nothing because **Slack reparents a reply's `ts` to its
  thread's root**, so it is wrong by a whole thread rather than by one message; and writing only
  from top-level cards, which fixes that but leaves a gap open when a write is swallowed — and a
  missing account pointer costs the identification entirely, since one with no card to answer
  stays silent. `event_cards.remember_forward()` answers all three: a newer thread wins whoever
  writes it, an older one never does, and a gap is filled by whoever arrives and corrected by
  the next newer card. Ordering is on `thread_at`, a numeric copy of the `ts`, because a string
  comparison works only while Slack's second count stays ten digits wide.
- **An event with no agreement is not threaded.** `Offer Released` and the CloudTrail writes get
  none: an offer edit is not part of one subscription's story, and a change set outcome already
  threads under its own submission card, which still takes precedence.
- **`SILENT_DETAIL_TYPES` is the events stack's `SILENT_FEEDS`.** `Purchase Agreement Buyer
  Eligibility Updated - Manufacturer` lands in the same second as the sale and restates it line
  for line — customer, domain, product, offer, agreement — while the only thing it adds,
  `eligibilityLevel`, is a level nobody acts on. It is also the card that ties with the sale for
  the thread root. Logged, never posted: the log group stays authoritative about what AWS sends.
  Promote it to `FORMATTERS` if the level ever starts mattering.
- **`aws.discovery-marketplace` reports the side where we are the buyer**, which is the opposite
  direction to everything else in the channel. `Private Offer Available` and `Listing Available`
  arrived together on 2026-12-09 for an offer *another vendor* had made to us: `sellerOfRecord`
  names them, the product is theirs, and the offer id is in their catalogue — so every name has
  to come from the payload, and `named_offer()` would return a bare id while looking like it had
  tried. The headline says **available to us** for the same reason the `- Acceptor` variants
  exist. The two are twins in the same second for the same offer, and `Listing Available` carries
  strictly less — no offer name, no publish date — so it is in `SILENT_DETAIL_TYPES` and the one
  that can name the offer is the one that posts. That rests on a single observation: a
  `Listing Available` seen without its twin is announcing something nothing else does.

**A `Domain:` line carries the email domain** (`lookups.customer_domain()`) — for the ~46% of
accounts with no `company_name`, the only human-readable identifier there is. It is a details
line, never a name; see the Slack rules.

**Measure its coverage at event time, not from an account census.** A census counts what resolves
*today*; a card can only show what had already been delivered when it fired, and an address row
becomes readable only at the first AddressFeed slot (≈05:56 UTC) after its `insert_date`. Scored
that way over every logged event: of 52 events naming a buyer, **36 (69%) could show a domain**,
10 could not because the buyer was brand new, and 6 buyers have no address at all. The split
falls exactly where the pipeline lag predicts:

| detail-type | domain available | not yet |
| :--- | :--- | :--- |
| `Purchase Agreement Ended - Proposer` | 10 of 10 | 0 |
| `License Deprovisioned - Manufacturer` | 6 of 6 | 0 |
| `Purchase Agreement Created - Proposer` | 8 of 16 | 5 |
| `License Updated - Manufacturer` | 8 of 16 | 5 |

An ending or deprovisioning event is by definition an old customer, so it always resolves. A
*new subscription* is a coin flip: half are repeat buyers — auto-renew mints a fresh
`agreement_id` every month, and existing customers buy other products — and half are genuinely
first contact and show a bare id.

**"It resolves on the next event" is false for a first-time buyer.** One business action produces
a burst within seconds to minutes (a renewal is three messages in ~3 min; a subscribe-then-cancel
cycle was five in ~30 s), so every event in that first burst predates the address by ~17 h. The
domain appears only on events at least one AddressFeed slot later — a renewal a month on, an
ending-soon warning, a termination.

Event payload gotchas:

- `Purchase Agreement Ended` has **no** `intent` and **no** `endTime`. The old formatter
  printed `Intent: -` / `End: -` on every one of them. Omit fields the event does not carry.
- One business action produces a **burst**. A renewal is three messages within ~3 minutes
  (agreement ended `RENEWED`, agreement created `RENEW`, license updated); a subscribe-then-
  cancel cycle was observed producing five in ~30 s (new subscription, license updated,
  subscription cancelled, license deprovisioned, `ResolveCustomer`). Headlines must not make
  any of that read as churn or as a fault.
- Every `StartChangeSet` CloudTrail write is followed ~20 s later by `Change Set
  Succeeded`/`Failed` for the same change set. The outcome replies to the submission card
  rather than arriving as a second top-level one — see "Change sets" below.
- **We are also a buyer.** `- Acceptor` variants arrive for agreements Perfsys purchased, so a
  detail-type suffix decides whether an event is churn risk or our own subscription lapsing.
  Read the suffix before writing a headline.
- New detail-types appear without warning — `Purchase Agreement Ending` on 2026-08-11,
  `Purchase Agreement Advisory Issued` on 2026-08-17. `format_generic()` therefore pulls the
  shapes every marketplace event shares (agreement id, acceptor, product code, offer, status)
  so an unmapped type still reads usefully the day it arrives. Check the log group for unmapped
  types occasionally and promote the ones that matter.
- CloudTrail actors arrive as full ARNs; `handler.actor()` shortens
  `…assumed-role/Keycloak-AdministratorAccess/eorlovsky` to
  `eorlovsky (Keycloak-AdministratorAccess)`.
- `ResolveCustomer` (from `aws.metering-marketplace`) is our own runtime resolving a buyer
  token, not a seller event. It arrived in bursts — 21 in 24 h on 2026-08-16 — and was the most
  frequent message in the channel until the CloudTrail rule gained
  `detail.eventName: [{anything-but: [ResolveCustomer]}]`. Measure before calling any of this
  noise dominant: a count on a quiet day put it at 3/day, which understated it sevenfold.

## Linking the two pipelines

The same business fact is reported twice — ② within seconds, ① the next morning —
and the channel used to show that as two unrelated cards. Cloning a private offer produced
**four messages across 11 hours**, and the feed card was the only one that knew the offer's
*name*, because the `Offer Released` event carries nothing but `offer-…`.

A feed card now replies to the EventBridge card that announced the same thing.
`shared/python/event_cards.py` holds the pointer for all of it, keyed `kind#identifier`
(`agreement#agmt-…`, `offer#offer-…`, `account#…`), written by the events stack and read by
the consumer.

**The join works for lifecycle and is impossible for money.** Measured over 30 days of events
against all 13 feeds:

| Feed | rows traceable to an earlier event | median lag | threaded |
| :--- | :--- | :--- | :--- |
| `AgreementFeed_V1` | 12 / 12 | 8.0 h | yes, silent |
| `AgreementTermFeed_V1` | 39 / 39 | 9.9 h | yes, silent |
| `OfferFeed_V1` + products + targets | 4 / 4 | ~3 h | yes, broadcast |
| `AddressFeed_V1` | via its account | ~17 h | its own path |
| `BillingEventFeed_V1` | **21 / 62**, 48% of parents >48 h old | 34.7 h | **no** |
| `TaxItemFeed_V1` | **0 / 21** | — | **no** |

- **The money feeds are not unfinished, they are unjoinable.** EventBridge emits no money
  events at all, so an invoice, a tax item or a payout has no antecedent card by construction.
  ① is the only source of money and ② never reports it. `DISBURSEMENT` rows carry no
  `agreement_id` whatsoever, and auto-renew mints a fresh one every month, so a charge's
  "parent" is routinely a card nobody remembers — one measured at 179 h. Do not extend
  `cards.THREADED_FEEDS` there.
- **Every threaded reply is also sent to the channel**, and that is enforced by `post()` rather
  than by a flag each caller passes — see the Slack rules below. Threading groups a card with
  the event it answers; it does not hide it.
- Effect over those 30 days: 18 top-level cards become 25 messages, each one attached to the
  event it restates instead of floating free. The win is legibility, not volume.
- **A delivery splits across parents, so the watermark is saved first**, breaking the usual
  "only after Slack accepts" rule for exactly the reason AddressFeed does: these are replies to
  messages already in the channel, so a replay would duplicate the groups that succeeded.
  Each group is isolated and a failure is logged. Affordable because a delivery carries a
  median of **one** parent and at most four.
- **A row with no parent still posts to the channel**, unlike a customer identification which
  stays silent. An agreement is a fact in its own right; a name with no card to attach it to is
  not.
- The partition key attribute is still called `account_id` because accounts were the only kind
  when the table was made, and renaming it means replacing the table — which would empty it,
  and an empty pointer means a *missing* identification rather than an unthreaded one.
  `thread_for(ACCOUNT, …)` falls back to the pre-upgrade bare key; that fallback can go once
  the last bare item has aged out of the 30-day TTL.

## HubSpot

Every marketplace buyer is a company, and the CRM is where the rest of the business
already looks. `shared/python/hubspot.py` keeps the Company record current from both
pipelines: ② stamps lifecycle facts within seconds, ① creates the record and fills in the
name and domain when `AddressFeed_V1` finally makes a new buyer nameable.

**This is enrichment, not an import.** Measured over all 60 accounts in the feeds against
the CRM portal:

| | accounts |
| :--- | ---: |
| ours or AWS's | 25 |
| already a HubSpot company | 17 |
| not in HubSpot | 18 — **13** of them free-mail or no domain |

So roughly five companies would ever be created, and the create path is the rare one.

**An AWS account id is the identity; a domain is not.** 34 of the 60 share a domain with
another account — one of our own covers 17, a free-mail provider covers 10 under five
different company names, `amazon.com` covers 5. `find_company()` therefore matches on
`primary_aws_account_id`, then `aws_account_ids_all`, and only then on domain, sequentially
rather than as one OR'd query: HubSpot would return whichever match *it* thought most
relevant, and a domain match is the weaker claim. A free-mail or configured-skip domain is
never used to match and never written to a company — 13 of the 18 unmatched accounts are in
exactly that state. Those buyers still get a company once identified, under a placeholder
name; see "Placeholder companies" below.

**Leading zeros are already stripped in the portal, inconsistently.** One company holds an
11-digit `primary_aws_account_id` for a buyer whose real id starts with a zero, while
another holds the padded form correctly — the same defect the Athena `bigint` inference
produced here. `account_key()` pads to 12 and `_search_values()` searches *both* spellings,
because matching only the correct one would create a duplicate company for every account
this has already happened to.

**The feed's domain is often worse than the CRM's, so nothing here overwrites one.**
Measured on the matched accounts: one buyer's feed `email_domain` is a free-mail provider
while the CRM holds their real trading domain; another's feed names the parent brand where
the CRM has the operating one. `domain`, `name` and `aws_data_source` are create-time
values only. `primary_aws_account_id` is filled in only when empty — the marketplace
account is not necessarily the one the rest of the CRM is organised around — while
`aws_account_ids_all` is always appended to.

**No money is synced, and that is not an omission.** Lifetime revenue would need a
cross-partition aggregation of `BillingEventFeed_V1`, whose rows are re-emitted across
monthly partitions (2,906 rows → 968 unique billing events). A delivery only reads the
partitions in its own `processedFiles`, and reading that feed's whole history is the one
thing `lookups` is documented never to do. Summing either way would be wrong. The
lifecycle fields are all joinable; money is not — the same boundary as
`cards.THREADED_FEEDS`.

### Finding the company before touching anything

`find_company()` always runs first, and a create only happens when every lookup misses.
Sequential rather than one OR'd query, because the order *is* the decision — HubSpot would
otherwise return whichever match it judged most relevant, and a domain match is the weakest
claim on the list:

1. `primary_aws_account_id` **IN** [padded id, stripped id] — one call. Both spellings,
   because the portal already holds an 11-digit id for a buyer whose real one starts with a
   zero.
2. `aws_account_ids_all` **CONTAINS_TOKEN** each spelling — a company holds several AWS
   accounts and only one is primary. One real matched company carries a different id there
   than the one its marketplace purchase came from.
3. `domain` **EQ** — only if the domain names an organisation. Skipped entirely for free mail
   and our own domains, so it is never reached for 34 of the 60 accounts.

**Which domain, though — a buyer has as many as their account has addresses.**
`lookups.customer_domain()` stops at the first non-empty one, mailing before tax, which is
right for a Slack details line and wrong here: a buyer who signed up from free mail but whose
*tax* address carries their real corporate domain was identified by the free-mail one, which
`usable_domain()` then rejects as naming nobody. They matched nothing, and once `_create()`
learned to make placeholders that mistake became permanent — a placeholder's domain is
deliberately never replaced. `lookups.customer_domains()` returns both domains the account's
addresses carry and `hubspot.preferred_domain()` picks: **one of our own domains wins
outright**, then the first usable one, then the first at all. The own-domain priority is not
decoration — `is_own()` is a stronger rejection than `usable_domain()` and must not be escaped
by a second address, or an account of ours carrying an external tax domain is created as a
customer and our own company lands on our own customer list.

**`customer_domains()` reads the current revision only, and must not be rewritten to use
`account_address_ids()`.** The two look interchangeable and are not. `account_address_ids()`
gathers every address *any* revision has pointed at, which is what deciding row ownership
needs; it walks the feed in partition order, **oldest first**, which is the worst available
order for deciding what to call a buyer today. Built that way, a superseded corporate domain
outranks the current mailing and tax addresses, so the CRM matches the wrong company and a
company created from it keeps the stale domain for good. The own-domain veto makes that worse
rather than safer: one long-replaced address carrying a skip domain would decline a real
customer's sync permanently, since AddressFeed identification fires once per buyer and is
never retried. `_index()` already resolves an account ref to its newest revision, so reading
`mailing_address_id` and `tax_address_id` off that row is both simpler and correct.
`customer_domain()` is now the first of this list, so the Slack hint and the CRM's choice
cannot drift apart.

**Known gap: a pointer into an address row that has not landed reads as no domain.** Accounts
land ≈00:37 and addresses ≈05:56, so an account revised to point at a new address is readable
for hours before that address is, and in that window a corporate domain already on file goes
unused — which on the AddressFeed path can mean a placeholder for a buyer we could have named.
This is long-standing `customer_domain()` behaviour, not something the CRM work introduced, and
it is pinned by `test_an_undelivered_current_address_reads_as_no_domain` so changing it is
deliberate.

**It was closed with a history fallback for one commit, and that is worth knowing about before
trying again.** Falling back to earlier revisions means *ranking* revisions, which is the thing
this function has got wrong three times. Reversing `account_address_ids()` looks newest-first
and is not: it reads tax before mailing, and its dedup-by-first-seen sinks an address that is
still current but was first seen long ago. It also re-opens the veto — with no current address
resolving, a long-replaced skip domain decides the account through
`hubspot.preferred_domain()`. And "no domain from the current revision" is not the same
question as "the row has not landed": a delivered address with a blank `email_domain` is
settled information, so reviving history there is simply wrong. A real fix walks revisions
newest-first by the same ranking key `_index()` already uses, per revision, mailing before
tax, and only when a pointer names a row that is genuinely absent.

> [!NOTE]
> **"Current revision" here means greatest `update_date`, not greatest `valid_from`.** They do
> disagree, and the gap between the two ways of counting that is the point. Measured over the
> whole account feed — 162 rows, 64 accounts, 60 with more than one revision — the two rankings
> pick a **different address for 5 of those 60**, and every revision carries a `valid_from`
> while no account's revisions share an `update_date`, so it is a real ordering difference and
> not a tie-break artefact.
>
> **It changes almost nothing that anyone reads, though.** Re-resolving every account under a
> `valid_from` ranking moves **1 of 64** `customer()` labels, moves **no domain at all**, and
> neither gains nor loses a single `company_name`. Different revisions of one account mostly
> point at addresses carrying the same domain, so the address-level count overstates the
> user-visible effect by five to one. Quote the second pair of numbers, not the first.
>
> Bi-temporally `valid_from` is the better claim about what is in force — `update_date` only
> says when AWS last wrote the row — and `_index()` ranks every lookup in the module by
> `update_date`, so changing it means moving `customer()`, `company_name()`, `product_title()`
> and `offer_name()` together. For one label and no domains, that is not worth the blast
> radius today. Re-measure before concluding otherwise: the argument is the numbers, not the
> principle.

At most three calls, and only on the way to a miss; one call in the common case. On a miss
with no usable domain, the events path creates nothing; the AddressFeed path creates a
placeholder.

### Placeholder companies

A buyer on free mail (or with no address domain at all) used to be declined outright, which
threw away their AWS account id — the one durable fact we hold about them, and the key every
later event matches on. `record(…, identified=True)` now creates a company for them anyway:

- **Named `Unknown AWS customer <account id>`** unless AWS gave a real `company_name`, with
  **domain `<account id>.unknown-aws-customer.invalid`** and website `https://` that. The
  portal requires a website, and a company domain is identity there, so it must be unique per
  buyer: never `gmail.com`, or every gmail buyer would collapse into one record and attract
  every gmail contact. `.invalid` is reserved (RFC 2606), so it can never be a real company's
  domain or match anyone's email.
- **Only on the AddressFeed path.** `identified` means the address has landed, so an unusable
  domain is final rather than late. On the events path a first-time buyer has no domain only
  because ① lags ②, and a repeat buyer known to the CRM by domain alone would be duplicated by
  a placeholder created then.
- **A placeholder is the one record whose `name` gets written later.** It is ours and says
  nothing, so a real company name replaces it the first time one arrives. Its `domain` is
  **not** replaced later: the record was found by account id, so no domain search ran, and
  the new domain could already belong to another company. Two records sharing a domain is a merge
  for a human, not something to write. A real record is still never touched.
- Buyers declined before this change are not backfilled: the address has already landed, and
  the identification fires only on rows past the watermark. Create those by hand.

### Every property this stack can write

Nothing outside this table is ever touched — not `lifecyclestage`, not the owner, not the
`aws_monthly_spend` / `aws_regions` family that other sources populate.

| Property | On create | On an existing company |
| :--- | :--- | :--- |
| `domain` | set from the feed; `<id>.unknown-aws-customer.invalid` for a placeholder | **never written** |
| `website` | `https://` + the domain above | **never written** |
| `name` | the real `company_name`, else a placeholder when there is no domain | **never written**, unless it is a placeholder |
| `aws_data_source` | set to `aws_marketplace` | **never written** |
| `primary_aws_account_id` | set | written **only when empty** |
| `aws_account_ids_all` | set | appended, deduplicated |
| `aws_accounts_count` | `1` | recounted, only when the list changed |
| `aws_source_account_ref` | — | the hashed `account_id` |
| `aws_marketplace_customer` | — | `true` on a purchase |
| `aws_marketplace_first_subscription` | — | **earliest wins** |
| `aws_marketplace_last_event` / `_last_event_date` | — | overwritten each event |
| `aws_marketplace_agreements` / `_offers` / `_products` | — | prepended, deduplicated, capped at 25 |

The three **never written** rows are the load-bearing ones. Measured on the accounts that
matched, the CRM's `domain` beats the feed's — one buyer's feed domain is a free-mail
provider while the CRM holds their real trading domain, another's names the parent brand
where the CRM has the operating one. Writing the feed's value over it would actively degrade
the record. `aws_data_source` is the same argument: overwriting it would erase which source
actually found the company first.

`primary_aws_account_id` is filled only when empty because the marketplace account is not
necessarily the one the rest of the CRM is organised around; `aws_account_ids_all` is where
a buyer's marketplace account always lands.

`aws_source_account_ref` holds the *hashed* `account_id`, because that is what every feed row
carries and nothing else bridges an event's plain id back to the data.

A create writes its properties once. The diff that follows starts from what the create just
sent rather than from `{}`, so the account id and count are not immediately re-sent — that
would cost a second API call and list them as "changed" on a card already saying the company
was created.

**Two Company properties exist in the portal that this stack deliberately never writes**, and
they are kept empty on purpose rather than by oversight:

- `aws_marketplace_lifetime_revenue` — **cannot be computed correctly here.** It would need a
  cross-partition aggregation of `BillingEventFeed_V1`, whose rows are re-emitted across
  monthly partitions (2,906 rows → 968 unique billing events). A delivery only reads the
  partitions in its own `processedFiles`, and reading that feed's whole history is the one
  thing `lookups` is documented never to do — single partitions reach 445 KB. Both routes give
  a wrong number, and a wrong revenue figure in the CRM is worse than a blank one. If this is
  ever wanted, it belongs in a scheduled Athena job, not in a delivery handler.
- `aws_marketplace_active_agreements` — buildable but would drift. `marketplace_history()` has
  the agreement rows and their statuses, so it could be set at identification time, but it
  would only recompute when an address lands and `AgreementFeed` lags ② by ~8 h. A count that
  silently goes stale is worse than an empty one, because someone eventually trusts it.

- **`- Acceptor` events never reach the CRM.** Those arrive for agreements Perfsys itself
  bought, so the account in them is our own; recording one would put our own company on our
  own customer list. `CRM_EVENTS` is the allowlist, and CloudTrail writes are out of it too —
  they name the employee who edited a listing, not anybody who bought it.
- **A failed lookup is not evidence the company is absent.** `find_company()` reports whether
  it actually reached HubSpot, and a miss it could not confirm returns `FAILED` rather than
  falling through to a create. Collapsing the two would duplicate an existing company every
  time HubSpot rate-limited or timed out — and a duplicate company is the one failure here
  that needs a human to undo. `tests/test_hubspot_resilience.py` drives the real HTTP layer
  through 401/403/429/500, timeouts, DNS failure and unparseable bodies to hold this.
- **The sync runs last in both handlers and every failure is swallowed.** It reaches a third
  party over the network and is by far the likeliest thing here to be slow or unavailable. In
  the events stack an escaping exception would fail an invocation whose message Slack has
  already accepted, and EventBridge would retry it — posting the card twice.
- **On the AddressFeed path it runs *before* the thread-pointer check**, deliberately. An
  identification with no card to answer stays silent, but the CRM record is worth having
  either way: that address landing is the only moment a first-time buyer becomes nameable at
  all. **The silence is for the identification and never for a failure.** `notable()` promises
  every failure reaches the channel precisely because they are all swallowed, and the `continue`
  on a missing card used to drop that line with it — so a bad token or a property missing from
  the portal was invisible for exactly the first-time buyers this sync exists for. A `FAILED`
  result now posts on its own, top-level, with no card to thread under. A `DECLINED` one still
  says nothing: declining a free-mail buyer is the common and correct outcome.
- **A first-time buyer's entire event burst is lost, so ① backfills the history.** There is
  no company to write to when the ② subscription, licence and offer events fire — the buyer
  has no usable domain until their address lands ~17 h later, and one business action
  produces its whole burst within seconds to minutes, so *all* of it predates the create. The
  next ② event for them might be a renewal a month away, or never, which would leave a
  company carrying a name and nothing else. `handler.marketplace_history()` therefore reads
  the buyer's agreements back out of `AgreementFeed_V1` at identification time and writes the
  lot. Safe because the ordering works for us here: agreements land ≈00:47 and the account
  ≈00:37, so by the AddressFeed slot at ≈05:56 the history is complete and already in the
  dimension feeds the invocation has loaded anyway. Measured over the real feeds, 36 buyers
  get a full history this way. It also repairs a thin record however it got thin.
- **`AgreementFeed_V1` carries no product**, only `offer_id`, so products come through
  `lookups.offer_products()`. And auto-renew means the agreement count is not a purchase
  count — one measured buyer shows 4 agreements against a single offer, another 6. Customer
  plus offer is the stable key; `aws_marketplace_first_subscription` is the *oldest*
  `acceptance_time`, never the newest.
- **An absent `<prefix>/hubspot-token` secret disables the whole thing**, which is the
  state every environment starts in. `settings.secret()` reads a missing secret as empty
  rather than failing, so the CRM stays optional without a template flag.
**What reaches the channel, and what deliberately does not.** `hubspot.record()` returns a
result rather than an id, and `hubspot.notable()` decides whether it is worth saying:

| Outcome | Slack |
| :--- | :--- |
| a company was **created** | 🆕 line on the identification card, linking the record |
| an agreement, offer, product, first-subscription date or account id changed | 🔗 threaded reply under the card |
| the write **failed** | ⚠️ threaded reply |
| only `last_event` / `last_event_date` / `aws_source_account_ref` moved | **nothing** |
| declined — one of ours, or not yet identified with no usable domain | **nothing** |

- **The routine filter is the whole design.** `last_event` moves on *every* customer event, so
  announcing an update as such would add a Slack message to every card in the channel to
  report that a timestamp advanced. `ROUTINE_PROPERTIES` is that list, and the test named
  `test_a_routine_event_adds_no_second_message` is what holds it.
- **A failure must be visible because every failure here is swallowed.** A revoked scope or a
  property that does not exist in the portal fails at the PATCH, silently, and the CRM would
  go stale with nothing in the channel to say so. Per-event rather than rate-limited, which is
  affordable only because the volume is: the log group held **9 events in 30 days**.
- **A create rides on the identification card rather than posting its own message**, because
  the company is created at exactly that moment and the card is posting anyway. On the events
  path the card is already posted by the time the sync runs — it runs last so a slow HubSpot
  cannot delay a notification — so there it is a threaded reply, and `post()` broadcasts it
  like every other threaded message.
- `hubspot.company_url_prefix` carries the portal id and its region, so the line links straight
  to the record. Empty just drops the link, keeping the text.
- `lookups.company_name()` exists because `lookups.customer()` falls back to the account id
  so a Slack headline is never empty. A CRM `name` must not inherit that — it would sit in a
  company list looking like a real record. Blank is better, and HubSpot fills it from the
  domain.

## Change sets

A product edit is the one everyday action that generates a burst of *our own* making, and on
2026-09-16 six edits produced ten cards, none of which named a product. All three change set
cards now do, and the outcome threads under the submission so one edit reads as one item.

**Every field a reader wants is in the payload already — it was simply not read.**

| Card | Where its context comes from |
| :--- | :--- |
| ⏳ submitted (`StartChangeSet`) | the event itself: `changeSet[].entity` (product **and revision**), `changeType`, and `detailsDocument.ProductTitle` |
| ✅ succeeded / ❌ FAILED | `DescribeChangeSet` — the events carry an id, a name and a failure *code*, nothing else |

- **`ProductTitle` in `detailsDocument` matters more than it looks.** A listing created today has
  no `ProductFeed` row for a day, and that is exactly when someone is editing it. The payload's
  own title names a product the lookup cannot.
- **`ErrorDetailList` lives on the *change*, not on the change set, and never on the event.**
  `format_change_set_failed()` looked for it on the event, so the `Detail:` line was empty on
  every failure card ever posted — the one card that pages the channel said only `Failure code:
  CLIENT_ERROR`. The real reason (two promotional media URLs AWS could not reach) was one API
  call away. `aws-marketplace:DescribeChangeSet` is read-only and best effort: losing it costs
  the product name and the error list, never the alert.
- **The headline shows the product's name, not its title.** Listing titles are
  `<name> - <marketing pitch>`; the pitch is 68 characters of headline for 25 of name, and the
  full title is on the `Product:` line underneath. Same rule as account ids: a bare `prod-…`
  never goes in a headline.
- Revisions are kept because a failed edit and its retry minutes later differ only by revision,
  and both land in one morning's channel.

**A change set can also sit in `PREPARING` for days, and AWS says nothing while it does.** Three
of those six edits looked like they had stopped dead — no success, no failure, no timeout, five
hours on — so `src/sweep.py` polls every 15 minutes and warns once per change set still
preparing. Polling is the only mechanism available.

**The premise that sweep was built on turned out to be false, and the correction is the point.**
The original note here claimed nine resolved change sets all finished within ~20 s, that the
stalled ones ran forever, and that nothing lived between the two populations. Measured properly
over all **66 change sets in the catalog from 2026-07-03 to 2026-09-30**:

| | |
| :--- | :--- |
| resolved | **66 of 66** — none is still pending |
| finished inside 4 min | 51 |
| took longer than 30 min | **12 (18%)**: 63, 64, 64, 65, 191, 567, 1891, 2016 ×3, 2772, 7498 min |

The three 2026-09-16 edits this sweep exists for came back **FAILED after 33.6 h**. Nobody had
waited long enough. So the outcome card always arrives, the two populations overlap continuously
from 63 min to 5.2 days, and every one of those 12 paged the channel for something about to
resolve on its own.

- **It warns, it does not page.** `SLACK_ALERT_MENTION` is gone from this card, and the text no
  longer says the update "has most likely not been applied" — that asserted an outcome AWS had
  not reported and was wrong all 12 times. Before putting anything in the loud tier, ask whether
  it can fire on a successful everyday flow; this could, and did.
- **The threshold is 2 h**, chosen to clear the dense 63–65 min cluster (4 of the 12) while still
  reporting a pending edit the same working day. No threshold is free of false positives — 12 h
  would still fire 6 times a quarter — so the honest fix was the mention, not the number.
- **Silence is the default everywhere else in this repo and is still the wrong default here**: a
  product edit pending for hours is worth stating, even though it is not worth an alert.
- `change_sets.claim_stuck()` is a conditional write, so a stall lasting hours warns once rather
  than four times an hour.
- An unparseable `StartTime` counts as stalled. A spurious warning beats dropping the signal.

**`perfsys-aws-seller-marketplace-change-sets`** holds the pointer, keyed by `change_set_id`,
with a 7-day TTL — an expired pointer degrades to an unthreaded card, which is safe, the same
inversion as the event card table. A failure is broadcast out of the thread and a success is not:
a reply nobody opens is not an alert, and a success needs no answering. An outcome with no
pointer posts unthreaded, which is the old behaviour and an acceptable floor — one change set
failed **three seconds** after it began, quicker than the submission card's own invocation.

**`src/notify.py` exists so `sweep.py` never writes `import handler`.** Both stacks have a module
named `handler`, so that import resolves by `sys.path` order — under the test suite, to the
consumer's. `tests/conftest.py` already loads the two by path to survive it; an unambiguous
module name is the version of that fix that needs no workaround. The consumer's equivalent is
called `announce.py` rather than `notify.py` **for exactly the same reason** — a second module
named `notify` would recreate the collision the first one was extracted to end, and it did, for
one commit.

## The month-end accounting pack

A scheduled Lambda posts last month's invoices — both sides, with every PDF — on the **5th at
07:00 UTC**. It is the only job here that answers a recurring question rather than announcing an
event, and it exists because doing it by hand produced the wrong currency.

**Each side comes from a different place, and no source alone is enough.**

| | Sales | Listing fees | Our invoices to AWS |
| :--- | :--- | :--- | :--- |
| Source | `BillingEventFeed_V1` | `invoicing:ListInvoiceSummaries` | `sales_invoice.py`, rendered here |
| Why | **sales invoices are not in the invoicing API at all** | carries the filing currency, and does not lag | **nobody hosts them — AWS issues no document to us** |

**The third side was missing until 2026-11-09, and a pack built only from AWS's records looks
complete without it.** Sales and fees are both AWS documents, so an accountant opening the
October 2026 zip got every invoice *except* the ones the books are built from. Ours are raised
per payout and threaded under that payout's card, days apart across the month — present in the
channel, absent from the pack. `month_end.self_invoices()` rebuilds them from the same payouts
through the same code, and `build_pack()` renders them into `invoices-to-aws/` beside a third
CSV. Safe to rebuild because the number is derived from the payout rather than from a counter:
this reproduces the document that was posted, it does not issue a second one. They are dated by
the **payout**, not by the sale — `unbilled_sales()` is the same statement from the other end.

**The fees go in twice, and the second copy is deliberate.** `fees/` holds AWS's own invoice
documents, which are the tax documents. `fees-as-purchase-invoices/` holds the same charges
rendered by `fee_invoice.py` in the shape the books post: AWS as supplier, Perfsys as customer,
one line, VAT broken out, total. The netting means no payment ever leaves the bank to anchor
that entry, and an EU fee's Estonian VAT is deductible input tax only against a purchase
invoice the books actually hold.

- **They say what they are.** Each page carries `Restatement of AWS invoice <id>`, because two
  indistinguishable papers for one charge is how a charge gets booked twice. The AWS document
  is the one to file; this is the posting document beside it.
- **They are rendered from `ListInvoiceSummaries`, not fetched**, so a month whose PDFs AWS
  will no longer serve — anything before 1 June 2025 — still gets one per fee.
- **The figures are the filing ones.** A fee is billed in one currency and assessed in another:
  USD 103.47 on the face of `EUINEE26-10005`, EUR 89.28 payable, EUR 17.28 of VAT, and the euro
  figure is what is reclaimed. `month_end.fees()` has already resolved that pair, so the billed
  amount is printed underneath as a cross-reference rather than silently dropped.
- **They share the pack's one document budget** rather than getting an exemption from it, and
  they are the third claim on it — the cap bounds the archive, not one side of it.
- **The accountant asked for them to stop and they did not.** His mark on one, 2026-11-27:
  *"This is a copy of the original AWS invoice. You don't need to send this copy."* The
  operator kept them on 2026-12-08 — the posting document is worth having even where the tax
  document is already filed. Worth knowing that the copy carries the *same filename* as AWS's
  own, one folder away, so the `Restatement of` line on the page is the only thing keeping
  them apart. That is the thing to change if this is ever revisited.

**A sales invoice is addressed to the buyer, so AWS neither lists it nor hands it over.**
`ListInvoiceSummaries` returns only documents addressed to this account — listing fees as
`ReceiverRole=SELLER`, our own consumption bills as `BUYER` — and **`GetInvoicePDF` enforces the
same restriction**. Knowing an id is not being entitled to the document: every sales invoice
tried, back to 2025-10, answers `AccessDeniedException`. The feed is the only record of a sale we
can hold, and the schedule is built entirely from it.

This page claimed the opposite until 2026-11-09 — *"Verified: 59 of 59 2026 sales invoices
returned a document"* — and the pack fetched them anyway. **That number cannot have measured what
it says.** What it measured is that 59 of 59 sales have an invoice id in the feed, which is true
and is why the feed works as an index. The attempt failed on the very first run, 5 Oct 2026, and
every month after, and stayed invisible because a failed fetch is not an error there: it joins
`missing`, which the card reported under AWS's 1 June 2025 retention cutoff. That sentence
explains a different failure, so the channel announced the bug monthly in words that read like
housekeeping. Before writing "verified" next to a count, check that the count is of the thing
being claimed.

The document our books need was never AWS's copy anyway — it is the invoice we issue *to* AWS,
which `self_invoices()` now puts in the pack.

**Four traps, each one found by getting it wrong first.**

- **A month's rows do not all live in that month's partition.** Partitions are keyed by *insert*
  date and the feed lags 15–32 h, so an invoice issued on the 31st is filed under the next month.
  `_partitions()` reads the following month too and filters on `invoice_date`. Reading one
  partition silently drops the end of every month, which is where month-end pressure is.
- **A sale appears once per stage of the cash cycle.** `INVOICED`, `COLLECTED` and `DISBURSED`
  restate the same money and only the first carries `balance_impacting=1`. Counting the others
  trebles the revenue.
- **The VAT to reclaim is in EUR and the feed says USD.** `TaxCurrencyAmount` holds the filing
  figure — USD 8.64 in the feed is EUR 7.40 on the document. Only the invoicing API has it.
  Note AWS returns a `TaxCurrencyAmount` carrying a *currency and no total* on zero-VAT invoices:
  taking the currency from there and the amount from the billing block labels a USD figure as
  euros, which is the one error in that schedule nobody catches by eye. The pair falls back
  together or not at all.
- **Each AWS Inc. fee is two documents.** `IINEE26-0000` is the VAT invoice; `2800000000` is a
  commercial invoice stating on its face *"This is not a VAT, ST or GST invoice"*. **The feed
  carries the numeric one**, so booking from the feed puts a non-VAT document in a VAT return.
  `_pair_documents()` matches them on issue date plus total, keeps the VAT invoice, and demotes
  the twin to a cross-reference column. A numeric invoice with no twin is kept rather than
  dropped — losing a real charge is worse than listing an odd document.

**The heading states the gross and the net, because the schedule lists the gross.** Each fee
line prints the invoice's `TotalAmount` — the figure on the PDF — while the heading summed
`TotalAmountBeforeTax`. The two differ by exactly the VAT, which is zero on every AWS Inc.
invoice and never zero on an Estonian one, so the September 2026 pack announced `$312.32` over
seven lines summing to `$350.64` and nothing in the card explained the gap. Both figures are now
on the heading: the gross reconciles to the lines and to the documents, the net is what gets
booked as the expense, and the difference is the VAT already broken out in its own column.

**Two ways a month can quietly lose a row, both found in review.**

- **`balance_impacting` cannot guard the buyer-VAT sum.** Those rows are always
  `0` — the money never touches our balance — so the flag that keeps revenue from being counted
  once per stage does nothing here. AWS emits only the `INVOICED` buyer-VAT row today (69 of 71
  across all history; the other two are `FORGIVEN` reversals, which are real movements and stay),
  but it restates the *buying* side of the same tax three times, 29/26/25. Nothing documents that
  asymmetry as a guarantee, so `RESTATED_STAGES` excludes `COLLECTED` and `DISBURSED` by name.
- **`IssuedDate` comes back in `tzlocal()`**, the timezone of whoever runs the code — UTC in
  Lambda, UTC+1/+2 on a European laptop. So the same invoice yields a different day depending on
  where it runs, and a local dry run cannot reproduce production. The month filter compares
  against a window of naive UTC dates, so an invoice stamped 23:16 UTC on the last of a month
  would render as the 1st of the next, fall out of this pack, and miss the next month's window
  too — dropped from both. The closest real stamp clears that by 44 minutes. `issued_date()`
  normalises to UTC.

**`IssuedDate` is a `datetime`, not a string.** Every other timestamp in this repository arrives
as ISO text from a feed CSV or an EventBridge payload; botocore returns a real `datetime` here.
`issued_date()` absorbs both, the same asymmetry `formatting.minute()` exists for. A fixture
written by hand as a string passes while the first live call raises `TypeError`.

**Why the 5th.** The last feed delivery for a month lands on the 1st or 2nd. The 5th leaves three
days of slack against the 32 h worst case and still arrives before anyone closes the month.

**Silence is the default everywhere else here and is the wrong default for this job**, the same
inversion as `src/sweep.py`: a month with no invoices is a fact the accountant needs told, not an
absence to infer. The pack posts either way, and the card carries the amounts so the zip is
optional. The archive attaches last and its failure is swallowed — the figures are already in the
channel, and a retry would repost them.

**The card itemises the fees in two lists, split by invoicing entity**, because that split *is*
the VAT decision and an accountant needs the same two groups the return does. Each line carries
the invoice id in a code span, the date, the amount, the filing-currency VAT where there is any,
and the company the sale was to.

- **The buyer comes from the feed, which the invoicing API knows nothing about.** `fee_context()`
  is that join. It must be keyed on **the id the feed uses**, and for an AWS Inc. fee that is the
  *commercial* number, not the VAT invoice — so a lookup by VAT invoice id alone finds nobody for
  most of a month's fees. Entries carry their twin as a fallback key.
- **An unnamed buyer shows the agreement id, never the account id.** `lookups.customer()` falls
  back to the bare account id so a Slack headline is never empty; in a customer column that reads
  as a company name, and ~47% of buyers have no `company_name` and never will. `customer_of()`
  uses `lookups.company_name()` and degrades to `` `agmt-…` ``. Same rule as the CRM's `name`.
- **Both headings are emitted even when a list is empty.** "No Estonian invoices this month" is
  worth reading; a dropped section leaves the reader wondering whether it was dropped.
- Naming buyers is why this function needs `s3:ListBucket` — `lookups` discovers feed partitions
  by listing them. A failed lookup degrades to the agreement id rather than costing the pack.

**Sales carry no Estonian VAT, and that is a legal fact printed on the invoice.** Every sales PDF
states that under **Article 9a of Regulation 282/2011 and Article 28 of Directive 2006/112/EC**
the supply is invoiced by AWS EMEA SARL *in its own name*, and that any VAT is charged by AWS in
its own name. So buyer VAT is reported per invoice and never summed into a total: it is neither
our income nor our liability. The same wording is why "Perfsys should invoice Amazon" is a real
question for a tax adviser rather than an obvious error — under Article 28 the supply is deemed
to pass through AWS EMEA SARL.

## Invoicing AWS back

AWS never invoices on our behalf *to us*. It deems the sale to the end buyer to be its own
under Article 9a, pays the proceeds net of its listing fee, and bills that fee back
separately. Nothing in that chain produces the document our own books need — an invoice from
Perfsys to AWS for what was supplied. That was written by hand, monthly, from the bank
statement, and the accountant found what the hand method costs: **28 AWS purchase invoices
across seven months with no matching payment**, because the netting was never recorded
anywhere.

**The invoice totals the sale, and what AWS withheld is the settlement block.** A USD 1,155.36
payout is a USD 1,200.00 sale with USD 36.00 of fee and USD 8.64 of VAT on that fee withheld at
source. All three are on the document, but only the sale is in the amount column: the total is
1,200.00, and the block beneath states what AWS retained, names the fee invoice it settles by
netting, and comes down to the 1,155.36 the bank received.

```
🧾 Invoice to AWS — $1,200.00 · <customer>     ← threaded under the payout card
   AWS-20260924-88ca · 24 Sep 2026 · $1,200.00 invoiced; AWS paid $1,155.36
   after retaining $36.00 listing fee + $8.64 AWS VAT on it.
   Settles listing fee invoice EUINEE26-00000 ($44.64) by netting.
```

**The deductions were line items for a fortnight and the accountant sent it back.** His mark on
`AWS-20261002-6035`, 2026-11-27: *"The invoice total should be EUR 1,300.00. The EUR 39.00 AWS
fee is already recorded separately."* He books AWS's fee invoice as a purchase invoice, so a
negative fee line here deducts it twice — once against our revenue and once as his purchase.
Revenue is the gross, the fee is an expense, and the document stating the revenue must not net
them. Matching our total to the bank line, which is why the deductions moved into the column on
2026-11-25, bought legibility at the cost of understating turnover; the settlement block buys
it back for free. **The October 2026 invoices were issued under all three models in a
fortnight** — gross with an Estonian customer, net with a US one, now gross with a US one.

**There is one customer, Amazon Web Services, Inc., and the bank is why.** Three addressees
were tried in a week — AWS's issuer footer copied verbatim, the Eesti filiaal, then the SARL
in Luxembourg. Every marketplace payout reaches the Payoneer statement as `Payment from
Amazon`, in both currencies and for both brokers, with no entity on the line: verified against
the October 2026 statements, seven USD lines and two EUR lines, the same label on all nine,
differing only in funding route (`XX Perfsys OU` or `XX CITIBANK`). Nothing downstream
distinguishes the two entities, so the invoice names the one that is always right about the
counterparty being outside the EU, and the supply is outside the scope of Estonian VAT.

The Luxembourg route with an Article 44 reverse charge is **undeliverable rather than wrong**:
a reverse charge has to name the customer's VAT number, and AWS states its Luxembourg number
on nothing it sends us — `EUINEE26-10005` carries only the branch's `EE102528066`. An
unobtainable number raises no invoices at all. The evidence pointing the other way is real and
unresolved: AWS's fee invoices for the 36 `AWS_EUROPE` payouts are issued by the Estonian
branch and charge 24% Estonian VAT. That is a question for the accountant.

**Currency never decided it either**, and assuming it did is a 40-document error. Over all 128
payouts: 84 USD/`AWS_INC`, 32 USD/`AWS_EUROPE`, 8 EUR/`AWS_INC`, 4 EUR/`AWS_EUROPE` — the two
axes are independent, so neither one can stand in for the other. `broker_id` stays on the
invoice model and still shapes the fee side; what no longer varies by it is the customer. The
invoice is denominated in whatever currency the payout arrived in.

**Whether these invoices carry VAT of ours is a determination, and the first reading of it
was wrong.** This page used to argue it from arithmetic: the accountant's worked example
`1155.36 + 36.00 + 8.64 = 1200.00` shows the total *is* the gross sale, so the 8.64 is AWS's
tax on AWS's fee and nothing of ours is due. That is sound about the **reconciliation** and
silent about the **supply**, which is a different question, and the invoice answered it badly.

On **2026-11-20** the accountant read the document and said so: it names a customer with an
Estonian VAT number and charges 0%, justified by an Article 9a note that explains who supplies
the *end buyer*. Article 9a says nothing about our supply to AWS, so the two halves
contradicted each other. His own reasoning — "you deduct VAT on their invoices, so charge it on
yours" — does not follow, because those are two supplies running in opposite directions and the
fee's input VAT stands on the branch's invoice to us regardless. The half that bites is that we
printed `EE102528066` on our own document and then charged nothing.

**Addressing the Estonian branch was tried for four days and made the contradiction sharper.**
From 2026-11-21 the customer block led with `Amazon Web Services EMEA SARL Eesti filiaal` and
its `EE102528066`, because that is the only registration AWS states anywhere on its own
invoices to us. That is an EE→EE domestic supply declaring 0% with no exemption to cite —
precisely what the accountant had objected to, now in bold at the top of the page.

**The Luxembourg SARL was the next attempt and lasted a day.** An `AWS_EUROPE` invoice
addressed there and reverse charged under Article 44 is the consistent EU position, and it
needs the customer's VAT number on the face of the document — which AWS states nowhere. An
`invoice.customer_eu_vat` setting that nobody can fill raises no EU invoices at all, so the
setting is gone and so is the Luxembourg block. See "one customer" above for what replaced it.

| | Was | Is now |
| :--- | :--- | :--- |
| Customer | the Eesti filiaal, then the SARL in Luxembourg | Amazon Web Services, Inc., for **both** brokers |
| Chosen by | `broker_id` | nothing — it does not vary. `broker_id` still shapes the fee side |
| Note | Article 9a deemed supply, then Article 44 reverse charge | customer established outside the EU, outside the scope of Estonian VAT |
| Customer VAT number | `invoice.customer_eu_vat`, required for EU | not needed, setting removed |
| Invoice total | the payout, for a fortnight | the gross sale, per the accountant on 2026-11-27 |
| What AWS withheld | line items above the total | the settlement block, named as AWS's own charge |
| VAT base at a non-zero rate | the net | the **gross**, which is what is invoiced |

> [!IMPORTANT]
> **Every legal note on these documents is configuration, keyed by
> `invoice.jurisdiction`, and there is no default.** They were module constants
> naming Estonia until 2026-12-30 — correct for this operator and silently wrong
> for anyone else who deployed the repository, which is a thing that can happen
> now that it is public. Three were load-bearing: `sales_invoice.VAT_NOTE`
> ("outside the scope of Estonian VAT", printed under a German VAT number for a
> German seller), and `fee_invoice`'s EU supplier block and note, which named
> AWS's *Estonian* branch and `EE102528066` as the supplier of whatever member
> state's VAT AWS had actually charged — because `month_end.EU_ENTITY_PREFIX`
> matches "Amazon Web Services EMEA" in all of them. On the fee restatement the
> figures stayed right and only the identity was wrong, which is the shape of
> error nobody re-checks, on the one document in the pack that exists to be
> posted to the books as the input-VAT voucher.
>
> Unset jurisdiction raises no sales invoices and renders no fee restatements,
> logging why. That is the same gate `INVOICE_SUPPLIER` has always stood behind
> and the same reasoning: declining is recoverable, a confidently wrong legal
> assertion is not. `EE` is the only regime shipped with notes; anything else
> sets `invoice.vat_note`, `invoice.fee_eu_note`, `invoice.fee_non_eu_note` and
> `invoice.fee_eu_supplier` itself. The flag `month_end` sets is now `eu_vat`
> rather than `estonian_vat`, because it never meant Estonia.
>
> `tests/test_fee_invoice.py::test_a_german_seller_never_sees_the_estonian_establishment`
> drives this through the environment and a module reload rather than by
> patching the lookup table — patching it passes against the bug, since the old
> code read the same dict.

**Both VAT settings still default to off.** A zero rate renders the same figures either way.
The ruling is the accountant's, and `invoice.vat_inclusive` is the one to set with it — charged
on top, a 1,200.00 sale invoices 1,488.00 against 1,155.36 received, and the settlement block
has to declare a balance AWS has no mechanism to pay because the payout is already made.
`test_an_inclusive_rate_keeps_the_settlement_reconciling` and the `_does_not` beside it hold
that distinction.

> [!IMPORTANT]
> **Every month up to and including October 2026 was issued under a superseded model** — and
> October under three of them inside a fortnight: gross total with an Estonian customer, then
> a net total, now a gross total with the US customer. Reissue from the current code. The
> numbers are derived from the payout, so a reissue reproduces the same invoice numbers rather
> than burning new ones.

**Three lines on the document said the wrong thing, and the accountant's red pen is the
measurement.** He marked up two October invoices by hand on 2026-11-21. None of the marks is
about a figure — every figure reconciled — and all three are about what a line *claims*:

| Line | Was | Is now | What it was read as |
| :--- | :--- | :--- | :--- |
| the buyer's invoice id | `AWS invoice: EUMPINXX26-0007` | `AWS reference: … (AWS's invoice to the buyer)` | a document we were withholding — "please send this invoice", monthly, with no answer possible |
| the withheld fee VAT | `Less VAT on the listing fee withheld` | named as AWS's Estonian VAT on AWS's fee, in the settlement block | our own VAT, subtracted and then not charged — which is how he reached "you should charge VAT" |
| the netting line | `Settles listing fee invoice <id> by netting.` | `Listing fee invoice <id>, total 44,64 USD, settled by netting.` | unmatchable: the retained amounts are the fee and its VAT separately, the AWS document states only their sum, so he added 36.00 and 8.64 by hand to find invoice 44.64 |

`GetInvoicePDF` refuses every `EUMPIN*` — it serves only documents addressed to this account,
and that one is addressed to the buyer — so the first line can never be satisfied by sending
the document. Naming it as AWS's is the whole available fix. `tests/test_sales_invoice.py`
holds all three by their rendered text.

One gap is left open deliberately: **an AWS Inc. fee cites the numeric commercial invoice,
not its `IINEE26-*` VAT twin**, because the feed carries the numeric one and the pairing lives
in `invoicing:ListInvoiceSummaries` — `month_end._pair_documents()` already does it for the
pack. Doing it here means an API call per invoice on the delivery path, for a document the
reader can reach from the pack. Not built.

**The payout is the trigger because it is the only independent check.** Both sides of the pair
are known earlier — **28 of 30 sales carry gross, fee and fee VAT at the `INVOICED` stage**,
hours after the sale, with the fee invoice id already on the row. What the payout adds is a
figure not derived from those rows: `gross - fee - fee_vat` must equal the disbursed amount.
Without it there is nothing to verify against, and the other two sales are why that matters —
`EUMPINXX26-0002` reached `INVOICED` with no fee row at all, so invoicing it there would have
claimed the gross with no fee shown and nothing would have caught it. The invoice threads under
the payout card, and like every threaded message here it is broadcast.

**The cost of waiting is not uniform, and the average hides it.** Measured over Jun–Oct 2026,
26 sales with a matched payout:

| | |
| :--- | :--- |
| lag from sale invoice to payout | median **0 days**, max **62** |
| sales paid in a different month from their invoice | **2 of 26**, plus 2 more still unpaid |
| payouts covering more than one customer | **0 of 28** |

Nearly every sale is paid within a day. One is not: a single subscription is disbursed
**~61 days later, every month** — `EUMPINXX26-0003` 9 Jun → 10 Aug, `EUMPINXX26-0004` 9 Jul →
8 Sep — because AWS disburses only after collecting from the buyer, and that buyer is on long
terms. So for that customer the invoice lands two months after the sale, every time, and the
figure to watch is the maximum rather than the median.

`month_end.unbilled_sales()` therefore lists every sale invoiced in the month whose payout was
not, rather than leaving a recurring two-month drift invisible. It fires on exactly those rows:
one straddling sale in August, one in September, the same buyer both times.

- **The number is derived from the payout alone (`AWS-20260924-88ca`), never from a counter.**
  A counter would have to be the only allocator of invoice numbers and it is not — invoices to
  Amazon are also raised by hand for revenue that never came through the marketplace, and
  three of one August's nine were exactly that. A derived number cannot collide with a
  sequence it does not take part in, and it is idempotent: a replayed delivery regenerates
  the same number instead of burning the next one.
- **The date alone is not enough, and no ordering rescues it.** Two payouts land on one date
  often enough to matter — twice in five months — and the 2026-07-13 pair carries the *same*
  `action_date` down to the second, so neither a finer timestamp nor a tie-break by position
  separates them. A positional `-2` suffix is actively wrong: it is a function of the
  snapshot, so a payout announced alone takes the bare number and a same-date payout arriving
  in a later delivery can be ranked ahead of it and given that number a second time — and the
  two 2026-07-13 payouts were inserted 13 h apart, which is how a pair lands in two
  deliveries. The discriminator has to be intrinsic, so the first four characters of
  `billing_event_id` go on every number.
- **The delivery snapshot is deduplicated before it is read.** It arrives raw from
  `read_delivered_rows()` while `new_rows` is already collapsed, and the feed is bi-temporal:
  a payout re-stated once AWS fills in its `bank_trace_id` is another version of the same
  `billing_event_id`. Ungrouped, that payout is invoiced twice.
  `feeds.latest_per_entity()` is the same collapse every other reader of this feed applies.
- **`bank_trace_id` cannot be part of that number.** AWS fills it in when the transfer
  settles, *after* the row is written: the two most recent payouts in the feed carry an empty
  one — the "112 of 112" above was measured over settled history only.
  `disbursement_reference_number` is present from 2025-09 onward and goes on the invoice face.
- **An invoice is only raised when the payout's own lines rebuild the payout.** `gross - fee -
  fee_vat` must equal the disbursed amount within a cent. It has for every payout in the
  feed's history, but an invoice built from a decomposition that does not add up would be
  wrong in the one direction nobody re-checks. Declining is the safe failure — the payout card
  is still in the channel. A disbursement with no seller revenue (a refund, a balance
  adjustment) is real and is not a sale, so it raises nothing either.
- **`broker_id` picks the customer and the VAT note**, the same split that decides everything
  else here: `AWS_EUROPE` is addressed to AWS EMEA SARL with the Article 9a deemed-supply
  note, `AWS_INC` to Amazon Web Services, Inc. as outside the scope of Estonian VAT. Both are
  live in the same month.
- **It runs last in the handler and every failure is swallowed**, like the VAT attachments and
  for the same reason: this executes *after* the watermark is saved, so an escaping exception
  would replay a delivery Slack already accepted and re-post the invoices that succeeded.
- An unnamed buyer shows the agreement id, never the bare account id — same rule as the CRM's
  `name` and the month-end pack's customer column.

**`pdf.py` is a PDF writer rather than a dependency**, because the alternatives cost more than
the feature. `reportlab` is ~10 MB with Pillow and `fpdf2` pulls `fonttools`, against a
consumer package already carrying 16 MB of pinned boto3 for the `invoicing` model. An invoice
is text, a few rules and no images. The base-14 fonts are what make it short: Helvetica and
Helvetica-Bold are built into every reader, so nothing is embedded or subset, and
`WinAnsiEncoding` covers `õ`, `ü` and `€` — the whole character set an Estonian invoice needs.
Two traps it hides: the cross-reference table stores **byte offsets**, so the body must be
serialised before the table naming it can be written; and PDF positions text from the bottom
left with y increasing upwards, so `Page` takes top-down millimetres and flips once.

`invoice.signatory` names who signs, and is configuration for the same reason the
supplier block is: a person's name is the operator's. It sat in `render()` as a
literal while the entity three lines above it was already read from SSM, so an
unset value now prints the signature rule alone — **push the configuration before
deploying this**, or the invoices go out unsigned.

`invoice.bank_details` is empty by default and lives in configuration, because an
account number does not belong in git — and these invoices record a transfer AWS has already
made, so payment instructions are a courtesy rather than an instruction.

## Configuration and secrets

**Nothing operator-specific lives in the repository or in a template default.** The
repository is meant to be public (Apache-2.0); the Slack token once sat in a template default and in
git history, which is the failure this layout exists to make impossible.

| What | Where | Read when |
| :--- | :--- | :--- |
| Slack / HubSpot tokens | Secrets Manager `<prefix>/slack-token`, `<prefix>/hubspot-token` | Lambda cold start |
| Channel, mentions, HubSpot link, invoice issuer | SSM `/<prefix>/config`, one JSON document | Lambda cold start |
| Feed KMS key ARN, SNS topic ARN | SSM `/<prefix>/data-feeds/*` | CloudFormation deploy |

- **One JSON document, not a parameter per key.** SSM rejects empty values, and half the
  settings are legitimately empty. A document carries empties and lists and costs one call.
- **The environment wins over SSM.** That keeps the suite offline (`conftest.py` sets the
  variables, `CONFIG_PARAMETER` stays unset) and lets one value be overridden from the
  console. A setting's environment name is its document key upper-cased:
  `slack_channel` ↔ `SLACK_CHANNEL`.
- **Tokens are fetched, never resolved into the environment.** A `{{resolve:secretsmanager}}`
  reference would show the token in the Lambda console. A missing secret reads as empty,
  which for HubSpot means "off".
- **An unreadable configuration document raises at import.** Posting to a guessed channel is
  worse than a failed invocation that retries. The deploy smoke test therefore doubles as a
  configuration check.
- **An empty `SLACK_TOKEN` or `SLACK_CHANNEL` raises at import too**, through `settings.require()`.
  `get()` and `secret()` return `""` by design, because an absent setting has to be able to mean
  "off" — that is exactly what an absent HubSpot token means. For Slack it cannot: an empty token
  builds a `WebClient` that fails at the first *real* notification instead, and an empty channel
  posts nowhere, so the stack looks deployed and the channel is silently dead. Moving the tokens
  out of `os.environ[...]` lost that `KeyError` for free; `require()` is it put back deliberately.
- **Every other failure to read a secret degrades to empty**, including a throttle or a KMS denial.
  `secret()` runs at module import in three modules, so a raise there costs the notification —
  which is the product — for a reason that does not even mean the configuration is wrong.
- **The account id is never configured.** Every ARN is built from `${AWS::AccountId}`.
- **Values that must exist at deploy time are `AWS::SSM::Parameter::Value<String>`
  template parameters.** CloudFormation resolves them with the *deployer's* credentials,
  which is why the deploy role carries `ssm:GetParameters` on `/<prefix>/*`.
  They are named `…ArnParameter`, not the old `DataFeedsKmsKeyArn`: an existing stack reuses
  a parameter's stored value and ignores the default, so keeping the name would have fed the
  old ARN to CloudFormation as an SSM parameter name and failed every deploy.
- `config.toml` is gitignored and SSM is the source of truth; `configure.py pull` rebuilds
  the file. An empty `invoice.supplier` raises no sales invoices — a document with no issuer
  is not an invoice.

## Deploying

**GitHub Actions owns production.** All four stacks deploy from `.github/workflows/deploy.yml` on
a merge to `main`; the manual commands below are break-glass, for when Actions is down or a
deploy has to be bisected. Deploying by hand is what let `main` drift from production before —
the `#aws-marketplace` channel move ran live for 5 days before it was committed and sat unmerged
for two months.

| Workflow | Trigger | What it does |
| :--- | :--- | :--- |
| `ci.yml` | every PR, every push to `main` | pytest, `cfn-lint` on all four templates, `sam build` both Lambda stacks, package checks. **No AWS credentials at all** |
| `deploy.yml` | merge to `main`, or `workflow_dispatch` | `lambdas` + `catalog` jobs in the `production` environment; `infra` in `production-infra`, and only on an explicit dispatch |

> [!IMPORTANT]
> **Three things gate a deploy, and the first one only became possible when this repository
> went public on 2026-12-15.**
>
> 1. **Required reviewers on both environments.** GitHub restricts that protection rule to
>    public repositories and Enterprise — while this repository was private on the `team`
>    plan, a `PUT` to the environments API returned `422 Please ensure the billing plan
>    supports the required reviewers protection rule`. Publishing lifted it, so a deploy now
>    waits for a human to approve the run. `prevent_self_review` is deliberately **off**: the
>    operator is the only reviewer, and turning it on would make every deploy unapprovable.
> 2. **`main` is a protected branch**, with `enforce_admins` on — so there is no direct push
>    to `main` at all, by anyone, and every change arrives through a pull request whose `test`
>    and `build` checks passed against an up-to-date branch. Linear history, no force pushes,
>    no branch deletion, conversations must be resolved.
> 3. **A deployment branch policy naming `main`** on each environment, so no other branch can
>    assume the deploy role through them.
>
> **Required approving reviews is deliberately `0`.** GitHub does not let you approve your own
> pull request, so raising it to 1 would block every merge while the operator works alone —
> it would not add a reviewer, it would remove the ability to ship. The environment approval
> in (1) is the gate that actually works for one person: it is self-approvable, and it pauses
> the deploy rather than the merge. Raise this to 1 the day a second maintainer appears.

Two things make this safe to run unattended:

- **The package check is a hard gate, not a printed warning.** `sam deploy` ships an unbuilt
  package happily (below), so the workflow `test -d`s `slack_sdk` and `botocore/data/invoicing`
  in both build outputs and fails the job rather than logging.
- **The infra stack is gated on its own change set.** It owns the bucket holding 10+ years of
  feed history, so the job creates a change set, refuses to execute if any resource shows
  `Replacement: True`/`Conditional` or `Action: Remove`, and only then executes. A check, not a
  human reading a diff at the end of a long day.

The catalog job runs `fix_table_schemas.py --apply` immediately after the stack deploy. That is
the only place a crawler change cannot silently revert the schema repair, and the script is
idempotent so running it every time costs nothing.

Both Lambda jobs **build in the same job that deploys**, rather than downloading CI's artifacts.
The one deploy accident this repo has had was shipping the wrong artifact; building beside the
deploy removes the question entirely. CI builds too — it is checking that a build is possible,
not producing what goes out.

CI builds **without** `--use-container`: every dependency is pure Python and the runner already
has 3.13. That is not true locally (see below).

Setup, once, by hand (the full operator guide is `docs/setup.md`):

0. Create the Secrets Manager tokens and run `scripts/configure.py push` — see
   "Configuration and secrets". A deploy cannot resolve its template parameters without them.
1. `aws cloudformation deploy --stack-name perfsys-aws-seller-marketplace-github-deploy-role
   --template-file .github/deploy-role.yaml --capabilities CAPABILITY_NAMED_IAM --profile perfsys
   --region us-east-1`
2. Set the repository variable `AWS_DEPLOY_ROLE_ARN` to that stack's `RoleArn` output.
3. Create GitHub Environments `production` and `production-infra`, each with a deployment
   branch policy naming `main` and nothing else, and each with the operator as a **required
   reviewer** — available because the repository is public; see the note above.
4. Protect `main`: required status checks `test` and `build`, strict, `enforce_admins` on,
   linear history, no force pushes, no deletions. Leave required approving reviews at `0`
   while there is one maintainer.

**Two things `samconfig.toml` and the AWS CLI do that break a CI run**, both of which cost a
failed deploy to find:

- `sam deploy` reads `samconfig.toml` **even when every value is passed on the command line**,
  picks up `profile = "perfsys"`, and fails with `The config profile (perfsys) could not be
  found` against an assumed role. The workflow writes an empty config file and passes
  `--config-file`, rather than deleting the one the break-glass path needs.
- Setting `AWS_PROFILE: ""` to mean "no profile" does not work: the AWS CLI reads the variable
  itself and looks for a profile literally named `""`. `fix_table_schemas.py` detects
  `AWS_ACCESS_KEY_ID` instead.

**The deploy role is new, deliberately.** The account's existing `GitHubActionsOIDCRole` trusts
`repo:tibica-io/*` on *any* ref and carries `AmazonS3FullAccess` + `AWSLambda_FullAccess` — any
branch of any repository in the org could deploy this account. Other repositories depend on it,
so it must not be narrowed in place either. Note that a job declaring `environment:` gets an
environment-scoped OIDC subject rather than a ref-scoped one, so the trust policy has to list
both forms; only the ref condition stops a pull request branch assuming the role.

### Break-glass: deploying by hand

`sam build` needs a container: there is no local Python 3.13, and Docker runs under Colima, so
SAM cannot find the socket on its own.

```bash
export DOCKER_HOST=unix:///Users/eorlovsky/.colima/default/docker.sock

# events stack (stack name, region and profile come from samconfig.toml)
sam build --use-container && sam deploy --no-confirm-changeset --profile perfsys

# data feeds consumer (no samconfig; pass everything). Pass -t and --build-dir
# explicitly: `cd data-feeds/consumer && sam build` has been observed writing
# into the repo-root .aws-sam/build/ instead, which replaces the events stack's
# artifact with DataFeedDeliveryHandler. The next events deploy then ships the
# wrong function, and the package check below is what catches it.
sam build --use-container \
  -t data-feeds/consumer/template.yaml \
  --build-dir data-feeds/consumer/.aws-sam/build
sam deploy \
  --template-file data-feeds/consumer/.aws-sam/build/template.yaml \
  --stack-name perfsys-aws-seller-marketplace-data-feeds-consumer \
  --resolve-s3 --capabilities CAPABILITY_IAM --no-confirm-changeset \
  --profile perfsys --region us-east-1
```

**Check the package before deploying.** `sam deploy` will happily ship an unbuilt package: if
`.aws-sam/build` is missing or stale it falls back to zipping `CodeUri` straight from source,
with no dependencies, and still prints `Successfully created/updated stack`. That shipped a
`slack_sdk`-less events Lambda on 2026-08-11 after a `sam build` failed because Colima was
stopped. Never chain `sam build | tail && sam deploy` — the pipe hides the build's exit status.

```bash
# events stack
ls .aws-sam/build/MarketplaceLambda/ | grep -q slack_sdk || echo "STOP: unbuilt package"

# consumer: slack_sdk plus the pinned boto3 carrying the `invoicing` model
D=data-feeds/consumer/.aws-sam/build/DataFeedDeliveryHandler
ls $D | grep -q slack_sdk || echo "STOP: unbuilt package"
ls $D/botocore/data/invoicing/ >/dev/null 2>&1 || echo "STOP: no invoicing model, VAT PDFs will not attach"
```

`samconfig.toml` sets `confirm_changeset = true`, which blocks on stdin — pass
`--no-confirm-changeset` for a non-interactive run. Infra and catalog stacks deploy with plain
`aws cloudformation` (see `data-feeds/README.md`); always change-set the infra stack, since it
owns retained resources.

## Testing

`pytest` — 650 tests, offline, about ten seconds. `pip install -r requirements-dev.txt` first; the
system `python3` is 3.9 without boto3, so use a venv on 3.13 to match the runtime.

### Verifying a live deployment

`scripts/smoke_test.py` is the operator-facing counterpart: 15 read-only checks against a real
account, one line each, non-zero exit on any failure, `--post` to add a single Slack card. It runs
in `deploy.yml` after both Lambda stacks deploy. **It targets the failures that are silent** — a
HubSpot property missing from the portal (the PATCH fails and the CRM goes stale), an empty
`invoice.supplier` (no invoice is raised and the log says so to nobody), a channel the app was
removed from. The loud failures already stop a deploy.

Three rules it exists to hold, each one learned by the script getting it wrong on its first run:

- **A denial to the caller is `SKIP`, never `FAIL`.** In the workflow the script holds the deploy
  role, which deliberately cannot read the Slack token or call `invoicing` — CI reaching a token
  is what this configuration layout prevents. Failing there would fail every deploy over a
  permission that is correct. A missing or empty value is still `FAIL`: that is about the
  deployment, not about who is asking. The summary states that a skipped check proved nothing.
- **Ten of the fifteen skipped on the first CI run, which is the measurement that matters.** Four
  of those were the role checks — the ones this script exists for, skipped in exactly the
  situation they were built for, because the deploy role could not call
  `iam:SimulatePrincipalPolicy`. It can now, along with `secretsmanager:DescribeSecret`, which
  the simulation needs only because a secret ARN carries a random suffix and has to be looked up.
  Both are metadata: a simulation returns a decision and `DescribeSecret` never returns
  `SecretString`, so the token stays out of CI. The token and `invoicing` skips are correct and
  stay. **Count the skips after changing this script** — a gate that verifies four things and
  prints green is worth less than it looks.
- **`secret_exists()` answers a question the message used to ask.** A denied read printed "the
  caller may not read it; exists?" where an answer belongs; it now describes the secret and says.
  A *required* secret that is absent is `FAIL` even for a caller that may not read it, because
  `settings.require()` raises at import and the first symptom otherwise is a notification that
  never arrives.
- **`SimulatePrincipalPolicy` must name the resource each policy is written against.** Simulating
  against `*` reported all four execution roles as broken, which is a false alarm in the shape of
  a real one. One action, one ARN, per call; secret ARNs are looked up because of their random
  suffix.
- **Imported modules build their own boto3 clients from the default session**, so `--profile` has
  to reach them through `AWS_PROFILE`, and `DATA_FEEDS_BUCKET` likewise. Without that the invoice
  render check reads a different account and reports `ParameterNotFound` on a parameter that
  plainly exists.

It prints no secret value and no customer name: it is the first script an outsider runs, against
live data, and its output goes to terminals and CI logs.

Two structural facts about the suite:

- **`tests/conftest.py` loads both handlers by path under distinct aliases.** `src/handler.py`
  and `data-feeds/consumer/src/handler.py` are *both* named `handler`, so a plain
  `import handler` resolves to whichever directory sits earlier on `sys.path` — silently, and
  it was the consumer's. Import `events_handler` / `consumer_handler` instead.
- **Every fixture is invented.** Accounts are `0000000000NN`, companies are placeholders. Real
  company names, domains and AWS account ids do not go into the repository. The shapes that
  matter are kept: hashed account ids, base64-ish address ids, the `9999` perpetual end date.

The fixtures encode the bugs, not just the happy path — the tie in `_is_first_identification`
(six backfill rows sharing one `insert_date` all passed as "the first"), an account whose
revisions point at different addresses, an address with no `company_name`, and the
`at_most_one_identification_per_account` invariant the whole filter exists to hold.

### Against real data, without deploying

The renderers are pure enough to exercise locally: stub `handler.post` and `watermark.save`,
monkeypatch `watermark.get` to return a chosen mark, and let S3 reads hit the real bucket with
`AWS_PROFILE=perfsys`. That covers card rendering, name resolution, watermark diffing and the
silent paths against real data. Validate the resulting payloads against Slack's Block Kit
limits (block count, text types, lengths, balanced code spans) before shipping.

The events handler can be swept the same way, and should be: replay every event in
`/aws/events/…-events` through `FORMATTERS` and assert no exception and no Block Kit violation.
143 events cost seconds and caught a real regression — an `event_product()` that preferred
`product.id` over `product.code` looked right on an agreement event and silently dropped the
resolved title on every License event, which carries both.

> [!WARNING]
> **A local replay renders today's names onto yesterday's event.** Lookups read the *current*
> feeds, so replaying an old event shows names and domains that did not exist when it fired —
> AddressFeed lands ~17 h after the agreement event. A card rendered locally for a brand-new
> customer will therefore show a `Domain:` line that the real card did not have. To judge what a
> card actually looked like, compare `event.time` against the first AddressFeed slot (≈05:56 UTC)
> after the address row's `insert_date`; do not read a static account census as coverage.

To verify in production without waiting for a delivery: seed a deliberately old watermark, then
`aws lambda invoke` the handler with an SNS-shaped payload naming a real partition key. The
handler stores the true max afterwards, so the table lands in the state the next real delivery
expects. Note this posts to the live channel.

## Known gaps, deliberately not done

- **No digest.** Feeds with nothing new are silent rather than rolled into a daily summary, so
  a completely quiet channel is indistinguishable from a broken pipeline without checking logs.
- **Related events are grouped but not collapsed.** A burst now threads under the card that
  opened its agreement — see "One agreement, one thread" — so a renewal triple is one item
  rather than three, but it is still three messages, and `reply_broadcast` means all three
  reach the channel. Collapsing them into a single edited card would need the whole burst in
  one invocation, which EventBridge does not offer. The cross-pipeline duplicate is fixed for
  the lifecycle feeds — see "Linking the two pipelines" — and cannot be fixed for the money
  feeds, which have no antecedent event to thread under.
- **No per-resource portal deep links.** The Management Portal now redirects to the unified
  Partner Central console and no per-offer/agreement URL pattern is documented, so messages
  carry full pasteable ids plus one link to `PORTAL_URL`. If a real deep-link pattern is
  confirmed, it is a one-constant change in `formatting.py` / `src/handler.py`.
- **A buyer's tax is labelled from `broker_id`, not from the feed that knows.** `TaxItemFeed_V1`
  carries the real `tax_type_code`, and the consumer does not read it. The card used to call
  every `AWS_TAX_SHARE`/`SELLING` row "buyer VAT", which produced `-$85.80 buyer VAT` for what is
  8.25% Texas sales and use tax — 6.25% state, 1% Austin, 1% transit authority, on a taxable base
  of 1,040.00 rather than the 1,300.00 sale beside it. `cards._billing_label()` now says "buyer
  VAT" only for `AWS_EUROPE` and "buyer tax" otherwise, which is right for every row observed but
  is still an inference from the invoicing entity. The amount is shown unsigned because AWS signs
  the two populations oppositely — EU VAT positive, US tax negative, on otherwise identical rows.
- **Nothing checks that a VAT period was actually filed.** The month-end pack puts the figures
  and the documents in the channel on the 5th; whether anyone acted on them is invisible here.
- **The month-end pack covers marketplace invoices only.** `ReceiverRole=SELLER` excludes
  Perfsys's own AWS consumption bills, which also carry deductible Estonian VAT and arrive in
  the same API. Widening it is a one-line filter change and a wider conversation about scope. Measured
  for September 2026: `EUINEE26-00003`, the August consumption bill, carries **€20.28** of
  deductible Estonian VAT that the pack never shows. It is `ReceiverRole: BUYER` with
  `BillingEntity: AWS`, where a listing fee is `SELLER` / `AWS_MARKETPLACE` — so the two are
  cleanly separable whenever the scope question is settled.

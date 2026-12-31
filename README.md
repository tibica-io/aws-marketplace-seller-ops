# aws-marketplace-seller-ops

Operations for an AWS Marketplace seller, in two SAM stacks and one Slack channel.

- **Notifications.** EventBridge events within seconds, Seller Data Feeds the next morning, each feed rendered as the card it deserves rather than as raw rows — sales, payouts, tax, offers and customer identification.
- **Accounting.** A month-end pack on the 5th with both sides of the ledger, the VAT to reclaim in the currency it is filed in, and every invoice PDF attached.
- **Invoicing AWS back.** AWS pays a seller net of its listing fee and issues no invoice to them for the sale. This raises that document per payout, at the gross, with the fee reconciled to what reached the bank.
- **CRM.** The buyer's HubSpot company record, kept current from both pipelines.

## What it looks like

A first-time buyer's purchase reaches the channel in seconds, naming nobody —
the EventBridge payload carries no name and no domain, and the address that
would name them lands about seventeen hours later. So the identification
arrives the next morning as a reply to the card it answers:

```
🎉 New subscription                     13:09   ← EventBridge, seconds after the sale
   Customer: 012345678901
   Product:  Example Product

   └─ 🪪 Customer identified            06:04   ← Data Feeds, +16 h 55 m
         `012345678901` · example.com · Springfield, IL, US
         🆕 Created in HubSpot
```

And a bank payout, which arrives as a row carrying no customer at all, is
rendered with the lines that make it up and the invoice this repository raises
for it:

```
💰 Disbursement — $1,155.36
   Reference: `DAS0000000000000` · Trace: `6000000K0000`
   Example Ltd · Example Product · $1,200.00 sale, less $36.00 fee and $8.64 VAT

   └─ 🧾 Invoice to AWS — $1,200.00 · Example Ltd
         AWS-20260924-88ca · 24 Sep 2026 · $1,200.00 invoiced; AWS paid $1,155.36
         after retaining $36.00 listing fee + $8.64 AWS VAT on it.
```

## Is this for you

It fits if you **sell on AWS Marketplace**, run Slack, and want the money side
legible without opening Partner Central. The notification half is useful to any
seller.

The **accounting and invoicing** half assumes a VAT-registered seller, and
ships legal wording for one jurisdiction (`EE`). Anywhere else you supply your
own notes from your accountant — and until you do, it raises no invoices at
all rather than guessing. That is deliberate: a declined invoice is
recoverable, a confidently wrong one on a filed document is not.

It is **production software for a single operator**, running live against a
real seller account. There is one maintainer, no support commitment and no API
stability promise — the modules are shaped by one account's needs and will
change when those change. Issues and pull requests are welcome.

Apache-2.0. Nothing operator-specific lives in this repository — see [Configuration](#configuration) and [`docs/setup.md`](docs/setup.md).

For Marketplace **Seller Data Feeds** (the daily CSV ingestion + Glue/Athena catalog), see [`data-feeds/`](data-feeds/README.md).

## Architecture

- **EventBridge rules** — two rules covering the business-event sources and write-only CloudTrail events (`readOnly=false`). Read-only CloudTrail traffic is dropped at the rule level.
- **Lambda** — `src/handler.py`. Formats each event by `detail-type` into a Block Kit message with an emoji headline (full JSON stays in the CloudWatch log group). Headlines are chosen from the business outcome, so a renewal reads as `🔄 Subscription renewed` rather than as an agreement ending. `❌ Change set FAILED` prefixes the message with `slack.alert_mention`; nothing else mentions the channel — `⚠️ License deprovisioned` used to, until it paged twice in one evening for a routine subscribe/cancel cycle.
- **CloudWatch Logs** — `/aws/events/${ProjectPrefix}-events` archives every matched event for debugging (30-day retention).

## Setup

Read **[docs/setup.md](docs/setup.md)**. In short:

1. Store the Slack bot token in Secrets Manager as `<prefix>/slack-token`. The
   HubSpot token is optional, as `<prefix>/hubspot-token`.
2. Copy `config.example.toml` to `config.toml`, fill it in, and run
   `python scripts/configure.py push`. That writes it to SSM Parameter Store.
3. Deploy: merge to `main` for GitHub Actions, or `sam build && sam deploy`.
4. Check it: `python scripts/smoke_test.py --profile <profile>`. Read-only, and
   it reports what it could not verify rather than calling it a pass.

No channel id, account id, token or legal entity is held in this repository or
in a template default. The Lambdas read their configuration at cold start
through `shared/python/settings.py`. An environment variable with the same name
overrides any single value, which keeps the tests offline.

## Configuration

| Setting | `config.toml` | Environment override |
| :--- | :--- | :--- |
| Slack channel id | `slack.channel` | `SLACK_CHANNEL` |
| Bot name / emoji | `slack.username`, `slack.icon_emoji` | `SLACK_USERNAME`, `SLACK_ICON_EMOJI` |
| Mention on genuine faults | `slack.alert_mention` | `SLACK_ALERT_MENTION` |
| Mention on VAT invoices | `slack.vat_mention` | `SLACK_VAT_MENTION` |
| HubSpot record link | `hubspot.company_url_prefix` | `HUBSPOT_COMPANY_URL_PREFIX` |
| Domains never made a company | `hubspot.skip_domains` | `HUBSPOT_SKIP_DOMAINS` |
| **VAT jurisdiction** — picks every legal note; unset raises no invoices | `invoice.jurisdiction` | `INVOICE_JURISDICTION` |
| Legal notes, for a jurisdiction not shipped | `invoice.vat_note`, `invoice.fee_eu_note`, `invoice.fee_non_eu_note` | `INVOICE_VAT_NOTE`, `INVOICE_FEE_EU_NOTE`, `INVOICE_FEE_NON_EU_NOTE` |
| AWS's EU establishment that bills you | `invoice.fee_eu_supplier` | `INVOICE_FEE_EU_SUPPLIER` (pipe-separated) |
| Invoice issuer / bank block | `invoice.supplier`, `invoice.bank_details` | `INVOICE_SUPPLIER`, `INVOICE_BANK_DETAILS` (pipe-separated) |
| Who signs the invoice | `invoice.signatory` | `INVOICE_SIGNATORY` |
| What you supplied, as the invoice line | `invoice.description` | `INVOICE_DESCRIPTION` |
| Invoice number prefix | `invoice.number_prefix` | `INVOICE_NUMBER_PREFIX` |
| Invoice VAT rate, and whether it is inside the payout | `invoice.vat_rate`, `invoice.vat_inclusive` | `INVOICE_VAT_RATE`, `INVOICE_VAT_INCLUSIVE` |
| Name for the reclaimable tax in month-end headings | `invoice.vat_label` | `INVOICE_VAT_LABEL` |
| Slack / HubSpot token | Secrets Manager | `SLACK_TOKEN`, `HUBSPOT_TOKEN` |

> [!IMPORTANT]
> **The invoicing half of this repository assumes a VAT-registered seller and
> ships legal notes for one jurisdiction, `EE`.** Set `invoice.jurisdiction` to
> `EE` and you get those; set it to anything else and you must write the notes
> yourself, from your own accountant's wording. Leave it unset and no invoices
> are raised at all — deliberately, because a declined invoice is recoverable
> and a confidently wrong legal assertion on a document an accountant files is
> not. The Slack notification half has no jurisdiction and needs none of this.

## Tests

```bash
python3.13 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Offline, under a second. See `CLAUDE.md` for the design notes behind every
decision here.

## History

This repository opens at a single commit. It ran privately against a live AWS
Marketplace account for a year first, and that history is not published because
it carries customer names, invoice numbers and account ids that were never ours
to release.

The figures quoted throughout `CLAUDE.md` — feed lag, payout decomposition,
change set durations, how often a buyer resolves to a name — come from that
period, measured against the real account rather than estimated. Where a number
is stated, it was counted; where something is an inference, it says so.

## License

[Apache License 2.0](LICENSE).

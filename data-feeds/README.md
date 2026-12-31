# AWS Marketplace Data Feeds

Three independent CloudFormation stacks that together ingest, observe, and query AWS Marketplace **Seller Data Feeds**.

The Marketplace subscription itself is wired through the AWS Marketplace Management Portal (one-time, not in code) — these stacks own the AWS-side resources that AWS writes into.

## Layout

| Folder | Stack name | Purpose |
| :--- | :--- | :--- |
| `infra/` | `perfsys-aws-seller-marketplace-commerce-analytics-customer-data` | S3 bucket + KMS key + SNS topic that AWS Marketplace delivers feeds and notifications into. **Adopted in place** — was originally created from AWS's published `DataFeedsResources.yaml`; this template adds `DeletionPolicy: Retain` and `aws:SourceArn` confused-deputy conditions, plus a KMS grant for Athena. |
| `consumer/` | `perfsys-aws-seller-marketplace-data-feeds-consumer` | Lambda subscribed to the SNS topic, plus the DynamoDB watermark table. Posts a delivery to `#aws-marketplace` only when the feed holds new records, resolving ids to customer/offer/product names first. Failures page the channel. Bot identity **AWS Marketplace** (`:tibica_aws:`). |
| `catalog/` | `perfsys-aws-seller-marketplace-data-feeds-catalog` | Glue database + quoted-CSV classifier + crawler + Athena workgroup over the bucket. The crawler runs daily at 07:00 UTC and produces one external table per feed; `catalog/fix_table_schemas.py` then forces them all-string and quote-aware. |
| `reports/` | *(no stack)* | Offline reports run by hand against the bucket. Not deployed, not on a schedule. |

## Bucket name (historical)

The bucket is `perfsys-aws-seller-marketplace-commerce-analytics-customer-data`. The "commerce-analytics-customer-data" suffix is misleading — these are **Data Feeds** (service principal `reports.marketplace.amazonaws.com`), not the older Marketplace Commerce Analytics product. The name is preserved because renaming requires re-subscribing through the Marketplace portal and re-backfilling all historical data.

## Deploy order

Stacks must be deployed in this order — `catalog/` depends on the KMS grant added in `infra/`.

### 1. `infra/` — create, or adopt + harden

Two different situations, and this section used to document only the second. If you are
deploying this repository for the first time, into your own account, **you are in the first
one** and nothing below the change-set block will work: a change set cannot create a stack
that does not exist, and `UsePreviousValue=true` has no previous value to read.

#### First time: create the stack

Pick the bucket name before anything else. It is yours and it is permanent — renaming it later
means re-subscribing through the Marketplace portal and re-backfilling every year of history.
The rest of this repository derives it from your project prefix, so use that shape unless you
have a reason not to:

```bash
PREFIX=your-prefix                 # the same value as PROJECT_PREFIX in deploy.yml
BUCKET=$PREFIX-commerce-analytics-customer-data

aws cloudformation deploy \
  --stack-name "$BUCKET" \
  --template-file infra/template.yaml \
  --parameter-overrides \
    "S3BucketName=$BUCKET" \
    "SnsTopicName=$PREFIX-data-feeds" \
  --capabilities CAPABILITY_IAM \
  --profile <your-profile> --region us-east-1
```

Then read the KMS key ARN and SNS topic ARN back out and put them in `config.toml` as
`data_feeds.kms_key_arn` and `data_feeds.topic_arn` — `scripts/configure.py push` refuses to
run without both, and CloudFormation resolves them at deploy time:

```bash
aws cloudformation describe-stacks --stack-name "$BUCKET" \
  --query 'Stacks[0].Outputs' --profile <your-profile> --region us-east-1
```

**Then subscribe, in the AWS Marketplace Management Portal.** Seller account → **Settings** →
**Data feeds**, and point the subscription at the bucket and topic this stack just made. That
step is a console click-path with no API, which is why it is not in code. Nothing arrives until
it is done, and the first delivery lands the following night — feeds are written between roughly
`00:18` and `02:10 UTC`, with `AddressFeed_V1` on its own schedule near `05:56 UTC`.

**Expect a silent first day.** First sighting of a feed seeds the watermark and posts nothing,
deliberately: on day one every row in a cumulative snapshot is pre-existing state. A quiet
channel for the first ~24 hours is the system working.

#### Afterwards: adopt + harden

Once the stack exists, every later change goes through a change set, because the bucket holds
the whole history. To re-pull the actual deployed template before any change:

```bash
aws cloudformation get-template \
  --stack-name perfsys-aws-seller-marketplace-commerce-analytics-customer-data \
  --template-stage Original \
  --profile perfsys --region us-east-1 \
  --query TemplateBody --output text > /tmp/deployed.yaml
diff /tmp/deployed.yaml infra/template.yaml
```

Apply changes via change-set (NEVER skip the change-set — replacement of the bucket would lose historical data and break the Marketplace subscription):

```bash
aws cloudformation create-change-set \
  --stack-name perfsys-aws-seller-marketplace-commerce-analytics-customer-data \
  --change-set-name $(date +%Y%m%d-%H%M%S) \
  --template-body file://infra/template.yaml \
  --parameters ParameterKey=S3BucketName,UsePreviousValue=true ParameterKey=SnsTopicName,UsePreviousValue=true \
  --capabilities CAPABILITY_IAM \
  --profile perfsys --region us-east-1
# inspect — every Replacement must be False — then execute-change-set
```

### 2. `consumer/` — Slack notifier

```bash
cd consumer
sam build
sam deploy \
  --stack-name perfsys-aws-seller-marketplace-data-feeds-consumer \
  --resolve-s3 --capabilities CAPABILITY_IAM \
  --no-confirm-changeset \
  --profile perfsys --region us-east-1
```

The Slack token, channel and every other operator setting come from Secrets Manager and SSM, shared with the events Lambda. See [`docs/setup.md`](../docs/setup.md).

### 3. `catalog/` — Glue + Athena

```bash
aws cloudformation deploy \
  --stack-name perfsys-aws-seller-marketplace-data-feeds-catalog \
  --template-file catalog/template.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --profile perfsys --region us-east-1
# bootstrap the table list (crawler also runs daily at 07:00 UTC)
aws glue start-crawler --name perfsys-aws-seller-marketplace-data-feeds-crawler \
  --profile perfsys --region us-east-1
```

### Why the crawler needs a classifier, and why every column is a string

AWS documents the feeds as RFC 4180 with *"Fields are escaped by double quotation marks"*. Left
to itself the crawler disagrees: it sets `areColumnsQuoted=false` on all 13 tables and emits
`LazySimpleSerDe` with nothing but `field.delim=","`. That SerDe has no concept of a quote, so
wherever AWS actually used one, the value keeps its literal quotes (`"US"`, four characters, so
a join on `address_id` matches nothing and reports success) and the row splits on commas *inside*
the quoted field. Measured on the largest partition of each feed:

| Feed | Rows shifted a column right | Fields keeping literal quotes |
| :--- | :--- | :--- |
| `AgreementTermFeed_V1` | 64 of 322 | 239 |
| `AddressFeed_V1` | 4 of 101 | — |
| `AgreementFeed_V1` | 0 | 53 |

No `trim` or `replace` in SQL repairs that; the damage happens during parsing. One CSV classifier
carrying `QuoteSymbol` is attached to the single crawler. The 07:00 UTC slot exists because
AddressFeed lands ≈05:56, leaving a 06:00 crawl four minutes of margin.

> [!WARNING]
> **The classifier alone fixes only AddressFeed.** Glue's CSV classifier claims a file only when
> quoting is pervasive, and AWS quotes just the fields that need it:
>
> | Feed | Share of fields quoted | Claimed by classifier? |
> | :--- | :--- | :--- |
> | `AddressFeed_V1` | 98.6% | yes → `OpenCSVSerde` |
> | `AgreementTermFeed_V1` | 8.8% | no → `LazySimpleSerDe` |
> | `AgreementFeed_V1` | 1.5% | no → `LazySimpleSerDe` |
> | the other ten | 0% | no → `LazySimpleSerDe` |
>
> So the feed that is *worst* corrupted is the one the classifier declines. The remaining ten
> quote nothing, so `LazySimpleSerDe` parses them correctly and only their column types are
> wrong. Both gaps are closed by `catalog/fix_table_schemas.py`, which must run after any crawl
> that creates a table — see below.

Column types must also be forced to `string` by that script, because the crawler's inference is
not merely imprecise, it is wrong:

- `accountfeed_v1.aws_account_id` was inferred `bigint`, and 4 of our 57 buyer account ids begin
  with a zero. Athena returned 11-digit numbers that neither paste nor join
  (`012345678901` → `12345678901`). Same class of damage to `taxitemfeed_v1.line_item_id`,
  `customer_bill_id` and `agreementdetailsreport_v1.customer_id`.
- `agreementfeed_v1.license_ids` was inferred `array<string>` but held a **one-element** array
  containing the raw text `"[""arn:aws:license-manager::…""]"`, so `cardinality()` returned 1
  no matter how many licenses there were.
- `agreementtermfeed_v1.term_configuration` was inferred as a `struct`, and its `selectorValue`
  held the fragment `"{""selectorValue"":""P1M""` — truncated at the comma inside its own JSON.
  `enableAutoRenew` was null on all 794 rows.

`OpenCSVSerde` cannot express `array` or `struct`, which costs nothing given the above. The one
real price is that money columns need an explicit cast — `CAST(amount AS double)` — in exchange
for every identifier surviving intact and every column matching, byte for byte, what
`csv.DictReader` hands the Lambdas.

### Rebuilding the tables

A classifier only applies when a table is **created**. Attaching one and re-running the crawler
leaves an existing table on `LazySimpleSerDe` — verified, the run reports `SUCCEEDED` and changes
nothing. So a classifier change means dropping the tables:

```bash
for t in $(aws glue get-tables --database-name marketplace_data_feeds \
            --profile perfsys --region us-east-1 --query 'TableList[].Name' --output text); do
  aws glue delete-table --database-name marketplace_data_feeds --name "$t" \
    --profile perfsys --region us-east-1
done
aws glue start-crawler --name perfsys-aws-seller-marketplace-data-feeds-crawler \
  --profile perfsys --region us-east-1
# then, once the crawler reports READY / SUCCEEDED:
python3 catalog/fix_table_schemas.py            # dry run
python3 catalog/fix_table_schemas.py --apply
```

Safe to repeat: S3 is the source of truth and is never touched, and the crawler rediscovers every
table and partition. Athena queries fail for the couple of minutes the crawl takes. This is
Athena-only either way — the Lambdas read the same CSVs with `csv.DictReader`, which handles the
quoting correctly, so no Slack card or name lookup was ever affected.

`fix_table_schemas.py` is idempotent and prints a dry run by default. It patches **partitions as
well as tables**, because a partition carries its own `StorageDescriptor` and Athena reads that
one — patching only the table looks like it worked and changes nothing. The crawler is configured
`Tables: MergeNewColumns` with `DeleteBehavior: LOG` so a later crawl adds new columns without
reverting the edits; re-check that if the crawler config ever changes, because the alternative
behaviour is silent.

## Querying

Athena workgroup: `marketplace-data-feeds`. Database: `marketplace_data_feeds`. Tables (one per feed):

`accountfeed_v1`, `addressfeed_v1`, `agreementchargefeed_v1`, `agreementdetailsreport_v1`, `agreementfeed_v1`, `agreementtermfeed_v1`, `billingeventfeed_v1`, `legacyidmappingfeed_v1`, `offerfeed_v1`, `offerproductfeed_v1`, `offertargetfeed_v1`, `productfeed_v1`, `taxitemfeed_v1`.

Every column is `string` (see above), so cast money before aggregating:

```sql
SELECT sum(CAST(amount AS double)) FROM marketplace_data_feeds.billingeventfeed_v1;
```

Bi-temporal "current truth" pattern (per AWS docs):

```sql
SELECT * FROM (
  SELECT *, ROW_NUMBER() OVER (
    PARTITION BY <pk>
    ORDER BY valid_from DESC, update_date DESC
  ) rn
  FROM marketplace_data_feeds.agreementfeed_v1
) WHERE rn = 1;
```

Query results land in `s3://perfsys-aws-seller-marketplace-athena-results/results/` and expire after 7 days.

## VAT report

`reports/vat_report.py` builds the listing fee VAT schedule an accountant needs. It is offline
and manual — nothing about VAT belongs in a Slack card.

```bash
python3 -m venv .venv && .venv/bin/pip install boto3   # needs a boto3 with the `invoicing` client
AWS_PROFILE=perfsys .venv/bin/python data-feeds/reports/vat_report.py --out /tmp/vat --pdfs
```

It writes `vat-listing-fees-<date>.csv`, prints monthly totals per currency, and with `--pdfs`
downloads the tax-compliant invoice PDF for every line that carried VAT.

**The `treatment` column is the whole point.** Which AWS entity invoices the listing fee decides
the VAT handling, and both are active in the same month:

| `broker_id` | Invoicing entity | Fee invoice ids | `treatment` |
| :--- | :--- | :--- | :--- |
| `AWS_EUROPE` | Amazon Web Services EMEA SARL, Eesti filiaal (`EE102528066`) | `EUINEE26-*` | `RECLAIM_INPUT_VAT` — 24% EE VAT charged |
| `AWS_INC` | Amazon Web Services, Inc. | numeric, `IINEE26-*` | `REVERSE_CHARGE` — no VAT charged |

Report both currencies. The feed's amounts are the movement against the AWS balance; the
`*_filing` columns come from `invoicing:ListInvoiceSummaries`' `TaxCurrencyAmount`, which is the
same invoice restated in the currency the VAT is assessed in, using AWS's own FX rate. Most
EMEA SARL fee invoices are issued in **USD** while the VAT is Estonian, so summing the feed
column across currencies produces a number that is on no return. Filing figures only exist from
**1 June 2025** — AWS retains no invoice data before that, for summaries or PDFs.

## Notifications

A delivery only reaches `#aws-marketplace` when the feed CSV contains records the channel has not seen. Everything else — `SKIPPED`, `COMPLETED` with no files, `COMPLETED` with no new rows — is logged only. `FAILED` posts immediately and mentions `slack.alert_mention` (default `<!here>`).

**Why the watermark exists.** AWS appends each daily delta into a cumulative per-month file, so every delivery re-states the whole month. The old consumer showed the newest five rows of whatever it was handed, which meant it reposted identical records for days — `TaxItemFeed_V1` sent the same four rows on 5, 6, 7 and 8 Aug 2026. The consumer now stores the highest `insert_date` it has announced per feed in DynamoDB (`perfsys-aws-seller-marketplace-data-feeds-watermarks`, key `feed_type`) and diffs against it, with a row count as fallback for any feed delivered without `insert_date`. Marks only move forward, so a redelivered execution cannot resurrect old records.

**First delivery after deploying is silent by design.** A feed with no stored mark seeds it and posts nothing: on day one every row in a cumulative snapshot is pre-existing state. Genuinely new records show up from the next delivery on. To re-announce a feed's current tail, delete its item:

```bash
aws dynamodb delete-item \
  --table-name perfsys-aws-seller-marketplace-data-feeds-watermarks \
  --key '{"feed_type":{"S":"AgreementFeed_V1"}}' \
  --profile perfsys --region us-east-1
```

The table is `Retain`-policied — losing it re-seeds every feed and swallows a day of real records.

**Names, not hashes.** Transactional feeds carry only identifiers, and account ids are hashed. Each notification resolves them through the dimension feeds (`AccountFeed` → `AddressFeed` for a company name, plus `OfferFeed`, `ProductFeed`, `AgreementFeed`), so a row reads `<company> — <offer name>` instead of `63fdbdc22cdd…`. Those five feeds are a few tens of KB in total and are re-read per invocation, never cached across them. If a lookup feed cannot be read the notification still posts, with raw ids.

CloudWatch logs always include the full SNS payload regardless of Slack outcome:

```bash
aws logs tail /aws/lambda/perfsys-aws-seller-marketplace-data-feed-handler \
  --since 1h --profile perfsys --region us-east-1
```

## Schema notes

CSV files follow RFC 4180, UTF-8, comma-separated, double-quoted. AWS appends a daily delta into a per-month file at `<feed>/year=YYYY/month=MM/data.csv`. Backfill (2010-01-01 to 2020-04-30) lives entirely in `year=2010/month=01/`. Common bi-temporal columns on every feed: `valid_from`, `insert_date`, `update_date`, `delete_date` (always blank), plus `valid_to` only on `addressfeed_v1`.

"""Reading AWS Marketplace data feed CSVs out of the delivery bucket.

Feeds are delivered as cumulative CSVs partitioned by `year=YYYY/month=MM`, so a
single delivery re-states every record inserted that month. Callers are expected
to diff against a watermark rather than treat a delivered file as a change set.
"""

import csv
import io
import os

import boto3

DATA_FEEDS_BUCKET = os.environ.get("DATA_FEEDS_BUCKET", "")

# The only feed carrying money, and so the only one with tax documents behind it.
BILLING_FEED = "BillingEventFeed_V1"

# The only feed that names a customer, and the reason a first-time buyer's card
# shows a bare account id: it lands ~17 h after the agreement event.
ADDRESS_FEED = "AddressFeed_V1"

# The largest partition seen so far is ~450 KB (BillingEventFeed). The cap only
# exists to keep a runaway file from exhausting the Lambda's memory.
MAX_CSV_BYTES = 5_000_000

s3_client = boto3.client("s3")


# Columns identifying the real-world entity a row describes. The feeds are
# bi-temporal: changing an entity appends another row version rather than
# updating one, so a single delivery can carry an agreement twice — once
# SUPERSEDED, once CANCELLED. Announce the current truth of each entity only.
BUSINESS_KEYS = {
    "AccountFeed_V1": ("account_id",),
    "AddressFeed_V1": ("address_id",),
    "AgreementChargeFeed_V1": ("agreement_id", "term_id", "time"),
    "AgreementFeed_V1": ("agreement_id",),
    "AgreementTermFeed_V1": ("agreement_id", "term_id"),
    "BillingEventFeed_V1": ("billing_event_id",),
    "LegacyIdMappingFeed_V1": ("mapping_type", "legacy_id"),
    "OfferFeed_V1": ("offer_id",),
    "OfferProductFeed_V1": ("offer_id", "product_id"),
    "OfferTargetFeed_V1": ("offer_target_id",),
    "ProductFeed_V1": ("product_id",),
    "TaxItemFeed_V1": ("tax_item_id",),
}


def latest_per_entity(feed_type, rows):
    """One row per entity — the newest version, by the feeds' own ordering.

    Mirrors the `ROW_NUMBER() … PARTITION BY <pk> ORDER BY valid_from DESC`
    pattern used for the Athena tables (see data-feeds/README.md).
    """
    keys = BUSINESS_KEYS.get(feed_type)
    if not keys:
        return rows

    latest = {}
    for row in rows:
        key = tuple((row.get(column) or "") for column in keys)
        version = (
            row.get("valid_from") or "",
            row.get("update_date") or "",
            row.get("insert_date") or "",
        )
        if key not in latest or version >= latest[key][0]:
            latest[key] = (version, row)
    return [row for _, row in latest.values()]


def extract_s3_key(path):
    """AWS sends processedFiles entries either as a bare key or a full s3:// URI."""
    if path.startswith("s3://"):
        _, _, key = path.replace("s3://", "", 1).partition("/")
        return key
    return path


def read_csv(key):
    """Rows of one feed CSV, or None when the object is too large to parse inline."""
    response = s3_client.get_object(Bucket=DATA_FEEDS_BUCKET, Key=key)
    if response["ContentLength"] > MAX_CSV_BYTES:
        print(f"Skipping s3://{DATA_FEEDS_BUCKET}/{key}: {response['ContentLength']} bytes")
        return None
    body = response["Body"].read().decode("utf-8")
    return list(csv.DictReader(io.StringIO(body)))


def partition_keys(feed_type):
    """Every partition CSV of a feed, oldest first — the keys sort chronologically."""
    keys = []
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=DATA_FEEDS_BUCKET, Prefix=f"{feed_type}/"):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(".csv"):
                keys.append(obj["Key"])
    return sorted(keys)


def read_history(feed_type):
    """Every row a feed has ever delivered, oldest partition first.

    Only used for the small dimension feeds (accounts, addresses, offers,
    products, agreements) whose entire history is a few tens of kilobytes.
    """
    rows = []
    for key in partition_keys(feed_type):
        partition_rows = read_csv(key)
        if partition_rows:
            rows.extend(partition_rows)
    return rows

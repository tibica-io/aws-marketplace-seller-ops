"""Per-feed high-water marks, so only genuinely new records reach Slack.

A delivered feed CSV is a cumulative month snapshot. Without a stored mark the
consumer reposts the same top rows every day — TaxItemFeed sent four identical
messages between 5 and 8 Aug 2026 before this existed.

A feed's mark is its highest seen `insert_date`, with a row count as fallback for
any feed that ever ships without that column. Marks only ever move forward, so a
redelivered older execution cannot resurrect records already announced.
"""

import os
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

WATERMARK_TABLE = os.environ.get("WATERMARK_TABLE", "")

dynamodb = boto3.client("dynamodb")


def get(feed_type):
    """(last_insert_date, last_row_count) for a feed; (None, None) when never seen."""
    if not WATERMARK_TABLE:
        return None, None

    response = dynamodb.get_item(
        TableName=WATERMARK_TABLE,
        Key={"feed_type": {"S": feed_type}},
        ConsistentRead=True,
    )
    item = response.get("Item")
    if not item:
        return None, None

    insert_date = item.get("last_insert_date", {}).get("S") or None
    row_count = item.get("last_row_count", {}).get("N")
    return insert_date, int(row_count) if row_count is not None else None


def save(feed_type, insert_date, row_count):
    """Advance a feed's mark, ignoring writes that would move it backwards."""
    if not WATERMARK_TABLE:
        return

    item = {
        "feed_type": {"S": feed_type},
        "last_row_count": {"N": str(row_count)},
        "updated_at": {"S": datetime.now(timezone.utc).isoformat()},
    }
    if insert_date:
        item["last_insert_date"] = {"S": insert_date}
        condition = (
            "attribute_not_exists(feed_type) "
            "OR attribute_not_exists(last_insert_date) "
            "OR last_insert_date < :insert_date"
        )
        values = {":insert_date": {"S": insert_date}}
    else:
        condition = (
            "attribute_not_exists(feed_type) "
            "OR attribute_not_exists(last_row_count) "
            "OR last_row_count < :row_count"
        )
        values = {":row_count": {"N": str(row_count)}}

    try:
        dynamodb.put_item(
            TableName=WATERMARK_TABLE,
            Item=item,
            ConditionExpression=condition,
            ExpressionAttributeValues=values,
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        print(f"{feed_type}: watermark already at or past {insert_date or row_count}")

"""Remembering which Slack message announced a thing, so a later card can reply to it.

The two pipelines report the same business fact hours apart — ② within seconds,
① the next morning — and the channel used to show that as two unrelated cards.
This table is how the halves find each other: the events stack records a card's
`ts` against the identifiers that card was about, and the data feeds consumer
reads it back when the matching rows land.

**It only works for the lifecycle half, and that is a property of the data.**
Measured over 30 days of events against all 13 feeds:

| Feed | rows traceable to an earlier event | median lag |
| :--- | :--- | :--- |
| `AgreementFeed_V1` | 12/12 | 8.0 h |
| `AgreementTermFeed_V1` | 39/39 | 9.9 h |
| `OfferFeed_V1` / products / targets | 4/4 | ~3 h |
| `AddressFeed_V1` | via its account | ~17 h |
| `BillingEventFeed_V1` | **21/62**, and 48% of those parents are >48 h old | 34.7 h |
| `TaxItemFeed_V1` | **0/21** | — |

The money feeds are not an unfinished case, they are an impossible one:
EventBridge emits no money events at all, so an invoice, a tax item or a
disbursement has no antecedent card to reply to. `DISBURSEMENT` rows carry no
agreement id whatsoever, and a billing row's agreement is often months old
because auto-renew mints a fresh `agreement_id` every month. Threading those
would hang a payout off a card nobody remembers. Do not extend this there; see
`cards.THREADED_FEEDS` for the list that is deliberately short.

Both stacks address the table **by name**, never through `!ImportValue`, so
neither has to be deployed before the other. That is the same reasoning that
keeps the shared layer duplicated rather than shared.

Everything here is best effort and returns rather than raises. A card pointer is
a nicety: losing one costs a thread, while an exception would cost the
notification itself. Callers still wrap it, because swallowing at both levels is
cheaper than reasoning about which unforeseen failure escapes.
"""

import os
import time

import boto3

EVENT_CARD_TABLE = os.environ.get("EVENT_CARD_TABLE", "")

# Only ever needs to outlive the lag between an event and the feed rows that
# restate it. The longest measured Tier 1 lag is 28 h; 30 days is generous and
# keeps the table from accumulating pointers to messages nobody will thread onto
# again.
RETENTION_SECONDS = 30 * 24 * 60 * 60

ACCOUNT = "account"
AGREEMENT = "agreement"
OFFER = "offer"

dynamodb_client = boto3.client("dynamodb")


def _key(kind, identifier):
    """`agreement#agmt-…` — one table, several kinds of pointer.

    The partition key attribute is still named `account_id` because accounts were
    the only kind when it was created, and renaming it would mean replacing the
    table. Replacing it would empty it, and an empty pointer means a *missing*
    customer identification rather than an unthreaded one, so the historical name
    is the cheaper of the two. It is the same trade this repository already makes
    for `commerce-analytics-customer-data` and "installator".
    """
    identifier = (identifier or "").strip()
    return f"{kind}#{identifier}" if identifier else ""


def remember(kind, identifier, thread_ts, note=""):
    """Record that `thread_ts` announced this thing. Last card for a key wins.

    Overwritten rather than appended deliberately: a later card belongs under the
    most recent mention, which is the one a reader was most likely looking at.

    Callers pass the *root* of the thread their card is in, never a reply's own
    `ts`. Within one burst that keeps every card answering the sale rather than
    answering each other; across bursts the key still moves on, which is what the
    paragraph above is about.
    """
    key = _key(kind, identifier)
    thread_ts = (thread_ts or "").strip()
    if not (EVENT_CARD_TABLE and key and thread_ts):
        return False

    try:
        dynamodb_client.put_item(
            TableName=EVENT_CARD_TABLE,
            Item={
                "account_id": {"S": key},
                "thread_ts": {"S": thread_ts},
                "detail_type": {"S": note or "-"},
                "expires_at": {"N": str(int(time.time()) + RETENTION_SECONDS)},
            },
        )
        return True
    except Exception as error:
        print(f"Could not remember card {thread_ts} for {key}: {error}")
        return False


def remember_if_absent(kind, identifier, thread_ts, note=""):
    """Record a pointer only where there is none. The repair path.

    A card threaded under an earlier one must not call `remember()` for a key it
    shares with other agreements: last-write-wins would move that key into this
    card's thread, and since Slack reparents a reply's `ts` to its thread root,
    it would drag a buyer's next identification back into an older agreement's
    story.

    A *missing* pointer is not an older story though, it is a gap — the card that
    should have written it had its write swallowed, since everything here
    degrades rather than raises. Leaving the gap is the one failure in this
    repository that produces no message at all: a customer identification with no
    pointer stays silent by design. So a reply fills a gap and never moves a
    pointer that exists.

    Conditional on the item being absent **or expired**, because DynamoDB serves
    an expired item until its sweeper gets to it — up to 48 h — and `_read()`
    already treats that as absent. Without the second clause the repair would
    decline in exactly the window where the pointer is least useful.
    """
    key = _key(kind, identifier)
    thread_ts = (thread_ts or "").strip()
    if not (EVENT_CARD_TABLE and key and thread_ts):
        return False

    try:
        dynamodb_client.put_item(
            TableName=EVENT_CARD_TABLE,
            Item={
                "account_id": {"S": key},
                "thread_ts": {"S": thread_ts},
                "detail_type": {"S": note or "-"},
                "expires_at": {"N": str(int(time.time()) + RETENTION_SECONDS)},
            },
            ConditionExpression="attribute_not_exists(account_id) OR expires_at <= :now",
            ExpressionAttributeValues={":now": {"N": str(int(time.time()))}},
        )
        return True
    except dynamodb_client.exceptions.ConditionalCheckFailedException:
        # A pointer is already there. The ordinary outcome, not a fault.
        return False
    except Exception as error:
        print(f"Could not repair card pointer {thread_ts} for {key}: {error}")
        return False


def _read(key):
    if not (EVENT_CARD_TABLE and key):
        return ""
    try:
        response = dynamodb_client.get_item(
            TableName=EVENT_CARD_TABLE, Key={"account_id": {"S": key}}
        )
    except Exception as error:
        print(f"Could not read card pointer for {key}: {error}")
        return ""

    item = response.get("Item") or {}
    # DynamoDB serves an expired item until its sweeper gets to it, which can be
    # 48 h. Honour the stamp ourselves so behaviour matches the declared TTL.
    try:
        if int(item.get("expires_at", {}).get("N", "0")) <= time.time():
            return ""
    except (TypeError, ValueError):
        return ""
    return item.get("thread_ts", {}).get("S", "")


def thread_for(kind, identifier):
    """The `ts` of the last card announcing this thing, or "" if there is none.

    An empty result is the normal case, not a fault: the thing may predate this
    table, its pointer may have expired, or it may never have reached the channel
    at all. The caller decides what that silence means — for a customer
    identification it means post nothing, for a feed card it means post
    unthreaded.
    """
    found = _read(_key(kind, identifier))
    if found or kind != ACCOUNT:
        return found
    # Accounts were written under a bare id before pointers gained kinds. Those
    # items expire 30 days after the last pre-upgrade card, and this fallback can
    # go with them — without it, the upgrade would silently swallow the customer
    # identifications already in flight, which post nothing at all when the
    # pointer is missing.
    return _read((identifier or "").strip())

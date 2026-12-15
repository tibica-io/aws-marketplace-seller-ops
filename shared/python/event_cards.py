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


def _seconds(thread_ts):
    """A Slack `ts` as a number, or None when it is not one."""
    try:
        return float(thread_ts)
    except (TypeError, ValueError):
        return None


def remember_forward(kind, identifier, thread_ts, note=""):
    """Move a pointer, but only ever forwards. For keys shared across agreements.

    `remember()` is last-write-wins, which is right for an agreement: that key
    belongs to one story and the newest card in it is the one to answer. An
    account and an offer are different. Several agreements write them — one buyer
    purchases repeatedly, auto-renew mints a fresh agreement monthly — and each
    card knows only its own thread, so last-write-wins lets whichever invocation
    happens to run last decide, which is not the same as the newest.

    Three ways that went wrong, each found by review on the pull request that
    added this, and all three are the same bug seen from different sides:

    1. A day-old agreement's `Ending` card wrote its own thread root and dragged
       a buyer's next identification back into that old thread.
    2. Writing the reply's own `ts` instead fixed nothing — Slack reparents a
       reply's `ts` to its thread's root, so it still resolved to the old thread.
       Wrong by a whole thread, not by one message.
    3. Writing only from top-level cards fixed that and lost the repair: every
       write here is swallowed, so a sale whose write failed left a gap, and an
       older agreement's reply could then fill it first.

    Forward-only answers all three at once. A newer thread always wins, whoever
    writes it and in whatever order; an older one never does; and a gap is filled
    by whoever arrives, then corrected the moment a newer card writes. That last
    part matters because a missing account pointer is the one failure here that
    produces no message at all — a customer identification with no card to answer
    stays silent by design.

    Ordering is on `thread_at`, a numeric copy of the `ts`, rather than on the
    `ts` string: Slack's values are ordered and fixed-width today, so a string
    comparison would work until the second count reaches eleven digits, and
    nothing would notice until then. An item without `thread_at` predates this
    and is replaceable, as is an expired one — DynamoDB serves those for up to
    48 h after their stamp and `_read()` already treats them as absent.
    """
    key = _key(kind, identifier)
    thread_ts = (thread_ts or "").strip()
    if not (EVENT_CARD_TABLE and key and thread_ts):
        return False

    item = {
        "account_id": {"S": key},
        "thread_ts": {"S": thread_ts},
        "detail_type": {"S": note or "-"},
        "expires_at": {"N": str(int(time.time()) + RETENTION_SECONDS)},
    }
    condition = "attribute_not_exists(account_id) OR expires_at <= :now"
    values = {":now": {"N": str(int(time.time()))}}

    order = _seconds(thread_ts)
    if order is not None:
        item["thread_at"] = {"N": str(order)}
        condition += " OR attribute_not_exists(thread_at) OR thread_at <= :at"
        values[":at"] = {"N": str(order)}

    try:
        dynamodb_client.put_item(
            TableName=EVENT_CARD_TABLE,
            Item=item,
            ConditionExpression=condition,
            ExpressionAttributeValues=values,
        )
        return True
    except dynamodb_client.exceptions.ConditionalCheckFailedException:
        # A newer thread is already recorded. The ordinary outcome, not a fault.
        return False
    except Exception as error:
        print(f"Could not move card pointer {thread_ts} for {key}: {error}")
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

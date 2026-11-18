"""Change set context: what a product update is changing, and how it ended.

A change set is announced twice — a `StartChangeSet` CloudTrail write when it is
submitted, then `Change Set Succeeded`/`Failed` when it resolves, typically ~20 s
later. Neither card could name the product before this module existed. The start
card read one field, `changeSetName`, which is the literal string "Update product
information" for every product edit, and the outcome card carried an id, that
same name, and a failure *code*.

Everything a reader wants is available, in two different places:

- The **start** event already carries it. `changeSet[].entity` names the product
  and its revision, `changeType` says which section is being changed, and
  `detailsDocument` even carries `ProductTitle` — so a brand-new product names
  itself with no lookup and nothing that can lag.
- The **outcome** event carries none of it, so the entity and the real errors
  come back from `DescribeChangeSet`. `FailureCode: CLIENT_ERROR` is the whole of
  what the event says; `ErrorDetailList` is what tells you two promotional media
  URLs were unreachable, which is the difference between a card that pages you
  and a card that fixes your morning.

The pointer table is how the two halves meet, the same pattern and the same
reasoning as `event_cards`: the start card's `ts` keyed by change set id, so the
outcome threads underneath instead of arriving as an unrelated second card.

**A change set can also simply stop.** Three of six product edits on 2026-09-16
sat in `PREPARING` for hours and AWS emitted no event of any kind for them, so
the channel showed a start card and then silence forever. `stuck()` is the only
way that reaches a reader, which is why the sweep exists at all.

Everything here is best effort and returns rather than raises. Context is a
nicety; the notification is not.
"""

import os
import time
from datetime import datetime, timezone

import boto3

import formatting
import lookups

CHANGE_SET_TABLE = os.environ.get("CHANGE_SET_TABLE", "")
CATALOG = os.environ.get("MARKETPLACE_CATALOG", "AWSMarketplace")

# A change set resolves in seconds. This only has to outlive the gap between the
# start card and its outcome, plus enough slack that a stuck one is still
# threadable when the sweep finally gives up on it.
RETENTION_SECONDS = 7 * 24 * 60 * 60

# Measured over all 66 change sets in the catalog between 2026-07-03 and
# 2026-09-30, which is a far better sample than the nine in the event log this
# was first set from: **every one of them resolved**, and 12 (18%) took longer
# than half an hour — 63 min, 64, 64, 65, 191, 567, 1891, 2016 ×3, 2772, 7498.
# The three 2026-09-16 edits this sweep was built for, recorded as having stalled
# forever, in fact came back FAILED after 33.6 h; nobody waited long enough.
#
# So the two populations are not separable and no threshold is free of false
# positives: 2 h still fires 8 times a quarter, 12 h still fires 6. Two hours is
# chosen because it clears the dense 63–65 min cluster — the commonest slow case
# by far — while still reporting the same working day. The warning no longer
# pages and no longer claims the edit failed; see `sweep.stuck_card()`.
STUCK_AFTER_SECONDS = 2 * 60 * 60

# A failed change set reports one error per offending field. Rendering all of
# them would blow Slack's 3000-character section on a product with many broken
# media URLs, and the first few already identify the problem.
MAX_ERRORS = 6
MAX_ERROR_CHARS = 350

dynamodb_client = boto3.client("dynamodb")
catalog_client = boto3.client("marketplace-catalog")


def describe(change_set_id):
    """`DescribeChangeSet`, or `{}` when it cannot be read.

    The outcome event is missing everything worth reading, so this call is what
    makes those cards useful. It is still best effort: a throttle or a missing
    permission costs the product name and the error list, never the card.
    """
    change_set_id = (change_set_id or "").strip()
    if not change_set_id:
        return {}
    try:
        return catalog_client.describe_change_set(
            Catalog=CATALOG, ChangeSetId=change_set_id
        )
    except Exception as error:
        print(f"Could not describe change set {change_set_id}: {error}")
        return {}


def product_label(identifier, title=""):
    """`<title> (`prod-…`) · revision 4` from a `prod-…@4` entity identifier.

    The revision matters: it is what distinguishes the edit that failed from the
    retry of the same product minutes later, and both appear in one morning's
    channel.
    """
    identifier = (identifier or "").strip()
    if not identifier:
        return ""
    product_id, _, revision = identifier.partition("@")
    title = (title or "").strip() or lookups.product_title(product_id)
    label = f"{title} (`{product_id}`)" if title else f"`{product_id}`"
    return f"{label} · revision {revision}" if revision else label


def from_start_event(detail):
    """(product label, change summary) from a `StartChangeSet` CloudTrail payload.

    `detailsDocument` carries `ProductTitle`, so this names a product that the
    `ProductFeed` lookup could not — a newly created listing has no feed row for
    a day, and that is exactly when someone is editing it.
    """
    changes = (detail.get("requestParameters") or {}).get("changeSet") or []
    if not isinstance(changes, list):
        changes = [changes]
    products, kinds = [], []
    for change in changes:
        # Skip rather than trust the shape. `detailsDocument` already arrives as
        # either an object or a list depending on the change type, this stack has
        # twice been surprised by a payload gaining or losing a key, and a
        # formatter that raises costs the card entirely.
        if not isinstance(change, dict):
            continue
        entity = change.get("entity") or {}
        if not isinstance(entity, dict):
            entity = {}
        document = change.get("detailsDocument")
        title = document.get("ProductTitle", "") if isinstance(document, dict) else ""
        label = product_label(entity.get("identifier"), title)
        if label and label not in products:
            products.append(label)
        kind = formatting.humanize(change.get("changeType", ""))
        if kind and kind not in kinds:
            kinds.append(kind)
    return "\n".join(products), ", ".join(kinds)


def from_described(described):
    """(product label, change summary) from a `DescribeChangeSet` response."""
    products, kinds = [], []
    for change in described.get("ChangeSet") or []:
        label = product_label((change.get("Entity") or {}).get("Identifier"))
        if label and label not in products:
            products.append(label)
        kind = formatting.humanize(change.get("ChangeType", ""))
        if kind and kind not in kinds:
            kinds.append(kind)
    return "\n".join(products), ", ".join(kinds)


def errors(described):
    """`ErrorCode — message` per error, capped.

    Lives on the change *within* the change set, not on the change set itself,
    which is why the event's own `ErrorDetailList` lookup always came back empty
    and the Detail line was blank on every failure card ever posted.
    """
    found = []
    for change in described.get("ChangeSet") or []:
        for error in change.get("ErrorDetailList") or []:
            code = (error.get("ErrorCode") or "").strip()
            message = (error.get("ErrorMessage") or "").strip()[:MAX_ERROR_CHARS]
            found.append(f"{code} — {message}" if code and message else code or message)
    return [error for error in found if error][:MAX_ERRORS]


# A listing title is a marketing string: the name, then a dash, then the pitch.
# "Tibica t.Git Professional - GitHub-like interface for AWS CodeCommit" is 68
# characters of headline for 25 characters of name, and the full title is on the
# Product line directly underneath either way.
_TAGLINE = " - "
MIN_HEADLINE_NAME = 4


def headline_name(label):
    """The product's name alone, for a headline. Ids and taglines belong below."""
    first = (label or "").split("\n")[0]
    title = first.split(" (`")[0].strip()
    # An id is not a name — the same rule as customer ids, where a headline of
    # `012345678901` reads as noise. It is already on the Product line.
    if not title or title.startswith("`"):
        return ""
    name = title.split(_TAGLINE)[0].strip()
    return name if len(name) >= MIN_HEADLINE_NAME else title


def remember(change_set_id, thread_ts):
    """Record the start card's `ts`, so the outcome can reply to it."""
    change_set_id = (change_set_id or "").strip()
    thread_ts = (thread_ts or "").strip()
    if not (CHANGE_SET_TABLE and change_set_id and thread_ts):
        return False
    try:
        dynamodb_client.update_item(
            TableName=CHANGE_SET_TABLE,
            Key={"change_set_id": {"S": change_set_id}},
            UpdateExpression="SET thread_ts = :ts, expires_at = :ttl",
            ExpressionAttributeValues={
                ":ts": {"S": thread_ts},
                ":ttl": {"N": str(int(time.time()) + RETENTION_SECONDS)},
            },
        )
        return True
    except Exception as error:
        print(f"Could not remember change set card {change_set_id}: {error}")
        return False


def thread_for(change_set_id):
    """`ts` of the start card, or "" when there is none.

    Empty is an ordinary outcome, not a fault. A change set submitted before this
    table existed has no pointer, and a fast failure can resolve before the start
    card is posted — one on 2026-09-16 failed three seconds after it began. The
    caller falls back to an unthreaded card, which is what every one of these used
    to be.
    """
    change_set_id = (change_set_id or "").strip()
    if not (CHANGE_SET_TABLE and change_set_id):
        return ""
    try:
        response = dynamodb_client.get_item(
            TableName=CHANGE_SET_TABLE,
            Key={"change_set_id": {"S": change_set_id}},
        )
    except Exception as error:
        print(f"Could not read change set pointer {change_set_id}: {error}")
        return ""
    return (response.get("Item") or {}).get("thread_ts", {}).get("S", "")


def claim_stuck(change_set_id):
    """True the first time a change set is reported stuck, False afterwards.

    The sweep runs every 15 minutes and a stall lasts hours, so without this one
    stuck change set would post a warning four times an hour until someone
    noticed. Conditional, so two overlapping sweeps cannot both claim it.
    """
    change_set_id = (change_set_id or "").strip()
    if not (CHANGE_SET_TABLE and change_set_id):
        return False
    try:
        dynamodb_client.update_item(
            TableName=CHANGE_SET_TABLE,
            Key={"change_set_id": {"S": change_set_id}},
            UpdateExpression="SET stuck_at = :now, expires_at = :ttl",
            ConditionExpression="attribute_not_exists(stuck_at)",
            ExpressionAttributeValues={
                ":now": {"N": str(int(time.time()))},
                ":ttl": {"N": str(int(time.time()) + RETENTION_SECONDS)},
            },
        )
        return True
    except dynamodb_client.exceptions.ConditionalCheckFailedException:
        return False
    except Exception as error:
        print(f"Could not claim stuck change set {change_set_id}: {error}")
        return False


def _epoch(value):
    """Seconds since the epoch from whatever `StartTime` turns out to be.

    boto3 hands back a datetime; a recorded fixture hands back the ISO string it
    was captured as. An unparseable value returns None and the caller treats the
    change set as stalled — a spurious warning is a better failure than silently
    dropping the only signal a stuck edit ever produces.
    """
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return value.timestamp()
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def stuck(now=None):
    """Change sets still preparing well past the point they should have resolved.

    AWS emits no event when one stalls, so this listing is the only evidence that
    an edit never landed.
    """
    cutoff = (now or time.time()) - STUCK_AFTER_SECONDS
    try:
        response = catalog_client.list_change_sets(
            Catalog=CATALOG,
            FilterList=[{"Name": "Status", "ValueList": ["PREPARING"]}],
            MaxResults=20,
        )
    except Exception as error:
        print(f"Could not list change sets: {error}")
        return []

    stalled = []
    for summary in response.get("ChangeSetSummaryList") or []:
        started = _epoch(summary.get("StartTime"))
        if started is None or started <= cutoff:
            stalled.append(summary)
    return stalled

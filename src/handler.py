"""Formats AWS Marketplace seller events into Slack Block Kit notifications.

Every event gets an emoji headline that says what happened in business terms, so
a renewal does not read as a lost customer and a failed change set does not look
like routine traffic. Only a genuine fault mentions the channel, which here means
a failed change set and nothing else.

Product codes and account ids are resolved to names through the data feeds, via
the shared lookups layer: a 25-character product code names nothing to a reader.
Resolution is best effort — if the feeds cannot be read the event still posts,
with raw identifiers.

Identifiers stay unshortened — they are meant to be pasted into the Marketplace
portal or an API call. Full event JSON lives in the CloudWatch log group.
"""

from datetime import datetime, timezone

import change_sets
import event_cards
import formatting
import hubspot
import lookups
from notify import SLACK_ALERT_MENTION, id_tag, lines, post

STATUS_EMOJI = {
    "ACTIVE": "✅",
    "CANCELLED": "❌",
    "EXPIRED": "⌛",
    "RENEWED": "🔄",
    "REPLACED": "↩️",
    "ROLLED_BACK": "↩️",
    "SUPERSEDED": "↩️",
    "TERMINATED": "❌",
}

ENDED_HEADLINES = {
    "RENEWED": ("🔄", "Term ended and renewed"),
    "EXPIRED": ("⌛", "Subscription expired"),
    "TERMINATED": ("❌", "Subscription terminated"),
    "CANCELLED": ("❌", "Subscription cancelled"),
}

def actor(arn):
    """`…assumed-role/Keycloak-AdministratorAccess/eorlovsky` -> `eorlovsky (Keycloak-AdministratorAccess)`."""
    if not arn:
        return "unknown actor"
    parts = arn.split(":")[-1].split("/")
    if parts[0] == "assumed-role" and len(parts) >= 3:
        return f"{parts[2]} ({parts[1]})"
    return parts[-1]


def tail(arn):
    """Last segment of an ARN — a license id, or an offer id from a catalog resource."""
    if not arn:
        return ""
    return arn.split("/")[-1].split(":")[-1]


def named_customer(account_id):
    """`<company name> (`<aws account id>`)`, or the bare id when unresolvable."""
    account_id = (account_id or "").strip()
    if not account_id:
        return ""
    name = lookups.customer(account_id)
    # lookups.customer() falls back to the account id itself, which would render
    # as "012345678901 (`012345678901`)". The id belongs in the code span alone.
    if not name or name == account_id:
        return id_tag(account_id)
    return f"{name} ({id_tag(account_id)})"


def named_product(product_code):
    """`<product title> (`<product code>`)` — the code alone names nothing."""
    product_code = (product_code or "").strip()
    if not product_code:
        return ""
    title = lookups.product_title(product_code)
    return f"{title} ({id_tag(product_code)})" if title else id_tag(product_code)


def event_product(detail):
    """The product an event is about, preferring what the payload already states.

    Agreement events carry `product.title` and `product.id` outright, so there is
    nothing to resolve and nothing that can lag. License and CloudTrail events
    carry `product.code` instead, which does need the lookup — hence both paths.
    Reading only the code is why a new subscription card never named the product:
    `named_product("")` returns nothing, silently, on the one event that matters
    most.
    """
    product = detail.get("product") or {}
    identifier = (product.get("id") or "").strip()
    code = (product.get("code") or "").strip()

    # A code resolves to a title through ProductFeed; a `prod-…` id does not. So
    # take the payload's own title first, then the lookup, and never let the mere
    # presence of an id stop us reaching the code — a License event carries both,
    # and preferring the id there costs the title.
    # `lookups.product_title()` indexes ProductFeed by `product_id` as well as by
    # `product_code`, so a `prod-…` resolves as readily as a code does. Trying
    # only the code is why the buyer-eligibility card printed a bare `prod-…`
    # beside a sale card naming the same product in the same second: that event
    # carries an id, no title and no code.
    title = (product.get("title") or "").strip()
    if not title:
        title = lookups.product_title(code) or lookups.product_title(identifier)

    # Prefer `prod-…` in the code span: it is pasteable, the 25-character code is not.
    tag = id_tag(identifier or code)
    if title:
        return f"{title} ({tag})" if tag else title
    return tag


def customer_hint(account_id):
    """The buyer's email domain, as a hint on a details line.

    Never a name. `perfsys.com` is not `Perfsys`, and account 000000000099 has an
    `amazon.com` address, so deriving a name once posted a test subscription as
    *Amazon*. On a details line Slack linkifies it, which reads correctly as a
    hint rather than as a claim about who they are.

    Empty until the buyer's `AddressFeed_V1` row lands, which for a brand-new
    customer means their whole first day — the address arrived 16 h 55 m after the
    agreement event in the measured case, against 11 h 28 m for the account. The
    event itself carries no buyer name and no domain, so a first card is the bare
    account id and nothing here can change that. It pays off from the second event
    onwards, and immediately for the 43 of 102 addresses that carry no
    `company_name` at all.
    """
    return lookups.customer_domain((account_id or "").strip())


def named_offer(offer_id):
    """`<offer name> (`offer-…`)`, or the bare id when unresolvable."""
    offer_id = (offer_id or "").strip()
    if not offer_id:
        return ""
    name = lookups.offer_name(offer_id)
    return f"{name} ({id_tag(offer_id)})" if name else id_tag(offer_id)


def with_customer(headline, account_id):
    """Put the customer in the headline, where it is read first."""
    account_id = (account_id or "").strip()
    name = lookups.customer(account_id)
    # An account id is not a name. In a headline it reads as noise, and it is
    # already on the Customer line and in the footer, so leave the headline clean.
    if not name or name == account_id:
        return headline
    return f"{headline} — {name}"


def trace(event, extra=""):
    """Context footer: where the event came from, when, and how to follow up."""
    stamp = formatting.minute(event.get("time"))
    parts = [part for part in (extra, event.get("source"), stamp) if part]
    parts.append(f"<{formatting.PORTAL_URL}|Marketplace portal>")
    return formatting.context(" · ".join(parts))


def agreement_parts(event):
    """(agreement, acceptor account id, offer id) from an agreement event."""
    detail = event.get("detail", {})
    return (
        detail.get("agreement") or {},
        (detail.get("acceptor") or {}).get("accountId", ""),
        (detail.get("offer") or {}).get("id", ""),
    )


def format_agreement_created(event):
    agreement, acceptor, offer = agreement_parts(event)
    intent = agreement.get("intent", "")
    status = agreement.get("status", "")
    emoji, headline = ("🔄", "Subscription renewed") if intent == "RENEW" else ("🎉", "New subscription")

    blocks = [
        formatting.header(f"{emoji} {with_customer(headline, acceptor)}"),
        formatting.section(
            lines(
                [
                    ("Customer", named_customer(acceptor)),
                    ("Domain", customer_hint(acceptor)),
                    ("Product", event_product(event.get("detail") or {})),
                    ("Offer", named_offer(offer)),
                    ("Runs until", formatting.day(agreement.get("endTime"))),
                    ("Status", f"{STATUS_EMOJI.get(status, 'ℹ️')} {status}" if status else ""),
                ]
            )
            or "_(no agreement detail in event)_"
        ),
        trace(event, id_tag(agreement.get("id"))),
    ]
    return f"{headline}: account {acceptor or '-'}", blocks


def format_agreement_ended(event):
    agreement, acceptor, offer = agreement_parts(event)
    status = agreement.get("status", "")
    emoji, headline = ENDED_HEADLINES.get(status, ("📉", "Subscription ended"))

    blocks = [
        formatting.header(f"{emoji} {with_customer(headline, acceptor)}"),
        formatting.section(
            lines(
                [
                    ("Customer", named_customer(acceptor)),
                    ("Domain", customer_hint(acceptor)),
                    ("Product", event_product(event.get("detail") or {})),
                    ("Offer", named_offer(offer)),
                    ("Reason", status),
                ]
            )
            or "_(no agreement detail in event)_"
        ),
        trace(event, id_tag(agreement.get("id"))),
    ]
    return f"{headline}: account {acceptor or '-'}", blocks


def license_blocks(emoji, headline, event):
    detail = event.get("detail", {})
    acceptor = (detail.get("acceptor") or {}).get("accountId", "")
    agreement_id = (detail.get("agreement") or {}).get("id", "")
    license_arn = (detail.get("license") or {}).get("arn", "")

    body = lines(
        [
            ("Customer", named_customer(acceptor)),
            ("Domain", customer_hint(acceptor)),
            ("Product", event_product(detail)),
            ("License", id_tag(tail(license_arn))),
        ]
    )

    return [
        formatting.header(f"{emoji} {with_customer(headline, acceptor)}"),
        formatting.section(body or "_(no license detail in event)_"),
        trace(event, id_tag(agreement_id)),
    ]


def format_license_updated(event):
    return "License updated", license_blocks("🔑", "License updated", event)


def format_license_deprovisioned(event):
    # No channel mention: deprovisioning is the normal consequence of a
    # cancellation, not a fault. Two @here pings fired for routine subscribe /
    # cancel churn on 2026-08-10 before this was dropped.
    return "License deprovisioned", license_blocks("⚠️", "License deprovisioned", event)


def instant(value):
    """A timezone-aware UTC datetime from an event timestamp, or None.

    The tzinfo is forced rather than trusted. Both timestamps on a change set
    outcome carry `Z` today, but subtracting a naive datetime from an aware one
    raises `TypeError`, which would escape a card and fail the invocation —
    EventBridge would then retry an event whose card had already posted. A
    duration is the least important thing on the card; it must not be able to
    duplicate one.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def took(detail):
    """`17 s` / `2 min` between a change set starting and resolving."""
    began, ended = instant(detail.get("StartTime")), instant(detail.get("EndTime"))
    if not (began and ended):
        return ""
    seconds = int((ended - began).total_seconds())
    if seconds < 0:
        return ""
    return f"{seconds} s" if seconds < 90 else f"{round(seconds / 60)} min"


def format_change_set_succeeded(event):
    """The outcome event names no product, so the entity comes from the API.

    All the event carries is an id and the string "Update product information",
    which is what every product edit is called. `DescribeChangeSet` is what turns
    that into a card naming the listing that changed.
    """
    detail = event.get("detail", {})
    name = detail.get("ChangeSetName", "-")
    described = change_sets.describe(detail.get("ChangeSetId"))
    product, changed = change_sets.from_described(described)

    headline = "✅ Change set succeeded"
    title = change_sets.headline_name(product)
    blocks = [
        formatting.header(f"{headline} — {title}" if title else headline),
        formatting.section(
            lines(
                [
                    ("Product", product),
                    ("Changed", changed),
                    ("Change set", name),
                    ("Took", took(detail)),
                ]
            )
            or f"*{name}*"
        ),
        trace(event, id_tag(detail.get("ChangeSetId"))),
    ]
    return f"Change set succeeded: {title or name}", blocks


def format_change_set_failed(event):
    """The one card here that pages the channel, so it must say what broke.

    It used to read `Failure code: CLIENT_ERROR` and an empty `Detail:` line: the
    formatter looked for `ErrorDetailList` on the event, but AWS puts it on the
    individual changes inside `DescribeChangeSet`, never on the event. So the
    alert said only that something had gone wrong, and the reason — two
    promotional media URLs AWS could not reach — was one API call away.
    """
    detail = event.get("detail", {})
    name = detail.get("ChangeSetName", "-")
    described = change_sets.describe(detail.get("ChangeSetId"))
    product, changed = change_sets.from_described(described)
    reasons = change_sets.errors(described)

    headline = "❌ Change set FAILED"
    title = change_sets.headline_name(product)
    body = lines(
        [
            ("Product", product),
            ("Changing", changed),
            ("Change set", name),
            ("Failure code", detail.get("FailureCode", "")),
        ]
    )
    if reasons:
        body += "\n*Errors:*\n" + "\n".join(f"• {reason}" for reason in reasons)

    blocks = [
        formatting.header(f"{headline} — {title}" if title else headline),
        formatting.section(f"{SLACK_ALERT_MENTION}\n{body}"),
        trace(event, id_tag(detail.get("ChangeSetId"))),
    ]
    return f"Change set FAILED: {title or name}", blocks


def format_agreement_ending(event):
    """An agreement approaching its end date.

    The Proposer variant is a customer's subscription lapsing — churn risk worth
    chasing. The Acceptor variant is one of *our own* subscriptions expiring.
    Very different actions, so they get different headlines.
    """
    agreement, acceptor, offer = agreement_parts(event)
    resources = event.get("resources") or []
    agreement_id = agreement.get("id") or (tail(resources[0]) if resources else "")
    we_are_buyer = event.get("detail-type", "").endswith("- Acceptor")

    emoji, headline = (
        ("⏳", "Our own subscription ending soon")
        if we_are_buyer
        else ("⏳", "Customer subscription ending soon")
    )
    blocks = [
        formatting.header(f"{emoji} {with_customer(headline, acceptor)}"),
        formatting.section(
            lines(
                [
                    ("Customer" if not we_are_buyer else "Seller", named_customer(acceptor)),
                    # Only for the Proposer variant: on an Acceptor event the
                    # account is our own, and our domain under a "Seller" label
                    # would read as though it named the other party.
                    ("Domain", "" if we_are_buyer else customer_hint(acceptor)),
                    ("Product", event_product(event.get("detail") or {})),
                    ("Offer", named_offer(offer)),
                    ("Ends", formatting.day(agreement.get("endTime"))),
                ]
            )
            or f"*Agreement:* {id_tag(agreement_id)}"
        ),
        trace(event, id_tag(agreement_id)),
    ]
    return f"{headline}: {agreement_id or '-'}", blocks


def format_offer_released(event):
    resources = event.get("resources") or []
    offer_id = tail(resources[0]) if resources else ""
    blocks = [
        formatting.header("🏷️ Offer released"),
        formatting.section(f"*Offer:* {named_offer(offer_id)}" if offer_id else "_(no offer in event)_"),
        trace(event),
    ]
    return f"Offer released: {offer_id or '-'}", blocks


def format_private_offer_available(event):
    """An offer made to *us*, which is the opposite direction to everything else.

    `aws.discovery-marketplace` reports the buying side: `sellerOfRecord` names
    the seller, the product is theirs, and the offer id belongs to their
    catalogue. So every name comes out of the payload — our own feeds know
    nothing about any of it, and `named_offer()` would return a bare id while
    looking like it had tried. Same reading rule as the `- Acceptor` variants:
    check who is on which side before writing a headline.

    Measured on the one example in the log group, which is why the headline says
    plainly who it is for rather than inferring anything cleverer.
    """
    detail = event.get("detail") or {}
    offer = detail.get("offer") or {}
    product = detail.get("product") or {}

    seller = ((detail.get("sellerOfRecord") or {}).get("name") or "").strip()
    title = (product.get("title") or "").strip()
    name = (offer.get("name") or "").strip()
    offer_id = (offer.get("id") or "").strip()

    body = lines(
        [
            ("Seller", seller),
            ("Product", event_product(detail)),
            ("Offer", f"{name} ({id_tag(offer_id)})" if name else id_tag(offer_id)),
            ("Expires", formatting.day(offer.get("expirationDate", ""))),
        ]
    )
    headline = "📬 Private offer available to us"
    if title:
        headline = f"{headline} — {title}"

    blocks = [
        formatting.header(headline),
        formatting.section(body or "_carries no offer we recognise_"),
        trace(event),
    ]
    return f"Private offer available to us: {title or offer_id or '-'}", blocks


def format_change_set_started(event):
    """A submitted product edit, named.

    Everything here is in the payload already — the entity and its revision, the
    change types, and `ProductTitle` inside `detailsDocument`, which names even a
    listing too new to have a `ProductFeed` row. The old card printed the actor,
    the literal string "Update product information" and the time, which is the
    same card for every product in the catalogue.

    This is the parent the outcome replies to, and for a change set that stalls
    it is the only card there will ever be.
    """
    detail = event.get("detail", {})
    product, changed = change_sets.from_start_event(detail)

    headline = "⏳ Change set submitted"
    title = change_sets.headline_name(product)
    blocks = [
        formatting.header(f"{headline} — {title}" if title else headline),
        formatting.section(
            lines(
                [
                    ("Product", product),
                    ("Changing", changed),
                    ("Change set", (detail.get("requestParameters") or {}).get("changeSetName")),
                    ("Submitted by", actor((detail.get("userIdentity") or {}).get("arn"))),
                ]
            )
        ),
        trace(event, id_tag(started_change_set_id(detail))),
    ]
    return f"Change set submitted: {title or 'product update'}", blocks


def started_change_set_id(detail):
    """The id `StartChangeSet` minted, which the outcome event arrives keyed by."""
    return ((detail.get("responseElements") or {}).get("changeSetId") or "").strip()


def format_cloudtrail_write(event):
    detail = event.get("detail", {})
    event_name = detail.get("eventName", "-")
    if event_name == "StartChangeSet":
        return format_change_set_started(event)

    change_set_name = (detail.get("requestParameters") or {}).get("changeSetName")
    blocks = [
        formatting.header(f"🛠 Marketplace API write: {event_name}"),
        formatting.section(
            lines(
                [
                    ("Actor", actor((detail.get("userIdentity") or {}).get("arn"))),
                    ("Change set", change_set_name),
                    ("At", formatting.minute(detail.get("eventTime") or event.get("time"))),
                ]
            )
        ),
        trace(event),
    ]
    return f"Marketplace API write: {event_name}", blocks


def format_generic(event):
    """Fallback for a detail-type we have never seen.

    New types appear without warning — `Purchase Agreement Ending` on 2026-08-11,
    `Purchase Agreement Advisory Issued` on 2026-08-17 — and the old fallback
    printed a bare ARN. Pulling the shapes every marketplace event shares means
    an unmapped type still reads usefully on the day it first arrives, instead of
    waiting for someone to notice and add a formatter.
    """
    detail_type = event.get("detail-type", "Unknown")
    detail = event.get("detail") or {}
    agreement = detail.get("agreement") or {}
    resources = event.get("resources") or []
    agreement_id = (agreement.get("id") or "").strip() or (tail(resources[0]) if resources else "")
    acceptor = (detail.get("acceptor") or {}).get("accountId", "")

    body = lines(
        [
            ("Customer", named_customer(acceptor)),
            ("Domain", customer_hint(acceptor)),
            ("Product", event_product(detail)),
            ("Offer", named_offer((detail.get("offer") or {}).get("id", ""))),
            ("Status", agreement.get("status", "")),
            # No `Agreement:` line: `trace()` already puts the id in the footer,
            # and printing it twice is something no mapped formatter does.
            ("Resource", id_tag(resources[0]) if resources and not agreement_id else ""),
        ]
    )
    blocks = [
        formatting.header(f"ℹ️ {with_customer(detail_type, acceptor)}"),
        formatting.section(body or f"_{detail_type} carries no detail we recognise_"),
        trace(event, id_tag(agreement_id)),
    ]
    return detail_type, blocks


FORMATTERS = {
    "Purchase Agreement Created - Proposer": format_agreement_created,
    "Purchase Agreement Ended - Proposer": format_agreement_ended,
    "Purchase Agreement Ending - Proposer": format_agreement_ending,
    "Purchase Agreement Ending - Acceptor": format_agreement_ending,
    "License Updated - Manufacturer": format_license_updated,
    "License Deprovisioned - Manufacturer": format_license_deprovisioned,
    "Change Set Succeeded": format_change_set_succeeded,
    "Change Set Failed": format_change_set_failed,
    "Offer Released": format_offer_released,
    "Private Offer Available": format_private_offer_available,
    "AWS API Call via CloudTrail": format_cloudtrail_write,
}


# The outcome of a change set replies to the card that announced its submission,
# so one product edit reads as one item instead of two unrelated ones. The reply
# is still sent to the channel — `notify.post()` does that for every threaded
# message — so the thread supplies the context without hiding the result.
THREADED_UNDER_START = {"Change Set Succeeded", "Change Set Failed"}


# One agreement is one thread. A single purchase emits a burst — the sale, the
# licence that provisions it, the buyer's eligibility level, and an `Ending`
# warning a day later — and the channel showed that as three or four unrelated
# top-level cards. Every card after the first now replies to the card that opened
# the agreement, which `event_cards` has held all along for the data feeds
# consumer's benefit: the events stack wrote that table and never read it.
#
# Measured over all 131 events in the log group: 88 carry an agreement id across
# 32 agreements, and 24 of those emit more than one event. Gaps inside a burst
# run 1–80 s, with two bursts reaching 25 h, so a pointer written by the first
# card is there to be read by every later one.
#
# **Four of those 24 bursts contain a same-second pair and cannot be threaded.**
# Separate invocations both read the pointer before either writes it, so both
# post top-level — the `Created - Proposer`/`- Acceptor` twins of our own test
# purchases, and the eligibility card that `SILENT_DETAIL_TYPES` now withholds
# anyway. Ordering them would mean claiming the thread *before* posting and
# making the loser wait for the winner's `ts`, which puts a DynamoDB poll in
# front of a notification. Not worth it: the notification is the product, and the
# residue is twin cards that restate each other.
def event_agreement_id(event):
    """The agreement an event is about, which is the thread it belongs in.

    `Offer Released` and the CloudTrail writes carry no agreement and get none —
    an offer edit is not part of any one subscription's story, and a change set
    outcome already threads under its own submission card.
    """
    agreement_id = ((event.get("detail", {}).get("agreement") or {}).get("id") or "").strip()
    if agreement_id:
        return agreement_id
    for resource in event.get("resources") or []:
        identifier = tail(resource)
        if identifier.startswith("agmt-"):
            return identifier
    return ""


# Types that reach the log group and nothing else. `Purchase Agreement Buyer
# Eligibility Updated - Manufacturer` lands in the same second as the sale it
# belongs to and restates it line for line — customer, domain, product, offer,
# agreement — while the one fact it carries that the sale card does not,
# `eligibilityLevel`, is a level nobody acts on. It is also the card that cannot
# be threaded, because it ties with the sale. Logging without posting keeps the
# log group authoritative about what AWS sends and the channel at one card per
# business action. Promote it to `FORMATTERS` if the level ever starts mattering.
#
# `Listing Available` is here for the same reason one step removed: it arrived in
# the same second as the `Private Offer Available` for the same offer and carries
# strictly less — the same product and offer id, without the offer's name or its
# publish date. One thing, one card, and the one that survives is the one that
# can name it. Note this rests on a single observation: if a `Listing Available`
# is ever seen without its twin, it is announcing something nothing else does,
# and this line is what to revisit.
SILENT_DETAIL_TYPES = {
    "Purchase Agreement Buyer Eligibility Updated - Manufacturer",
    "Listing Available",
}


def card_subjects(event):
    """(kind, identifier) for everything a card was about, for the pointer table.

    The next morning's feed rows restate the same fact and join back on exactly
    these ids: `AgreementFeed`/`AgreementTermFeed` on `agreement_id`, the three
    offer feeds on `offer_id`, `AddressFeed` on the account. All of them are
    100% traceable to an earlier event when measured over 30 days, which is why
    these three kinds and no others are recorded.
    """
    detail = event.get("detail") or {}
    agreement = detail.get("agreement") or {}
    resources = event.get("resources") or []
    # `Offer Released` puts the offer in `resources`, not in `detail.offer`.
    resource_ids = [tail(resource) for resource in resources]

    subjects = [
        (event_cards.ACCOUNT, (detail.get("acceptor") or {}).get("accountId", "")),
        (event_cards.AGREEMENT, agreement.get("id", "")),
        (event_cards.OFFER, (detail.get("offer") or {}).get("id", "")),
    ]
    for identifier in resource_ids:
        if identifier.startswith("agmt-"):
            subjects.append((event_cards.AGREEMENT, identifier))
        elif identifier.startswith("offer-"):
            subjects.append((event_cards.OFFER, identifier))

    seen, unique = set(), []
    for kind, identifier in subjects:
        identifier = (identifier or "").strip()
        if identifier and (kind, identifier) not in seen:
            seen.add((kind, identifier))
            unique.append((kind, identifier))
    return unique


# Detail-types that say something about a *customer* and therefore belong in the
# CRM. The `- Acceptor` variants are deliberately absent: those arrive for
# agreements Perfsys itself purchased, so the account in them is our own and
# recording it as a buyer would put our own company on our own customer list.
# CloudTrail writes are absent for the same kind of reason — they name the
# employee who edited a listing, not anybody who bought it.
CRM_EVENTS = {
    "Purchase Agreement Created - Proposer",
    "Purchase Agreement Ended - Proposer",
    "Purchase Agreement Ending - Proposer",
    "License Updated - Manufacturer",
    "License Deprovisioned - Manufacturer",
}

# The one event that establishes somebody as a customer, rather than reporting on
# an existing one. A renewal arrives as this type too, with `intent=RENEW`, which
# is still a purchase — `_updates()` keeps the earliest date either way.
SUBSCRIPTION_EVENT = "Purchase Agreement Created - Proposer"


def sync_company(event):
    """Record what this event says about the buyer on their HubSpot company.

    Only the lifecycle facts, because only those are joinable: EventBridge
    carries no money at all, so revenue cannot come from here, and it cannot
    safely come from the feeds either — see `hubspot` for why.

    Plain values, not the card's rendered ones. A card wraps identifiers in code
    spans and appends them to titles because a Slack reader needs both; a CRM
    property wants the bare fact.
    """
    detail_type = event.get("detail-type", "")
    if detail_type not in CRM_EVENTS:
        return None

    detail = event.get("detail") or {}
    agreement, acceptor, offer = agreement_parts(event)
    account_id = (acceptor or "").strip()
    if not account_id:
        return None

    stamp = (event.get("time") or "").strip()
    fields = {
        hubspot.LAST_EVENT: detail_type,
        hubspot.LAST_EVENT_DATE: stamp,
        # The hashed id is what every feed row carries, so storing it is what
        # makes a record traceable back to the data this came from.
        hubspot.SOURCE_REF: lookups.hashed_account_id(account_id),
    }
    if detail_type == SUBSCRIPTION_EVENT:
        fields[hubspot.IS_CUSTOMER] = "true"
        fields[hubspot.FIRST_SUBSCRIPTION] = stamp[:10]

    product = detail.get("product") or {}
    title = (product.get("title") or "").strip() or lookups.product_title(
        (product.get("code") or "").strip()
    )

    return hubspot.record(
        account_id,
        domain=hubspot.preferred_domain(lookups.customer_domains(account_id)),
        name=lookups.company_name(account_id),
        fields=fields,
        lists={
            hubspot.AGREEMENTS: [(agreement.get("id") or "").strip()],
            hubspot.OFFERS: [(offer or "").strip()],
            hubspot.PRODUCTS: [title],
        },
    )


def report_sync(result, thread_ts):
    """Reply to the card with what the CRM did, when that is worth saying.

    A reply rather than a line on the card itself, because the card is already
    posted by the time this runs — and it runs last on purpose, so that a slow or
    unreachable HubSpot can never delay or cost the notification.

    **Most events say nothing here.** `hubspot.notable()` keeps creates, genuine
    changes and failures; it drops the `last_event` timestamp advancing, which
    moves on every single customer event. Announcing that would put a Slack
    message against every card in the channel to report that a database row was
    touched — the noise this repository keeps measuring its way out of.
    """
    line = hubspot.summary_line(result)
    if not line:
        return False
    post("HubSpot sync", [formatting.section(line)], thread_ts=thread_ts or None)
    return True


def outcome_change_set_id(event):
    """The change set an event resolves, or "" when it is not an outcome event."""
    if event.get("detail-type") not in THREADED_UNDER_START:
        return ""
    return ((event.get("detail") or {}).get("ChangeSetId") or "").strip()


def handler(event, context):
    try:
        lookups.reset()
        detail_type = event.get("detail-type", "Unknown")
        detail = event.get("detail") or {}
        if detail_type in SILENT_DETAIL_TYPES:
            print(f"Event '{detail_type}' is silent; logged and not posted.")
            return {"statusCode": 200, "body": "ok"}

        formatter = FORMATTERS.get(detail_type, format_generic)
        fallback, blocks = formatter(event)

        # Empty whenever this is not a change set outcome, and also when the start
        # card has not been recorded — a change set can fail three seconds after it
        # begins, which is quicker than the start card's own invocation. Falling
        # back to an unthreaded card costs the grouping, never the notification.
        # Failing that, the card that opened this agreement, so a purchase and the
        # licence and renewal events that follow it read as one item.
        thread_ts = change_sets.thread_for(outcome_change_set_id(event)) or event_cards.thread_for(
            event_cards.AGREEMENT, event_agreement_id(event)
        )
        ts = post(fallback, blocks, thread_ts=thread_ts or None)
        print(f"Event '{detail_type}' sent to Slack.")

        # Last, and after the message is already accepted: remembering a card so a
        # later one can thread under it must never be able to cost us the
        # notification. Swallowed here as well as inside the modules, because an
        # unforeseen failure escaping into the caller would mark the invocation
        # failed and have EventBridge retry a message that was already posted.
        try:
            # The agreement keeps the thread's root, not this card: a pointer at
            # a reply would make the next card in the burst a reply to a reply,
            # and would leave tomorrow's feed rows hanging off the licence update
            # rather than off the sale a reader actually remembers.
            #
            # The account and the offer are written by several agreements — one
            # buyer purchases repeatedly, and auto-renew mints a fresh agreement
            # every month — and each card knows only its own thread. So they move
            # forward only: a newer thread wins whoever writes it and in whatever
            # order, an older one never does, and a gap left by a swallowed write
            # is filled by whoever arrives and corrected by the next newer card.
            # `remember_forward()` carries the three ways last-write-wins failed
            # here.
            anchor = thread_ts or ts
            for kind, identifier in card_subjects(event):
                if kind == event_cards.AGREEMENT:
                    event_cards.remember(kind, identifier, anchor, detail_type)
                else:
                    event_cards.remember_forward(kind, identifier, anchor, detail_type)
            if detail.get("eventName") == "StartChangeSet":
                change_sets.remember(started_change_set_id(detail), ts)
        except Exception as error:
            print(f"Could not remember card for '{detail_type}': {error}")

        # Also last, and for the same reason: a CRM write reaches a third party
        # over the network and is by far the likeliest thing here to be slow or
        # unavailable. It must never be able to fail an invocation whose message
        # Slack has already accepted, because EventBridge would retry it and
        # post the card twice.
        try:
            report_sync(sync_company(event), ts)
        except Exception as error:
            print(f"Could not sync '{detail_type}' to HubSpot: {error}")

        return {"statusCode": 200, "body": "ok"}
    except Exception as e:
        print(f"Error sending event to Slack: {e}")
        return {"statusCode": 500, "body": f"Error: {e}"}

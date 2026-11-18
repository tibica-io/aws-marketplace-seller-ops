"""Slack Block Kit builders and value formatters shared by the feed cards."""

import re
from datetime import datetime

# Deep links per offer/agreement are not documented: the Management Portal now
# redirects to the unified Partner Central console, so only the entry point is
# guaranteed to resolve. Full identifiers go in the message instead, ready to paste.
PORTAL_URL = "https://aws.amazon.com/marketplace/management/"

CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}

# AWS uses year 9999 for "perpetual" on agreements and offers.
PERPETUAL_PREFIX = "9999"

FEED_LABELS = {
    "AccountFeed_V1": ("👤", "Customer accounts"),
    "AddressFeed_V1": ("📍", "Customer addresses"),
    "AgreementChargeFeed_V1": ("💵", "Agreement charges"),
    "AgreementFeed_V1": ("🤝", "Agreements"),
    "AgreementTermFeed_V1": ("📜", "Agreement terms"),
    "BillingEventFeed_V1": ("💰", "Billing events"),
    "DailyUsageFeed_V1": ("📈", "Daily usage"),
    "LegacyIdMappingFeed_V1": ("🔀", "Legacy id mappings"),
    "OfferFeed_V1": ("🏷️", "Offers"),
    "OfferProductFeed_V1": ("🔗", "Offer products"),
    "OfferTargetFeed_V1": ("🎯", "Offer targets"),
    "ProductFeed_V1": ("📦", "Products"),
    "TaxItemFeed_V1": ("🧾", "Tax items"),
}

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def feed_emoji(feed_type):
    return FEED_LABELS.get(feed_type, ("📄", ""))[0]


def feed_label(feed_type):
    """Human name for a feed, falling back to the raw feed type."""
    return FEED_LABELS.get(feed_type, ("", feed_type))[1] or feed_type


def money(amount, currency):
    """`1200.000000` + `USD` -> `$1,200.00`; unparseable input is passed through."""
    if amount in (None, ""):
        return ""
    try:
        value = float(amount)
    except ValueError:
        return f"{amount} {currency}".strip()

    symbol = CURRENCY_SYMBOLS.get((currency or "").strip().upper(), "")
    sign = "-" if value < 0 else ""
    if symbol:
        return f"{sign}{symbol}{abs(value):,.2f}"
    return f"{sign}{abs(value):,.2f} {currency}".strip()


def is_zero(amount):
    try:
        return float(amount) == 0
    except (TypeError, ValueError):
        return False


def day(value):
    """`2026-08-10T11:08:08Z` -> `10 Aug 2026`; the year-9999 sentinel means perpetual."""
    if not value:
        return ""
    if value.startswith(PERPETUAL_PREFIX):
        return "no end date"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value[:10]
    return f"{parsed.day} {parsed:%b %Y}"


def month_name(period):
    """`2026-08` -> `August 2026`, for a card that reports on a whole month."""
    try:
        parsed = datetime.strptime(period[:7], "%Y-%m")
    except (TypeError, ValueError):
        return period or ""
    return f"{parsed:%B %Y}"


def minute(value):
    """`2026-08-16T15:37:52Z` -> `16 Aug 2026 15:37 UTC`, for event timestamps.

    Takes a `datetime` as well as a string. Every caller today passes a string —
    feed CSVs and EventBridge payloads are JSON — but an API response is a
    plausible future caller and botocore returns real datetimes for most
    timestamp fields. `value.replace("Z", …)` on a datetime reaches
    `datetime.replace`, which takes keyword arguments, so the failure would be a
    `TypeError` deep inside a card rather than anything legible.
    """
    if not value:
        return ""
    if isinstance(value, datetime):
        return f"{value.day} {value:%b %Y %H:%M} UTC"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return value
    return f"{parsed.day} {parsed:%b %Y %H:%M} UTC"


def humanize(value):
    """`FreeTrialPricingTerm` / `LISTING_FEE` -> `Free trial pricing` / `Listing fee`."""
    if not value:
        return ""
    text = value.replace("_", " ")
    text = _CAMEL_BOUNDARY.sub(" ", text)
    words = [word for word in text.split() if word.lower() != "term"]
    if not words:
        return value
    spaced = " ".join(words)
    return spaced[0].upper() + spaced[1:].lower()


def header(text):
    return {"type": "header", "text": {"type": "plain_text", "text": text[:150], "emoji": True}}


def section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}}


def context(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:3000]}]}

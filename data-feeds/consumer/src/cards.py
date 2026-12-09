"""One Slack section per feed record: a name-led first line, details second.

Every card follows the same shape so the channel reads consistently:

    *Who or what it is*
    status · dates · money · `actionable-id`

Opaque hashes (billing_event_id, tax_item_id, term_id, address_id) are dropped —
nobody can act on them. Identifiers that can be pasted into the portal or an API
call (agmt-, offer-, prod-, AWS account ids) are shown in full.
"""

import formatting
import lookups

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

ACTION_LABELS = {
    "COLLECTED": "Collected",
    "DISBURSED": "Disbursed",
    "FORGIVEN": "Forgiven",
    "INVOICED": "Invoiced",
    "REFUNDED": "Refunded",
}

TRANSACTION_LABELS = {
    "AWS_REV_SHARE": "AWS fee",
    "DISBURSEMENT": "payout to bank",
    "SELLER_REV_SHARE": "seller revenue",
}

POLARITY_LABELS = {
    "PositiveTargeting": "targeted",
    "NegativeTargeting": "excluded",
}

# The AWS entity behind a sale, which decides the buyer's tax treatment as well
# as our own. `AWS_INC` and anything else means the buyer is outside the EU.
EU_BROKER = "AWS_EUROPE"


def _card(title, details):
    """Assemble the two-line card, dropping details that resolved to nothing."""
    body = " · ".join(detail for detail in details if detail)
    return f"*{title}*\n{body}" if body else f"*{title}*"


def _id(value):
    value = (value or "").strip()
    return f"`{value}`" if value else ""


def _customer_label(account_ref):
    """A buyer for a card's first line: the company name, else the account id.

    `lookups.customer()` cannot be used here. It falls back to the bare account
    id so a headline is never empty, and in bold that reads as the company's
    name — four cards in one morning announced a sale to *012345678901*.

    But dropping the id for a placeholder is the opposite mistake. ~47% of
    buyers have no `company_name` and never will, so "Unnamed customer" alone
    would make every one of those cards identical in the one line the channel
    is scanned by, and the id is the only thing that tells two of them apart.
    So both: the placeholder says the name is missing, and the id in a code
    span is an identifier rather than a name. `named_customer()` in the events
    stack draws the same distinction with the same backticks.

    Empty when the account resolves to nothing at all, so callers keep their
    own fallback for a card that is not about a customer.
    """
    name = lookups.company_name(account_ref)
    if name:
        return name
    account_id = lookups.aws_account_id(account_ref)
    return f"Unnamed customer {_id(account_id)}" if account_id else ""


def _agreement_title(agreement_id, fallback):
    """"<buyer> — <offer>" for an agreement id, as far as each resolves.

    Terms and charges carry nothing but `agreement_id`, so the buyer has to be
    reached through the agreement. Composed here rather than in
    `lookups.agreement_label()` because the fallback carries Slack markup, and
    `lookups` is read by the CRM sync and the reports too.
    """
    acceptor, offer = lookups.agreement_parties(agreement_id)
    parts = [_customer_label(acceptor), offer]
    return " — ".join(part for part in parts if part) or fallback


def _billing_label(row):
    """What a billing line actually is, from `transaction_type` + `charge_side`.

    `transaction_type` alone is not enough. `AWS_TAX_SHARE` is tax we pay on the
    AWS fee when `charge_side` is BUYING, but tax charged to the *buyer* when it
    is SELLING — and that one never touches our balance (`balance_impacting` 0),
    so calling it a tax share overstated revenue by the VAT amount.

    **The buyer's tax is not always VAT, and `broker_id` is what says so.** A
    US-domiciled buyer is taxed `Sales`/`SellerUse` per `TaxItemFeed_V1`: one real
    line read `-€85.80 buyer VAT` for what is 8.25% Texas sales and use tax, split
    across a state, a city and a transit authority. The true label lives in a feed
    the consumer does not read, but the entity behind the sale is on the row
    already, and it separates the two populations cleanly in all observed history
    — every `AWS_EUROPE` buyer tax row is EU VAT (BE 21%, DE 19%, DK 25%) and the
    only non-EU one is the Texas buyer. A non-committal "buyer tax" is the honest
    answer where we cannot tell, and never claims VAT that was never charged.
    """
    transaction_type = (row.get("transaction_type") or "").strip()
    if transaction_type in ("AWS_TAX_SHARE", "SELLER_TAX_SHARE"):
        if (row.get("charge_side") or "").strip() == "BUYING":
            return "tax on AWS fee"
        kind = "VAT" if (row.get("broker_id") or "").strip() == EU_BROKER else "tax"
        suffix = "" if (row.get("balance_impacting") or "").strip() == "1" else " (not your balance)"
        return f"buyer {kind}{suffix}"
    return TRANSACTION_LABELS.get(
        transaction_type, formatting.humanize(transaction_type).lower()
    )


def is_fee_tax(row):
    """A tax line on AWS's own listing fee — what `_billing_label` calls "tax on AWS fee".

    This is the only billing line that produces a reclaimable input VAT position,
    so it is the one worth chasing a document for. It needs all four conditions:
    a tax transaction type, on the BUYING side (we are the payer, not the buyer),
    balance impacting (the other emissions of the same movement are not real), and
    a non-zero amount (a zero-value credit note carries no tax to claim).
    """
    return (
        (row.get("transaction_type") or "").strip() in ("AWS_TAX_SHARE", "SELLER_TAX_SHARE")
        and (row.get("charge_side") or "").strip() == "BUYING"
        and (row.get("balance_impacting") or "").strip() == "1"
        and not formatting.is_zero(row.get("amount"))
    )


def fee_tax_invoices(rows):
    """invoice_id -> the taxed fee rows on it, for every 'tax on AWS fee' in a delivery.

    Keyed by invoice because the document is per invoice. In this account each fee
    invoice has carried exactly one line item, but grouping means a multi-line
    invoice yields one attachment rather than a duplicate per line.
    """
    invoices = {}
    for row in rows:
        if is_fee_tax(row):
            invoices.setdefault((row.get("invoice_id") or "").strip(), []).append(row)
    invoices.pop("", None)
    return invoices


def _amount_of(row):
    try:
        return float(row.get("amount") or 0)
    except ValueError:
        return 0.0


def _is_buyer_tax(row):
    """Tax AWS charged the buyer: never our income, never our liability."""
    return (row.get("transaction_type") or "").strip() in (
        "AWS_TAX_SHARE",
        "SELLER_TAX_SHARE",
    ) and (row.get("charge_side") or "").strip() == "SELLING"


def _billing_amounts(rows, negate=False):
    """`$400.00 seller revenue · -$12.00 AWS fee`, biggest line first.

    On a payout the feed's signs are inverted from the reader's point of view —
    revenue leaves the AWS balance as -400 and the fee returns as +12 — so the
    disbursement card negates them to read as the build-up of the cash received.

    **A buyer tax line is shown unsigned, because AWS does not sign it
    consistently.** EU VAT arrives positive (+456.00 DE, +84.00 BE, +235.00 DK)
    and US sales tax negative (-85.80 TX) on rows that are otherwise identical —
    same transaction type, same charge side, both `balance_impacting=0`. A minus
    reads as money off our revenue, which it never is: the tax is charged by AWS
    in its own name under Article 9a, so the sign carries no meaning worth
    printing and one of the two is actively misleading.
    """
    parts = []
    for row in sorted(rows, key=lambda r: abs(_amount_of(r)), reverse=True):
        if _is_buyer_tax(row):
            value = abs(_amount_of(row))
        else:
            value = -_amount_of(row) if negate else _amount_of(row)
        amount = formatting.money(f"{value:.6f}", row.get("currency"))
        if amount:
            parts.append(f"{amount} {_billing_label(row)}".strip())
    return " · ".join(parts)


def _period(row):
    """Service period a billing line covers — the question a payout raises."""
    start = formatting.day(row.get("usage_period_start_date"))
    end = formatting.day(row.get("usage_period_end_date"))
    if start and end:
        return f"period {start} → {end}"
    return ""


def _place(*parts):
    """Join location parts, dropping blanks and repeats (city and region often match)."""
    seen = []
    for part in parts:
        part = (part or "").strip()
        if part and part not in seen:
            seen.append(part)
    return ", ".join(seen)


def account(row):
    aws_id = (row.get("aws_account_id") or "").strip()
    title = lookups.customer(row.get("account_id"))
    if not title or title == aws_id:
        # The id is already on the details line; repeating it as a name says nothing.
        title = "Unnamed customer"
    return _card(
        title,
        [
            f"AWS account `{aws_id}`" if aws_id else "",
            lookups.customer_domain(row.get("account_id")),
            row.get("catalog"),
        ],
    )


def address(row):
    """Who an account belongs to, now that the address naming it has landed.

    An EventBridge card for a first-time buyer can only ever show a bare account
    id: the event carries no name and no domain, and the address arrives ~17 h
    later. This card is the other half of that — it closes the loop by naming the
    account, so it leads with the account id rather than with the company.
    """
    company = (row.get("company_name") or "").strip()
    domain = (row.get("email_domain") or "").strip()
    place = _place(row.get("city"), row.get("state_or_region"), row.get("country_code"))

    account = lookups.account_for_address(row.get("address_id"))
    aws_id = ((account or {}).get("aws_account_id") or "").strip()
    legal = ((account or {}).get("tax_legal_name") or "").strip()

    # A domain is never a name (see the Slack rules in CLAUDE.md), so an unnamed
    # company stays unnamed and the domain sits on the details line.
    name = company or legal
    details = " · ".join(part for part in (_id(aws_id), domain, place) if part)

    if name:
        return f"*{name}*\n{details}" if details else f"*{name}*"
    # With no name the account id *is* the identity, so a pseudo-title like
    # "Account 012345678901" would just repeat the code span underneath it.
    return details or "*Unidentified address*"


def agreement(row):
    title = _customer_label(row.get("acceptor_account_id")) or "Unnamed customer"
    offer = lookups.offer_name(row.get("offer_id"))
    if offer:
        title = f"{title} — {offer}"

    status = (row.get("status") or "").strip()
    period = " → ".join(
        part for part in (formatting.day(row.get("start_time")), formatting.day(row.get("end_time"))) if part
    )
    value = row.get("estimated_agreement_value")
    return _card(
        title,
        [
            f"{STATUS_EMOJI.get(status, 'ℹ️')} {status}" if status else "",
            period,
            "" if formatting.is_zero(value) else formatting.money(value, row.get("currency_code")),
            _id(row.get("agreement_id")),
        ],
    )


def agreement_charge(row):
    title = _agreement_title(row.get("agreement_id"), "Agreement charge")
    amount = formatting.money(row.get("amount"), row.get("currency_code"))
    charged_on = formatting.day(row.get("time"))
    return _card(
        title,
        [amount, f"charged {charged_on}" if charged_on else "", _id(row.get("agreement_id"))],
    )


def agreement_term(row):
    title = _agreement_title(row.get("agreement_id"), "Agreement term")
    return _card(
        title,
        [formatting.humanize(row.get("term_type")), _id(row.get("agreement_id"))],
    )


def billing_event(row):
    action = ACTION_LABELS.get(
        (row.get("action") or "").strip(), formatting.humanize(row.get("action"))
    )
    kind = _billing_label(row)
    amount = formatting.money(row.get("amount"), row.get("currency"))
    title = " ".join(part for part in (action, amount) if part) or "Billing event"
    if kind:
        title = f"{title} — {kind}"

    invoiced = formatting.day(row.get("invoice_date"))
    return _card(
        title,
        [
            lookups.customer(row.get("end_user_account_id")),
            lookups.product_title(row.get("product_id")),
            f"invoice {invoiced}" if invoiced else "",
            _id(row.get("agreement_id")),
        ],
    )


def legacy_mapping(row):
    title = formatting.humanize(row.get("mapping_type")) or "Legacy id mapping"
    return _card(title, [f"`{row.get('legacy_id', '-')}` → `{row.get('new_id', '-')}`"])


def offer(row):
    """An offer with its products and buyers folded in.

    AWS delivers OfferFeed, OfferProductFeed and OfferTargetFeed in separate
    slots, so one new offer used to arrive as three messages half an hour apart.
    Products and targets are attributes of an offer, not events of their own, so
    they are looked up here and those two feeds stay out of the channel.
    """
    name = (row.get("name") or "").strip()
    if not name or name.startswith(lookups.PLACEHOLDER_OFFER_PREFIX):
        name = "Unnamed draft offer"

    offer_id = (row.get("offer_id") or "").strip()
    products = lookups.offer_products(offer_id)
    targets = lookups.offer_targets(offer_id)
    expires = formatting.day(row.get("expiration_date"))
    revision = (row.get("offer_revision") or "").strip()

    if len(targets) > 2:
        buyers = f"{len(targets)} buyer accounts"
    else:
        buyers = ", ".join(targets)

    return _card(
        name,
        [
            ", ".join(products[:2]) + (f" +{len(products) - 2} more" if len(products) > 2 else ""),
            buyers,
            "no expiry" if expires == "no end date" else (f"expires {expires}" if expires else ""),
            f"revision {revision}" if revision else "",
            _id(offer_id),
        ],
    )


def offer_product(row):
    offer_label = lookups.offer_name(row.get("offer_id")) or "Unnamed draft offer"
    product = lookups.product_title(row.get("product_id")) or (row.get("product_id") or "-")
    return _card(f"{offer_label} → {product}", [_id(row.get("offer_id")), _id(row.get("product_id"))])


def offer_target(row):
    title = lookups.offer_name(row.get("offer_id")) or "Unnamed draft offer"
    value = (row.get("value") or "").strip()
    # A bare id here rendered `012345678901 (`012345678901`)` — the same double
    # print the events handler's `named_customer()` was fixed for.
    target = lookups.company_name(value)
    polarity = POLARITY_LABELS.get((row.get("polarity") or "").strip(), "")
    return _card(
        title,
        [
            f"{target} (`{value}`)" if target else f"`{value}`" if value else "",
            polarity or formatting.humanize(row.get("target_type")),
            _id(row.get("offer_id")),
        ],
    )


def product(row):
    title = (row.get("title") or "").strip() or "Untitled product"
    code = (row.get("product_code") or "").strip()
    return _card(
        title,
        [_id(row.get("product_id")), f"code `{code}`" if code else "", row.get("catalog")],
    )


def _money_if_nonzero(amount, currency):
    """Formatted money, or "" for a blank or zero figure.

    `formatting.money("0.00000000000", "")` is truthy and renders as a bare
    `0.00`, which is how a tax row with nothing in it produced the card
    `*Tax item on 0.00*`.
    """
    if not (amount or "").strip() or formatting.is_zero(amount):
        return ""
    return formatting.money(amount, currency)


TAX_AMOUNT_FIELDS = (
    ("tax_amount", "tax_currency"),
    ("taxable_amount", "tax_currency"),
    ("legal_amount", "legal_currency"),
)


def _has_tax_figure(row):
    """Skip tax rows with no tax, no taxable base and no legal amount."""
    return any(_money_if_nonzero(row.get(a), row.get(c)) for a, c in TAX_AMOUNT_FIELDS)


def tax_item(row):
    tax = _money_if_nonzero(row.get("tax_amount"), row.get("tax_currency"))
    taxable = _money_if_nonzero(row.get("taxable_amount"), row.get("tax_currency"))
    # Some rows carry no tax figure at all, only a local-currency legal amount.
    # That is not the tax, so it is labelled rather than presented as one.
    legal = _money_if_nonzero(row.get("legal_amount"), row.get("legal_currency"))

    title = f"Tax {tax}" if tax else "Tax item"
    if taxable:
        title = f"{title} on {taxable}"

    place = _place(row.get("taxed_customer_city"), row.get("taxed_customer_country"))
    invoiced = formatting.day(row.get("invoice_date"))
    return _card(
        title,
        [
            lookups.company_name(row.get("taxed_customer_account_id")) or place,
            f"legal amount {legal}" if legal and not tax else "",
            formatting.humanize(row.get("tax_calculation_reason_code")),
            f"invoice {invoiced}" if invoiced else "",
        ],
    )


def generic(row):
    """Fallback for a feed with no card of its own, or a row that broke one."""
    skip = {"valid_from", "insert_date", "update_date", "delete_date"}
    pairs = [f"{key} `{value}`" for key, value in row.items() if key not in skip and value]
    return " · ".join(pairs[:6]) or "_(empty record)_"


RENDERERS = {
    "AccountFeed_V1": account,
    "AddressFeed_V1": address,
    "AgreementChargeFeed_V1": agreement_charge,
    "AgreementFeed_V1": agreement,
    "AgreementTermFeed_V1": agreement_term,
    "BillingEventFeed_V1": billing_event,
    "LegacyIdMappingFeed_V1": legacy_mapping,
    "OfferFeed_V1": offer,
    "OfferProductFeed_V1": offer_product,
    "OfferTargetFeed_V1": offer_target,
    "ProductFeed_V1": product,
    "TaxItemFeed_V1": tax_item,
}


def render(feed_type, row):
    renderer = RENDERERS.get(feed_type, generic)
    try:
        return renderer(row)
    except Exception as error:
        # One malformed row must not cost us the whole notification.
        print(f"Card rendering failed for {feed_type}: {error}")
        return generic(row)


def _is_named_offer(row):
    """Skip offers still carrying AWS's placeholder name — those are drafts mid-edit."""
    name = (row.get("name") or "").strip()
    return bool(name) and not name.startswith(lookups.PLACEHOLDER_OFFER_PREFIX)


def _identifying_key(row):
    """Sort key picking one canonical address row per account.

    Ties are the trap here. A plain `insert_date <` comparison looks right and
    silently keeps *every* row when several share a timestamp — the backfill
    inserted six addresses for one account at the same instant, and all six
    passed as "the first". Including `address_id` makes the minimum unique, so
    exactly one row per account can ever win.
    """
    return ((row.get("insert_date") or "").strip(), (row.get("address_id") or "").strip())


def _is_first_identification(row):
    """Keep an address only when it is the one that first identifies its account.

    Every other address row is a revision of an address we already had, or a
    second address on an account we could already name. Neither tells us
    anything new, and this card exists only to close the gap on a customer who
    appeared in the channel as a bare account id.

    Relevance is decided separately, by the handler: an identification is only
    posted when there is a stored event card to thread it under. That is a
    stronger test than anything derivable from the feed, because it means we
    genuinely showed the reader an unnamed account and owe them the name.
    """
    address_id = (row.get("address_id") or "").strip()
    if not address_id or not (row.get("insert_date") or "").strip():
        return False

    account = lookups.account_for_address(address_id)
    if not account:
        # Nothing points at this address. AccountFeed lands ~5 h before
        # AddressFeed, so this is not the usual lag — an address we cannot
        # attribute to an account identifies nobody.
        return False

    versions = [
        version
        for candidate in lookups.account_address_ids(account)
        for version in lookups.address_history(candidate)
    ]
    return bool(versions) and _identifying_key(row) == min(_identifying_key(v) for v in versions)


# Rows a feed delivers that are not news. Applied before anything is counted.
ROW_FILTERS = {
    "AddressFeed_V1": _is_first_identification,
    "OfferFeed_V1": _is_named_offer,
    "TaxItemFeed_V1": _has_tax_figure,
}

# Feeds whose rows restate something EventBridge already announced, and the id
# they join back on. Their cards reply to that announcement instead of arriving
# as an unrelated second message hours later.
#
# The list is short because the data makes it short, not because the rest is
# unfinished. Measured over 30 days of events against every feed:
#
# * These three join 100% of the time, with the parent 8–10 h old at the median
#   and never more than 28 h — well inside the pointer table's 30-day TTL.
# * `BillingEventFeed_V1` joins only 21 of 62 rows, and 48% of those parents are
#   already more than 48 h old (one was 179 h). Auto-renew mints a fresh
#   `agreement_id` every month and a charge refers to the agreement being billed,
#   so the "parent" is routinely a card nobody remembers. `DISBURSEMENT` rows
#   carry no agreement id at all.
# * `TaxItemFeed_V1` joins 0 of 21. It has no agreement id, and its account id
#   never appears in an event.
#
# The reason is structural: **EventBridge emits no money events**, so an invoice,
# a tax item or a payout has no antecedent card by construction. ① is the only
# source of money and ② never reports it. Do not extend this map to the money
# feeds — there is nothing on the other end of the join.
#
# Threading groups a card with the event it answers; it does not hide it. Every
# threaded reply is also sent to the channel — `handler.post()` does that for all
# of them — because these threads hang off cards 8–17 h old and nobody scrolls
# back to open one. The thread supplies the context, the broadcast supplies the
# reach.
THREADED_FEEDS = {
    "AgreementFeed_V1": ("agreement", "agreement_id"),
    "AgreementTermFeed_V1": ("agreement", "agreement_id"),
    "OfferFeed_V1": ("offer", "offer_id"),
}

# Feeds consumed only as lookup data. Their deliveries advance the watermark and
# are logged, but never posted: an offer's products and targets are reported as
# part of the offer card instead. A target added later bumps the offer revision,
# which arrives as a new OfferFeed row, so changes are not lost.
SILENT_FEEDS = {
    # Products and targets are attributes of an offer, folded into its card.
    "OfferProductFeed_V1",
    "OfferTargetFeed_V1",
    # An account row carries no name at all — only hashed ids and pointers at the
    # address that does. There is nothing in it a reader could act on.
    "AccountFeed_V1",
    # AddressFeed is deliberately NOT here. It was, on the grounds that an address
    # landing is not news but what makes the news readable. That held until the
    # measurements: a first-time buyer's EventBridge card can only show a bare
    # account id, because the event carries no name and the address arrives ~17 h
    # later, and 43 of 102 address rows never gain a `company_name` at all. So the
    # address landing *is* the only moment we learn who bought something.
    # `_is_first_identification` keeps that to the rows which actually tell us
    # something new — roughly one message every two to three weeks.
}


def aggregate_agreement_terms(rows):
    """One card per agreement listing its term types.

    Terms are contract plumbing — Support, Legal, Renewal, pricing — and a single
    purchase emits one row per term. Rendered individually this was the largest
    and least actionable message in the channel (23 records in one night).
    """
    grouped = {}
    for row in rows:
        grouped.setdefault((row.get("agreement_id") or "").strip(), []).append(row)

    cards = []
    for agreement_id, group in grouped.items():
        types = []
        for row in group:
            term_type = formatting.humanize(row.get("term_type"))
            if term_type and term_type not in types:
                types.append(term_type)
        count = len(types)
        cards.append(
            _card(
                _agreement_title(agreement_id, "Agreement"),
                [f"{count} term{'' if count == 1 else 's'}: {', '.join(types)}", _id(agreement_id)],
            )
        )
    return cards


def _disbursement_card(parent, children):
    """A bank payout with the lines that make it up.

    AWS ships the payout itself as a `DISBURSEMENT` row carrying no agreement and
    no customer — only a reference. Its component lines point back at it through
    `disbursement_billing_event_id`, and those carry the agreement, the customer
    and the service period. Reported separately, a payout is unattributable: a
    USD 385.12 deposit appeared in the channel as a bare "disbursement to bank"
    while the customer it belonged to sat three lines away.
    """
    currency = parent.get("currency")
    try:
        cash = -float(parent.get("amount") or 0)
    except ValueError:
        cash = 0.0
    paid = formatting.money(f"{abs(cash):.6f}", currency)
    verb = "paid to your bank" if cash >= 0 else "reclaimed from your balance"

    detailed = sale_line(children)
    customer = _customer_label(detailed.get("end_user_account_id")) or _agreement_title(
        detailed.get("agreement_id"), ""
    )

    # Both payout identifiers, in code spans so either can be copied with one
    # double-click into a bank reconciliation.
    #
    # `bank_trace_id` is the one that matches a statement line (`6000000K0000`,
    # `IA000000000000`) and is present on every *settled* payout — AWS fills it
    # in when the transfer clears, so the newest rows carry none yet;
    # `disbursement_reference_number` is AWS's own reference and is absent on the
    # 21 payouts before 2025-09. Neither exists anywhere else: a COLLECTED or
    # INVOICED row carries no disbursement field at all, so this card is the only
    # place a payout can be tied to money arriving.
    reference = _id(parent.get("disbursement_reference_number"))
    bank_trace = _id(parent.get("bank_trace_id"))

    title = f"{customer} — {paid} {verb}" if customer else f"{paid} {verb}"
    trailer = " · ".join(
        part
        for part in (
            _period(detailed),
            f"invoice {detailed['invoice_id']}" if detailed.get("invoice_id") else "",
            f"ref {reference}" if reference else "",
            f"bank trace {bank_trace}" if bank_trace else "",
            _id(detailed.get("agreement_id")),
        )
        if part
    )
    body = [f"*{title}*"]
    components = _billing_amounts(children, negate=True)
    if components:
        body.append(components)
    if trailer:
        body.append(trailer)
    return "\n".join(body)


def _invoice_card(action, agreement_id, invoice_date, rows):
    """One card per customer invoice stage, instead of one per money line."""
    label = _customer_label(rows[0].get("end_user_account_id")) or _agreement_title(
        agreement_id, ""
    )
    stage = ACTION_LABELS.get(action, formatting.humanize(action))
    title = f"{stage} — {label}" if label else stage
    trailer = " · ".join(
        part
        for part in (
            _period(rows[0]),
            f"invoice {formatting.day(invoice_date)}" if invoice_date else "",
            _id(agreement_id),
        )
        if part
    )
    body = [f"*{title}*"]
    components = _billing_amounts(rows)
    if components:
        body.append(components)
    if trailer:
        body.append(trailer)
    return "\n".join(body)


def sale_line(children):
    """The line describing the sale, which is the only one that names its invoice.

    **Every line of a payout carries the agreement**, so "the first row with an
    `agreement_id`" picks whichever one AWS happened to write first — and AWS
    writes them in no fixed order. On one 2026-10-02 payout the fee row
    came first, so the card announced `invoice EUINEE26-00001`, the AWS *listing
    fee* invoice, where the reader expects the sale invoice `EUMPINXX26-0001`.
    The payout beside it rendered correctly only because its revenue row happened
    to come first.

    `SELLER_REV_SHARE` is the line that carries the sale's own invoice id, so it
    is selected by transaction type. The fallback keeps a customer name on a
    disbursement with no revenue line at all — a refund or balance adjustment,
    which raises no invoice but still belongs in the channel.
    """
    return next(
        (
            row
            for row in children
            if (row.get("transaction_type") or "").strip() == "SELLER_REV_SHARE"
        ),
        next((row for row in children if (row.get("agreement_id") or "").strip()), {}),
    )


def disbursement_groups(rows):
    """`([(payout, its lines)], everything else)` for a billing delivery.

    Extracted so the payout card and the outgoing sales invoice walk the same
    pointer rather than two copies of it. A `DISBURSEMENT` row carries no
    agreement and no customer; its component lines point back at it through
    `disbursement_billing_event_id`, and only they know what the payout was for.
    """
    parents = [row for row in rows if (row.get("transaction_type") or "").strip() == "DISBURSEMENT"]
    parent_ids = {(row.get("billing_event_id") or "").strip() for row in parents}

    children = {}
    remaining = []
    for row in rows:
        if (row.get("transaction_type") or "").strip() == "DISBURSEMENT":
            continue
        link = (row.get("disbursement_billing_event_id") or "").strip()
        if link and link in parent_ids:
            children.setdefault(link, []).append(row)
        else:
            remaining.append(row)

    groups = [
        (parent, children.get((parent.get("billing_event_id") or "").strip(), []))
        for parent in parents
    ]
    return groups, remaining


def aggregate_billing_events(rows):
    """Payouts first, each with its own lines; then remaining lines by invoice."""
    groups, remaining = disbursement_groups(rows)
    cards = [_disbursement_card(parent, children) for parent, children in groups]

    grouped = {}
    for row in remaining:
        key = (
            (row.get("action") or "").strip(),
            (row.get("agreement_id") or "").strip(),
            (row.get("invoice_date") or "")[:10],
        )
        grouped.setdefault(key, []).append(row)
    cards.extend(_invoice_card(*key, group) for key, group in grouped.items())
    return cards


# Feeds rendered as a whole rather than row by row.
AGGREGATORS = {
    "AgreementTermFeed_V1": aggregate_agreement_terms,
    "BillingEventFeed_V1": aggregate_billing_events,
}

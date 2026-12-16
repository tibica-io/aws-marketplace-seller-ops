"""Resolving feed identifiers to names humans recognise.

The transactional feeds only carry identifiers, and account identifiers are
hashed (`20ae33b929df…`), so a message built straight from a row names nobody.
The dimension feeds close the gap:

    AgreementFeed.acceptor_account_id
      -> AccountFeed.account_id
      -> AccountFeed.mailing_address_id / tax_address_id
      -> AddressFeed.address_id
      -> company_name / email_domain

Every index is built lazily and thrown away after each invocation, so a warm
container never serves a name from yesterday's snapshot.
"""

import feeds

ACCOUNT_FEED = "AccountFeed_V1"
ADDRESS_FEED = "AddressFeed_V1"
AGREEMENT_FEED = "AgreementFeed_V1"
OFFER_FEED = "OfferFeed_V1"
OFFER_PRODUCT_FEED = "OfferProductFeed_V1"
OFFER_TARGET_FEED = "OfferTargetFeed_V1"
PRODUCT_FEED = "ProductFeed_V1"

# AWS names an unnamed draft offer after its creation timestamp.
PLACEHOLDER_OFFER_PREFIX = "Offer created on "

_rows_cache = {}
_index_cache = {}


def reset():
    """Drop cached feed data. Called once per Lambda invocation."""
    _rows_cache.clear()
    _index_cache.clear()


def _rows(feed_type):
    if feed_type not in _rows_cache:
        try:
            _rows_cache[feed_type] = feeds.read_history(feed_type)
        except Exception as error:
            # Name resolution is a nicety; a message with raw ids still beats no message.
            print(f"Lookup feed {feed_type} unavailable: {error}")
            _rows_cache[feed_type] = []
    return _rows_cache[feed_type]


def _index(feed_type, *key_fields):
    """Index a feed's history by each key field, newest revision of a key winning."""
    cache_key = (feed_type, key_fields)
    if cache_key in _index_cache:
        return _index_cache[cache_key]

    stamped = {}
    for row in _rows(feed_type):
        stamp = row.get("update_date") or row.get("insert_date") or ""
        for field in key_fields:
            key = (row.get(field) or "").strip()
            if not key:
                continue
            previous = stamped.get(key)
            if previous is None or stamp >= previous[0]:
                stamped[key] = (stamp, row)

    index = {key: value[1] for key, value in stamped.items()}
    _index_cache[cache_key] = index
    return index


def _clean(value):
    return (value or "").strip()


def _account_revisions(account):
    """Every row of this account, newest first, ranked as `_index()` ranks.

    Deliberately the same key `_index()` uses — `update_date`, else
    `insert_date` — rather than `valid_from`. A helper that ranked revisions
    differently would disagree with `company_name()` about which revision is in
    force for the same account, and that drift is worse than the key being
    imperfect. Measured over the real account feed, the two keys pick a
    different address for 5 of 60 multi-revision accounts but move only 1 of 64
    resolved labels and no domain at all, so the imperfection is small and the
    drift would not be.

    Ties break toward the later row, matching `_index()`'s `>=`: a re-emitted
    row carries its original stamps, so position is the only thing separating
    two revisions AWS wrote in the same second.
    """
    identity = {_clean(account.get("account_id")), _clean(account.get("aws_account_id"))}
    identity.discard("")
    if not identity:
        return []

    numbered = [
        (index, row)
        for index, row in enumerate(_rows(ACCOUNT_FEED))
        if identity & {_clean(row.get("account_id")), _clean(row.get("aws_account_id"))}
    ]
    numbered.sort(
        key=lambda pair: (
            _clean(pair[1].get("update_date")) or _clean(pair[1].get("insert_date")),
            pair[0],
        ),
        reverse=True,
    )
    return [row for _, row in numbered]


def customer(account_ref):
    """Display label for a hashed account_id or a plain AWS account id, else ""."""
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(_clean(account_ref))
    if not account:
        return ""

    addresses = _index(ADDRESS_FEED, "address_id")
    for field in ("mailing_address_id", "tax_address_id"):
        address = addresses.get(_clean(account.get(field)))
        if not address:
            continue
        # Only a real company_name is a name. A domain is a hint, never a label:
        # deriving one produced "*Amazon*" on a test subscription whose only
        # address detail was `email_domain: amazon.com`.
        label = _clean(address.get("company_name"))
        if label:
            return label

    return _clean(account.get("tax_legal_name")) or _clean(account.get("aws_account_id"))


def customer_domain(account_ref):
    """Email domain on a customer's address, as a hint next to an unnamed account.

    The first of `customer_domains()`, so the Slack hint and the CRM's choice can
    never disagree about what this account's addresses say.
    """
    domains = customer_domains(account_ref)
    return domains[0] if domains else ""


def customer_domains(account_ref):
    """Both email domains the customer's *current* addresses carry, mailing first.

    `customer_domain()` returns only the first, which is right for a Slack hint
    and wrong for the CRM: a buyer who signed up from free mail but whose tax
    address carries their real corporate domain is identified by the free-mail
    one, which `hubspot.usable_domain()` rejects as naming nobody — so a good
    domain one field away is never seen and the buyer becomes a placeholder
    whose domain is never replaced.

    **The current revision only, deliberately — not `account_address_ids()`.**
    That helper gathers every address *any* revision has pointed at, which is
    right for deciding which rows belong to an account and wrong for deciding
    what to call them now. It walks the feed in partition order, oldest first,
    so a superseded corporate domain would outrank the current mailing and tax
    addresses: the CRM would match the wrong company, and a company created
    from it would keep that stale domain for good. Worse with
    `hubspot.preferred_domain()`'s own-domain veto, where one long-replaced
    address carrying a skip domain would decline a real customer's sync
    permanently, because AddressFeed identification fires once per buyer.

    `_index()` already resolves an account ref to its newest revision, so both
    fields below are the ones in force today.

    **A pointer into an address row that has not landed falls back to the newest
    revision whose addresses have.** The account feed lands ≈00:37 and addresses
    ≈05:56, so an account revised to point at a new address is readable for
    hours before that address is, and in that window a corporate domain already
    on file would otherwise go unused — which on the AddressFeed path can mean a
    placeholder for a buyer we could have named.

    Three things that fallback has to get right, each one learned by shipping it
    wrong:

    - **It triggers on an absent row, never on an absent domain.** "The current
      revision yielded no domain" and "the row has not landed" are different
      questions. A delivered address with a blank `email_domain` is settled
      information — blank fields are ordinary in this feed, 43 of 102 address
      rows carry no `company_name` — so reviving a superseded domain there is a
      regression, not a recovery.
    - **It walks whole revisions, newest first, mailing before tax.** Reversing
      `account_address_ids()` looks like that and is not: it reads tax before
      mailing, and its dedup-by-first-seen sinks an address that is still
      current but was first seen long ago. Ranking is by the same key `_index()`
      uses, so this helper cannot disagree with `company_name()` about which
      revision is newest.
    - **It stops at the first revision that resolves**, rather than pooling every
      historical domain. Pooling hands `hubspot.preferred_domain()`'s own-domain
      veto to any long-replaced address, which declines a real buyer for good on
      a sync that runs once. One revision's addresses are a coherent answer; a
      pile of them from different years is not. A skip domain on that newest
      resolving revision still wins, and should: it is the most recent thing we
      actually know about this account.
    """
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(_clean(account_ref))
    if not account:
        return []

    addresses = _index(ADDRESS_FEED, "address_id")

    def domains_of(row):
        found = []
        for field in ("mailing_address_id", "tax_address_id"):
            address = addresses.get(_clean(row.get(field)))
            domain = _clean((address or {}).get("email_domain"))
            if domain and domain not in found:
                found.append(domain)
        return found

    current = domains_of(account)
    if current:
        return current

    undelivered = any(
        _clean(account.get(field)) and _clean(account.get(field)) not in addresses
        for field in ("mailing_address_id", "tax_address_id")
    )
    if not undelivered:
        return []

    for row in _account_revisions(account):
        found = domains_of(row)
        if found:
            return found
    return []


def company_name(account_ref):
    """A genuine company name, or "" — never the account id `customer()` falls back to.

    A Slack headline can degrade to an identifier because the reader sees the
    whole card around it. A CRM `name` cannot: it would sit in a company list
    looking like a real record, and a 12-digit number is not a company. So the
    one caller that must not accept the fallback asks here instead.
    """
    account_ref = _clean(account_ref)
    name = customer(account_ref)
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(account_ref)
    if not name or name == _clean((account or {}).get("aws_account_id")):
        return ""
    return name


def aws_account_id(account_ref):
    """The plain 12-digit id for a hashed `account_id`, or "".

    The mirror of `hashed_account_id()`, and the other half of
    `company_name()`: a card that declines the account-id fallback in its
    headline still has to show the id somewhere, and a transactional row carries
    only the hash.
    """
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(_clean(account_ref))
    return _clean((account or {}).get("aws_account_id"))


def hashed_account_id(account_ref):
    """The `account_id` every feed row carries, given a plain AWS account id.

    The join in this repository runs the other way round everywhere else, but a
    CRM record is only traceable back to the feeds if it stores the identifier
    the feeds actually use — the events carry the plain id, the rows carry the
    hash, and nothing else bridges the two.
    """
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(_clean(account_ref))
    return _clean((account or {}).get("account_id"))


def account_for_address(address_id):
    """The account an address belongs to — the join run backwards.

    `AddressFeed` rows carry no account reference at all; the pointer lives on
    `AccountFeed.mailing_address_id` / `tax_address_id`. So an address row on its
    own names a company but cannot say whose it is, which is exactly what an
    identification card needs.

    Safe to run on an AddressFeed delivery: accounts land ≈00:37 UTC and
    addresses ≈05:56, so the account row is always already in S3 by then.
    """
    return _index(ACCOUNT_FEED, "mailing_address_id", "tax_address_id").get(_clean(address_id))


def address_history(address_id):
    """Every version of one address, oldest first — for spotting a first sighting."""
    rows = [row for row in _rows(ADDRESS_FEED) if _clean(row.get("address_id")) == _clean(address_id)]
    return sorted(rows, key=lambda row: _clean(row.get("insert_date")))


def account_address_ids(account):
    """Every address id *any revision* of this account has pointed at.

    An account is not one row. The feeds are bi-temporal, so changing a customer
    appends another AccountFeed row, and different revisions point at different
    addresses. Reading only the row handed in makes two addresses of one customer
    look like two separate customers — which let three accounts each produce
    several "first identification" cards. The identity is `aws_account_id` (and
    its hashed `account_id`), so gather across every row carrying either.
    """
    if not account:
        return []

    identity = {_clean(account.get("account_id")), _clean(account.get("aws_account_id"))}
    identity.discard("")

    ids = []
    for row in _rows(ACCOUNT_FEED):
        if not identity & {_clean(row.get("account_id")), _clean(row.get("aws_account_id"))}:
            continue
        for field in ("mailing_address_id", "tax_address_id"):
            value = _clean(row.get(field))
            if value and value not in ids:
                ids.append(value)
    return ids


def offer_name(offer_id):
    """Offer name, or "" when unknown or still carrying AWS's placeholder name."""
    offer = _index(OFFER_FEED, "offer_id").get(_clean(offer_id))
    name = _clean((offer or {}).get("name"))
    if name.startswith(PLACEHOLDER_OFFER_PREFIX):
        return ""
    return name


def product_title(product_ref):
    """Product title for a product id or product code, else ""."""
    product = _index(PRODUCT_FEED, "product_id", "product_code").get(_clean(product_ref))
    return _clean((product or {}).get("title"))


def _grouped(feed_type, key_field):
    """Rows of a feed bucketed by one column."""
    cache_key = ("grouped", feed_type, key_field)
    if cache_key in _index_cache:
        return _index_cache[cache_key]

    grouped = {}
    for row in _rows(feed_type):
        key = _clean(row.get(key_field))
        if key:
            grouped.setdefault(key, []).append(row)
    _index_cache[cache_key] = grouped
    return grouped


def _revision(row):
    try:
        return int(row.get("offer_revision") or 0)
    except ValueError:
        return 0


def _current_revision_rows(feed_type, offer_id):
    """An offer's rows at its highest revision — earlier revisions list stale
    products and targets, since editing an offer appends rows rather than updating."""
    rows = _grouped(feed_type, "offer_id").get(_clean(offer_id), [])
    if not rows:
        return []
    newest = max(_revision(row) for row in rows)
    return [row for row in rows if _revision(row) == newest]


def offer_products(offer_id):
    """Product titles attached to an offer, at its current revision."""
    titles = []
    for row in _current_revision_rows(OFFER_PRODUCT_FEED, offer_id):
        title = product_title(row.get("product_id")) or _clean(row.get("product_id"))
        if title and title not in titles:
            titles.append(title)
    return titles


def offer_targets(offer_id):
    """Buyer labels an offer is targeted at, at its current revision."""
    targets = []
    for row in _current_revision_rows(OFFER_TARGET_FEED, offer_id):
        value = _clean(row.get("value"))
        label = customer(value) or value
        if label and label not in targets:
            targets.append(label)
    return targets


def account_agreements(account_ref):
    """Every agreement one account has accepted, newest first.

    Matches on the hashed `account_id` and the plain `aws_account_id` alike,
    because the events carry one and the rows carry the other, and an account is
    not one row — revisions of it appear under both.

    Auto-renew mints a fresh `agreement_id` every month, so this is a history and
    not a count of anything: one customer on a monthly offer produced 12 ids in a
    year. Customer plus offer is the stable key, never the agreement id.
    """
    account_ref = _clean(account_ref)
    account = _index(ACCOUNT_FEED, "account_id", "aws_account_id").get(account_ref)
    identity = {account_ref}
    if account:
        identity |= {_clean(account.get("account_id")), _clean(account.get("aws_account_id"))}
    identity.discard("")

    rows = [
        row
        for row in _rows(AGREEMENT_FEED)
        if _clean(row.get("acceptor_account_id")) in identity
    ]
    rows.sort(key=lambda row: _clean(row.get("acceptance_time")) or _clean(row.get("valid_from")), reverse=True)

    seen, unique = set(), []
    for row in rows:
        agreement_id = _clean(row.get("agreement_id"))
        if agreement_id and agreement_id not in seen:
            seen.add(agreement_id)
            unique.append(row)
    return unique


def agreement_parties(agreement_id):
    """`(acceptor account ref, offer name)` for an agreement id.

    The pieces rather than a finished label, because how an unnamed buyer is
    written is a presentation decision: a Slack card wants the account id in a
    code span beside a placeholder, a CSV column wants neither. `cards` and the
    month-end pack compose their own from these.
    """
    agreement = _index(AGREEMENT_FEED, "agreement_id").get(_clean(agreement_id))
    if not agreement:
        return "", ""
    return _clean(agreement.get("acceptor_account_id")), offer_name(agreement.get("offer_id"))


def agreement_label(agreement_id):
    """"Customer — Offer" for an agreement id, as far as both resolve.

    `company_name()` rather than `customer()`, because every caller puts this in
    a name position. A caller that wants the account id when there is no name
    composes it from `agreement_parties()` instead.
    """
    acceptor, offer = agreement_parties(agreement_id)
    parts = [company_name(acceptor), offer]
    return " — ".join(part for part in parts if part)

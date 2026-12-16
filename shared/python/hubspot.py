"""Keeping the HubSpot Company record for a Marketplace buyer up to date.

Every agreement, license and offer event names an AWS account, and that account
is almost always a company the CRM already knows. Measured over all 60 accounts
in the feeds: 25 are our own or AWS's, **17 already exist as HubSpot companies**,
and only 18 do not — 13 of those being free-mail or no-domain buyers. So this
is enrichment of records that already exist, not a bulk import, and the create
path is the rare one.

Three facts from that measurement shape everything here.

**An AWS account id is the identity; a domain is not.** 34 of the 60 accounts
share a domain with another account — one of our own domains covers 17, a free
mail provider covers 10 under five different company names, and `amazon.com`
covers 5. Keying on domain would merge unrelated buyers into one record. So the
match order is account id first, domain only as a fallback, and only when the
domain names an organisation at all.

**Leading zeros are already being stripped, inconsistently.** One company in the
portal holds an 11-digit `primary_aws_account_id` for a buyer whose real id
starts with a zero, while another holds the padded form correctly. It is the same
defect the Athena `bigint` inference produced in this repo. `account_key()` pads,
and `_search_values()` looks for both forms, because matching only the correct
one would create a duplicate company for every account this has already happened
to.

**The feed's domain is often worse than the one HubSpot already holds.** Measured
on the accounts that matched: a buyer whose feed `email_domain` is a free mail
provider has a real company domain in the CRM, and one whose feed says the parent
brand has the trading domain there. So a domain is a *matching key and a
create-time seed only*. Nothing here ever overwrites `domain`, `name`, or
`aws_data_source` on a record that already exists — writing the feed's value over
the CRM's would actively degrade it.

**No money is synced, and that is not an omission.** Lifetime revenue would need
a cross-partition aggregation of `BillingEventFeed_V1`, whose rows are re-emitted
across monthly partitions (2,906 rows collapsing to 968 unique billing events).
A delivery only reads the partitions named in its own `processedFiles`, and
reading the feed's whole history is the one thing `lookups` is documented never
to do — single monthly partitions reach 445 KB. Summing either way would be
wrong. The lifecycle fields below are all joinable; money is not.

Everything is best effort and returns rather than raises. A CRM write is a
nicety; the Slack notification is the product. Callers wrap this as well, on the
same reasoning as `event_cards` — swallowing at both levels is cheaper than
reasoning about which unforeseen failure escapes.
"""

import json
import re
import urllib.error
import urllib.request

import settings

HUBSPOT_TOKEN = settings.secret("HUBSPOT_TOKEN")

API_ROOT = "https://api.hubapi.com"
TIMEOUT_SECONDS = 15

# Domains that name a mailbox provider rather than an organisation. A buyer on
# one of these is a person, and inventing a company called after their mail host
# is the same failure as deriving a company name from a domain — a guess
# presented as a fact. 10 of our 60 accounts sit on one such domain alone, under
# five different company names, so this is the common case and not an edge one.
FREE_EMAIL_DOMAINS = frozenset(
    {
        "aol.com",
        "comcast.net",
        "gmail.com",
        "gmx.de",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mail.com",
        "mail.co.uk",
        "mail.ru",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "yahoo.com",
        "yandex.ru",
    }
)

# Our own accounts and AWS's, which must never become customer companies. Held
# in configuration rather than in code so adding one needs no deploy of the
# module, and so no third party's domain is written into the repository. A list
# in `config.toml` arrives pipe-joined; the environment form is comma-separated.
SKIP_DOMAINS = frozenset(
    part.strip().lower()
    for part in re.split(r"[,|]", settings.get("HUBSPOT_SKIP_DOMAINS"))
    if part.strip()
)

# Existing properties, already populated for 306 companies by other sources.
PRIMARY_ACCOUNT = "primary_aws_account_id"
ALL_ACCOUNTS = "aws_account_ids_all"
ACCOUNTS_COUNT = "aws_accounts_count"
DATA_SOURCE = "aws_data_source"
SOURCE_REF = "aws_source_account_ref"

# New properties this module owns outright. Created by hand in the portal; the
# names are repeated here because they are the contract between the two.
IS_CUSTOMER = "aws_marketplace_customer"
FIRST_SUBSCRIPTION = "aws_marketplace_first_subscription"
LAST_EVENT = "aws_marketplace_last_event"
LAST_EVENT_DATE = "aws_marketplace_last_event_date"
AGREEMENTS = "aws_marketplace_agreements"
OFFERS = "aws_marketplace_offers"
PRODUCTS = "aws_marketplace_products"

# The name of a company created for a buyer who gave AWS neither a company name
# nor a domain that names an organisation — a person on free mail, typically.
# The AWS account id is the one durable fact we hold about them, and declining to
# create anything lost it. Recognised by its prefix, so a real name that arrives
# later can replace it; see `_updates()`.
PLACEHOLDER_NAME_PREFIX = "Unknown AWS customer "

# The portal requires every company to have a website, and a company's domain is
# its identity there, so a placeholder gets one of its own: unique because it
# carries the account id, and under `.invalid` (RFC 2606) so it can never be a
# real company's domain or match anybody's email address.
PLACEHOLDER_DOMAIN_SUFFIX = "unknown-aws-customer.invalid"

# The value added to the existing `aws_data_source` enumeration, so a company
# this stack created is distinguishable from one an infrastructure scan found.
DATA_SOURCE_VALUE = "aws_marketplace"

# Where a company record lives, so a Slack line can link straight to it. Carries
# the portal id and its region, neither of which is a secret and both of which
# differ per account — hence configuration rather than a constant.
COMPANY_URL_PREFIX = settings.get("HUBSPOT_COMPANY_URL_PREFIX")

# Properties whose changing is not news. `last_event` moves on every single
# customer event, so announcing it would put a Slack message against every card
# in the channel to report that a timestamp advanced. The repository's own rule
# for the loud tier applies to any tier: ask whether it fires on a successful
# everyday flow. These three do; everything else is occasional and worth seeing.
ROUTINE_PROPERTIES = frozenset({LAST_EVENT, LAST_EVENT_DATE, SOURCE_REF, ACCOUNTS_COUNT})

CREATED = "created"
UPDATED = "updated"
DECLINED = "declined"
UNCHANGED = "unchanged"
FAILED = "failed"

# Reads as an English phrase on the Slack line, keyed by the changed property.
CHANGE_LABELS = {
    AGREEMENTS: "agreement",
    OFFERS: "offer",
    PRODUCTS: "product",
    FIRST_SUBSCRIPTION: "first subscription",
    IS_CUSTOMER: "marked a customer",
    PRIMARY_ACCOUNT: "AWS account",
    ALL_ACCOUNTS: "AWS account",
    "name": "company name",
}


def _result(action, company_id="", changed=(), reason=""):
    return {
        "action": action,
        "company_id": company_id,
        "changed": sorted(changed),
        "reason": reason,
    }


def notable(result):
    """Whether this outcome is worth a line in Slack.

    A create always is: measured over the whole account, about five companies
    would ever be created. A failure always is, because every failure here is
    swallowed — without this, a bad token or a mistyped property name degrades to
    permanent silence and the CRM quietly goes stale.

    An update only counts when something substantive moved. Declining to create a
    company for a free-mail buyer is the common and correct outcome, not news.
    """
    action = (result or {}).get("action")
    if action in (CREATED, FAILED):
        return True
    if action != UPDATED:
        return False
    return bool(set(result.get("changed") or ()) - ROUTINE_PROPERTIES)


def company_url(company_id):
    """A clickable link to the record, or "" when the prefix is not configured."""
    company_id = _clean(company_id)
    if not (COMPANY_URL_PREFIX and company_id):
        return ""
    return f"{COMPANY_URL_PREFIX.rstrip('/')}/{company_id}"


def summary_line(result):
    """One Slack line describing what happened, or "" when it is not worth saying.

    Deliberately one line appended to a card that is posting anyway, rather than
    a message of its own. A CRM write happens on essentially every customer
    event; a message per write would double the channel to report that a database
    row changed.
    """
    if not notable(result):
        return ""

    action = result.get("action")
    if action == FAILED:
        return f"⚠️ _HubSpot sync failed: {result.get('reason') or 'unknown error'}_"

    url = company_url(result.get("company_id"))
    if action == CREATED:
        link = f"<{url}|HubSpot company>" if url else "HubSpot"
        return f"🆕 _Added to {link}_"

    changes = []
    for name in result.get("changed") or ():
        label = CHANGE_LABELS.get(name)
        if label and label not in changes:
            changes.append(label)
    what = ", ".join(changes) or "details"
    link = f"<{url}|HubSpot>" if url else "HubSpot"
    return f"🔗 _{link} updated — {what}_"

# Newest-first, oldest dropped past this. Auto-renew mints a fresh agreement id
# every month — one customer produced 12 in a year on a single offer — so an
# append-forever list would grow without bound and say nothing extra.
MAX_LIST_ENTRIES = 25

FETCH_PROPERTIES = [
    "name",
    "domain",
    PRIMARY_ACCOUNT,
    ALL_ACCOUNTS,
    AGREEMENTS,
    OFFERS,
    PRODUCTS,
    FIRST_SUBSCRIPTION,
    # Fetched so a re-assertion can be recognised as one. Auto-renew arrives as
    # `Purchase Agreement Created` every month, and writing `true` over `true`
    # would report "marked a customer" to the channel on every renewal — the
    # recurring everyday flow the routine filter exists to keep quiet.
    IS_CUSTOMER,
]


def _clean(value):
    return (value or "").strip()


def account_key(value):
    """A 12-digit AWS account id, zero-padded, or "" when it is not one.

    Padding is the point. A buyer id beginning with a zero reaches HubSpot
    stripped if anything on the way treated it as a number, and this repository
    has already seen that happen in Athena and seen the result in the portal.
    """
    value = _clean(value)
    if not value.isdigit() or len(value) > 12:
        return ""
    return value.zfill(12)


def _search_values(aws_account_id):
    """Both spellings of an account id: the correct one and the damaged one."""
    padded = account_key(aws_account_id)
    if not padded:
        return []
    stripped = padded.lstrip("0")
    return [padded] if stripped == padded else [padded, stripped]


def placeholder_name(aws_account_id):
    return f"{PLACEHOLDER_NAME_PREFIX}{aws_account_id}"


def placeholder_domain(aws_account_id):
    return f"{aws_account_id}.{PLACEHOLDER_DOMAIN_SUFFIX}"


def is_placeholder(name):
    return _clean(name).startswith(PLACEHOLDER_NAME_PREFIX)


def is_own(domain):
    """True for our own accounts and AWS's, which are not customers at all.

    A stronger rejection than `usable_domain()`, and a different one. A free-mail
    buyer is a real customer whose domain merely cannot identify them, so an
    existing record for them is still worth updating. One of *our* accounts is
    not a customer in any sense: we subscribe to our own listings to test them,
    and one such account appears in the events as an ordinary buyer. Writing it
    would put our own company on our own customer list, which is the same mistake
    the `- Acceptor` allowlist in the events handler exists to avoid.
    """
    return _clean(domain).lower().lstrip("@") in SKIP_DOMAINS


def usable_domain(domain):
    """A domain that may identify a company, or "" when it identifies nobody.

    Free mail and our own domains are both rejected here: neither distinguishes
    one buyer from another, so matching or creating on either would attach a
    customer's marketplace history to a record shared with unrelated accounts.
    """
    domain = _clean(domain).lower().lstrip("@")
    if not domain or "." not in domain:
        return ""
    if domain in FREE_EMAIL_DOMAINS or domain in SKIP_DOMAINS:
        return ""
    return domain


def preferred_domain(domains):
    """The one domain to identify a buyer by, from every address they carry.

    A buyer has as many candidate domains as their account has addresses, and
    taking the first one is how a usable domain gets hidden. A buyer who signed
    up from free mail but whose tax address carries their real corporate domain
    was identified by the free-mail domain, which `usable_domain()` rejects as
    naming nobody — so they matched nothing in the CRM and, once `_create()`
    learned to make placeholders, were created as one permanently: a
    placeholder's domain is deliberately never replaced.

    **One of our own domains anywhere wins outright**, ahead of any usable one.
    `is_own()` is a stronger rejection than `usable_domain()` and must not be
    escaped by a second address: an account of ours that happens to carry an
    external tax domain is still not a customer, and creating it as one puts
    our own company on our own customer list.
    """
    cleaned = []
    for domain in domains or ():
        domain = _clean(domain).lower().lstrip("@")
        if domain and domain not in cleaned:
            cleaned.append(domain)

    for domain in cleaned:
        if is_own(domain):
            return domain
    for domain in cleaned:
        if usable_domain(domain):
            return domain
    return cleaned[0] if cleaned else ""


def _api(method, path, payload=None):
    """One HubSpot REST call, returning the decoded body or None.

    Never raises. A missing token is the ordinary state in the test suite and in
    any environment where the integration is simply not configured, so it is a
    quiet return rather than a failure.
    """
    if not HUBSPOT_TOKEN:
        return None

    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        f"{API_ROOT}{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {HUBSPOT_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        # The body carries HubSpot's own reason — a bad property name, a missing
        # scope — which is the only useful part of a 4xx here.
        detail = ""
        try:
            detail = error.read().decode()[:400]
        except Exception:
            pass
        print(f"HubSpot {method} {path} failed: {error.code} {detail}")
    except Exception as error:
        print(f"HubSpot {method} {path} failed: {error}")
    return None


def _search(property_name, operator, values):
    """First company matching one filter, as (id, properties, reached).

    `reached` is False when the call itself failed, which is **not** the same as
    finding nothing and must never be collapsed into it: treating a timeout or a
    429 as "no such company" would send us on to create a duplicate of a record
    that already exists. `_api` returns None only on failure, and a successful
    search with no matches returns a dict, so the two are distinguishable here.
    """
    filters = [{"propertyName": property_name, "operator": operator}]
    if operator == "IN":
        filters[0]["values"] = values
    else:
        filters[0]["value"] = values[0]

    found = _api(
        "POST",
        "/crm/v3/objects/companies/search",
        {
            "filterGroups": [{"filters": filters}],
            "properties": FETCH_PROPERTIES,
            "limit": 1,
        },
    )
    if found is None:
        return None, {}, False
    results = found.get("results") or []
    if not results:
        return None, {}, True
    return results[0].get("id"), results[0].get("properties") or {}, True


def find_company(aws_account_id, domain=""):
    """Locate a company by account id, then by domain. (id, properties, searched).

    Sequential rather than one OR'd query, because the order is the whole point:
    a domain match is a weaker claim than an account id match, and HubSpot would
    return whichever it considered most relevant rather than whichever we trust.
    Three calls at worst, and only on a miss; the event volume here is a handful
    a day.

    `searched` is False when any lookup failed to complete without finding
    anything, so the caller knows a miss is not evidence of absence. Creating on
    the strength of an unanswered search would duplicate an existing company
    every time HubSpot rate-limited us.
    """
    reached = True
    values = _search_values(aws_account_id)
    if values:
        company_id, properties, ok = _search(PRIMARY_ACCOUNT, "IN", values)
        if company_id:
            return company_id, properties, True
        reached = reached and ok
        # A company can hold several AWS accounts, and only one of them is the
        # primary. One matched company in the portal already carries a different
        # account id there than the one its marketplace purchase came from.
        for value in values:
            company_id, properties, ok = _search(ALL_ACCOUNTS, "CONTAINS_TOKEN", [value])
            if company_id:
                return company_id, properties, True
            reached = reached and ok

    domain = usable_domain(domain)
    if domain:
        company_id, properties, ok = _search("domain", "EQ", [domain])
        return company_id, properties, reached and ok
    return None, {}, reached


def _merge_list(existing, additions):
    """Newest-first list of unique entries, capped. None when nothing changed.

    **Membership decides whether anything changed; order is only re-asserted
    when something new arrives.** Both halves of that were found the hard way.

    Prepending only the *unseen* entries reversed the list: when ② had already
    written the newest agreement and ① then backfilled the whole history behind
    it, every older id was unseen and landed in front of the newest one, so the
    cap dropped the most recent agreement instead of the oldest.

    Letting `additions` reorder unconditionally then broke the opposite case. ②
    passes a *single* id per event, so an ending warning or a licence update
    naming an older agreement moved that id to the front, wrote it back, and
    announced an "agreement" change to the channel when the set had not moved at
    all. Common for a customer on more than one product — one real buyer holds
    three agreements against three offers.

    So a caller supplying a genuinely new entry is telling us the order; a caller
    merely re-mentioning one is not.
    """
    current = [line.strip() for line in (existing or "").splitlines() if line.strip()]
    incoming = [entry for entry in (_clean(value) for value in additions) if entry]
    if not set(incoming) - set(current):
        return None

    ordered, seen = [], set()
    for entry in incoming + current:
        if entry not in seen:
            seen.add(entry)
            ordered.append(entry)

    # Capped by entries, never by characters: truncating the text would leave a
    # half-written identifier that matches nothing and copies wrong.
    ordered = ordered[:MAX_LIST_ENTRIES]
    return "\n".join(ordered) if ordered != current else None


def _updates(properties, aws_account_id, fields, lists, name=""):
    """Which properties actually need writing, given what the record already holds.

    Anything already populated by another source is left alone. `domain`, `name`
    and `aws_data_source` are never written to a real record: the CRM's values
    for those are better than the feed's, measurably so.

    A placeholder's `name` is the one exception, because it is ours and says
    nothing: it takes a real company name the first time one arrives. Its
    `domain` is not filled in later. The record was found by account id, so no
    domain search ran, and writing one could give it the domain of a company the
    CRM already holds — two records sharing an identity, which is a merge for a
    human to decide.
    """
    updates = {}
    padded = account_key(aws_account_id)

    if is_placeholder(properties.get("name")) and _clean(name) and not is_placeholder(name):
        updates["name"] = _clean(name)

    if padded:
        # Only when empty. Overwriting would move a company's primary account to
        # whichever one happened to buy through the Marketplace, which is not
        # necessarily the account the rest of the CRM is organised around.
        if not _clean(properties.get(PRIMARY_ACCOUNT)):
            updates[PRIMARY_ACCOUNT] = padded
        merged = _merge_list(properties.get(ALL_ACCOUNTS), [padded])
        if merged:
            updates[ALL_ACCOUNTS] = merged
            updates[ACCOUNTS_COUNT] = len(merged.splitlines())

    for name, value in (fields or {}).items():
        value = _clean(value)
        # A value equal to what is already stored is not a change. Without this,
        # every monthly renewal would re-assert `aws_marketplace_customer: true`
        # and announce it. Properties outside FETCH_PROPERTIES compare against
        # nothing and so always write, which is right for the two timestamps that
        # are meant to be overwritten every time.
        if value and value != _clean(properties.get(name)):
            updates[name] = value

    for name, additions in (lists or {}).items():
        merged = _merge_list(properties.get(name), [a for a in additions if a])
        if merged:
            updates[name] = merged

    # Earliest wins: a renewal must not reset the date of the first purchase.
    first = _clean((fields or {}).get(FIRST_SUBSCRIPTION))
    existing_first = _clean(properties.get(FIRST_SUBSCRIPTION))
    if first and existing_first and existing_first <= first:
        updates.pop(FIRST_SUBSCRIPTION, None)

    return updates


def record(aws_account_id, domain="", name="", fields=None, lists=None, identified=False):
    """Find or create the buyer's company and merge what we know into it.

    Returns a result describing what happened, so the caller can put a line in
    Slack when it is worth saying — see `summary_line()`. Doing nothing is a
    normal outcome, not a fault: an unconfigured token, one of our own accounts,
    or a buyer with no usable domain who has not been identified yet all land
    there.

    `identified` means the buyer's address has landed, so the domain passed in is
    the final word rather than "not delivered yet". Only then may a buyer with no
    usable domain get a placeholder company — see `_create()`.
    """
    if not HUBSPOT_TOKEN:
        return _result(DECLINED, reason="no token configured")

    padded = account_key(aws_account_id)
    if not padded:
        print(f"HubSpot: {aws_account_id!r} is not an AWS account id, skipping")
        return _result(DECLINED, reason="not an AWS account id")

    # Before the lookup, not inside it. Our own accounts buy our own listings for
    # testing and arrive in the events indistinguishable from a customer's —
    # replaying the real event log, one of them produced two "customer" writes
    # aimed at our own company record. Declining to match on our domain was not
    # enough, because the account id would still have found the company.
    if is_own(domain):
        print(f"HubSpot: {padded} is one of ours, not a customer")
        return _result(DECLINED, reason="one of our own accounts")

    try:
        company_id, properties, searched = find_company(padded, domain)

        if not (company_id or searched):
            # A lookup that never completed is not evidence the company is
            # absent. Creating on the strength of it would duplicate an existing
            # record every time HubSpot timed out or rate-limited us, and a
            # duplicate company is the one failure here that needs a human to
            # undo.
            return _result(FAILED, reason="could not search the CRM")

        created = False
        if not company_id:
            company_id, properties, failure = _create(padded, domain, name, identified)
            if not company_id:
                # Declining and failing look identical from here — both produce no
                # company — and conflating them is what made a rejected create
                # silent. A missing portal property or a missing `aws_data_source`
                # option fails exactly here, on exactly the first-time buyer this
                # sync exists for, so it has to reach the channel.
                if failure:
                    return _result(FAILED, reason=failure)
                return _result(DECLINED, reason="no domain that names an organisation")
            # Carry the properties the create just wrote into the diff, rather
            # than starting from {}. Otherwise the very next step re-sends the
            # account id and count it has this instant set, costing a second API
            # call and listing them as "changed" on a card that already says the
            # company was created.
            created = True

        updates = _updates(properties, padded, fields, lists, name)
        if updates:
            if not _api(
                "PATCH", f"/crm/v3/objects/companies/{company_id}", {"properties": updates}
            ):
                # The body of the 4xx is already logged by `_api`. A property that
                # does not exist in the portal fails exactly here, and silently,
                # which is the failure this result exists to make visible.
                return _result(FAILED, company_id, reason="the CRM rejected the write")
            print(f"HubSpot: updated company {company_id} for {padded}: {sorted(updates)}")

        if created:
            return _result(CREATED, company_id, updates)
        if updates:
            return _result(UPDATED, company_id, updates)
        return _result(UNCHANGED, company_id)
    except Exception as error:
        print(f"HubSpot: could not record {padded}: {error}")
        return _result(FAILED, reason=str(error)[:200])


def _create(aws_account_id, domain, name, identified=False):
    """Create a company for a buyer the CRM has never seen.

    Returns `(id, properties, failure)`. The third value separates "we chose not
    to" from "the CRM refused", which produce the same empty id and must not
    produce the same silence.

    **A domain that names a mail provider or ourselves is never written.** It
    would make HubSpot treat this buyer as the same company as every other
    account on that domain — 10 of our 60 sit on one free-mail provider alone.

    **Without one, an identified buyer still gets a company, named as a
    placeholder.** 13 of the 18 unmatched accounts are free-mail or no-domain
    buyers, and declining lost their AWS account id, which is the one durable
    fact we hold about them. HubSpot needs a name or a domain, not both.

    An unidentified buyer is still declined. On the events path a first-time
    buyer has no domain only because their address has not landed yet, and a
    repeat buyer whose company is known to the CRM by domain alone would be
    duplicated by a placeholder created then — the one failure here that needs
    a human to undo.
    """
    domain = usable_domain(domain)
    if not (domain or identified):
        print(f"HubSpot: no company for {aws_account_id} yet, no domain that names an organisation")
        return "", {}, ""

    properties = {
        PRIMARY_ACCOUNT: aws_account_id,
        ALL_ACCOUNTS: aws_account_id,
        ACCOUNTS_COUNT: 1,
        # Only ever set here. On an existing record it would overwrite whichever
        # source actually found the company first.
        DATA_SOURCE: DATA_SOURCE_VALUE,
    }
    # Only a real company_name is a name, the same rule the Slack cards follow.
    # HubSpot fills a blank one from the domain itself, which is a better guess
    # than ours would be. With no real domain there is nothing to fill it from,
    # so the placeholder says plainly that we do not know.
    if _clean(name):
        properties["name"] = _clean(name)
    elif not domain:
        properties["name"] = placeholder_name(aws_account_id)
    domain = domain or placeholder_domain(aws_account_id)
    properties["domain"] = domain
    properties["website"] = f"https://{domain}"

    created = _api("POST", "/crm/v3/objects/companies", {"properties": properties})
    company_id = (created or {}).get("id") or ""
    if not company_id:
        return "", {}, "the CRM rejected the create"
    print(f"HubSpot: created company {company_id} for {aws_account_id} ({domain})")
    return company_id, properties, ""

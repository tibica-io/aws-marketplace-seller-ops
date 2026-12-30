"""Shared test setup: import paths, fake environment, and synthetic feed data.

Two things have to happen before any module under test is imported:

* Both handlers read `os.environ["SLACK_TOKEN"]` and friends at module load, so
  the environment is populated here rather than inside a fixture.
* `feeds`, `watermark` and `event_cards` construct boto3 clients at module load.
  Construction needs a region but no credentials, so a dummy region is enough and
  the suite stays offline. Any test that would actually *call* AWS monkeypatches
  the client instead.

All fixture data is invented. Real company names, domains and AWS account ids
never go into the repository, so the accounts here are `0000000000NN` and the
companies are placeholders — while keeping the shapes that matter: hashed
account ids, base64-ish address ids, ISO timestamps, and the `9999` perpetual
end date.
"""

import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# The Lambda layer mounts shared/python at /opt/python, so these import by plain
# name in production. Mirror that here instead of turning them into a package.
for path in (
    REPO_ROOT / "shared" / "python",
    REPO_ROOT / "src",
    REPO_ROOT / "data-feeds" / "consumer" / "src",
):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("SLACK_TOKEN", "xoxb-not-a-real-token")
os.environ.setdefault("SLACK_CHANNEL", "C0TESTCHANNEL")
os.environ.setdefault("SLACK_USERNAME", "AWS Marketplace")
os.environ.setdefault("SLACK_ICON_EMOJI", ":tibica_aws:")
os.environ.setdefault("SLACK_ALERT_MENTION", "<!here>")
os.environ.setdefault("SLACK_VAT_MENTION", "<@U0TESTUSER>")
os.environ.setdefault("DATA_FEEDS_BUCKET", "test-data-feeds-bucket")
os.environ.setdefault("WATERMARK_TABLE", "test-watermarks")
os.environ.setdefault("EVENT_CARD_TABLE", "test-event-cards")
os.environ.setdefault("CHANGE_SET_TABLE", "test-change-sets")
os.environ.setdefault("INVOICE_SUPPLIER", "Seller OÜ (00000000)|Street 1, Tallinn 10111, Estonia|VAT number: EE000000000")
os.environ.setdefault("INVOICE_SIGNATORY", "A. Seller")
# The suite's seller is Estonian, like the operator who wrote these modules, so
# the shipped `EE` notes are the ones exercised. Unset, every invoice declines —
# which is the point of the gate and is covered by its own test rather than by
# making the whole suite render nothing.
os.environ.setdefault("INVOICE_JURISDICTION", "EE")


# --- The two `handler` modules ---------------------------------------------
#
# Both stacks have a module named `handler`, so a plain `import handler` resolves
# to whichever directory happens to sit earlier on sys.path — silently, and it
# was the consumer's. Load each by path under an unambiguous name and register it
# so tests can `import events_handler` / `import consumer_handler`. Their own
# sibling imports (`cards`, `invoices`, `watermark`) still resolve via sys.path,
# exactly as they do under the Lambda runtime.


def _load(alias, path):
    if alias in sys.modules:
        return sys.modules[alias]
    spec = importlib.util.spec_from_file_location(alias, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


events_handler = _load("events_handler", REPO_ROOT / "src" / "handler.py")
consumer_handler = _load(
    "consumer_handler", REPO_ROOT / "data-feeds" / "consumer" / "src" / "handler.py"
)

# The sweep is a second entry point on the events stack's CodeUri. It imports
# `notify` rather than `handler` precisely so that loading it here cannot pick up
# the consumer's module — importing it by plain name is the assertion that holds.
events_sweep = _load("events_sweep", REPO_ROOT / "src" / "sweep.py")


# --- Synthetic feeds -------------------------------------------------------
#
# Keyed by feed type so a test can hand the whole dict to `fake_feeds`.

ADDRESSES = [
    # A named company, resolvable end to end.
    {
        "address_id": "addr-named-aaa=", "company_name": "Northwind Traders",
        "email_domain": "northwind.example", "country_code": "DE",
        "state_or_region": "Berlin", "city": "Berlin", "postal_code": "10115",
        "address_line_1": "1 Example Weg",
        "valid_from": "2026-01-05T10:00:00Z", "insert_date": "2026-01-05T20:00:00Z",
        "update_date": "2026-01-05T20:00:00Z", "delete_date": "",
    },
    # No company_name at all — the 42%-of-rows case. Only a domain to go on.
    {
        "address_id": "addr-unnamed-bbb=", "company_name": "",
        "email_domain": "unnamed.example", "country_code": "US",
        "state_or_region": "CA", "city": "SAN FRANCISCO", "postal_code": "94104",
        "address_line_1": "2 Example Street",
        "valid_from": "2026-02-10T09:00:00Z", "insert_date": "2026-02-10T19:00:00Z",
        "update_date": "2026-02-10T19:00:00Z", "delete_date": "",
    },
    # Second address on the *same* account as addr-named-aaa=, inserted later.
    # Deliberately a different name, so a test can tell which one won.
    {
        "address_id": "addr-second-ccc=", "company_name": "Northwind Nordics AB",
        "email_domain": "northwind.example", "country_code": "DE",
        "state_or_region": "Berlin", "city": "Berlin", "postal_code": "10115",
        "address_line_1": "3 Example Weg",
        "valid_from": "2026-03-01T09:00:00Z", "insert_date": "2026-03-01T19:00:00Z",
        "update_date": "2026-03-01T19:00:00Z", "delete_date": "",
    },
    # Two addresses sharing one insert_date, on one account. The tie case that
    # made a naive `insert_date <` filter keep both.
    {
        "address_id": "addr-tie-1-ddd=", "company_name": "Tie Company One",
        "email_domain": "tie.example", "country_code": "EE",
        "state_or_region": "Harju", "city": "Tallinn", "postal_code": "10111",
        "address_line_1": "4 Example tee",
        "valid_from": "2026-04-01T09:00:00Z", "insert_date": "2026-04-01T19:00:00Z",
        "update_date": "2026-04-01T19:00:00Z", "delete_date": "",
    },
    {
        "address_id": "addr-tie-2-eee=", "company_name": "Tie Company Two",
        "email_domain": "tie.example", "country_code": "EE",
        "state_or_region": "Harju", "city": "Tallinn", "postal_code": "10111",
        "address_line_1": "5 Example tee",
        "valid_from": "2026-04-01T09:00:00Z", "insert_date": "2026-04-01T19:00:00Z",
        "update_date": "2026-04-01T19:00:00Z", "delete_date": "",
    },
    # An address that gets revised in place: two rows, one address_id. Belongs to
    # its own account so "newest version wins" can be asserted unambiguously.
    {
        "address_id": "addr-revised-ggg=", "company_name": "Contoso Ltd",
        "email_domain": "contoso.example", "country_code": "IE",
        "state_or_region": "", "city": "Dublin", "postal_code": "D02",
        "address_line_1": "7 Example Quay",
        "valid_from": "2026-05-01T09:00:00Z", "insert_date": "2026-05-01T19:00:00Z",
        "update_date": "2026-05-01T19:00:00Z", "delete_date": "",
    },
    {
        "address_id": "addr-revised-ggg=", "company_name": "Contoso Europe Ltd",
        "email_domain": "contoso.example", "country_code": "IE",
        "state_or_region": "", "city": "Dublin", "postal_code": "D04",
        "address_line_1": "8 Example Quay",
        "valid_from": "2026-05-20T09:00:00Z", "insert_date": "2026-05-20T19:00:00Z",
        "update_date": "2026-05-20T19:00:00Z", "delete_date": "",
    },
    # An orphan: no account points at it.
    {
        "address_id": "addr-orphan-fff=", "company_name": "Orphan Holdings",
        "email_domain": "orphan.example", "country_code": "GB",
        "state_or_region": "", "city": "London", "postal_code": "EC1A",
        "address_line_1": "6 Example Row",
        "valid_from": "2026-06-01T09:00:00Z", "insert_date": "2026-06-01T19:00:00Z",
        "update_date": "2026-06-01T19:00:00Z", "delete_date": "",
    },
]

ACCOUNTS = [
    {
        "account_id": "hash0000000000000000000000000000000000a1",
        "aws_account_id": "000000000001", "mailing_address_id": "addr-named-aaa=",
        "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
        "catalog": "AWSMarketplace", "encrypted_account_id": "",
        "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-01-05T10:00:00Z", "insert_date": "2026-01-05T15:00:00Z",
        "update_date": "2026-01-05T15:00:00Z", "delete_date": "",
    },
    # Same account, later revision, pointing at a *different* address. Resolving
    # through one row only made this look like a separate customer.
    {
        "account_id": "hash0000000000000000000000000000000000a1",
        "aws_account_id": "000000000001", "mailing_address_id": "addr-second-ccc=",
        "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
        "catalog": "AWSMarketplace", "encrypted_account_id": "",
        "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-03-01T09:00:00Z", "insert_date": "2026-03-01T15:00:00Z",
        "update_date": "2026-03-01T15:00:00Z", "delete_date": "",
    },
    # Unnamed customer: address has no company_name and there is no legal name.
    {
        "account_id": "hash0000000000000000000000000000000000b2",
        "aws_account_id": "000000000002", "mailing_address_id": "addr-unnamed-bbb=",
        "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
        "catalog": "AWSMarketplace", "encrypted_account_id": "",
        "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-02-10T09:00:00Z", "insert_date": "2026-02-10T15:00:00Z",
        "update_date": "2026-02-10T15:00:00Z", "delete_date": "",
    },
    # No address at all, but a tax_legal_name to fall back to.
    {
        "account_id": "hash0000000000000000000000000000000000c3",
        "aws_account_id": "000000000003", "mailing_address_id": "",
        "tax_address_id": "", "tax_legal_name": "Legal Name Only OU",
        "tax_registration_number": "EE000000000", "catalog": "AWSMarketplace",
        "encrypted_account_id": "", "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-02-11T09:00:00Z", "insert_date": "2026-02-11T15:00:00Z",
        "update_date": "2026-02-11T15:00:00Z", "delete_date": "",
    },
    # One account holding both tied addresses.
    {
        "account_id": "hash0000000000000000000000000000000000d4",
        "aws_account_id": "000000000004", "mailing_address_id": "addr-tie-1-ddd=",
        "tax_address_id": "addr-tie-2-eee=", "tax_legal_name": "",
        "tax_registration_number": "", "catalog": "AWSMarketplace",
        "encrypted_account_id": "", "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-04-01T09:00:00Z", "insert_date": "2026-04-01T15:00:00Z",
        "update_date": "2026-04-01T15:00:00Z", "delete_date": "",
    },
    # Single account revision pointing at an address that is later revised, so
    # "newest version of the address wins" can be tested on its own.
    {
        "account_id": "hash0000000000000000000000000000000000f6",
        "aws_account_id": "000000000006", "mailing_address_id": "addr-revised-ggg=",
        "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
        "catalog": "AWSMarketplace", "encrypted_account_id": "",
        "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-01-05T10:00:00Z", "insert_date": "2026-01-05T15:00:00Z",
        "update_date": "2026-01-05T15:00:00Z", "delete_date": "",
    },
    # A leading-zero-preserving id that is also all digits, to catch anything
    # that round-trips an account id through an int.
    {
        "account_id": "hash0000000000000000000000000000000000e5",
        "aws_account_id": "000000000005", "mailing_address_id": "",
        "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
        "catalog": "AWSMarketplace", "encrypted_account_id": "",
        "recipient_account_id": "", "owner_account_id": "",
        "valid_from": "2026-07-01T09:00:00Z", "insert_date": "2026-07-01T15:00:00Z",
        "update_date": "2026-07-01T15:00:00Z", "delete_date": "",
    },
]

PRODUCTS = [
    {
        "product_id": "prod-example0000001", "product_code": "examplecode0000000000001",
        "title": "Example Hosting Product", "manufacturer_account_id": "",
        "valid_from": "2026-01-01T00:00:00Z", "insert_date": "2026-01-01T00:00:00Z",
        "update_date": "2026-01-01T00:00:00Z", "delete_date": "",
    },
]

OFFERS = [
    {
        "offer_id": "offer-example000001", "name": "Example Private Offer",
        "offer_revision": "3", "valid_from": "2026-01-02T00:00:00Z",
        "insert_date": "2026-01-02T00:00:00Z", "update_date": "2026-01-02T00:00:00Z",
        "delete_date": "",
    },
    {
        "offer_id": "offer-draft0000001",
        "name": "Offer created on 2026-03-02T11:30:17.388Z",
        "offer_revision": "1", "valid_from": "2026-03-02T00:00:00Z",
        "insert_date": "2026-03-02T00:00:00Z", "update_date": "2026-03-02T00:00:00Z",
        "delete_date": "",
    },
]

AGREEMENTS = [
    {
        "agreement_id": "agmt-example000000001",
        "acceptor_account_id": "hash0000000000000000000000000000000000a1",
        "offer_id": "offer-example000001", "product_id": "prod-example0000001",
        "agreement_status": "ACTIVE", "valid_from": "2026-01-06T00:00:00Z",
        "insert_date": "2026-01-06T00:00:00Z", "update_date": "2026-01-06T00:00:00Z",
        "delete_date": "",
    },
]

FEED_DATA = {
    "AccountFeed_V1": ACCOUNTS,
    "AddressFeed_V1": ADDRESSES,
    "AgreementFeed_V1": AGREEMENTS,
    "OfferFeed_V1": OFFERS,
    "ProductFeed_V1": PRODUCTS,
    "OfferProductFeed_V1": [],
    "OfferTargetFeed_V1": [],
}


@pytest.fixture
def fake_feeds(monkeypatch):
    """Serve the synthetic feeds instead of reading S3, and clear lookup caches.

    Returns the mutable dict, so a test can add or replace a feed's rows before
    exercising a lookup.
    """
    import feeds
    import lookups

    data = {key: list(value) for key, value in FEED_DATA.items()}

    def read_history(feed_type):
        return list(data.get(feed_type, []))

    monkeypatch.setattr(feeds, "read_history", read_history)
    lookups.reset()
    yield data
    lookups.reset()


# The operator smoke test. Loaded by path like the handlers above: `scripts/` is
# not a package and is not on sys.path, and the two pieces of logic in it worth
# testing — which errors mean "not allowed to look" and which ARNs the policies
# are written against — are pure.
smoke_test = _load("smoke_test", REPO_ROOT / "scripts" / "smoke_test.py")

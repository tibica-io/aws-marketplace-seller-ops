"""The id -> name join chain, and the ways it has silently returned the wrong thing."""

import lookups
import pytest


class TestCustomer:
    def test_resolves_a_company_name_through_the_address(self, fake_feeds):
        """Account 1 has two revisions; the newer points at `addr-second-ccc=`,
        so that address supplies the name."""
        assert lookups.customer("000000000001") == "Northwind Nordics AB"

    def test_resolves_from_the_hashed_account_id_too(self, fake_feeds):
        # Transactional feeds carry only the hash, so both keys must work.
        assert lookups.customer("hash0000000000000000000000000000000000a1") == (
            "Northwind Nordics AB"
        )

    def test_never_derives_a_name_from_a_domain(self, fake_feeds):
        """A domain is not a name.

        Capitalising the first label once posted a test subscription as *Amazon*,
        because the account's only address detail was an `amazon.com` domain. The
        account id is an ugly answer but an honest one.
        """
        assert lookups.customer("000000000002") == "000000000002"

    def test_falls_back_to_tax_legal_name_before_the_account_id(self, fake_feeds):
        assert lookups.customer("000000000003") == "Legal Name Only OU"

    def test_falls_back_to_the_account_id_when_nothing_resolves(self, fake_feeds):
        assert lookups.customer("000000000005") == "000000000005"

    def test_unknown_account_resolves_to_nothing(self, fake_feeds):
        assert lookups.customer("999999999999") == ""
        assert lookups.customer("") == ""
        assert lookups.customer(None) == ""

    def test_preserves_a_leading_zero(self, fake_feeds):
        """Account ids are strings. Anything that treats one as a number drops the
        leading zero, which is how Athena served 11-digit ids that neither paste
        nor join."""
        assert lookups.customer("000000000005").startswith("0")
        assert len(lookups.customer("000000000005")) == 12

    def test_newest_revision_of_an_address_wins(self, fake_feeds):
        """`addr-revised-ggg=` was revised from "Contoso Ltd" to
        "Contoso Europe Ltd". Account 6 points only at that address, so the
        later version is the current truth."""
        assert lookups.customer("000000000006") == "Contoso Europe Ltd"

    def test_newest_account_revision_decides_which_address_is_read(self, fake_feeds):
        """Two customers of one account id must not be invented, but equally the
        *current* revision's address is the one that names them."""
        assert lookups.customer("000000000001") == "Northwind Nordics AB"
        assert lookups.customer("000000000006") == "Contoso Europe Ltd"


class TestCustomerDomain:
    def test_returns_the_email_domain(self, fake_feeds):
        assert lookups.customer_domain("000000000002") == "unnamed.example"

    def test_empty_when_the_account_has_no_address(self, fake_feeds):
        assert lookups.customer_domain("000000000003") == ""

    def test_empty_for_an_unknown_account(self, fake_feeds):
        assert lookups.customer_domain("999999999999") == ""


class TestAccountForAddress:
    def test_runs_the_join_backwards(self, fake_feeds):
        """Address rows carry no account reference; the pointer is on the account."""
        account = lookups.account_for_address("addr-unnamed-bbb=")
        assert account["aws_account_id"] == "000000000002"

    def test_finds_an_account_via_its_tax_address(self, fake_feeds):
        account = lookups.account_for_address("addr-tie-2-eee=")
        assert account["aws_account_id"] == "000000000004"

    def test_none_for_an_orphan_address(self, fake_feeds):
        assert lookups.account_for_address("addr-orphan-fff=") is None


class TestAccountAddressIds:
    def test_gathers_across_every_revision_of_the_account(self, fake_feeds):
        """An account is not one row.

        The feeds are bi-temporal, so changing a customer appends another
        AccountFeed row, and different revisions point at different addresses.
        Reading only the row handed in made two addresses of one customer look
        like two customers, and three accounts each produced several
        "first identification" cards.
        """
        account = lookups.account_for_address("addr-named-aaa=")
        ids = lookups.account_address_ids(account)
        assert set(ids) == {"addr-named-aaa=", "addr-second-ccc="}

    def test_includes_mailing_and_tax_addresses(self, fake_feeds):
        account = lookups.account_for_address("addr-tie-1-ddd=")
        assert set(lookups.account_address_ids(account)) == {
            "addr-tie-1-ddd=", "addr-tie-2-eee=",
        }

    def test_empty_for_no_account(self, fake_feeds):
        assert lookups.account_address_ids(None) == []
        assert lookups.account_address_ids({}) == []

    def test_does_not_repeat_an_id(self, fake_feeds):
        account = lookups.account_for_address("addr-named-aaa=")
        ids = lookups.account_address_ids(account)
        assert len(ids) == len(set(ids))


class TestAddressHistory:
    def test_returns_every_version_oldest_first(self, fake_feeds):
        history = lookups.address_history("addr-revised-ggg=")
        assert len(history) == 2
        assert [row["insert_date"] for row in history] == sorted(
            row["insert_date"] for row in history
        )

    def test_empty_for_an_unknown_address(self, fake_feeds):
        assert lookups.address_history("addr-nope=") == []


class TestOfferName:
    def test_returns_a_real_offer_name(self, fake_feeds):
        assert lookups.offer_name("offer-example000001") == "Example Private Offer"

    def test_treats_the_aws_placeholder_as_absent(self, fake_feeds):
        """AWS names an unnamed draft after its creation timestamp. That is not a
        name, and showing it makes a draft look like a released offer."""
        assert lookups.offer_name("offer-draft0000001") != (
            "Offer created on 2026-03-02T11:30:17.388Z"
        )


class TestProductTitle:
    def test_resolves_by_product_code(self, fake_feeds):
        assert lookups.product_title("examplecode0000000000001") == (
            "Example Hosting Product"
        )

    def test_resolves_by_product_id(self, fake_feeds):
        assert lookups.product_title("prod-example0000001") == "Example Hosting Product"

    def test_empty_for_an_unknown_code(self, fake_feeds):
        assert lookups.product_title("nosuchcode") == ""


class TestDegradation:
    def test_an_unreadable_feed_degrades_to_raw_ids(self, monkeypatch):
        """Name resolution must never cost us the notification."""
        import feeds

        def explode(feed_type):
            raise RuntimeError("S3 unavailable")

        monkeypatch.setattr(feeds, "read_history", explode)
        lookups.reset()
        assert lookups.customer("000000000001") == ""
        assert lookups.customer_domain("000000000001") == ""
        assert lookups.account_for_address("addr-named-aaa=") is None
        lookups.reset()

    def test_reset_clears_cached_names(self, fake_feeds):
        """A warm container must never serve yesterday's snapshot."""
        assert lookups.customer("000000000002") == "000000000002"
        fake_feeds["AddressFeed_V1"] = [
            dict(row, company_name="Renamed Ltd")
            for row in fake_feeds["AddressFeed_V1"]
            if row["address_id"] == "addr-unnamed-bbb="
        ]
        # Still cached from the first call.
        assert lookups.customer("000000000002") == "000000000002"
        lookups.reset()
        assert lookups.customer("000000000002") == "Renamed Ltd"


class TestCustomerDomains:
    """Every domain a buyer's addresses carry, not just the first.

    `customer_domain()` stops at the first non-empty one, which is right for a
    Slack details line and wrong for the CRM: a free-mail mailing address hides
    a usable tax-address domain one field away, and the buyer is then created as
    a placeholder whose domain is deliberately never replaced.
    """

    @staticmethod
    def _buyer_with_two_addresses(fake_feeds, mailing_domain, tax_domain):
        fake_feeds["AddressFeed_V1"] = fake_feeds["AddressFeed_V1"] + [
            {
                "address_id": "addr-mixed-mail=", "company_name": "",
                "email_domain": mailing_domain, "country_code": "US",
                "state_or_region": "CA", "city": "Springfield", "postal_code": "90000",
                "address_line_1": "1 Example Street",
                "valid_from": "2026-05-01T10:00:00Z", "insert_date": "2026-05-01T20:00:00Z",
                "update_date": "2026-05-01T20:00:00Z", "delete_date": "",
            },
            {
                "address_id": "addr-mixed-tax=", "company_name": "",
                "email_domain": tax_domain, "country_code": "US",
                "state_or_region": "CA", "city": "Springfield", "postal_code": "90000",
                "address_line_1": "1 Example Street",
                "valid_from": "2026-05-01T10:00:00Z", "insert_date": "2026-05-01T20:00:00Z",
                "update_date": "2026-05-01T20:00:00Z", "delete_date": "",
            },
        ]
        fake_feeds["AccountFeed_V1"] = fake_feeds["AccountFeed_V1"] + [
            {
                "account_id": "hash00000000000000000000000000000000mix1",
                "aws_account_id": "000000000031",
                "mailing_address_id": "addr-mixed-mail=",
                "tax_address_id": "addr-mixed-tax=",
                "tax_legal_name": "", "tax_registration_number": "",
                "catalog": "AWSMarketplace", "encrypted_account_id": "",
                "recipient_account_id": "", "owner_account_id": "",
                "valid_from": "2026-05-01T10:00:00Z", "insert_date": "2026-05-01T15:00:00Z",
                "update_date": "2026-05-01T15:00:00Z", "delete_date": "",
            },
        ]
        import lookups as _lookups

        _lookups.reset()


    @staticmethod
    def _with_revisions(fake_feeds, old_domain, current_domain):
        """One account, two revisions pointing at different addresses.

        The superseded row is listed first, as the feed's partition order
        delivers it, so a helper that walks history returns it first.
        """
        fake_feeds["AddressFeed_V1"] = fake_feeds["AddressFeed_V1"] + [
            {
                "address_id": "addr-former-xxx=", "company_name": "",
                "email_domain": old_domain, "country_code": "US",
                "state_or_region": "CA", "city": "Springfield", "postal_code": "90000",
                "address_line_1": "1 Example Street",
                "valid_from": "2026-02-01T10:00:00Z", "insert_date": "2026-02-01T20:00:00Z",
                "update_date": "2026-02-01T20:00:00Z", "delete_date": "",
            },
            {
                "address_id": "addr-current-yyy=", "company_name": "",
                "email_domain": current_domain, "country_code": "US",
                "state_or_region": "CA", "city": "Springfield", "postal_code": "90000",
                "address_line_1": "2 Example Street",
                "valid_from": "2026-09-01T10:00:00Z", "insert_date": "2026-09-01T20:00:00Z",
                "update_date": "2026-09-01T20:00:00Z", "delete_date": "",
            },
        ]
        base = {
            "account_id": "hash00000000000000000000000000000000rev1",
            "aws_account_id": "000000000032",
            "tax_address_id": "", "tax_legal_name": "", "tax_registration_number": "",
            "catalog": "AWSMarketplace", "encrypted_account_id": "",
            "recipient_account_id": "", "owner_account_id": "", "delete_date": "",
        }
        fake_feeds["AccountFeed_V1"] = fake_feeds["AccountFeed_V1"] + [
            {**base, "mailing_address_id": "addr-former-xxx=",
             "valid_from": "2026-02-01T10:00:00Z", "insert_date": "2026-02-01T15:00:00Z",
             "update_date": "2026-02-01T15:00:00Z"},
            {**base, "mailing_address_id": "addr-current-yyy=",
             "valid_from": "2026-09-01T10:00:00Z", "insert_date": "2026-09-01T15:00:00Z",
             "update_date": "2026-09-01T15:00:00Z"},
        ]
        import lookups as _lookups

        _lookups.reset()

    def test_lists_both_addresses_in_order(self, fake_feeds):
        self._buyer_with_two_addresses(fake_feeds, "gmail.com", "acme.example")
        assert lookups.customer_domains("000000000031") == ["gmail.com", "acme.example"]

    def test_customer_domain_still_returns_only_the_first(self, fake_feeds):
        """The Slack details line is unchanged — this is an addition, not a swap."""
        self._buyer_with_two_addresses(fake_feeds, "gmail.com", "acme.example")
        assert lookups.customer_domain("000000000031") == "gmail.com"

    def test_reads_the_current_revision_only(self, fake_feeds):
        """A superseded address must not outrank the one in force.

        `account_address_ids()` gathers every address *any* revision pointed at,
        which is right for deciding which rows belong to an account and wrong
        here: it walks the feed oldest partition first, so a long-replaced
        corporate domain would be chosen over today's, the CRM would match the
        wrong company, and a company created from it would keep the stale
        domain, since `domain` is never rewritten.
        """
        self._with_revisions(fake_feeds, old_domain="former.example",
                             current_domain="acme.example")
        assert lookups.customer_domains("000000000032") == ["acme.example"]

    def test_a_skip_domain_on_a_superseded_address_does_not_veto(self, fake_feeds):
        """`hubspot.preferred_domain()` lets one of our own domains win outright,
        so a historical address carrying one would decline a real customer's sync
        for good — AddressFeed identification fires once per buyer and is never
        retried. Scoping to the current revision is what keeps that veto honest.
        """
        self._with_revisions(fake_feeds, old_domain="ours.example",
                             current_domain="acme.example")
        assert lookups.customer_domains("000000000032") == ["acme.example"]

    def test_an_undelivered_current_address_falls_back_to_a_landed_one(self, fake_feeds):
        """A pointer into a row that has not arrived is not evidence of no domain.

        Accounts land ~00:37 and addresses ~05:56, so an account revised to point
        at a new address is readable hours before that address is. Dropping the
        domain we already hold would let the one-shot identification create a
        permanent placeholder for a buyer whose corporate domain is on file.
        """
        self._with_revisions(fake_feeds, old_domain="acme.example",
                             current_domain="pending.example")
        fake_feeds["AddressFeed_V1"] = [
            row for row in fake_feeds["AddressFeed_V1"]
            if row["address_id"] != "addr-current-yyy="
        ]
        import lookups as _lookups

        _lookups.reset()
        assert lookups.customer_domains("000000000032") == ["acme.example"]

    def test_the_fallback_never_outranks_a_landed_current_address(self, fake_feeds):
        """It is reached only when the current revision yields nothing, so it
        cannot resurrect the stale-domain bug it sits next to."""
        self._with_revisions(fake_feeds, old_domain="former.example",
                             current_domain="acme.example")
        assert lookups.customer_domains("000000000032") == ["acme.example"]

    def test_gathers_both_fields_of_the_current_revision(self, fake_feeds):
        """Account 1's newer revision points at `addr-second-ccc=`."""
        assert lookups.customer_domains("000000000001") == ["northwind.example"]

    def test_empty_for_an_unknown_account(self, fake_feeds):
        assert lookups.customer_domains("999999999999") == []
        assert lookups.customer_domains("") == []

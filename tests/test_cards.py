"""Feed card renderers and the three content hooks.

Heaviest coverage is on `_is_first_identification`, because both of its bugs were
found by running it over real data rather than by reading it.
"""

import cards
import feeds
import formatting
import lookups
import pytest


def address_row(fake_feeds, address_id, insert_date=None):
    """The newest version of one address from the fixtures."""
    rows = [r for r in fake_feeds["AddressFeed_V1"] if r["address_id"] == address_id]
    if insert_date:
        rows = [r for r in rows if r["insert_date"] == insert_date]
    return max(rows, key=lambda r: r["insert_date"])


class TestIdentificationFilter:
    def test_keeps_the_address_that_first_identifies_an_account(self, fake_feeds):
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        assert keep(address_row(fake_feeds, "addr-unnamed-bbb=")) is True

    def test_drops_a_later_address_on_an_already_identifiable_account(self, fake_feeds):
        """Account 1 was identifiable from `addr-named-aaa=`, so its second
        address tells us nothing new."""
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        assert keep(address_row(fake_feeds, "addr-second-ccc=")) is False

    def test_drops_a_revision_of_a_known_address(self, fake_feeds):
        """An address revised in place is not a new identification."""
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        revision = address_row(fake_feeds, "addr-revised-ggg=",
                               insert_date="2026-05-20T19:00:00Z")
        assert keep(revision) is False

    def test_drops_an_address_no_account_points_at(self, fake_feeds):
        """An address we cannot attribute to an account identifies nobody."""
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        assert keep(address_row(fake_feeds, "addr-orphan-fff=")) is False

    def test_ties_do_not_let_both_rows_through(self, fake_feeds):
        """Regression: a plain `insert_date <` test keeps *everything* when
        timestamps match.

        The backfill inserted six addresses for one account at the same instant
        and all six passed as "the first". Account 4 holds two addresses sharing
        one `insert_date`; exactly one may win, chosen deterministically.
        """
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        verdicts = [
            keep(address_row(fake_feeds, "addr-tie-1-ddd=")),
            keep(address_row(fake_feeds, "addr-tie-2-eee=")),
        ]
        assert sum(verdicts) == 1, "a tie must not admit both rows"

    def test_at_most_one_identification_per_account(self, fake_feeds):
        """The invariant the whole filter exists to hold.

        Regression for resolving through a single AccountFeed row: revisions of
        one account point at different addresses, which made two addresses of one
        customer look like two customers.
        """
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        per_account = {}
        for row in fake_feeds["AddressFeed_V1"]:
            if not keep(row):
                continue
            account = lookups.account_for_address(row["address_id"]) or {}
            key = account.get("aws_account_id", "?")
            per_account[key] = per_account.get(key, 0) + 1
        assert per_account, "the filter admitted nothing at all"
        assert all(count == 1 for count in per_account.values()), per_account

    def test_is_deterministic(self, fake_feeds):
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        rows = fake_feeds["AddressFeed_V1"]
        assert [keep(r) for r in rows] == [keep(r) for r in rows]

    def test_rejects_a_row_with_no_address_id_or_insert_date(self, fake_feeds):
        keep = cards.ROW_FILTERS[feeds.ADDRESS_FEED]
        assert keep({}) is False
        assert keep({"address_id": "addr-named-aaa="}) is False
        assert keep({"insert_date": "2026-01-01T00:00:00Z"}) is False


class TestAddressCard:
    def test_leads_with_the_company_when_there_is_one(self, fake_feeds):
        card = cards.render(feeds.ADDRESS_FEED,
                            address_row(fake_feeds, "addr-named-aaa="))
        assert "*Northwind Traders*" in card
        assert "`000000000001`" in card

    def test_does_not_repeat_the_account_id_as_a_pseudo_title(self, fake_feeds):
        """`*Account 000000000002*` above `` `000000000002` `` says it twice."""
        card = cards.render(feeds.ADDRESS_FEED,
                            address_row(fake_feeds, "addr-unnamed-bbb="))
        assert card.count("000000000002") == 1
        assert "*Account" not in card

    def test_keeps_the_domain_out_of_a_name_position(self, fake_feeds):
        """Slack linkifies anything domain-shaped, so a domain in a name position
        reads as a claim about who the customer is."""
        card = cards.render(feeds.ADDRESS_FEED,
                            address_row(fake_feeds, "addr-unnamed-bbb="))
        assert not card.startswith("*unnamed.example")
        assert "unnamed.example" in card

    def test_includes_the_location(self, fake_feeds):
        card = cards.render(feeds.ADDRESS_FEED,
                            address_row(fake_feeds, "addr-unnamed-bbb="))
        assert "SAN FRANCISCO" in card and "US" in card

    def test_a_renderer_that_raises_falls_back_to_generic(self, fake_feeds, monkeypatch):
        """One malformed row must not cost the whole notification."""
        def explode(row):
            raise ValueError("bad row")

        monkeypatch.setitem(cards.RENDERERS, feeds.ADDRESS_FEED, explode)
        card = cards.render(feeds.ADDRESS_FEED, {"address_id": "addr-x"})
        assert isinstance(card, str) and card


class TestSilentFeeds:
    def test_address_feed_is_no_longer_silent(self):
        """It was, until the measurements showed an address landing is the only
        moment we ever learn who a new customer is."""
        assert feeds.ADDRESS_FEED not in cards.SILENT_FEEDS

    def test_account_feed_stays_silent(self):
        """An account row carries no name at all — only hashed ids and pointers."""
        assert "AccountFeed_V1" in cards.SILENT_FEEDS

    def test_offer_attributes_stay_silent(self):
        assert "OfferProductFeed_V1" in cards.SILENT_FEEDS
        assert "OfferTargetFeed_V1" in cards.SILENT_FEEDS


class TestOfferFilter:
    def test_drops_an_offer_still_carrying_the_aws_placeholder_name(self):
        keep = cards.ROW_FILTERS["OfferFeed_V1"]
        assert keep({"name": "Offer created on 2026-03-02T11:30:17.388Z"}) is False

    def test_keeps_a_named_offer(self):
        keep = cards.ROW_FILTERS["OfferFeed_V1"]
        assert keep({"name": "Example Private Offer"}) is True

    def test_drops_an_offer_with_no_name(self):
        keep = cards.ROW_FILTERS["OfferFeed_V1"]
        assert keep({"name": ""}) is False
        assert keep({}) is False


class TestTaxFilter:
    def test_drops_a_row_with_no_tax_no_base_and_no_legal_amount(self):
        """14 of 21 rows in one August delivery said nothing at all."""
        keep = cards.ROW_FILTERS["TaxItemFeed_V1"]
        assert keep({"tax_amount": "0.00000", "taxable_amount": "0.00000",
                     "legal_amount": "0.00000"}) is False

    def test_keeps_a_row_carrying_real_tax(self):
        keep = cards.ROW_FILTERS["TaxItemFeed_V1"]
        assert keep({"tax_amount": "17.28000", "taxable_amount": "72.00000",
                     "legal_amount": "17.28000"}) is True


class TestFeeTaxDetection:
    """All four conditions are required. Verified against history: 28 invoices
    matched, and none of the 68 buyer-VAT (SELLING) rows."""

    BASE = {"transaction_type": "AWS_TAX_SHARE", "charge_side": "BUYING",
            "balance_impacting": "1", "amount": "-17.280000",
            "invoice_id": "EUINEE26-00000"}

    def test_matches_a_tax_on_the_aws_fee(self):
        assert cards.is_fee_tax(dict(self.BASE)) is True

    @pytest.mark.parametrize("field,value", [
        ("charge_side", "SELLING"),
        ("balance_impacting", "0"),
        ("amount", "0.00000"),
        ("transaction_type", "AWS_REV_SHARE"),
    ])
    def test_rejects_when_any_condition_fails(self, field, value):
        row = dict(self.BASE)
        row[field] = value
        assert cards.is_fee_tax(row) is False

    def test_groups_invoices_and_drops_blank_ids(self):
        rows = [dict(self.BASE), dict(self.BASE, invoice_id="")]
        assert list(cards.fee_tax_invoices(rows)) == ["EUINEE26-00000"]


class TestPayoutCard:
    """A bank payout and the lines that make it up.

    The payout row carries no customer and no agreement — only references. Its
    component lines point back through `disbursement_billing_event_id` and carry
    everything else, which is why the two are rendered as one card.

    Signs are relative to the AWS balance, not to a bank: revenue *leaves* the
    balance as -2400 when disbursed and the fee returns as +72. The card negates
    them so it reads as the build-up of the cash received.
    """

    PAYOUT = {"transaction_type": "DISBURSEMENT", "billing_event_id": "be-payout",
              "amount": "-2310.720000", "currency": "EUR",
              "disbursement_reference_number": "DAS0000000000000",
              "bank_trace_id": "6000000T0000"}
    REVENUE = {"transaction_type": "SELLER_REV_SHARE", "disbursement_billing_event_id": "be-payout",
               "amount": "-2400.000000", "currency": "EUR", "agreement_id": "agmt-0000000001",
               "invoice_id": "INV-0000", "usage_period_start_date": "2026-09-01T00:00:00Z",
               "usage_period_end_date": "2026-10-01T00:00:00Z"}
    FEE = {"transaction_type": "AWS_REV_SHARE", "disbursement_billing_event_id": "be-payout",
           "amount": "72.000000", "currency": "EUR"}

    def card(self, **payout):
        rows = [dict(self.PAYOUT, **payout), dict(self.REVENUE), dict(self.FEE)]
        cards_out = cards.aggregate_billing_events(rows)
        assert len(cards_out) == 1, "the payout absorbs its own component lines"
        return cards_out[0]

    def test_shows_both_reconciliation_identifiers(self, fake_feeds):
        """`bank_trace_id` matches the bank statement line and is on every payout;
        the AWS reference is absent on payouts before 2025-09."""
        card = self.card()
        assert "ref `DAS0000000000000`" in card
        assert "bank trace `6000000T0000`" in card

    def test_a_historical_payout_still_shows_its_bank_trace(self, fake_feeds):
        card = self.card(disbursement_reference_number="")
        assert "ref " not in card
        assert "bank trace `6000000T0000`" in card

    def test_reads_as_cash_received_not_as_a_balance_movement(self, fake_feeds):
        """The headline is what landed; the components must add up *to* it, so the
        feed's balance-relative signs are inverted."""
        card = self.card()
        assert "€2,310.72 paid to your bank" in card
        assert "€2,400.00 seller revenue" in card
        assert "-€72.00 AWS fee" in card

    def test_carries_the_service_period_and_agreement(self, fake_feeds):
        card = self.card()
        assert "period 1 Sep 2026 → 1 Oct 2026" in card
        assert "`agmt-0000000001`" in card

    def test_the_invoice_shown_is_the_sale_not_the_listing_fee(self, fake_feeds):
        """Every line of a real payout carries the agreement, and AWS writes them
        in no fixed order. Taking the first row with an `agreement_id` announced
        the AWS listing-fee invoice on one 2026-10-02 payout, whose fee
        row came first; the payout beside it was right only by luck."""
        fee_first = [
            dict(self.PAYOUT),
            dict(self.FEE, agreement_id="agmt-0000000001", invoice_id="EUINEE26-00000"),
            dict(self.REVENUE),
        ]
        card = cards.aggregate_billing_events(fee_first)[0]
        assert "invoice INV-0000" in card
        assert "EUINEE26-00000" not in card


class TestBuyerTaxLabel:
    """Tax AWS charged the buyer. Never our income, never our liability — and
    not always VAT.

    A US-domiciled buyer is taxed `Sales`/`SellerUse`, which `TaxItemFeed_V1`
    knows and the consumer does not read. One real card read `-€85.80 buyer VAT`
    for 8.25% Texas sales and use tax split across a state, a city and a transit
    authority. `broker_id` is on the row already and separates the two cleanly.
    """

    SALE = {"transaction_type": "SELLER_REV_SHARE", "charge_side": "SELLING",
            "action": "INVOICED", "balance_impacting": "1", "amount": "1300.000000",
            "currency": "EUR", "agreement_id": "agmt-0000000002"}

    def tax(self, broker, amount):
        return {"transaction_type": "AWS_TAX_SHARE", "charge_side": "SELLING",
                "action": "INVOICED", "balance_impacting": "0", "amount": amount,
                "currency": "EUR", "broker_id": broker, "agreement_id": "agmt-0000000002"}

    def test_an_eu_buyers_tax_is_called_vat(self):
        assert cards._billing_label(self.tax("AWS_EUROPE", "456.00")) == (
            "buyer VAT (not your balance)"
        )

    def test_a_non_eu_buyers_tax_is_not_called_vat(self):
        """8.25% Texas sales and use tax is not VAT, and saying so claimed a tax
        treatment that was never applied."""
        assert cards._billing_label(self.tax("AWS_INC", "-85.800000")) == (
            "buyer tax (not your balance)"
        )

    def test_an_unknown_broker_degrades_to_the_neutral_label(self):
        assert "VAT" not in cards._billing_label(self.tax("", "10.00"))

    def test_tax_on_our_own_fee_is_unaffected(self):
        fee_tax = dict(self.tax("AWS_EUROPE", "-17.280000"), charge_side="BUYING",
                       balance_impacting="1")
        assert cards._billing_label(fee_tax) == "tax on AWS fee"

    def test_buyer_tax_is_shown_unsigned_whichever_way_aws_signed_it(self, fake_feeds):
        """EU VAT arrives positive and US tax negative on otherwise identical
        rows. A minus reads as money off our revenue, which it never is."""
        eu = cards._billing_amounts([self.tax("AWS_EUROPE", "456.00")])
        us = cards._billing_amounts([self.tax("AWS_INC", "-85.800000")])
        assert eu == "€456.00 buyer VAT (not your balance)"
        assert us == "€85.80 buyer tax (not your balance)"

    def test_the_other_lines_keep_their_signs(self, fake_feeds):
        """Only the buyer tax is unsigned — a fee really is money off the payout."""
        fee = {"transaction_type": "AWS_REV_SHARE", "charge_side": "BUYING",
               "amount": "-39.000000", "currency": "EUR"}
        assert cards._billing_amounts([fee]) == "-€39.00 AWS fee"
        assert cards._billing_amounts([fee], negate=True) == "€39.00 AWS fee"


class TestUnnamedBuyerHeadline:
    """A buyer with no company name: placeholder *and* id, never a bare id.

    Two opposite mistakes, both made here. `lookups.customer()` falls back to
    the account id so a headline is never empty, and these renderers took that
    at face value — four cards in one morning led with *012345678901* in bold,
    which reads as the company's name. Replacing it with "Unnamed customer"
    alone is the other one: ~47% of buyers have no `company_name` and never
    will, so every such card would read identically in the one line the channel
    is scanned by, and the id is what tells two of them apart.

    So both, and the backticks carry the distinction: a code span is an
    identifier, bold text is a name.

    Account `000000000005` in the fixtures is that buyer — a real account with
    no company name, no legal name and no address.
    """

    UNNAMED = "hash0000000000000000000000000000000000e5"
    BARE_ID = "000000000005"

    def agreement_card(self, **row):
        return cards.agreement(
            {"acceptor_account_id": self.UNNAMED, "agreement_id": "agmt-0000000009",
             "status": "ACTIVE", "offer_id": "", **row}
        )

    def test_the_headline_says_unnamed_and_still_carries_the_id(self, fake_feeds):
        assert self.agreement_card().splitlines()[0] == f"*Unnamed customer `{self.BARE_ID}`*"

    def test_the_id_is_never_bold_and_bare(self, fake_feeds):
        """`*012345678901*` is the rendering that reads as a company name."""
        assert f"*{self.BARE_ID}*" not in self.agreement_card()

    def test_the_id_appears_once(self, fake_feeds):
        """Twice is the `012345678901 (`012345678901`)` defect, in another shape."""
        assert self.agreement_card().count(self.BARE_ID) == 1

    def test_the_offer_still_follows_the_buyer(self, fake_feeds):
        card = self.agreement_card(offer_id="offer-example000001")
        assert card.splitlines()[0].startswith(f"*Unnamed customer `{self.BARE_ID}` — ")

    def test_a_named_buyer_is_unaffected(self, fake_feeds):
        card = cards.agreement(
            {"acceptor_account_id": "hash0000000000000000000000000000000000a1",
             "agreement_id": "agmt-0000000001", "status": "ACTIVE", "offer_id": ""}
        )
        headline = card.splitlines()[0]
        assert headline.startswith("*Northwind Nordics AB")
        assert "Unnamed" not in headline

    def test_a_term_card_reaches_the_buyer_through_the_agreement(self, fake_feeds):
        """Terms and charges carry only `agreement_id`, so the buyer has to be
        looked up — and used to come back as a bare id in the headline."""
        fake_feeds["AgreementFeed_V1"] = fake_feeds["AgreementFeed_V1"] + [
            {"agreement_id": "agmt-0000000009", "acceptor_account_id": self.UNNAMED,
             "offer_id": "", "product_id": "", "agreement_status": "ACTIVE",
             "valid_from": "2026-07-02T00:00:00Z", "insert_date": "2026-07-02T00:00:00Z",
             "update_date": "2026-07-02T00:00:00Z", "delete_date": ""}
        ]
        lookups.reset()
        card = cards.agreement_term({"agreement_id": "agmt-0000000009", "term_type": "SupportTerm"})
        assert card.splitlines()[0] == f"*Unnamed customer `{self.BARE_ID}`*"
        assert "`agmt-0000000009`" in card

    def test_a_card_with_no_resolvable_buyer_keeps_its_own_fallback(self, fake_feeds):
        """An unknown agreement is not a customer card, so it must not claim to
        name one."""
        card = cards.agreement_term({"agreement_id": "agmt-nothere", "term_type": "SupportTerm"})
        assert card.splitlines()[0] == "*Agreement term*"

    def test_an_offer_target_shows_the_id_once_not_twice(self, fake_feeds):
        """`f"{target} (`{value}`)"` rendered the id either side of the bracket
        when `customer()` handed back the id as the name."""
        card = cards.offer_target(
            {"offer_id": "offer-00000000001", "value": self.BARE_ID,
             "polarity": "PositiveTargeting"}
        )
        assert f"`{self.BARE_ID}`" in card
        assert card.count(self.BARE_ID) == 1

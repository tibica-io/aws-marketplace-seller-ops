"""The events Lambda's formatters and the naming helpers they share."""

import copy

import pytest

# Both stacks have a module named `handler`; conftest loads each by path under an
# unambiguous name so this cannot silently resolve to the consumer's.
import events_handler as handler

CREATED = {
    "detail-type": "Purchase Agreement Created - Proposer",
    "source": "aws.agreement-marketplace",
    "time": "2026-09-07T13:09:44Z",
    "resources": ["arn:aws:aws-marketplace::aws:agreement:agmt-example000000001"],
    "detail": {
        "agreement": {"id": "agmt-example000000001", "endTime": "9999-01-01T00:00:00Z",
                      "intent": "NEW", "status": "ACTIVE"},
        "acceptor": {"accountId": "000000000001"},
        "proposer": {"name": "Seller OU", "accountId": "000000000042"},
        "offer": {"name": "Example Private Offer", "id": "offer-example000001"},
        "product": {"title": "Example Hosting Product", "id": "prod-example0000001"},
        "catalog": "AWSMarketplace",
    },
}

LICENSE = {
    "detail-type": "License Updated - Manufacturer",
    "source": "aws.agreement-marketplace",
    "time": "2026-09-07T13:10:34Z",
    "resources": [],
    "detail": {
        "agreement": {"id": "agmt-example000000001"},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
        # License events carry `code`, not `title` — and *also* an id.
        "product": {"code": "examplecode0000000000001", "id": "prod-example0000001"},
        "license": {"arn": "arn:aws:license-manager::000000000000:license:l-example"},
        "catalog": "AWSMarketplace",
    },
}


# An offer made to *us*: `aws.discovery-marketplace` reports the buying side, so
# the seller is somebody else and the product is theirs. Shape taken from the one
# in the log group, with the identifiers replaced.
PRIVATE_OFFER = {
    "detail-type": "Private Offer Available",
    "source": "aws.discovery-marketplace",
    "time": "2026-12-09T13:05:35Z",
    "resources": [],
    "detail": {
        "catalog": "AWSMarketplace",
        "product": {"id": "prod-vendor00000001", "title": "Some Vendor Storefront"},
        "offer": {
            "id": "offer-vendor0000001",
            "name": "Some Vendor Storefront - express private offer - 2026-12-09 13:04:22 UTC",
            "expirationDate": "2027-01-08T23:59:59.999Z",
            "publishDate": "2026-12-09T13:05:35.922Z",
        },
        "sellerOfRecord": {"name": "Some Vendor"},
        "requestId": "00000000-0000-0000-0000-000000000000",
    },
}


def render(event):
    detail_type = event.get("detail-type", "Unknown")
    formatter = handler.FORMATTERS.get(detail_type, handler.format_generic)
    return formatter(event)


def body_of(blocks):
    return "\n".join(
        (b.get("text") or {}).get("text", "")
        for b in blocks
        if b.get("type") == "section"
    )


class TestEventProduct:
    def test_uses_the_payload_title_when_present(self, fake_feeds):
        """Agreement events carry `product.title` outright — no lookup, nothing
        that can lag behind the event."""
        result = handler.event_product(CREATED["detail"])
        assert "Example Hosting Product" in result
        assert "`prod-example0000001`" in result

    def test_resolves_a_code_when_there_is_no_title(self, fake_feeds):
        """Regression: preferring `product.id` over `product.code` looked correct
        on an agreement event and silently dropped the resolved title on every
        License event, which carries both."""
        result = handler.event_product(LICENSE["detail"])
        assert "Example Hosting Product" in result, "lost the title to the bare id"

    def test_prefers_the_pasteable_id_in_the_code_span(self, fake_feeds):
        """`prod-…` can be pasted into the console; the 25-char code cannot."""
        result = handler.event_product(LICENSE["detail"])
        assert "`prod-example0000001`" in result
        assert "examplecode0000000000001" not in result

    def test_falls_back_to_a_bare_id(self, fake_feeds):
        result = handler.event_product({"product": {"id": "prod-unknown00000001"}})
        assert result == "`prod-unknown00000001`"

    def test_empty_when_the_event_carries_no_product(self, fake_feeds):
        assert handler.event_product({}) == ""
        assert handler.event_product({"product": {}}) == ""

    def test_new_subscription_card_names_the_product(self, fake_feeds):
        """The whole point: this line was silently absent because the formatter
        read only `product.code`, which agreement events do not carry."""
        _, blocks = render(CREATED)
        assert "*Product:*" in body_of(blocks)
        assert "Example Hosting Product" in body_of(blocks)


class TestNamedCustomer:
    def test_shows_a_resolved_name_with_the_id(self, fake_feeds):
        assert handler.named_customer("000000000001") == (
            "Northwind Nordics AB (`000000000001`)"
        )

    def test_does_not_print_the_id_twice(self, fake_feeds):
        """Regression: `lookups.customer()` falls back to the account id, so this
        rendered `` 000000000002 (`000000000002`) ``."""
        result = handler.named_customer("000000000002")
        assert result == "`000000000002`"
        assert result.count("000000000002") == 1

    def test_empty_for_no_account(self, fake_feeds):
        assert handler.named_customer("") == ""
        assert handler.named_customer(None) == ""


class TestWithCustomer:
    def test_appends_a_real_name(self, fake_feeds):
        assert handler.with_customer("New subscription", "000000000001") == (
            "New subscription — Northwind Nordics AB"
        )

    def test_leaves_the_headline_clean_when_only_an_id_is_known(self, fake_feeds):
        """An account id is not a name; in a headline it reads as noise, and it is
        already on the Customer line and in the footer."""
        assert handler.with_customer("New subscription", "000000000002") == (
            "New subscription"
        )

    def test_leaves_the_headline_clean_for_an_unknown_account(self, fake_feeds):
        assert handler.with_customer("New subscription", "999999999999") == (
            "New subscription"
        )


class TestDomainHint:
    def test_offers_the_domain_for_an_unnamed_customer(self, fake_feeds):
        assert handler.customer_hint("000000000002") == "unnamed.example"

    def test_empty_before_the_address_has_landed(self, fake_feeds):
        """A first-time buyer has no address for ~17 h, so their first card can
        only ever show a bare account id."""
        assert handler.customer_hint("999999999999") == ""

    def test_the_card_omits_the_line_rather_than_showing_it_blank(self, fake_feeds):
        event = copy.deepcopy(CREATED)
        event["detail"]["acceptor"]["accountId"] = "999999999999"
        _, blocks = render(event)
        assert "*Domain:*" not in body_of(blocks)


class TestHeadlines:
    def test_a_renewal_does_not_read_as_a_new_sale(self, fake_feeds):
        event = copy.deepcopy(CREATED)
        event["detail"]["agreement"]["intent"] = "RENEW"
        _, blocks = render(event)
        assert "renewed" in blocks[0]["text"]["text"].lower()

    def test_perpetual_end_date_reads_as_no_end_date(self, fake_feeds):
        _, blocks = render(CREATED)
        assert "no end date" in body_of(blocks)

    def test_an_acceptor_variant_is_our_own_subscription(self, fake_feeds):
        """The suffix decides whether this is churn risk or our own lapse."""
        event = copy.deepcopy(CREATED)
        event["detail-type"] = "Purchase Agreement Ending - Acceptor"
        event["detail"]["agreement"]["endTime"] = "2026-12-01T00:00:00Z"
        _, blocks = render(event)
        assert "our own" in blocks[0]["text"]["text"].lower()

    def test_an_unmapped_detail_type_still_reads_usefully(self, fake_feeds):
        """New detail-types appear without warning."""
        event = copy.deepcopy(CREATED)
        event["detail-type"] = "Purchase Agreement Teleported - Proposer"
        fallback, blocks = render(event)
        assert fallback
        assert "agmt-example000000001" in body_of(blocks) + str(blocks)


class TestBlockKitLimits:
    """Slack rejects the whole message, so these are hard limits."""

    EVENTS = [CREATED, LICENSE, PRIVATE_OFFER]

    @pytest.mark.parametrize("event", EVENTS, ids=lambda e: e["detail-type"])
    def test_within_slack_limits(self, event, fake_feeds):
        fallback, blocks = render(event)
        assert fallback, "fallback text is required"
        assert len(blocks) <= 50
        for block in blocks:
            text = (block.get("text") or {}).get("text")
            if text is None:
                text = "".join(e.get("text", "") for e in block.get("elements", []))
            assert len(text) <= 3000
            if block.get("type") == "header":
                assert len(text) <= 150
            assert text.count("`") % 2 == 0, f"unbalanced code span: {text!r}"

    def test_a_very_long_product_title_cannot_break_the_header(self, fake_feeds):
        event = copy.deepcopy(CREATED)
        event["detail"]["product"]["title"] = "X" * 400
        _, blocks = render(event)
        assert len(blocks[0]["text"]["text"]) <= 150


class TestPrivateOfferAvailable:
    """We are also a buyer, and this is the one card that says so outright."""

    def test_the_headline_says_the_offer_is_for_us(self, fake_feeds):
        """A reader scanning a seller channel must not take this for a sale."""
        _, blocks = render(PRIVATE_OFFER)
        assert "available to us" in blocks[0]["text"]["text"]

    def test_it_names_the_seller(self, fake_feeds):
        assert "*Seller:* Some Vendor" in body_of(render(PRIVATE_OFFER)[1])

    def test_every_name_comes_from_the_payload(self, fake_feeds):
        """Our feeds know nothing about another vendor's catalogue, so a lookup
        would return a bare id while looking like it had tried."""
        body = body_of(render(PRIVATE_OFFER)[1])
        assert "Some Vendor Storefront" in body
        assert "`prod-vendor00000001`" in body
        assert "`offer-vendor0000001`" in body

    def test_it_shows_when_the_offer_lapses(self, fake_feeds):
        assert "*Expires:* 8 Jan 2027" in body_of(render(PRIVATE_OFFER)[1])

    def test_it_survives_a_payload_with_nothing_in_it(self, fake_feeds):
        """Everything here is best effort; an empty card still has to render."""
        bare = {"detail-type": "Private Offer Available", "source": "aws.discovery-marketplace",
                "time": "2026-12-09T13:05:35Z", "detail": {}}
        fallback, blocks = render(bare)
        assert fallback
        assert len(blocks) == 3


class TestActor:
    def test_shortens_an_assumed_role_arn(self):
        arn = "arn:aws:sts::000000000042:assumed-role/SomeRole/someuser"
        assert handler.actor(arn) == "someuser (SomeRole)"

    def test_handles_a_plain_arn(self):
        assert handler.actor("arn:aws:iam::000000000042:user/someuser") == "someuser"

    def test_handles_nothing(self):
        assert handler.actor("") == "unknown actor"
        assert handler.actor(None) == "unknown actor"

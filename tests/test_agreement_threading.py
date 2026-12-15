"""One agreement is one thread.

A single purchase emits a burst of events seconds apart — the sale, the buyer's
eligibility level, the licence that provisions it — and the channel showed them
as three unrelated top-level cards that happened to share an id. The events stack
had written `event_cards` since the day it was built, purely so the data feeds
consumer could thread the next morning's rows; it never read its own table.

Measured over all 131 events in the log group: 88 carry an agreement id across 32
agreements, 24 of which emit more than one event, at gaps of 1–80 s and twice at
25 h. So the pointer the first card writes is always there for the rest — except
in the four bursts containing a same-second pair, which no read-then-write can
order and which this does not pretend to fix.
"""

import copy

import events_handler as handler
import pytest

AGREEMENT = "agmt-example000000007"

CREATED = {
    "detail-type": "Purchase Agreement Created - Proposer",
    "source": "aws.agreement-marketplace",
    "time": "2026-12-11T12:20:45Z",
    "resources": [f"arn:aws:aws-marketplace::aws:agreement:{AGREEMENT}"],
    "detail": {
        "agreement": {"id": AGREEMENT, "acceptanceTime": "2026-12-11T12:20:35.416Z",
                      "endTime": "2027-02-11T12:20:35.416Z", "intent": "NEW",
                      "status": "ACTIVE"},
        "acceptor": {"accountId": "000000000001"},
        "proposer": {"name": "Seller OU", "accountId": "000000000042"},
        "offer": {"name": "Example Private Offer", "id": "offer-example000001"},
        "product": {"title": "Example Hosting Product", "id": "prod-example0000001"},
        "catalog": "AWSMarketplace",
    },
}

# The type that arrived unannounced on 2026-12-09 and ties with the sale to the
# second. It carries an id-only product, no title and no code.
ELIGIBILITY = {
    "detail-type": "Purchase Agreement Buyer Eligibility Updated - Manufacturer",
    "source": "aws.agreement-marketplace",
    "time": "2026-12-11T12:20:45Z",
    "resources": [f"arn:aws:aws-marketplace::aws:agreement:{AGREEMENT}"],
    "detail": {
        "agreement": {"id": AGREEMENT},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
        "product": {"id": "prod-example0000001"},
        "eligibilityLevel": {"previousLevel": "", "level": "ESTABLISHED",
                             "updatedAt": "2026-12-11T12:20:44.449Z"},
        "catalog": "AWSMarketplace",
    },
}

LICENSE = {
    "detail-type": "License Updated - Manufacturer",
    "source": "aws.agreement-marketplace",
    "time": "2026-12-11T12:21:30Z",
    "resources": [f"arn:aws:aws-marketplace::aws:agreement:{AGREEMENT}"],
    "detail": {
        "agreement": {"id": AGREEMENT},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
        "product": {"code": "examplecode0000000000001", "id": "prod-example0000001"},
        "license": {"arn": "arn:aws:license-manager::000000000000:license:l-example"},
        "catalog": "AWSMarketplace",
    },
}

# A day later, and the far end of the measured range: two bursts span 25 h.
ENDING = {
    "detail-type": "Purchase Agreement Ending - Proposer",
    "source": "aws.agreement-marketplace",
    "time": "2026-12-12T13:20:45Z",
    "resources": [f"arn:aws:aws-marketplace::aws:agreement:{AGREEMENT}"],
    "detail": {
        "agreement": {"id": AGREEMENT, "endTime": "2027-02-11T12:20:35.416Z",
                      "status": "ACTIVE"},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
        "catalog": "AWSMarketplace",
    },
}

OFFER_RELEASED = {
    "detail-type": "Offer Released",
    "source": "aws.marketplacecatalog",
    "time": "2026-12-11T09:00:00Z",
    "resources": ["arn:aws:aws-marketplace:us-east-1::offer/offer-example000001"],
    "detail": {"catalog": "AWSMarketplace"},
}


def order(fake_ts):
    """`ts-3` -> 3. Stands in for the numeric order a real `ts` carries."""
    return int(fake_ts.split("-")[1])


@pytest.fixture
def rig(monkeypatch, fake_feeds):
    """Capture posts and stand in for the pointer table, touching no service."""
    state = {"posts": [], "pointers": {}, "drop": set()}

    def post(fallback, blocks, thread_ts=None):
        state["posts"].append(
            {"fallback": fallback, "blocks": blocks,
             "thread_ts": thread_ts, "broadcast": bool(thread_ts)}
        )
        return f"ts-{len(state['posts'])}"

    def remember(kind, identifier, thread_ts, note=""):
        # `state["drop"]` names keys whose write is swallowed, which is what
        # every failure in `event_cards` looks like from here.
        if f"{kind}#{identifier}" in state["drop"]:
            return False
        state["pointers"][f"{kind}#{identifier}"] = thread_ts
        return True

    def remember_forward(kind, identifier, thread_ts, note=""):
        key = f"{kind}#{identifier}"
        if key in state["drop"]:
            return False
        current = state["pointers"].get(key)
        if current is not None and order(current) > order(thread_ts):
            return False
        state["pointers"][key] = thread_ts
        return True

    monkeypatch.setattr(handler, "post", post)
    monkeypatch.setattr(handler.event_cards, "remember", remember)
    monkeypatch.setattr(handler.event_cards, "remember_forward", remember_forward)
    monkeypatch.setattr(
        handler.event_cards,
        "thread_for",
        lambda kind, identifier: state["pointers"].get(f"{kind}#{identifier}", ""),
    )
    monkeypatch.setattr(handler.change_sets, "thread_for", lambda cs_id: "")
    # The CRM is exercised in its own suite and runs after the card either way.
    monkeypatch.setattr(handler, "sync_company", lambda event: None)
    return state


class TestOneAgreementOneThread:
    def test_the_sale_opens_the_thread(self, rig):
        handler.handler(CREATED, None)
        assert rig["posts"][0]["thread_ts"] is None

    def test_the_licence_replies_to_the_sale(self, rig):
        """45 s apart in the measured burst, and three unrelated cards before."""
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)

        sale, licence = rig["posts"]
        assert licence["thread_ts"] == "ts-1", "the licence floated free of its sale"

    def test_a_warning_a_day_later_still_lands_in_the_thread(self, rig):
        """The pointer's 30-day TTL covers the 25 h bursts in the log group."""
        handler.handler(CREATED, None)
        handler.handler(ENDING, None)

        assert rig["posts"][1]["thread_ts"] == "ts-1"

    def test_every_reply_is_also_sent_to_the_channel(self, rig):
        """Threading groups a burst; it must not hide half of it. These threads
        hang off cards hours to a day old and nobody scrolls back to open one."""
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)

        assert rig["posts"][1]["broadcast"] is True

    def test_the_agreement_pointer_stays_on_the_root(self, rig):
        """Not on the reply. A pointer at a reply would make the next card in the
        burst a reply to a reply, and would leave tomorrow's feed rows hanging off
        the licence update rather than off the sale a reader remembers."""
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)

        assert rig["pointers"][f"agreement#{AGREEMENT}"] == "ts-1"

    def test_a_shared_pointer_tracks_the_most_recent_top_level_card(self, rig):
        """An account and an offer outlive any one agreement, so they track the
        latest thread opened about them rather than the latest card. A reply
        stores nothing: it belongs to the agreement's story, not the buyer's."""
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)

        assert rig["pointers"]["account#000000000001"] == "ts-1"
        assert rig["pointers"]["offer#offer-example000001"] == "ts-1"

    def test_an_old_agreement_cannot_drag_a_shared_pointer_into_its_thread(self, rig):
        """One buyer purchases several times, and auto-renew mints a fresh
        agreement every month, so yesterday's agreement gets cards today.

        Storing that reply's `ts` on the account is wrong by a whole thread, not
        by one message: Slack reparents a reply's `ts` to its thread's root, so
        the next customer identification would open under the *older* sale even
        though the pointer named a newer message."""
        newer = copy.deepcopy(CREATED)
        newer["detail"]["agreement"]["id"] = "agmt-example000000009"
        newer["resources"] = ["arn:aws:aws-marketplace::aws:agreement:agmt-example000000009"]

        handler.handler(CREATED, None)   # ts-1, the older sale
        handler.handler(newer, None)     # ts-2, the same buyer's newer sale
        handler.handler(ENDING, None)    # ts-3, a reply in the older sale's thread

        assert rig["posts"][2]["thread_ts"] == "ts-1", "the warning left its thread"
        assert rig["pointers"]["account#000000000001"] == "ts-2", "followed a reply backwards"
        assert rig["pointers"][f"agreement#{AGREEMENT}"] == "ts-1", "the agreement lost its root"

    def test_an_older_agreement_cannot_claim_a_gap_and_keep_it(self, rig):
        """The gap repair and the ordering rule have to hold together.

        If the newer sale's own write is swallowed, an older agreement's reply
        reaches the empty key first and fills it with a stale root. Forward-only
        is what makes that temporary: the newer agreement's next card carries a
        newer root and takes the key back, where a fill-only-if-absent rule would
        have left the older one in place for good."""
        newer = copy.deepcopy(CREATED)
        newer["detail"]["agreement"]["id"] = "agmt-example000000009"
        newer["resources"] = ["arn:aws:aws-marketplace::aws:agreement:agmt-example000000009"]
        newer_licence = copy.deepcopy(LICENSE)
        newer_licence["detail"]["agreement"]["id"] = "agmt-example000000009"
        newer_licence["resources"] = list(newer["resources"])

        handler.handler(CREATED, None)          # ts-1, the older sale
        rig["drop"].add("account#000000000001")
        handler.handler(newer, None)            # ts-2, newer sale, write swallowed
        rig["drop"].clear()
        handler.handler(ENDING, None)           # ts-3, the older agreement replies
        assert rig["pointers"]["account#000000000001"] == "ts-1", "the stale fill is the premise"

        handler.handler(newer_licence, None)    # ts-4, the newer agreement replies

        assert rig["pointers"]["account#000000000001"] == "ts-2", "stuck on the older thread"

    def test_a_reply_repairs_a_shared_pointer_the_sale_failed_to_write(self, rig):
        """Every write here is swallowed, so the sale's account pointer can
        simply be missing. Until shared keys stopped following replies, the next
        card in the burst repaired that by accident; now it is deliberate.

        It matters because a missing account pointer is not an unthreaded
        message, it is no message: a customer identification with nothing to
        answer stays silent by design."""
        rig["drop"].add("account#000000000001")

        handler.handler(CREATED, None)   # ts-1, its account write swallowed
        rig["drop"].clear()
        handler.handler(LICENSE, None)   # ts-2, a reply in the sale's thread

        assert rig["pointers"]["account#000000000001"] == "ts-1", "the gap was left open"

    def test_the_repair_names_the_root_rather_than_the_reply(self, rig):
        """A pointer at the licence card would hand the identification a reply's
        `ts`, and Slack would reparent it anyway — so write what that resolves
        to, which is the sale."""
        rig["drop"].add("offer#offer-example000001")

        handler.handler(CREATED, None)
        rig["drop"].clear()
        handler.handler(LICENSE, None)

        assert rig["pointers"]["offer#offer-example000001"] == "ts-1"

    def test_a_repair_never_overwrites_a_newer_pointer(self, rig):
        """The whole reason a reply may not call `remember()`."""
        newer = copy.deepcopy(CREATED)
        newer["detail"]["agreement"]["id"] = "agmt-example000000009"
        newer["resources"] = ["arn:aws:aws-marketplace::aws:agreement:agmt-example000000009"]

        handler.handler(CREATED, None)   # ts-1, the older sale
        handler.handler(newer, None)     # ts-2, the newer sale
        handler.handler(ENDING, None)    # ts-3, a reply under the older sale

        assert rig["pointers"]["account#000000000001"] == "ts-2"

    def test_a_third_card_still_answers_the_sale(self, rig):
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)
        handler.handler(ENDING, None)

        assert [post["thread_ts"] for post in rig["posts"]] == [None, "ts-1", "ts-1"]

    def test_an_event_with_no_agreement_posts_top_level(self, rig):
        """An offer release is not part of any one subscription's story."""
        handler.handler(CREATED, None)
        handler.handler(OFFER_RELEASED, None)

        assert rig["posts"][1]["thread_ts"] is None

    def test_a_different_agreement_opens_its_own_thread(self, rig):
        other = copy.deepcopy(CREATED)
        other["detail"]["agreement"]["id"] = "agmt-example000000008"
        other["resources"] = ["arn:aws:aws-marketplace::aws:agreement:agmt-example000000008"]

        handler.handler(CREATED, None)
        handler.handler(other, None)

        assert rig["posts"][1]["thread_ts"] is None


class TestListingAvailableIsSilent:
    """The twin of `Private Offer Available`, arriving in the same second for the
    same offer with the offer's name and publish date missing. One thing, one
    card, and the survivor is the one that can name it."""

    LISTING = {
        "detail-type": "Listing Available",
        "source": "aws.discovery-marketplace",
        "time": "2026-12-09T13:05:35Z",
        "resources": [],
        "detail": {
            "catalog": "AWSMarketplace",
            "product": {"id": "prod-vendor00000001", "title": "Some Vendor Storefront"},
            "offer": {"id": "offer-vendor0000001",
                      "expirationDate": "2027-01-08T23:59:59.999Z"},
            "sellerOfRecord": {"name": "Some Vendor"},
        },
    }

    def test_it_posts_nothing(self, rig):
        handler.handler(self.LISTING, None)
        assert rig["posts"] == []

    def test_the_invocation_still_succeeds(self, rig):
        assert handler.handler(self.LISTING, None)["statusCode"] == 200


class TestEligibilityIsSilent:
    def test_it_posts_nothing(self, rig):
        """It lands in the same second as the sale and restates it line for line;
        the one fact it adds is a level nobody acts on."""
        handler.handler(ELIGIBILITY, None)

        assert rig["posts"] == []

    def test_it_does_not_claim_the_thread(self, rig):
        """It used to tie with the sale for the pointer, which decided by luck
        whether the burst hung off the sale or off the eligibility card."""
        handler.handler(ELIGIBILITY, None)
        handler.handler(CREATED, None)
        handler.handler(LICENSE, None)

        assert rig["pointers"][f"agreement#{AGREEMENT}"] == "ts-1"
        assert rig["posts"][1]["thread_ts"] == "ts-1"

    def test_the_invocation_still_succeeds(self, rig):
        """EventBridge retries a non-200, which would be a loop over an event we
        deliberately do not post."""
        assert handler.handler(ELIGIBILITY, None)["statusCode"] == 200


class TestIdOnlyProduct:
    def test_an_id_resolves_to_a_title(self, fake_feeds):
        """`lookups.product_title()` indexes ProductFeed by `product_id` as well
        as by `product_code`. Reading only the code is why a card printed a bare
        `prod-…` beside a sale card naming the same product in the same second."""
        result = handler.event_product({"product": {"id": "prod-example0000001"}})

        assert "Example Hosting Product" in result
        assert "`prod-example0000001`" in result

    def test_an_unknown_id_is_still_shown_in_full(self, fake_feeds):
        """A truncated id cannot be pasted anywhere."""
        assert handler.event_product(
            {"product": {"id": "prod-unknown00000001"}}
        ) == "`prod-unknown00000001`"


class TestGenericCard:
    def test_it_does_not_print_the_agreement_id_twice(self, fake_feeds):
        """`trace()` already puts it in the footer, and no mapped formatter
        repeats it on a line of its own."""
        unmapped = copy.deepcopy(ELIGIBILITY)
        unmapped["detail-type"] = "Purchase Agreement Advisory Issued - Manufacturer"

        _, blocks = handler.format_generic(unmapped)
        # The footer is a context block, so its text hangs off `elements` rather
        # than `text` — counting only `text` would pass while saying nothing.
        rendered = "\n".join(
            [(block.get("text") or {}).get("text", "") for block in blocks]
            + [
                element.get("text", "")
                for block in blocks
                for element in block.get("elements") or []
            ]
        )

        assert AGREEMENT in rendered, "the footer lost the agreement id"
        assert rendered.count(AGREEMENT) == 1

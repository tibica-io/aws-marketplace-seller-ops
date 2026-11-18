"""Linking a feed row back to the EventBridge card that announced the same fact.

The two pipelines report one business event twice — ② within seconds, ① the next
morning — and the channel showed that as two unrelated cards. Cloning a private
offer produced four messages across 11 hours, and the feed card was the only one
that knew the offer's *name*.

The join is real for lifecycle feeds and impossible for money ones, so these
tests pin both halves: that agreements and offers thread, and that billing and
tax deliberately do not. Measured over 30 days of events, `BillingEventFeed_V1`
joins 21 of 62 rows with 48% of those parents already over 48 h old, and
`TaxItemFeed_V1` joins 0 of 21 — EventBridge emits no money events at all, so
there is nothing on the other end.
"""

import cards
import consumer_handler as consumer
import event_cards
import events_handler as events
import feeds
import pytest


def sns(feed, execution="exec-1"):
    return {
        "feedType": feed,
        "executionStatus": "COMPLETED",
        "processedFiles": ["data.csv"],
        "executionId": execution,
    }


AGREEMENT_EVENT = {
    "detail-type": "Purchase Agreement Created - Proposer",
    "source": "aws.agreement-marketplace",
    "time": "2026-09-13T07:31:00Z",
    "detail": {
        "agreement": {"id": "agmt-example000000001", "status": "ACTIVE"},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
    },
}

OFFER_RELEASED = {
    "detail-type": "Offer Released",
    "source": "aws.marketplacecatalog",
    "time": "2026-09-16T13:43:00Z",
    "resources": [
        "arn:aws:aws-marketplace:us-east-1:000000000000:AWSMarketplace/Offer/offer-example000001"
    ],
    "detail": {},
}


class TestCardSubjects:
    def test_records_every_id_the_card_was_about(self):
        subjects = events.card_subjects(AGREEMENT_EVENT)
        assert (event_cards.ACCOUNT, "000000000001") in subjects
        assert (event_cards.AGREEMENT, "agmt-example000000001") in subjects
        assert (event_cards.OFFER, "offer-example000001") in subjects

    def test_reads_an_offer_out_of_the_resource_arn(self):
        """`Offer Released` carries the offer in `resources`, not `detail.offer` —
        and that card is the one a released offer's feed row answers."""
        assert events.card_subjects(OFFER_RELEASED) == [
            (event_cards.OFFER, "offer-example000001")
        ]

    def test_does_not_repeat_an_id_that_appears_twice(self):
        event = dict(AGREEMENT_EVENT)
        event["resources"] = [
            "arn:aws:aws-marketplace:us-east-1:0:AWSMarketplace/Agreement/agmt-example000000001"
        ]
        subjects = events.card_subjects(event)
        assert len(subjects) == len(set(subjects))

    def test_an_event_naming_nothing_records_nothing(self):
        assert events.card_subjects({"detail": {}}) == []
        assert events.card_subjects({}) == []


class TestThreadedFeedConfig:
    def test_only_the_feeds_that_actually_join_are_listed(self):
        assert set(cards.THREADED_FEEDS) == {
            "AgreementFeed_V1", "AgreementTermFeed_V1", "OfferFeed_V1"
        }

    def test_the_money_feeds_are_deliberately_absent(self):
        """Not unfinished — impossible. EventBridge emits no money events, so an
        invoice, a tax item or a payout has no antecedent card to reply to."""
        assert feeds.BILLING_FEED not in cards.THREADED_FEEDS
        assert "TaxItemFeed_V1" not in cards.THREADED_FEEDS

    def test_address_feed_keeps_its_own_path(self):
        """Its identifications post nothing at all without a parent, which is the
        opposite of the fallback these feeds want."""
        assert feeds.ADDRESS_FEED not in cards.THREADED_FEEDS

    def test_the_config_carries_only_a_kind_and_a_join_field(self):
        """Broadcast is not per-feed: `handler.post()` sends every threaded reply
        to the channel, so there is no flag here to get wrong."""
        for kind, field in cards.THREADED_FEEDS.values():
            assert kind in ("agreement", "offer")
            assert field.endswith("_id")


@pytest.fixture
def rig(monkeypatch, fake_feeds):
    state = {"posts": [], "marks": [], "pointers": {}}

    def post(fallback, blocks, thread_ts=None):
        state["posts"].append({"fallback": fallback, "blocks": blocks,
                               "thread_ts": thread_ts, "broadcast": bool(thread_ts)})
        return f"ts-{len(state['posts'])}"

    monkeypatch.setattr(consumer, "post", post)
    monkeypatch.setattr(consumer.watermark, "save",
                        lambda feed, mark, count: state["marks"].append((feed, mark, count)))
    monkeypatch.setattr(consumer.watermark, "get", lambda feed: ("2026-01-01T00:00:00Z", 0))
    monkeypatch.setattr(consumer.event_cards, "thread_for",
                        lambda kind, ident: state["pointers"].get((kind, ident), ""))
    return state


def agreement_row(agreement_id, insert_date="2026-09-14T02:47:00Z"):
    return {
        "agreement_id": agreement_id,
        "acceptor_account_id": "hash0000000000000000000000000000000000a1",
        "offer_id": "offer-example000001",
        "product_id": "prod-example0000001",
        "agreement_status": "ACTIVE",
        "start_date": "2026-09-13T00:00:00Z",
        "end_date": "2026-12-12T00:00:00Z",
        "valid_from": insert_date,
        "insert_date": insert_date,
        "update_date": insert_date,
        "delete_date": "",
    }


class TestThreadedDelivery:
    def read(self, rig, monkeypatch, feed, rows):
        monkeypatch.setattr(consumer, "read_delivered_rows", lambda files: (rows, None))
        consumer.process_delivery(sns(feed))
        return rig["posts"]

    def test_a_row_threads_under_the_card_that_announced_it(self, rig, monkeypatch):
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-parent"
        posts = self.read(rig, monkeypatch, "AgreementFeed_V1",
                          [agreement_row("agmt-example000000001")])
        assert len(posts) == 1
        assert posts[0]["thread_ts"] == "ts-parent"
        assert posts[0]["broadcast"] is True, "a threaded card still reaches the channel"

    def test_a_row_with_no_parent_still_posts_to_the_channel(self, rig, monkeypatch):
        """Unlike a customer identification, an agreement is a fact in its own
        right — silence would lose it."""
        posts = self.read(rig, monkeypatch, "AgreementFeed_V1",
                          [agreement_row("agmt-example000000002")])
        assert len(posts) == 1
        assert posts[0]["thread_ts"] is None

    def test_one_delivery_splits_across_its_parents(self, rig, monkeypatch):
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-a"
        rig["pointers"][("agreement", "agmt-example000000002")] = "ts-b"
        posts = self.read(rig, monkeypatch, "AgreementFeed_V1", [
            agreement_row("agmt-example000000001"),
            agreement_row("agmt-example000000002", "2026-09-14T02:48:00Z"),
        ])
        assert sorted(p["thread_ts"] for p in posts) == ["ts-a", "ts-b"]

    def test_rows_sharing_a_parent_stay_in_one_message(self, rig, monkeypatch):
        """`AgreementTermFeed` brings several rows per agreement; they belong in
        one card, not one message each."""
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-parent"
        rows = [
            dict(agreement_row("agmt-example000000001", f"2026-09-14T02:4{n}:00Z"),
                 term_id=f"term-{n}", term_type="LegalTerm")
            for n in range(1, 4)
        ]
        posts = self.read(rig, monkeypatch, "AgreementTermFeed_V1", rows)
        assert len(posts) == 1
        assert posts[0]["thread_ts"] == "ts-parent"

    def test_parented_and_orphaned_rows_split_into_two_messages(self, rig, monkeypatch):
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-parent"
        posts = self.read(rig, monkeypatch, "AgreementFeed_V1", [
            agreement_row("agmt-example000000001"),
            agreement_row("agmt-example000000009", "2026-09-14T02:48:00Z"),
        ])
        assert {p["thread_ts"] for p in posts} == {"ts-parent", None}

    def test_the_watermark_is_saved_before_posting(self, rig, monkeypatch):
        """These are replies to messages already in the channel, so a replay would
        duplicate the groups that succeeded. Same trade as the identifications."""
        order = []
        monkeypatch.setattr(consumer.watermark, "save",
                            lambda *a: order.append("mark"))
        monkeypatch.setattr(consumer, "post",
                            lambda *a, **k: order.append("post") or "ts-1")
        monkeypatch.setattr(consumer, "read_delivered_rows",
                            lambda files: ([agreement_row("agmt-example000000001")], None))
        consumer.process_delivery(sns("AgreementFeed_V1"))
        assert order == ["mark", "post"]

    def test_one_failed_group_does_not_cost_the_others(self, rig, monkeypatch):
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-a"
        rig["pointers"][("agreement", "agmt-example000000002")] = "ts-b"
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Slack hiccup")
            return "ts-ok"

        monkeypatch.setattr(consumer, "post", flaky)
        monkeypatch.setattr(consumer, "read_delivered_rows", lambda files: ([
            agreement_row("agmt-example000000001"),
            agreement_row("agmt-example000000002", "2026-09-14T02:48:00Z"),
        ], None))
        consumer.process_delivery(sns("AgreementFeed_V1"))
        assert calls["n"] == 2

    def test_a_pointer_is_read_once_per_identifier(self, rig, monkeypatch):
        reads = []
        monkeypatch.setattr(consumer.event_cards, "thread_for",
                            lambda kind, ident: reads.append(ident) or "ts-parent")
        rows = [agreement_row("agmt-example000000001", f"2026-09-14T02:4{n}:00Z")
                for n in range(1, 5)]
        monkeypatch.setattr(consumer, "read_delivered_rows", lambda files: (rows, None))
        consumer.process_delivery(sns("AgreementTermFeed_V1"))
        assert reads == ["agmt-example000000001"]


class TestUnthreadedFeedsAreUnchanged:
    def test_a_billing_delivery_still_posts_one_message(self, rig, monkeypatch):
        rows = [{
            "billing_event_id": "be-1", "transaction_type": "SELLER_REV_SHARE",
            "agreement_id": "agmt-example000000001", "amount": "400.000000",
            "currency": "USD", "charge_side": "SELLING", "balance_impacting": "1",
            "invoice_id": "INV-1", "insert_date": "2026-09-14T02:28:00Z",
            "valid_from": "2026-09-14T02:28:00Z", "update_date": "", "delete_date": "",
        }]
        rig["pointers"][("agreement", "agmt-example000000001")] = "ts-parent"
        monkeypatch.setattr(consumer, "read_delivered_rows", lambda files: (rows, None))
        consumer.process_delivery(sns(feeds.BILLING_FEED))
        assert len(rig["posts"]) == 1
        assert rig["posts"][0]["thread_ts"] is None, (
            "a payout must not hang off an agreement card that may be months old"
        )

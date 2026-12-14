"""The cross-stack pointer from an identifier to the Slack card that announced it.

Every path here is a degradation path. A lost pointer costs a thread; a raised
exception would cost the notification, and in the consumer's case would replay a
whole delivery. So the tests are mostly about what does *not* happen.
"""

import time

import pytest

import event_cards


class ConditionalCheckFailedException(Exception):
    """What botocore raises when a conditional write is declined."""


class FakeDynamo:
    # Mirrors the namespace botocore hangs off a real client, which
    # `remember_if_absent()` catches by name.
    class exceptions:
        ConditionalCheckFailedException = ConditionalCheckFailedException

    def __init__(self, item=None, error=None):
        self.item = item
        self.error = error
        self.puts = []

    def put_item(self, **kwargs):
        if self.error:
            raise self.error
        # A conditional put is declined by a live item and allowed by an expired
        # one, which is the distinction the repair path turns on.
        if "ConditionExpression" in kwargs and self.item:
            if int(self.item.get("expires_at", {}).get("N", "0")) > time.time():
                raise ConditionalCheckFailedException("declined")
        self.puts.append(kwargs)

    def get_item(self, **kwargs):
        if self.error:
            raise self.error
        return {"Item": self.item} if self.item else {}


@pytest.fixture
def fake(monkeypatch):
    def install(item=None, error=None):
        client = FakeDynamo(item=item, error=error)
        monkeypatch.setattr(event_cards, "dynamodb_client", client)
        return client

    return install


def pointer(ts="1757000000.123456", expires_in=3600):
    return {
        "account_id": {"S": "000000000001"},
        "thread_ts": {"S": ts},
        "detail_type": {"S": "Purchase Agreement Created - Proposer"},
        "expires_at": {"N": str(int(time.time()) + expires_in)},
    }


class TestRemember:
    def test_stores_the_pointer(self, fake):
        client = fake()
        assert event_cards.remember(event_cards.ACCOUNT, "000000000001", "1757000000.123456", "X") is True
        item = client.puts[0]["Item"]
        assert item["account_id"]["S"] == "account#000000000001"
        assert item["thread_ts"]["S"] == "1757000000.123456"

    def test_sets_a_ttl_stamp(self, fake):
        client = fake()
        event_cards.remember(event_cards.ACCOUNT, "000000000001", "1757000000.123456")
        expires = int(client.puts[0]["Item"]["expires_at"]["N"])
        assert expires > time.time()
        assert expires <= time.time() + event_cards.RETENTION_SECONDS + 5

    def test_retention_outlives_the_address_lag(self):
        """The measured lag is ~17 h, and a missed delivery window adds a day."""
        assert event_cards.RETENTION_SECONDS >= 2 * 24 * 60 * 60

    def test_records_a_placeholder_detail_type(self, fake):
        """DynamoDB rejects an empty string attribute."""
        client = fake()
        event_cards.remember(event_cards.ACCOUNT, "000000000001", "1757000000.123456", "")
        assert client.puts[0]["Item"]["detail_type"]["S"] == "-"

    def test_nothing_to_store_is_false_not_an_error(self, fake):
        fake()
        assert event_cards.remember(event_cards.ACCOUNT, "", "1757000000.123456") is False
        assert event_cards.remember(event_cards.ACCOUNT, "000000000001", "") is False
        assert event_cards.remember(event_cards.ACCOUNT, None, None) is False

    def test_a_dynamodb_failure_returns_false(self, fake):
        """The events Lambda has already posted by the time this runs."""
        fake(error=RuntimeError("table gone"))
        assert event_cards.remember(event_cards.ACCOUNT, "000000000001", "1757000000.123456") is False

    def test_no_table_configured_is_false(self, fake, monkeypatch):
        client = fake()
        monkeypatch.setattr(event_cards, "EVENT_CARD_TABLE", "")
        assert event_cards.remember(event_cards.ACCOUNT, "000000000001", "1757000000.1") is False
        assert client.puts == []


class TestRememberIfAbsent:
    """The repair path: fill a gap, never move a pointer that exists.

    A threaded card cannot use `remember()` for a key it shares with other
    agreements — last-write-wins would pull that key into its own thread. But
    every write here is swallowed, so the card that should have recorded the key
    may simply have failed, and an account with no pointer costs the next
    morning's customer identification entirely. That one fails by saying nothing.
    """

    def test_writes_when_there_is_no_pointer(self, fake):
        client = fake()
        assert event_cards.remember_if_absent(
            event_cards.ACCOUNT, "000000000001", "1757000000.123456", "X"
        ) is True
        assert client.puts[0]["Item"]["thread_ts"]["S"] == "1757000000.123456"

    def test_declines_a_live_pointer(self, fake):
        """The ordinary outcome. A pointer that exists belongs to whatever card
        opened it, and may name a newer agreement than this reply's."""
        client = fake(item=pointer(ts="1757000000.999999"))
        assert event_cards.remember_if_absent(
            event_cards.ACCOUNT, "000000000001", "1757000000.111111"
        ) is False
        assert client.puts == []

    def test_replaces_an_expired_pointer(self, fake):
        """DynamoDB serves an expired item for up to 48 h after its stamp, and
        `thread_for()` already reads that as absent. Declining here would refuse
        the repair in exactly the window where the pointer is least useful."""
        client = fake(item=pointer(expires_in=-60))
        assert event_cards.remember_if_absent(
            event_cards.ACCOUNT, "000000000001", "1757000000.111111"
        ) is True
        assert client.puts[0]["Item"]["thread_ts"]["S"] == "1757000000.111111"

    def test_a_real_failure_is_swallowed(self, fake):
        """Same contract as everything else here: a lost pointer costs a thread,
        a raised exception would cost the notification."""
        fake(error=RuntimeError("throttled"))
        assert event_cards.remember_if_absent(
            event_cards.ACCOUNT, "000000000001", "1757000000.111111"
        ) is False


class TestKinds:
    """One table, several kinds of pointer, namespaced so they cannot collide."""

    def test_each_kind_gets_its_own_key(self, fake):
        client = fake()
        event_cards.remember(event_cards.AGREEMENT, "agmt-000000001", "1757000000.1")
        event_cards.remember(event_cards.OFFER, "offer-00000001", "1757000000.2")
        keys = [put["Item"]["account_id"]["S"] for put in client.puts]
        assert keys == ["agreement#agmt-000000001", "offer#offer-00000001"]

    def test_an_offer_and_an_agreement_of_the_same_name_do_not_collide(self, fake):
        client = fake()
        event_cards.remember(event_cards.AGREEMENT, "same-id", "1757000000.1")
        event_cards.remember(event_cards.OFFER, "same-id", "1757000000.2")
        keys = {put["Item"]["account_id"]["S"] for put in client.puts}
        assert len(keys) == 2

    def test_a_kind_reads_back_its_own_namespace(self, monkeypatch):
        client = TestLegacyAccountPointers.TwoStep(hit_on="never")
        monkeypatch.setattr(event_cards, "dynamodb_client", client)
        event_cards.thread_for(event_cards.AGREEMENT, "agmt-000000001")
        assert client.asked == ["agreement#agmt-000000001"]


class TestLegacyAccountPointers:
    """Accounts were stored under a bare id before pointers gained kinds.

    Without this fallback the upgrade would silently swallow the customer
    identifications already in flight — those post *nothing at all* when the
    pointer is missing, so the name would simply never reach the channel.
    """

    class TwoStep:
        def __init__(self, hit_on):
            self.hit_on = hit_on
            self.asked = []

        def get_item(self, **kwargs):
            key = kwargs["Key"]["account_id"]["S"]
            self.asked.append(key)
            if key != self.hit_on:
                return {}
            return {"Item": {"thread_ts": {"S": "1757000000.123456"},
                             "expires_at": {"N": str(int(time.time()) + 3600)}}}

    def test_falls_back_to_a_pre_upgrade_bare_key(self, monkeypatch):
        client = self.TwoStep(hit_on="000000000001")
        monkeypatch.setattr(event_cards, "dynamodb_client", client)
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == (
            "1757000000.123456"
        )
        assert client.asked == ["account#000000000001", "000000000001"]

    def test_the_namespaced_key_wins_and_costs_no_second_read(self, monkeypatch):
        client = self.TwoStep(hit_on="account#000000000001")
        monkeypatch.setattr(event_cards, "dynamodb_client", client)
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == (
            "1757000000.123456"
        )
        assert client.asked == ["account#000000000001"]

    def test_only_accounts_get_the_fallback(self, monkeypatch):
        """Agreements and offers are new, so there is nothing to fall back to and
        a second read would be wasted on every miss."""
        client = self.TwoStep(hit_on="agmt-000000001")
        monkeypatch.setattr(event_cards, "dynamodb_client", client)
        assert event_cards.thread_for(event_cards.AGREEMENT, "agmt-000000001") == ""
        assert client.asked == ["agreement#agmt-000000001"]


class TestThreadFor:
    def test_returns_the_stored_ts(self, fake):
        fake(pointer())
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == "1757000000.123456"

    def test_an_unknown_account_is_empty_not_an_error(self, fake):
        """The normal case: the customer may predate the table entirely."""
        fake(None)
        assert event_cards.thread_for(event_cards.ACCOUNT, "999999999999") == ""

    def test_honours_the_ttl_stamp_itself(self, fake):
        """DynamoDB keeps serving an expired item for up to 48 h, so trusting the
        declared TTL would thread onto a month-old message."""
        fake(pointer(expires_in=-60))
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == ""

    def test_a_pointer_with_no_stamp_is_not_trusted(self, fake):
        item = pointer()
        del item["expires_at"]
        fake(item)
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == ""

    def test_a_malformed_stamp_is_not_trusted(self, fake):
        item = pointer()
        item["expires_at"] = {"N": "not-a-number"}
        fake(item)
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == ""

    def test_a_dynamodb_failure_returns_empty(self, fake):
        """This runs inside the consumer, where a raise would block the watermark
        save and replay the whole delivery."""
        fake(error=RuntimeError("throttled"))
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == ""

    def test_no_account_and_no_table_are_empty(self, fake, monkeypatch):
        fake(pointer())
        assert event_cards.thread_for(event_cards.ACCOUNT, "") == ""
        monkeypatch.setattr(event_cards, "EVENT_CARD_TABLE", "")
        assert event_cards.thread_for(event_cards.ACCOUNT, "000000000001") == ""

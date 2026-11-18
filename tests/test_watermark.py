"""Watermark reads and the conditional, forward-only write.

The condition expression is the part worth testing: it is what stops a
redelivered older execution from resurrecting records already announced, and a
`ConditionalCheckFailedException` is a normal outcome here rather than a fault.
"""

import pytest
from botocore.exceptions import ClientError

import watermark


class FakeDynamo:
    """Records calls; raises whatever the test asks it to."""

    def __init__(self, item=None, error=None):
        self.item = item
        self.error = error
        self.puts = []
        self.gets = []

    def get_item(self, **kwargs):
        self.gets.append(kwargs)
        return {"Item": self.item} if self.item else {}

    def put_item(self, **kwargs):
        self.puts.append(kwargs)
        if self.error:
            raise self.error


def conditional_failure():
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
        "PutItem",
    )


@pytest.fixture
def fake(monkeypatch):
    def install(item=None, error=None):
        client = FakeDynamo(item=item, error=error)
        monkeypatch.setattr(watermark, "dynamodb", client)
        return client

    return install


class TestGet:
    def test_reads_both_marks(self, fake):
        fake({"last_insert_date": {"S": "2026-09-01T00:00:00Z"},
              "last_row_count": {"N": "42"}})
        assert watermark.get("TaxItemFeed_V1") == ("2026-09-01T00:00:00Z", 42)

    def test_a_never_seen_feed_reads_as_none_none(self, fake):
        """Distinguishable from a seeded mark, which is why the table has no TTL:
        an expired item would look like a first sighting and silently swallow a
        day of real records."""
        fake(None)
        assert watermark.get("TaxItemFeed_V1") == (None, None)

    def test_reads_consistently(self, fake):
        """An eventually-consistent read can serve a stale mark and re-announce."""
        client = fake({"last_row_count": {"N": "1"}})
        watermark.get("TaxItemFeed_V1")
        assert client.gets[0]["ConsistentRead"] is True

    def test_a_row_count_only_mark(self, fake):
        fake({"last_row_count": {"N": "7"}})
        assert watermark.get("DailyUsageFeed_V1") == (None, 7)


class TestSave:
    def test_guards_on_insert_date_when_the_feed_has_one(self, fake):
        client = fake()
        watermark.save("TaxItemFeed_V1", "2026-09-02T00:00:00Z", 10)
        put = client.puts[0]
        assert "last_insert_date < :insert_date" in put["ConditionExpression"]
        assert put["ExpressionAttributeValues"] == {
            ":insert_date": {"S": "2026-09-02T00:00:00Z"}
        }

    def test_falls_back_to_the_row_count_for_a_feed_without_insert_date(self, fake):
        client = fake()
        watermark.save("DailyUsageFeed_V1", "", 10)
        put = client.puts[0]
        assert "last_row_count < :row_count" in put["ConditionExpression"]
        assert "last_insert_date" not in put["Item"]

    def test_allows_the_very_first_write(self, fake):
        client = fake()
        watermark.save("TaxItemFeed_V1", "2026-09-02T00:00:00Z", 10)
        assert "attribute_not_exists(feed_type)" in client.puts[0]["ConditionExpression"]

    def test_a_backwards_write_is_swallowed_not_raised(self, fake):
        """A redelivered older execution is routine, not an error."""
        fake(error=conditional_failure())
        watermark.save("TaxItemFeed_V1", "2026-08-01T00:00:00Z", 10)

    def test_any_other_dynamodb_error_still_raises(self, fake):
        """A throttle or a missing table must not look like a successful save, or
        the delivery is marked announced and the rows are lost."""
        fake(error=ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}},
            "PutItem",
        ))
        with pytest.raises(ClientError):
            watermark.save("TaxItemFeed_V1", "2026-09-02T00:00:00Z", 10)

    def test_stamps_when_it_was_written(self, fake):
        client = fake()
        watermark.save("TaxItemFeed_V1", "2026-09-02T00:00:00Z", 10)
        assert client.puts[0]["Item"]["updated_at"]["S"].startswith("20")

    def test_no_table_configured_is_a_no_op(self, fake, monkeypatch):
        """Local runs and tests must not need a table."""
        client = fake()
        monkeypatch.setattr(watermark, "WATERMARK_TABLE", "")
        watermark.save("TaxItemFeed_V1", "2026-09-02T00:00:00Z", 10)
        assert client.puts == []

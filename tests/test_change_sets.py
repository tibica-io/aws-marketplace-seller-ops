"""Change set cards: naming the product, and saying why an update failed.

Every payload shape here is taken from a real event or API response, with the
identifiers replaced. The two that matter:

* `StartChangeSet` nests the entity and a `detailsDocument` under
  `requestParameters.changeSet`, and that document carries `ProductTitle`.
* `DescribeChangeSet` puts `ErrorDetailList` on each *change*, never on the
  change set. The old failure card looked for it on the event itself, found
  nothing, and posted `Failure code: CLIENT_ERROR` with an empty Detail line
  every single time.
"""

from datetime import datetime, timezone

import change_sets
import events_handler as handler
import pytest

STARTED = {
    "detail-type": "AWS API Call via CloudTrail",
    "source": "aws.marketplacecatalog",
    "time": "2026-09-16T09:59:46Z",
    "detail": {
        "eventName": "StartChangeSet",
        "eventTime": "2026-09-16T09:59:46Z",
        "userIdentity": {
            "arn": "arn:aws:sts::000000000000:assumed-role/SomeRole/someuser"
        },
        "requestParameters": {
            "catalog": "AWSMarketplace",
            "changeSetName": "Update product information",
            "changeSet": [
                {
                    "changeType": "UpdateInformation",
                    "entity": {
                        "type": "SaaSProduct@1.0",
                        "identifier": "prod-example0000001@4",
                    },
                    "detailsDocument": {
                        "ProductTitle": "Example Hosting Product",
                        "LongDescription": "…",
                        "PromotionalMedia": [],
                    },
                },
                {
                    "changeType": "UpdateBuyerEngagementOptions",
                    "entity": {
                        "type": "SaaSProduct@1.0",
                        "identifier": "prod-example0000001@4",
                    },
                    "detailsDocument": [],
                },
            ],
        },
        "responseElements": {"changeSetId": "cs0000000000000000000001"},
    },
}

FAILED = {
    "detail-type": "Change Set Failed",
    "source": "aws.marketplacecatalog",
    "time": "2026-09-16T09:59:49Z",
    "detail": {
        "ChangeSetId": "cs0000000000000000000001",
        "ChangeSetName": "Update product information",
        "StartTime": "2026-09-16T09:59:46Z",
        "EndTime": "2026-09-16T09:59:49Z",
        "FailureCode": "CLIENT_ERROR",
        # Note what is *not* here: no entity, no product, no error list. This is
        # the entire payload AWS sends for a failure.
    },
}

SUCCEEDED = {
    "detail-type": "Change Set Succeeded",
    "source": "aws.marketplacecatalog",
    "time": "2026-09-16T10:58:16Z",
    "detail": {
        "ChangeSetId": "cs0000000000000000000002",
        "ChangeSetName": "Update product information",
        "StartTime": "2026-09-16T10:57:59Z",
        "EndTime": "2026-09-16T10:58:16Z",
    },
}

DESCRIBED_FAILED = {
    "ChangeSetId": "cs0000000000000000000001",
    "ChangeSetName": "Update product information",
    "Status": "FAILED",
    "FailureCode": "CLIENT_ERROR",
    "ChangeSet": [
        {
            "ChangeType": "UpdateInformation",
            "Entity": {"Type": "SaaSProduct@1.0", "Identifier": "prod-example0000001@4"},
            "ErrorDetailList": [
                {
                    "ErrorCode": "INVALID_MEDIA_LOCATION",
                    "ErrorMessage": "Media location not accessible: https://example.test/media/one",
                },
                {
                    "ErrorCode": "INVALID_MEDIA_LOCATION",
                    "ErrorMessage": "Media location not accessible: https://example.test/media/two",
                },
            ],
        }
    ],
}

DESCRIBED_SUCCEEDED = {
    "ChangeSetId": "cs0000000000000000000002",
    "Status": "SUCCEEDED",
    "ChangeSet": [
        {
            "ChangeType": "UpdateInformation",
            "Entity": {"Type": "SaaSProduct@1.0", "Identifier": "prod-example0000001@7"},
            "ErrorDetailList": [],
        }
    ],
}


def body_of(blocks):
    return "\n".join(
        block["text"]["text"] for block in blocks if block["type"] == "section"
    )


def head_of(blocks):
    return next(block["text"]["text"] for block in blocks if block["type"] == "header")


@pytest.fixture
def described(monkeypatch):
    """Serve a canned `DescribeChangeSet` instead of calling the catalog API."""
    responses = {
        "cs0000000000000000000001": DESCRIBED_FAILED,
        "cs0000000000000000000002": DESCRIBED_SUCCEEDED,
    }
    monkeypatch.setattr(change_sets, "describe", lambda cs_id: responses.get(cs_id, {}))
    return responses


class TestProductLabel:
    def test_names_the_product_and_keeps_the_revision(self, fake_feeds):
        """The revision separates a failed edit from the retry minutes later."""
        label = change_sets.product_label("prod-example0000001@4")
        assert label == "Example Hosting Product (`prod-example0000001`) · revision 4"

    def test_prefers_the_title_the_payload_already_carries(self, fake_feeds):
        """A listing created today has no ProductFeed row for a day, and that is
        exactly when someone is editing it."""
        label = change_sets.product_label("prod-brandnew0000001@1", "Brand New Product")
        assert label.startswith("Brand New Product (`prod-brandnew0000001`)")

    def test_falls_back_to_the_bare_id(self, fake_feeds):
        label = change_sets.product_label("prod-unknown0000001@2")
        assert label == "`prod-unknown0000001` · revision 2"

    def test_survives_an_identifier_with_no_revision(self, fake_feeds):
        assert change_sets.product_label("prod-example0000001") == (
            "Example Hosting Product (`prod-example0000001`)"
        )

    def test_empty_identifier_yields_nothing(self, fake_feeds):
        assert change_sets.product_label("") == ""
        assert change_sets.product_label(None) == ""


class TestHeadlineName:
    def test_gives_the_title_alone(self, fake_feeds):
        label = change_sets.product_label("prod-example0000001@4")
        assert change_sets.headline_name(label) == "Example Hosting Product"

    def test_refuses_to_put_a_bare_id_in_a_headline(self, fake_feeds):
        """The same rule as customer ids: an identifier is not a name, and in a
        headline it reads as noise. It is already on the Product line."""
        label = change_sets.product_label("prod-unknown0000001@2")
        assert change_sets.headline_name(label) == ""

    def test_drops_the_marketing_tagline(self):
        """Real titles are `<name> - <pitch>`; the pitch is 68 characters of
        headline for 25 characters of name, and the full title sits on the
        Product line directly underneath."""
        label = "Example Hosting - FREE hosting on AWS (`prod-example0000001`) · revision 2"
        assert change_sets.headline_name(label) == "Example Hosting"

    def test_keeps_a_title_that_is_all_one_name(self):
        label = "Example Hosting Product (`prod-example0000001`)"
        assert change_sets.headline_name(label) == "Example Hosting Product"

    def test_will_not_trim_down_to_a_stub(self):
        """A title beginning `A - …` must not become a one-letter headline."""
        label = "A - Something Long And Descriptive (`prod-example0000001`)"
        assert change_sets.headline_name(label) == "A - Something Long And Descriptive"

    def test_handles_nothing(self):
        assert change_sets.headline_name("") == ""
        assert change_sets.headline_name(None) == ""


class TestFromStartEvent:
    def test_reads_product_and_changes_out_of_the_payload(self, fake_feeds):
        product, changed = change_sets.from_start_event(STARTED["detail"])
        assert product == "Example Hosting Product (`prod-example0000001`) · revision 4"
        assert changed == "Update information, Update buyer engagement options"

    def test_does_not_repeat_one_product_per_change(self, fake_feeds):
        """Two changes on one entity is the ordinary shape of a product edit."""
        product, _ = change_sets.from_start_event(STARTED["detail"])
        assert product.count("prod-example0000001") == 1

    def test_survives_a_details_document_that_is_a_list(self, fake_feeds):
        """`UpdateBuyerEngagementOptions` sends a list, not an object."""
        product, changed = change_sets.from_start_event(STARTED["detail"])
        assert product and changed

    def test_empty_payload_yields_empty_strings(self, fake_feeds):
        assert change_sets.from_start_event({}) == ("", "")

    @pytest.mark.parametrize("change_set", [
        "not a list of changes",
        ["a bare string"],
        [None],
        {"changeType": "UpdateInformation"},
        [{"entity": "not an object", "changeType": "UpdateInformation"}],
    ])
    def test_an_unexpected_shape_does_not_cost_the_card(self, fake_feeds, change_set):
        """A formatter that raises loses the notification outright, and this stack
        has twice been surprised by a payload gaining or losing a key."""
        product, changed = change_sets.from_start_event(
            {"requestParameters": {"changeSet": change_set}}
        )
        assert isinstance(product, str) and isinstance(changed, str)

    def test_a_usable_change_still_renders_beside_a_broken_one(self, fake_feeds):
        product, changed = change_sets.from_start_event(
            {
                "requestParameters": {
                    "changeSet": [
                        "junk",
                        {
                            "changeType": "UpdateInformation",
                            "entity": {"identifier": "prod-example0000001@4"},
                        },
                    ]
                }
            }
        )
        assert "Example Hosting Product" in product
        assert changed == "Update information"


class TestErrors:
    def test_reads_the_list_off_the_change_not_the_change_set(self):
        """The bug this exists for: the old card looked on the event, found
        nothing, and printed an empty Detail line on every failure."""
        found = change_sets.errors(DESCRIBED_FAILED)
        assert len(found) == 2
        assert found[0].startswith("INVALID_MEDIA_LOCATION — Media location not accessible")

    def test_no_errors_is_an_empty_list_not_a_blank_entry(self):
        assert change_sets.errors(DESCRIBED_SUCCEEDED) == []
        assert change_sets.errors({}) == []

    def test_caps_a_runaway_list(self):
        described = {
            "ChangeSet": [
                {
                    "ErrorDetailList": [
                        {"ErrorCode": "E", "ErrorMessage": "m"} for _ in range(50)
                    ]
                }
            ]
        }
        assert len(change_sets.errors(described)) == change_sets.MAX_ERRORS

    def test_truncates_one_enormous_message(self):
        described = {
            "ChangeSet": [
                {"ErrorDetailList": [{"ErrorCode": "E", "ErrorMessage": "x" * 5000}]}
            ]
        }
        assert len(change_sets.errors(described)[0]) < change_sets.MAX_ERROR_CHARS + 20


class TestStartCard:
    def test_names_the_product_in_the_headline(self, fake_feeds):
        _, blocks = handler.format_cloudtrail_write(STARTED)
        assert head_of(blocks) == "⏳ Change set submitted — Example Hosting Product"

    def test_says_what_is_being_changed(self, fake_feeds):
        _, blocks = handler.format_cloudtrail_write(STARTED)
        body = body_of(blocks)
        assert "*Changing:* Update information, Update buyer engagement options" in body
        assert "revision 4" in body

    def test_keeps_the_submitter(self, fake_feeds):
        _, blocks = handler.format_cloudtrail_write(STARTED)
        assert "someuser (SomeRole)" in body_of(blocks)

    def test_carries_the_change_set_id_for_the_outcome_to_match(self, fake_feeds):
        _, blocks = handler.format_cloudtrail_write(STARTED)
        context = "\n".join(
            element["text"]
            for block in blocks
            if block["type"] == "context"
            for element in block["elements"]
        )
        assert "`cs0000000000000000000001`" in context

    def test_other_api_writes_are_untouched(self, fake_feeds):
        event = {
            "detail-type": "AWS API Call via CloudTrail",
            "source": "aws.agreement-marketplace",
            "time": "2026-09-09T12:08:00Z",
            "detail": {"eventName": "SendAgreementCancellationRequest"},
        }
        _, blocks = handler.format_cloudtrail_write(event)
        assert head_of(blocks) == (
            "🛠 Marketplace API write: SendAgreementCancellationRequest"
        )


class TestFailureCard:
    def test_states_the_actual_reason(self, fake_feeds, described):
        _, blocks = handler.format_change_set_failed(FAILED)
        body = body_of(blocks)
        assert "INVALID_MEDIA_LOCATION" in body
        assert "https://example.test/media/one" in body
        assert "https://example.test/media/two" in body

    def test_names_the_product_the_event_does_not(self, fake_feeds, described):
        _, blocks = handler.format_change_set_failed(FAILED)
        assert head_of(blocks) == "❌ Change set FAILED — Example Hosting Product"

    def test_still_mentions_the_channel(self, fake_feeds, described):
        """The only card in this stack that pages, and now it says why."""
        _, blocks = handler.format_change_set_failed(FAILED)
        assert handler.SLACK_ALERT_MENTION in body_of(blocks)

    def test_posts_without_the_api(self, fake_feeds, monkeypatch):
        """A throttled or unpermitted describe costs context, never the alert."""
        monkeypatch.setattr(change_sets, "describe", lambda cs_id: {})
        fallback, blocks = handler.format_change_set_failed(FAILED)
        assert fallback and blocks
        assert "CLIENT_ERROR" in body_of(blocks)
        assert handler.SLACK_ALERT_MENTION in body_of(blocks)


class TestSuccessCard:
    def test_names_the_product_and_the_duration(self, fake_feeds, described):
        _, blocks = handler.format_change_set_succeeded(SUCCEEDED)
        assert head_of(blocks) == "✅ Change set succeeded — Example Hosting Product"
        assert "*Took:* 17 s" in body_of(blocks)

    def test_falls_back_to_the_change_set_name_with_no_api(self, fake_feeds, monkeypatch):
        monkeypatch.setattr(change_sets, "describe", lambda cs_id: {})
        _, blocks = handler.format_change_set_succeeded(SUCCEEDED)
        assert "Update product information" in body_of(blocks)


class TestTook:
    @pytest.mark.parametrize("start,end,expected", [
        ("2026-09-16T10:57:59Z", "2026-09-16T10:58:16Z", "17 s"),
        ("2026-09-16T10:00:00Z", "2026-09-16T10:04:00Z", "4 min"),
        ("2026-09-16T10:00:00Z", "", ""),
        ("", "", ""),
        ("not a date", "nor this", ""),
    ])
    def test_reads_a_duration(self, start, end, expected):
        assert handler.took({"StartTime": start, "EndTime": end}) == expected

    def test_survives_one_timestamp_without_a_zone(self):
        """Subtracting a naive datetime from an aware one raises TypeError, which
        would fail the invocation and have EventBridge retry an event whose card
        had already posted. A duration must not be able to duplicate a message."""
        assert handler.took(
            {"StartTime": "2026-09-16T10:57:59Z", "EndTime": "2026-09-16T10:58:16"}
        ) == "17 s"

    def test_ignores_a_clock_running_backwards(self):
        assert handler.took(
            {"StartTime": "2026-09-16T10:58:16Z", "EndTime": "2026-09-16T10:57:59Z"}
        ) == ""


class TestStuckCardTimestamp:
    def test_the_catalog_api_hands_back_a_string(self):
        """Pinned because it is unusual: most botocore timestamp fields
        deserialize to `datetime`, but `ListChangeSets` declares `StartTime` as a
        string and returns `2026-09-16T10:56:51Z` verbatim. Verified against the
        live API. `formatting.minute()` accepts both either way."""
        assert change_sets.formatting.minute("2026-09-16T10:56:51Z") == (
            "16 Sep 2026 10:56 UTC"
        )

    def test_a_datetime_renders_rather_than_raising(self):
        """If that model ever changes, the sweep must not start returning 500 and
        silently stop reporting stalled change sets."""
        moment = datetime(2026, 9, 16, 10, 56, 51, tzinfo=timezone.utc)
        assert change_sets.formatting.minute(moment) == "16 Sep 2026 10:56 UTC"


class TestStuckDetection:
    def test_flags_a_change_set_past_the_threshold(self, monkeypatch):
        summaries = [
            {"ChangeSetId": "old", "StartTime": "2026-09-16T10:00:00Z"},
            {"ChangeSetId": "recent", "StartTime": "2026-09-16T12:50:00Z"},
        ]
        monkeypatch.setattr(
            change_sets.catalog_client,
            "list_change_sets",
            lambda **kwargs: {"ChangeSetSummaryList": summaries},
        )
        # 2026-09-16T13:00:00Z
        stalled = change_sets.stuck(now=1789562400.0)
        assert [s["ChangeSetId"] for s in stalled] == ["old"]

    def test_the_commonest_slow_case_is_not_reported_at_all(self, monkeypatch):
        """The dense slow cluster sits at 63–65 minutes and always resolves.

        Four of the twelve change sets that ran past the old half-hour threshold
        between 2026-07-03 and 2026-09-30 finished in 63, 64, 64 and 65 minutes.
        Two hours clears that cluster entirely while still reporting a pending
        edit the same working day.
        """
        summaries = [
            # 65 minutes old at the moment below — the commonest slow case.
            {"ChangeSetId": "slow", "StartTime": "2026-09-16T11:55:00Z"},
            # 3 hours old, which no resolved change set in that window matched
            # without going on to take many hours more.
            {"ChangeSetId": "pending", "StartTime": "2026-09-16T10:00:00Z"},
        ]
        monkeypatch.setattr(
            change_sets.catalog_client,
            "list_change_sets",
            lambda **kwargs: {"ChangeSetSummaryList": summaries},
        )
        # 2026-09-16T13:00:00Z
        stalled = change_sets.stuck(now=1789562400.0)
        assert [s["ChangeSetId"] for s in stalled] == ["pending"]

    def test_an_unreadable_start_time_is_treated_as_stalled(self, monkeypatch):
        """A spurious warning beats dropping the only signal a stalled edit gives."""
        monkeypatch.setattr(
            change_sets.catalog_client,
            "list_change_sets",
            lambda **kwargs: {"ChangeSetSummaryList": [{"ChangeSetId": "x"}]},
        )
        assert len(change_sets.stuck(now=1789562400.0)) == 1

    def test_a_failed_listing_reports_nothing_rather_than_raising(self, monkeypatch):
        def explode(**kwargs):
            raise RuntimeError("denied")

        monkeypatch.setattr(change_sets.catalog_client, "list_change_sets", explode)
        assert change_sets.stuck() == []

"""One product edit, one item in the channel — and a warning when it stalls.

A change set is announced twice and the two events share only an id, so before
this the channel got two unrelated top-level cards per edit: six product updates
on 2026-09-16 produced ten messages. The outcome now replies to the card that
announced the submission.

Every threaded reply is also sent to the channel, which `notify.post()` enforces
for all of them: a reply nobody opens is not a notification, and these threads
hang off cards hours old.

The third case is the one AWS gives no event for at all: three of those six edits
stopped in `PREPARING` and were still there five hours later, with nothing in the
channel to say so.
"""

import change_sets
import events_handler as handler
import events_sweep as sweep
import notify
import pytest

from test_change_sets import FAILED, STARTED, SUCCEEDED, DESCRIBED_FAILED, DESCRIBED_SUCCEEDED


@pytest.fixture
def rig(monkeypatch, fake_feeds):
    """Capture posts and the change set pointer table, touching neither service."""
    state = {"posts": [], "pointers": {}, "claimed": set()}

    def post(fallback, blocks, thread_ts=None):
        state["posts"].append(
            {"fallback": fallback, "blocks": blocks,
             "thread_ts": thread_ts, "broadcast": bool(thread_ts)}
        )
        return f"ts-{len(state['posts'])}"

    def remember(change_set_id, thread_ts):
        state["pointers"][change_set_id] = thread_ts
        return True

    def claim_stuck(change_set_id):
        if change_set_id in state["claimed"]:
            return False
        state["claimed"].add(change_set_id)
        return True

    for module in (handler, sweep):
        monkeypatch.setattr(module, "post", post)
    monkeypatch.setattr(change_sets, "remember", remember)
    monkeypatch.setattr(change_sets, "claim_stuck", claim_stuck)
    monkeypatch.setattr(
        change_sets, "thread_for", lambda cs_id: state["pointers"].get(cs_id, "")
    )
    monkeypatch.setattr(
        change_sets,
        "describe",
        lambda cs_id: {
            "cs0000000000000000000001": DESCRIBED_FAILED,
            "cs0000000000000000000002": DESCRIBED_SUCCEEDED,
        }.get(cs_id, {}),
    )
    monkeypatch.setattr(handler.event_cards, "remember", lambda *a, **k: True)
    return state


class TestThreading:
    def test_the_outcome_replies_to_the_submission(self, rig):
        handler.handler(STARTED, None)
        handler.handler(FAILED, None)

        start, outcome = rig["posts"]
        assert start["thread_ts"] is None
        assert outcome["thread_ts"] == "ts-1"

    def test_the_outcome_is_also_sent_to_the_channel(self, rig):
        """Threading groups the outcome with its submission; it does not hide it.
        The thread hangs off a card the reader may never open."""
        handler.handler(STARTED, None)
        handler.handler(FAILED, None)
        assert rig["posts"][1]["broadcast"] is True

    def test_a_success_is_broadcast_too(self, rig):
        """No card is quieter than another for being good news — a succeeded
        change set is the confirmation that the edit landed."""
        succeeded = dict(SUCCEEDED)
        succeeded["detail"] = dict(SUCCEEDED["detail"], ChangeSetId="cs0000000000000000000001")
        handler.handler(STARTED, None)
        handler.handler(succeeded, None)
        assert rig["posts"][1]["thread_ts"] == "ts-1"
        assert rig["posts"][1]["broadcast"] is True

    def test_an_outcome_with_no_submission_card_posts_normally(self, rig):
        """A change set can fail three seconds after it starts, quicker than the
        submission card's own invocation. Unthreaded is the old behaviour, which
        is an acceptable floor."""
        handler.handler(FAILED, None)
        assert rig["posts"][0]["thread_ts"] is None
        assert rig["posts"][0]["broadcast"] is False

    def test_the_submission_pointer_is_keyed_by_change_set_id(self, rig):
        handler.handler(STARTED, None)
        assert rig["pointers"] == {"cs0000000000000000000001": "ts-1"}

    def test_an_ordinary_event_is_never_threaded(self, rig):
        event = {
            "detail-type": "Purchase Agreement Created - Proposer",
            "source": "aws.agreement-marketplace",
            "time": "2026-09-13T07:31:00Z",
            "detail": {
                "agreement": {"id": "agmt-example000000001", "status": "ACTIVE"},
                "acceptor": {"accountId": "000000000001"},
            },
        }
        handler.handler(event, None)
        assert rig["posts"][0]["thread_ts"] is None
        assert rig["posts"][0]["broadcast"] is False

    def test_a_pointer_failure_does_not_cost_the_card(self, rig, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("table gone")

        monkeypatch.setattr(change_sets, "remember", explode)
        assert handler.handler(STARTED, None)["statusCode"] == 200
        assert len(rig["posts"]) == 1


class TestStuckSweep:
    SUMMARY = {
        "ChangeSetId": "cs0000000000000000000001",
        "ChangeSetName": "Update product information",
        "StartTime": "2026-09-16T10:54:07Z",
        "Status": "PREPARING",
        "EntityIdList": ["prod-example0000001"],
    }

    @pytest.fixture
    def stalled(self, monkeypatch):
        monkeypatch.setattr(change_sets, "stuck", lambda: [dict(self.SUMMARY)])

    def test_warns_about_a_change_set_aws_reports_nothing_for(self, rig, stalled):
        sweep.handler_entry({}, None)
        assert len(rig["posts"]) == 1
        assert "Example Hosting Product" in rig["posts"][0]["blocks"][0]["text"]["text"]

    def test_the_warning_does_not_page_and_does_not_claim_a_failure(self, rig, stalled):
        """Measured over all 66 change sets from 2026-07-03 to 2026-09-30, *every*
        one resolved — including the three this sweep was built for, which came
        back FAILED after 33.6 h rather than never.

        12 of the 66 took longer than half an hour, from 63 min to 5.2 days, so
        the slow and the stuck populations overlap completely and every one of
        those 12 would have paged the channel to report something that was about
        to resolve on its own. A pending edit is worth stating; it is not worth
        waking anyone for, and the card must not assert an outcome AWS has not
        reported.
        """
        sweep.handler_entry({}, None)
        body = rig["posts"][0]["blocks"][1]["text"]["text"]
        assert notify.SLACK_ALERT_MENTION not in body
        assert "not been applied" not in body
        assert "Still preparing" in body

    def test_it_replies_to_the_submission_card_and_broadcasts(self, rig, stalled):
        handler.handler(STARTED, None)
        sweep.handler_entry({}, None)
        warning = rig["posts"][1]
        assert warning["thread_ts"] == "ts-1"
        assert warning["broadcast"] is True

    def test_it_warns_once_however_often_it_runs(self, rig, stalled):
        """The sweep runs four times an hour and a stall lasts hours."""
        for _ in range(5):
            sweep.handler_entry({}, None)
        assert len(rig["posts"]) == 1

    def test_nothing_stuck_posts_nothing(self, rig, monkeypatch):
        monkeypatch.setattr(change_sets, "stuck", lambda: [])
        sweep.handler_entry({}, None)
        assert rig["posts"] == []

    def test_a_failing_sweep_does_not_raise(self, rig, monkeypatch):
        def explode():
            raise RuntimeError("denied")

        monkeypatch.setattr(change_sets, "stuck", explode)
        assert sweep.handler_entry({}, None)["statusCode"] == 500


class TestBlockKitLimits:
    """Slack rejects the whole message, so a violation costs the notification."""

    @pytest.fixture
    def cards(self, rig):
        handler.handler(STARTED, None)
        handler.handler(FAILED, None)
        sweep_summary = dict(TestStuckSweep.SUMMARY)
        return [post["blocks"] for post in rig["posts"]] + [
            sweep.stuck_card(sweep_summary)[1]
        ]

    def test_blocks_and_lengths_are_within_limits(self, cards):
        for blocks in cards:
            assert len(blocks) <= 50
            for block in blocks:
                if block["type"] == "header":
                    assert len(block["text"]["text"]) <= 150
                    assert block["text"]["type"] == "plain_text"
                if block["type"] == "section":
                    assert 0 < len(block["text"]["text"]) <= 3000
                    assert block["text"]["type"] == "mrkdwn"

    def test_code_spans_are_balanced(self, cards):
        """An odd backtick swallows the rest of the message into a code span."""
        for blocks in cards:
            for block in blocks:
                text = block.get("text", {}).get("text", "")
                for element in block.get("elements", []):
                    text += element.get("text", "")
                assert text.count("`") % 2 == 0, text

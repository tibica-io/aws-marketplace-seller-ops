"""What happens when HubSpot is wrong, absent, or hostile.

The properties in this integration are created by hand in a portal nobody here
controls, and the sync talks to a third party over the network. Both are outside
this repository's reach, so the question these tests answer is not "does it
work" but **"can it ever cost us a Slack notification"** — which is the product.

Everything below drives the real `_api` through a stubbed `urlopen`, rather than
stubbing `_api` itself, so the HTTP error handling is exercised for real.
"""

import io
import urllib.error

import pytest

import consumer_handler
import events_handler
import hubspot
from test_hubspot_sync import agreement_event  # noqa: F401  (fixtures reuse it)


@pytest.fixture
def slack(monkeypatch):
    posts = []

    def fake_post(fallback, blocks, thread_ts=None):
        posts.append({"fallback": fallback, "blocks": blocks, "thread_ts": thread_ts})
        return "111.1"

    monkeypatch.setattr(events_handler, "post", fake_post)
    monkeypatch.setattr(consumer_handler, "post", fake_post)
    monkeypatch.setattr(events_handler.event_cards, "remember", lambda *a, **k: True)
    monkeypatch.setattr(events_handler.change_sets, "thread_for", lambda *a, **k: "")
    return posts


def serve(monkeypatch, responder):
    """Point the real HTTP layer at `responder(url, body) -> bytes`, or an error."""
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "pat-not-a-real-token")

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._payload

    def fake_urlopen(request, timeout=None):
        return FakeResponse(responder(request.full_url, request.data))

    monkeypatch.setattr(hubspot.urllib.request, "urlopen", fake_urlopen)


def http_error(code, body):
    return urllib.error.HTTPError(
        "https://api.hubapi.com/x", code, "error", {}, io.BytesIO(body.encode())
    )


# --- The portal is not aligned with the code -------------------------------


def test_a_property_missing_from_the_portal_never_costs_the_card(
    fake_feeds, slack, monkeypatch
):
    """The likeliest failure this integration has, since properties are hand-made.

    A PATCH naming a property that does not exist is a 400. The event card must
    still be in the channel, and the invocation must still succeed — EventBridge
    retries a failed one, which would post the card twice.
    """
    def responder(url, body):
        if url.endswith("/search"):
            return b'{"results": [{"id": "77", "properties": {}}]}'
        raise http_error(400, '{"message": "Property \\"aws_marketplace_customer\\" does not exist"}')

    serve(monkeypatch, responder)

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert slack[0]["fallback"].startswith("New subscription")
    # ...and the operator is told, rather than the CRM silently going stale.
    assert "⚠️" in slack[1]["blocks"][0]["text"]["text"]


def test_a_rejected_create_never_costs_the_identification(fake_feeds, slack, monkeypatch):
    """The `aws_data_source` option missing is exactly this 400."""
    def responder(url, body):
        if url.endswith("/search"):
            return b'{"results": []}'
        raise http_error(400, '{"message": "aws_marketplace was not one of the allowed options"}')

    serve(monkeypatch, responder)
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "999.9")

    posted = consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}],
        {"executionId": "exec-1"},
    )

    assert posted == 1
    assert "Customer identified" in slack[0]["blocks"][0]["text"]["text"]


# --- HubSpot is unreachable, slow, or hostile ------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("name resolution failed"),
        TimeoutError("timed out"),
        http_error(401, '{"message": "expired authentication"}'),
        http_error(403, '{"message": "missing scope"}'),
        http_error(429, '{"message": "rate limited"}'),
        http_error(500, "upstream exploded"),
        ValueError("something entirely unexpected"),
    ],
)
def test_no_hubspot_failure_reaches_the_caller(fake_feeds, slack, monkeypatch, failure):
    def responder(url, body):
        raise failure

    serve(monkeypatch, responder)

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert slack[0]["fallback"].startswith("New subscription")


def test_a_nonsense_response_body_is_survivable(fake_feeds, slack, monkeypatch):
    serve(monkeypatch, lambda url, body: b"<html>not json at all</html>")

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert slack[0]["fallback"].startswith("New subscription")
    # An unreadable response is a failure, and reported as one rather than
    # mistaken for "this company does not exist".
    assert "⚠️" in slack[1]["blocks"][0]["text"]["text"]


def test_a_response_of_the_wrong_shape_is_survivable(fake_feeds, slack, monkeypatch):
    # Valid JSON, but nothing the code expects to find in it.
    serve(monkeypatch, lambda url, body: b'{"results": [{"unexpected": true}]}')

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert slack[0]["fallback"].startswith("New subscription")


# --- Not configured at all -------------------------------------------------


def test_an_unset_token_makes_the_whole_thing_a_no_op(fake_feeds, slack, monkeypatch):
    """The default in both templates, and the state every environment starts in."""
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "")

    def explode(*args, **kwargs):
        raise AssertionError("no HTTP call may be attempted without a token")

    monkeypatch.setattr(hubspot.urllib.request, "urlopen", explode)

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert len(slack) == 1


def test_importing_the_module_touches_no_network_and_needs_no_config():
    """Nothing is constructed at import, so a bad environment cannot break a cold start."""
    import importlib

    importlib.reload(hubspot)
    assert hubspot.record("000000000001")["action"] == hubspot.DECLINED


# --- A failed lookup is not evidence of absence ----------------------------


@pytest.mark.parametrize(
    "failure",
    [http_error(429, "rate limited"), http_error(500, "boom"), TimeoutError("timed out")],
)
def test_an_unanswered_search_never_creates_a_duplicate(
    fake_feeds, slack, monkeypatch, failure
):
    """The one failure here that needs a human to undo.

    HubSpot rate-limits, and a 429 on the lookup used to read as "no such
    company" — sending us straight on to create a second record for a buyer who
    already had one.
    """
    attempted = []

    def responder(url, body):
        if url.endswith("/search"):
            raise failure
        attempted.append(url)
        return b'{"id": "duplicate"}'

    serve(monkeypatch, responder)

    result = events_handler.handler(agreement_event(), None)

    assert attempted == []
    assert result["statusCode"] == 200
    assert "⚠️" in slack[1]["blocks"][0]["text"]["text"]


def test_a_completed_search_finding_nothing_does_create(fake_feeds, slack, monkeypatch):
    """The other half: an authoritative empty result is what a create rests on."""
    created = []

    def responder(url, body):
        if url.endswith("/search"):
            return b'{"results": []}'
        if url.endswith("/companies"):      # the create, not the PATCH that follows
            created.append(url)
        return b'{"id": "77"}'

    serve(monkeypatch, responder)
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "999.9")

    consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}],
        {"executionId": "exec-1"},
    )

    assert len(created) == 1

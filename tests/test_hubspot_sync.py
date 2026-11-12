"""Where the two pipelines hand a buyer to the CRM.

`test_hubspot.py` covers the module in isolation. This covers the decisions the
*handlers* make: which events describe a customer at all, that the names written
are the resolved ones rather than the rendered card text, and that a CRM failure
can never cost a Slack notification.
"""

import pytest

import consumer_handler
import events_handler
import feeds
import hubspot
import lookups


@pytest.fixture
def recorded(monkeypatch):
    """Capture `hubspot.record()` calls instead of reaching HubSpot."""
    calls = []

    def fake_record(aws_account_id, domain="", name="", fields=None, lists=None, identified=False):
        calls.append(
            {
                "account": aws_account_id,
                "domain": domain,
                "name": name,
                "fields": fields or {},
                "lists": lists or {},
                "identified": identified,
            }
        )
        return {"action": "updated", "company_id": "company-id", "changed": [], "reason": ""}

    monkeypatch.setattr(hubspot, "record", fake_record)
    return calls


def agreement_event(detail_type="Purchase Agreement Created - Proposer", **detail):
    payload = {
        "agreement": {"id": "agmt-example000000001", "status": "ACTIVE"},
        "acceptor": {"accountId": "000000000001"},
        "offer": {"id": "offer-example000001"},
        "product": {"id": "prod-example0000001", "title": "Example Hosting Product"},
    }
    payload.update(detail)
    return {
        "detail-type": detail_type,
        "source": "aws.agreement-marketplace",
        "time": "2026-09-18T13:09:47Z",
        "detail": payload,
    }


# --- Which events reach the CRM --------------------------------------------


def test_a_new_subscription_is_recorded(fake_feeds, recorded):
    events_handler.sync_company(agreement_event())

    assert len(recorded) == 1
    assert recorded[0]["account"] == "000000000001"
    assert recorded[0]["fields"][hubspot.IS_CUSTOMER] == "true"
    assert recorded[0]["fields"][hubspot.FIRST_SUBSCRIPTION] == "2026-09-18"


def test_our_own_subscription_is_never_recorded_as_a_customer(fake_feeds, recorded):
    # The `- Acceptor` variants arrive for agreements Perfsys itself bought.
    # Recording one would put our own company on our own customer list.
    events_handler.sync_company(
        agreement_event(detail_type="Purchase Agreement Ending - Acceptor")
    )

    assert recorded == []


def test_a_change_set_names_no_customer(fake_feeds, recorded):
    events_handler.sync_company(
        {
            "detail-type": "AWS API Call via CloudTrail",
            "time": "2026-09-18T13:09:47Z",
            "detail": {"eventName": "StartChangeSet"},
        }
    )

    assert recorded == []


def test_an_event_with_no_acceptor_records_nothing(fake_feeds, recorded):
    events_handler.sync_company(agreement_event(acceptor={}))

    assert recorded == []


def test_an_ending_event_updates_but_does_not_claim_a_first_subscription(fake_feeds, recorded):
    events_handler.sync_company(
        agreement_event(detail_type="Purchase Agreement Ended - Proposer")
    )

    fields = recorded[0]["fields"]
    assert fields[hubspot.LAST_EVENT] == "Purchase Agreement Ended - Proposer"
    assert hubspot.FIRST_SUBSCRIPTION not in fields
    assert hubspot.IS_CUSTOMER not in fields


# --- What is handed over ---------------------------------------------------


def test_resolved_names_are_sent_not_the_rendered_card_text(fake_feeds, recorded):
    events_handler.sync_company(agreement_event())

    # The card would render "Northwind Nordics AB (`000000000001`)"; a CRM
    # property wants the bare fact. The name is the one on the account's *newest*
    # revision, which is a second address — the bi-temporal case the lookups
    # already resolve, and which the CRM must not get an older answer for.
    assert recorded[0]["name"] == "Northwind Nordics AB"
    assert recorded[0]["domain"] == "northwind.example"


def test_the_hashed_account_id_is_stored_so_the_feeds_can_be_rejoined(fake_feeds, recorded):
    events_handler.sync_company(agreement_event())

    assert recorded[0]["fields"][hubspot.SOURCE_REF] == (
        "hash0000000000000000000000000000000000a1"
    )


def test_the_agreement_offer_and_product_are_listed(fake_feeds, recorded):
    events_handler.sync_company(agreement_event())

    lists = recorded[0]["lists"]
    assert lists[hubspot.AGREEMENTS] == ["agmt-example000000001"]
    assert lists[hubspot.OFFERS] == ["offer-example000001"]
    assert lists[hubspot.PRODUCTS] == ["Example Hosting Product"]


def test_a_product_code_is_resolved_to_a_title(fake_feeds, recorded):
    # License events carry `product.code`, not `product.title`.
    events_handler.sync_company(
        agreement_event(
            detail_type="License Updated - Manufacturer",
            product={"code": "examplecode0000000000001"},
        )
    )

    assert recorded[0]["lists"][hubspot.PRODUCTS] == ["Example Hosting Product"]


def test_an_unnamed_customer_is_handed_over_with_no_name(fake_feeds, recorded):
    # ~47% of accounts never resolve to a company name. An account id is not one,
    # and `lookups.company_name()` is what refuses to pretend otherwise.
    events_handler.sync_company(agreement_event(acceptor={"accountId": "000000000002"}))

    assert recorded[0]["name"] == ""
    assert recorded[0]["domain"] == "unnamed.example"


# --- The lookups the sync depends on ---------------------------------------


def test_company_name_refuses_the_account_id_fallback(fake_feeds):
    # `lookups.customer()` deliberately falls back to the account id so a Slack
    # headline is never empty. A CRM name must not inherit that.
    assert lookups.customer("000000000005") == "000000000005"
    assert lookups.company_name("000000000005") == ""


def test_company_name_keeps_a_legal_name(fake_feeds):
    assert lookups.company_name("000000000003") == "Legal Name Only OU"


def test_hashed_account_id_bridges_the_event_to_the_feeds(fake_feeds):
    assert lookups.hashed_account_id("000000000001") == (
        "hash0000000000000000000000000000000000a1"
    )
    assert lookups.hashed_account_id("000000000099") == ""


# --- Failure must stay local -----------------------------------------------


def test_a_crm_failure_does_not_fail_the_event_handler(fake_feeds, monkeypatch):
    """EventBridge retries a failed invocation, which would post the card twice."""
    posted = []
    monkeypatch.setattr(events_handler, "post", lambda *args, **kwargs: posted.append(args) or "111.1")
    monkeypatch.setattr(events_handler.event_cards, "remember", lambda *a, **k: True)
    monkeypatch.setattr(events_handler.change_sets, "thread_for", lambda *a, **k: "")

    def explode(*args, **kwargs):
        raise RuntimeError("HubSpot is down")

    monkeypatch.setattr(hubspot, "record", explode)

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert len(posted) == 1


def test_the_address_feed_creates_a_company_even_with_no_card_to_answer(
    fake_feeds, recorded, monkeypatch
):
    """The identification stays silent; the CRM record is still worth having.

    An address landing is the only moment a first-time buyer becomes nameable at
    all — it arrives ~17 h after their agreement event and carries the only
    company name and domain that ever arrive. Whether a Slack card exists to
    reply to is a separate question from whether the CRM should know.
    """
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "")
    posted = []
    monkeypatch.setattr(consumer_handler, "post", lambda *a, **k: posted.append(a))

    count = consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}], {}
    )

    assert count == 0
    assert posted == []
    assert len(recorded) == 1
    assert recorded[0]["account"] == "000000000001"
    assert recorded[0]["domain"] == "northwind.example"


def test_only_the_address_feed_may_create_a_placeholder_company(fake_feeds, recorded, monkeypatch):
    """The events path sees no domain for a new buyer only because it is early.

    A placeholder created there would duplicate a repeat buyer whose company the
    CRM knows by domain alone. The address landing is the final word.
    """
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "")
    consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}], {}
    )
    events_handler.sync_company(agreement_event())

    assert [call["identified"] for call in recorded] == [True, False]


def test_a_crm_failure_does_not_stop_an_identification(fake_feeds, monkeypatch):
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "111.1")
    monkeypatch.setattr(consumer_handler, "post", lambda *a, **k: "222.2")

    def explode(*args, **kwargs):
        raise RuntimeError("HubSpot is down")

    monkeypatch.setattr(hubspot, "record", explode)

    count = consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}],
        {"executionId": "exec-1"},
    )

    assert count == 1


def test_the_address_feed_skips_an_address_with_no_account(fake_feeds, recorded):
    consumer_handler.post_identifications(
        [{"address_id": "addr-orphan-fff=", "insert_date": "2026-06-01T19:00:00Z"}], {}
    )

    assert recorded == []


def test_the_sync_is_off_by_default(fake_feeds):
    """No token configured is the state every environment starts in."""
    assert hubspot.HUBSPOT_TOKEN == ""
    assert hubspot.record("000000000001", domain="northwind.example")["action"] == hubspot.DECLINED


def test_address_feed_is_still_the_feed_the_identification_reads(fake_feeds):
    """Guards the constant the consumer path keys off."""
    assert feeds.ADDRESS_FEED == "AddressFeed_V1"


# --- The gap a first-time buyer would otherwise leave -----------------------


def test_the_address_feed_backfills_the_history_the_events_could_not_write(
    fake_feeds, recorded, monkeypatch
):
    """A new buyer's whole event burst predates their address by ~17 h.

    There is no company to write to when the subscription and licence events
    fire, and by the time there is one they are long gone — the next ② event
    might be a renewal a month away, or never. So the record this creates has to
    carry the history itself, read back out of the feeds that now hold it.
    """
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "")
    fake_feeds["OfferProductFeed_V1"] = [
        {
            "offer_id": "offer-example000001", "product_id": "prod-example0000001",
            "offer_revision": "3", "insert_date": "2026-01-02T00:00:00Z",
        }
    ]

    consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}], {}
    )

    fields, lists = recorded[0]["fields"], recorded[0]["lists"]
    assert fields[hubspot.IS_CUSTOMER] == "true"
    assert fields[hubspot.FIRST_SUBSCRIPTION] == "2026-01-06"
    assert lists[hubspot.AGREEMENTS] == ["agmt-example000000001"]
    assert lists[hubspot.OFFERS] == ["offer-example000001"]
    assert lists[hubspot.PRODUCTS] == ["Example Hosting Product"]


def test_an_account_that_has_bought_nothing_claims_no_history(fake_feeds, recorded, monkeypatch):
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "")

    consumer_handler.post_identifications(
        [{"address_id": "addr-revised-ggg=", "insert_date": "2026-05-20T19:00:00Z"}], {}
    )

    assert hubspot.IS_CUSTOMER not in recorded[0]["fields"]
    assert recorded[0]["lists"] == {}


def test_the_first_subscription_is_the_oldest_acceptance_not_the_newest(fake_feeds):
    """Auto-renew mints a fresh agreement id every month, newest first in the list."""
    fake_feeds["AgreementFeed_V1"] = [
        {
            "agreement_id": "agmt-renewal00000002",
            "acceptor_account_id": "hash0000000000000000000000000000000000a1",
            "offer_id": "offer-example000001", "status": "ACTIVE",
            "acceptance_time": "2026-08-01T00:00:00Z", "insert_date": "2026-08-01T00:00:00Z",
        },
        {
            "agreement_id": "agmt-original0000001",
            "acceptor_account_id": "hash0000000000000000000000000000000000a1",
            "offer_id": "offer-example000001", "status": "SUPERSEDED",
            "acceptance_time": "2026-01-06T00:00:00Z", "insert_date": "2026-01-06T00:00:00Z",
        },
    ]

    fields, lists = consumer_handler.marketplace_history("000000000001")

    assert fields[hubspot.FIRST_SUBSCRIPTION] == "2026-01-06"
    assert lists[hubspot.AGREEMENTS] == ["agmt-renewal00000002", "agmt-original0000001"]
    # One offer, twelve agreements a year: the offer is the stable key.
    assert lists[hubspot.OFFERS] == ["offer-example000001"]


def test_history_resolves_through_the_hashed_and_the_plain_account_id(fake_feeds):
    """Events carry the plain id, rows carry the hash, and an account is not one row."""
    by_plain = consumer_handler.marketplace_history("000000000001")
    by_hash = consumer_handler.marketplace_history(
        "hash0000000000000000000000000000000000a1"
    )

    assert by_plain == by_hash
    assert by_plain[1][hubspot.AGREEMENTS] == ["agmt-example000000001"]


# --- What the channel sees -------------------------------------------------


@pytest.fixture
def slack(monkeypatch):
    """Capture every Slack post from both handlers."""
    posts = []

    def fake_post(fallback, blocks, thread_ts=None):
        posts.append({"fallback": fallback, "blocks": blocks, "thread_ts": thread_ts})
        return "111.1"

    monkeypatch.setattr(events_handler, "post", fake_post)
    monkeypatch.setattr(consumer_handler, "post", fake_post)
    monkeypatch.setattr(events_handler.event_cards, "remember", lambda *a, **k: True)
    monkeypatch.setattr(events_handler.change_sets, "thread_for", lambda *a, **k: "")
    return posts


def text_of(post):
    return " ".join(
        block.get("text", {}).get("text", "") for block in post["blocks"]
    )


def test_a_routine_event_adds_no_second_message(fake_feeds, slack, monkeypatch):
    """The common case by a wide margin, and the whole reason this is filtered.

    A repeat customer's every event moves `last_event` and nothing else. One
    Slack message per card, exactly as before this integration existed.
    """
    monkeypatch.setattr(
        hubspot,
        "record",
        lambda *a, **k: hubspot._result(hubspot.UPDATED, "77", [hubspot.LAST_EVENT]),
    )

    events_handler.handler(agreement_event(), None)

    assert len(slack) == 1


def test_a_new_agreement_replies_under_the_card(fake_feeds, slack, monkeypatch):
    monkeypatch.setattr(
        hubspot,
        "record",
        lambda *a, **k: hubspot._result(hubspot.UPDATED, "77", [hubspot.AGREEMENTS]),
    )

    events_handler.handler(agreement_event(), None)

    assert len(slack) == 2
    # Threaded under the card it reports on, so one event stays one item.
    assert slack[1]["thread_ts"] == "111.1"
    assert "agreement" in text_of(slack[1])


def test_a_sync_failure_reaches_the_channel(fake_feeds, slack, monkeypatch):
    """Otherwise a bad token or a missing property is permanently silent."""
    monkeypatch.setattr(
        hubspot,
        "record",
        lambda *a, **k: hubspot._result(hubspot.FAILED, reason="the CRM rejected the write"),
    )

    events_handler.handler(agreement_event(), None)

    assert len(slack) == 2
    assert "⚠️" in text_of(slack[1])


def test_a_broken_report_does_not_cost_the_notification(fake_feeds, slack, monkeypatch):
    """The card is already posted; EventBridge would retry and repost it."""
    monkeypatch.setattr(events_handler, "report_sync", lambda *a, **k: 1 / 0)

    result = events_handler.handler(agreement_event(), None)

    assert result["statusCode"] == 200
    assert len(slack) == 1


def test_a_created_company_rides_on_the_identification_card(
    fake_feeds, slack, monkeypatch
):
    """Folded in, not sent separately — the card is posting anyway."""
    monkeypatch.setattr(consumer_handler.event_cards, "thread_for", lambda *a, **k: "999.9")
    monkeypatch.setattr(hubspot, "COMPANY_URL_PREFIX", "https://crm.example/record/0-2")
    monkeypatch.setattr(
        hubspot, "record", lambda *a, **k: hubspot._result(hubspot.CREATED, "77", [])
    )

    consumer_handler.post_identifications(
        [{"address_id": "addr-named-aaa=", "insert_date": "2026-01-05T20:00:00Z"}],
        {"executionId": "exec-1"},
    )

    assert len(slack) == 1
    body = text_of(slack[0])
    assert "Customer identified" in body
    assert "Added to" in body and "crm.example/record/0-2/77" in body

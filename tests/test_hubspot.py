"""The HubSpot company sync.

The fixtures here encode the three defects found by measuring the real portal
against the real feeds, because those are what the module exists to survive:

* an 11-digit `primary_aws_account_id` for a buyer whose id starts with a zero,
* a CRM `domain` that is better than the feed's `email_domain`,
* a domain shared by many unrelated accounts.

Everything is invented. Account ids are `0000000000NN`, domains are `.example`.
"""

import json

import pytest

import hubspot


@pytest.fixture
def api(monkeypatch):
    """Record calls and serve canned responses instead of reaching HubSpot.

    Keyed by `"<METHOD> <path>"`, and a search is matched on its filter so one
    test can answer the account-id lookup and the domain lookup differently.
    """
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "pat-not-a-real-token")
    calls = []
    responses = {}

    def fake_api(method, path, payload=None):
        calls.append({"method": method, "path": path, "payload": payload})
        if path.endswith("/search"):
            filters = payload["filterGroups"][0]["filters"][0]
            key = filters["propertyName"]
            return responses.get(f"search:{key}", {"results": []})
        return responses.get(f"{method} {path}", {"id": "new-company-id"})

    monkeypatch.setattr(hubspot, "_api", fake_api)
    return {"calls": calls, "responses": responses}


def searches(api):
    return [call for call in api["calls"] if call["path"].endswith("/search")]


def patches(api):
    return [call for call in api["calls"] if call["method"] == "PATCH"]


def creates(api):
    return [
        call
        for call in api["calls"]
        if call["method"] == "POST" and not call["path"].endswith("/search")
    ]


# --- Account ids -----------------------------------------------------------


def test_account_key_pads_a_leading_zero():
    # The whole reason this function exists: one company in the portal holds the
    # stripped form, and matching only the correct one would create a duplicate.
    assert hubspot.account_key("12345678901") == "012345678901"
    assert hubspot.account_key("012345678901") == "012345678901"


@pytest.mark.parametrize("value", ["", "   ", "not-an-account", "0123456789012345", None])
def test_account_key_rejects_anything_that_is_not_an_account_id(value):
    assert hubspot.account_key(value) == ""


def test_a_zero_padded_id_is_searched_under_both_spellings(api):
    hubspot.record("000000000012")

    values = searches(api)[0]["payload"]["filterGroups"][0]["filters"][0]["values"]
    assert values == ["000000000012", "12"]


def test_an_unpadded_id_is_searched_once(api):
    hubspot.record("123456789012")

    values = searches(api)[0]["payload"]["filterGroups"][0]["filters"][0]["values"]
    assert values == ["123456789012"]


def test_a_malformed_account_id_does_nothing_at_all(api):
    assert hubspot.record("not-an-account")["action"] == hubspot.DECLINED
    assert api["calls"] == []


# --- Which domains may identify a company ----------------------------------


@pytest.mark.parametrize("domain", ["gmail.com", "outlook.com", "icloud.com", "GMAIL.COM"])
def test_free_mail_never_identifies_a_company(domain):
    # 10 of the 60 real accounts sit on one such domain, under five different
    # company names. Matching on it would merge them into one record.
    assert hubspot.usable_domain(domain) == ""


def test_configured_skip_domains_never_identify_a_company(monkeypatch):
    monkeypatch.setattr(hubspot, "SKIP_DOMAINS", frozenset({"ours.example"}))
    assert hubspot.usable_domain("ours.example") == ""
    assert hubspot.usable_domain("theirs.example") == "theirs.example"


def test_one_of_our_own_accounts_is_not_synced_at_all(api, monkeypatch):
    """Found by replaying the real event log: we subscribe to our own listings.

    Declining to *match* on our domain was not enough — the account id lookup
    would still have found our own company and written marketplace customer
    fields onto it.
    """
    monkeypatch.setattr(hubspot, "SKIP_DOMAINS", frozenset({"ours.example"}))
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [{"id": "our-own-company", "properties": {}}]
    }

    assert hubspot.record("000000000012", domain="ours.example")["action"] == hubspot.DECLINED
    assert api["calls"] == []


def test_a_free_mail_buyer_is_still_a_customer_worth_updating(api):
    """The weaker rejection: their domain cannot identify them, but they can.

    An account-id match is exact, so an existing record gets its marketplace
    history. Only the create path needs a domain.
    """
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [{"id": "77", "properties": {"primary_aws_account_id": "000000000012"}}]
    }

    assert hubspot.record("000000000012", domain="gmail.com")["company_id"] == "77"


@pytest.mark.parametrize("value", ["", "localhost", "@", "  "])
def test_a_domain_shaped_like_nothing_identifies_nobody(value):
    assert hubspot.usable_domain(value) == ""


def test_a_domain_is_normalised():
    assert hubspot.usable_domain("  @Example.COM ") == "example.com"


# --- Matching --------------------------------------------------------------


def test_an_account_id_match_wins_over_a_domain_match(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [{"id": "by-account", "properties": {}}]
    }
    api["responses"]["search:domain"] = {"results": [{"id": "by-domain", "properties": {}}]}

    company_id, _, _ = hubspot.find_company("000000000012", "shared.example")

    assert company_id == "by-account"
    # The domain is never even asked about: a domain match is the weaker claim.
    assert [call["payload"]["filterGroups"][0]["filters"][0]["propertyName"] for call in searches(api)] == [
        "primary_aws_account_id"
    ]


def test_a_secondary_account_id_is_found_too(api):
    # A company holds several AWS accounts and only one is the primary. One real
    # matched company carries a different id there than the marketplace one.
    api["responses"]["search:aws_account_ids_all"] = {
        "results": [{"id": "by-secondary", "properties": {}}]
    }

    company_id, _, _ = hubspot.find_company("000000000012")

    assert company_id == "by-secondary"


def test_a_free_mail_domain_is_not_used_to_match(api):
    hubspot.find_company("000000000012", "gmail.com")

    assert "domain" not in [
        call["payload"]["filterGroups"][0]["filters"][0]["propertyName"] for call in searches(api)
    ]


# --- What is written, and what is left alone -------------------------------


def test_an_existing_domain_and_name_are_never_overwritten(api):
    # Measured on the real matches: the CRM's domain beats the feed's, which for
    # several buyers is a free mail provider or a parent brand.
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "name": "Real Trading Name Ltd",
                    "domain": "trading.example",
                    "primary_aws_account_id": "000000000012",
                },
            }
        ]
    }

    hubspot.record("000000000012", domain="parent.example", name="Parent Brand")

    written = patches(api)[0]["payload"]["properties"]
    assert "domain" not in written
    assert "name" not in written


def test_the_data_source_of_an_existing_company_is_left_alone(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [{"id": "77", "properties": {"primary_aws_account_id": "000000000012"}}]
    }

    hubspot.record("000000000012", fields={hubspot.LAST_EVENT: "License Updated"})

    assert hubspot.DATA_SOURCE not in patches(api)[0]["payload"]["properties"]


def test_a_primary_account_id_is_only_filled_in_when_empty(api):
    api["responses"]["search:aws_account_ids_all"] = {
        "results": [{"id": "77", "properties": {"primary_aws_account_id": "000000000099"}}]
    }

    hubspot.record("000000000012", fields={hubspot.LAST_EVENT: "License Updated"})

    written = patches(api)[0]["payload"]["properties"]
    assert hubspot.PRIMARY_ACCOUNT not in written
    # But the marketplace account is still recorded, on the list that holds many.
    assert "000000000012" in written[hubspot.ALL_ACCOUNTS]


def test_an_account_already_on_the_list_writes_nothing(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                },
            }
        ]
    }

    hubspot.record("000000000012")

    assert patches(api) == []


def test_list_properties_prepend_and_deduplicate(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: "agmt-older000000001",
                },
            }
        ]
    }

    hubspot.record(
        "000000000012",
        lists={hubspot.AGREEMENTS: ["agmt-newer000000002", "agmt-older000000001"]},
    )

    assert patches(api)[0]["payload"]["properties"][hubspot.AGREEMENTS] == (
        "agmt-newer000000002\nagmt-older000000001"
    )


def test_a_list_is_capped_by_entries_not_by_characters(api):
    # Auto-renew mints a fresh agreement id every month, so this list would grow
    # for ever. Truncating the text instead would leave a half-written id that
    # matches nothing and copies wrong.
    existing = "\n".join(f"agmt-{index:015d}" for index in range(40))
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: existing,
                },
            }
        ]
    }

    hubspot.record("000000000012", lists={hubspot.AGREEMENTS: ["agmt-brand-new"]})

    entries = patches(api)[0]["payload"]["properties"][hubspot.AGREEMENTS].splitlines()
    assert len(entries) == hubspot.MAX_LIST_ENTRIES
    assert entries[0] == "agmt-brand-new"
    assert all(entry.strip() == entry and entry for entry in entries)


def test_the_first_subscription_date_never_moves_forward(api):
    # A renewal arrives as the same detail-type as a first purchase.
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.FIRST_SUBSCRIPTION: "2025-01-01",
                },
            }
        ]
    }

    hubspot.record("000000000012", fields={hubspot.FIRST_SUBSCRIPTION: "2026-09-18"})

    assert patches(api) == []


def test_an_earlier_first_subscription_date_does_replace_a_later_one(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.FIRST_SUBSCRIPTION: "2026-09-18",
                },
            }
        ]
    }

    hubspot.record("000000000012", fields={hubspot.FIRST_SUBSCRIPTION: "2025-01-01"})

    assert patches(api)[0]["payload"]["properties"][hubspot.FIRST_SUBSCRIPTION] == "2025-01-01"


# --- Creating --------------------------------------------------------------


def test_a_new_company_is_created_from_a_real_domain(api):
    hubspot.record("000000000012", domain="newbuyer.example", name="New Buyer Ltd")

    properties = creates(api)[0]["payload"]["properties"]
    assert properties["domain"] == "newbuyer.example"
    assert properties["website"] == "https://newbuyer.example"
    assert properties["name"] == "New Buyer Ltd"
    assert properties[hubspot.PRIMARY_ACCOUNT] == "000000000012"
    assert properties[hubspot.DATA_SOURCE] == hubspot.DATA_SOURCE_VALUE


def test_no_company_is_created_for_a_free_mail_buyer(api):
    # 13 of the 18 real accounts with no CRM record are in this state. Silence is
    # the common path here, and the right one.
    assert hubspot.record("000000000012", domain="gmail.com")["action"] == hubspot.DECLINED
    assert creates(api) == []


def test_an_identified_free_mail_buyer_gets_a_placeholder_company(api):
    # Declining lost the AWS account id, the one durable fact we hold about a
    # buyer on free mail. The domain is still never written: it would make every
    # account on that mail provider look like one company.
    result = hubspot.record("000000000012", domain="gmail.com", identified=True)

    properties = creates(api)[0]["payload"]["properties"]
    assert result["action"] == hubspot.CREATED
    assert properties["name"] == "Unknown AWS customer 000000000012"
    assert properties["domain"] == "000000000012.unknown-aws-customer.invalid"
    assert properties["website"] == "https://000000000012.unknown-aws-customer.invalid"
    assert properties[hubspot.PRIMARY_ACCOUNT] == "000000000012"
    assert properties[hubspot.ALL_ACCOUNTS] == "000000000012"
    assert properties[hubspot.DATA_SOURCE] == hubspot.DATA_SOURCE_VALUE


def test_an_identified_buyer_with_no_domain_at_all_gets_a_placeholder_too(api):
    hubspot.record("000000000012", domain="", identified=True)

    assert creates(api)[0]["payload"]["properties"]["name"].startswith(
        hubspot.PLACEHOLDER_NAME_PREFIX
    )


def test_a_real_company_name_beats_the_placeholder(api):
    hubspot.record("000000000012", domain="gmail.com", name="Free Mail Ltd", identified=True)

    properties = creates(api)[0]["payload"]["properties"]
    assert properties["name"] == "Free Mail Ltd"
    assert properties["domain"] == "000000000012.unknown-aws-customer.invalid"


def test_an_unidentified_free_mail_buyer_is_still_declined(api):
    # On the events path a new buyer's address has not landed yet; a placeholder
    # made then would duplicate a company the CRM knows by domain alone.
    assert hubspot.record("000000000012", domain="")["action"] == hubspot.DECLINED
    assert creates(api) == []


def placeholder_company(api, **extra):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "name": "Unknown AWS customer 000000000012",
                    "domain": "000000000012.unknown-aws-customer.invalid",
                    hubspot.PRIMARY_ACCOUNT: "000000000012",
                    hubspot.ALL_ACCOUNTS: "000000000012",
                    **extra,
                },
            }
        ]
    }


def test_placeholder_domains_are_unique_per_account(api):
    hubspot.record("000000000012", domain="gmail.com", identified=True)
    hubspot.record("000000000013", domain="gmail.com", identified=True)

    domains = [call["payload"]["properties"]["domain"] for call in creates(api)]
    assert len(set(domains)) == 2


def test_a_placeholder_takes_a_real_name_when_one_arrives(api):
    placeholder_company(api)

    result = hubspot.record("000000000012", domain="gmail.com", name="New Buyer Ltd")

    assert patches(api)[0]["payload"]["properties"] == {"name": "New Buyer Ltd"}
    assert hubspot.notable(result) is True


def test_a_placeholder_is_never_given_a_domain_later(api):
    # Found by account id, so no domain search ran: the domain may already
    # belong to another company, and two records sharing one is a human's merge.
    placeholder_company(api)

    result = hubspot.record("000000000012", domain="newbuyer.example", identified=True)

    assert patches(api) == []
    assert result["action"] == hubspot.UNCHANGED


def test_no_company_is_created_without_a_name(api):
    # ~47% of accounts never resolve to a company name. HubSpot fills a blank one
    # from the domain, which is a better guess than deriving one ourselves --
    # that is how a test subscription once posted as a household brand.
    hubspot.record("000000000012", domain="unnamed.example", name="")

    assert "name" not in creates(api)[0]["payload"]["properties"]


# --- Degrading -------------------------------------------------------------


def test_nothing_happens_without_a_token(monkeypatch):
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "")
    assert hubspot.record("000000000012", domain="newbuyer.example")["action"] == hubspot.DECLINED


def test_a_failing_api_is_swallowed(monkeypatch):
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "pat-not-a-real-token")

    def explode(*args, **kwargs):
        raise RuntimeError("HubSpot is down")

    monkeypatch.setattr(hubspot, "_api", explode)
    # The notification is the product; a CRM write must never cost one.
    assert hubspot.record("000000000012", domain="newbuyer.example")["action"] == hubspot.FAILED


def test_the_request_carries_the_token_and_json(monkeypatch):
    """The one test that exercises `_api` itself, since everything else stubs it."""
    monkeypatch.setattr(hubspot, "HUBSPOT_TOKEN", "pat-not-a-real-token")
    seen = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"id": "42"}'

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["method"] = request.method
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data)
        return FakeResponse()

    monkeypatch.setattr(hubspot.urllib.request, "urlopen", fake_urlopen)

    assert hubspot._api("POST", "/crm/v3/objects/companies", {"properties": {}}) == {"id": "42"}
    assert seen["url"] == "https://api.hubapi.com/crm/v3/objects/companies"
    assert seen["auth"] == "Bearer pat-not-a-real-token"
    assert seen["body"] == {"properties": {}}


# --- What reaches Slack ----------------------------------------------------


def test_a_routine_update_says_nothing(monkeypatch):
    """`last_event` moves on every single customer event.

    Announcing it would put a Slack message against every card in the channel to
    report that a timestamp advanced — the noise this repository keeps measuring
    its way out of.
    """
    result = hubspot._result(
        hubspot.UPDATED, "77", [hubspot.LAST_EVENT, hubspot.LAST_EVENT_DATE]
    )

    assert hubspot.notable(result) is False
    assert hubspot.summary_line(result) == ""


def test_a_substantive_update_is_worth_a_line(monkeypatch):
    monkeypatch.setattr(hubspot, "COMPANY_URL_PREFIX", "https://crm.example/record/0-2")
    result = hubspot._result(
        hubspot.UPDATED, "77", [hubspot.AGREEMENTS, hubspot.LAST_EVENT, hubspot.OFFERS]
    )

    line = hubspot.summary_line(result)
    assert "<https://crm.example/record/0-2/77|HubSpot>" in line
    assert "agreement" in line and "offer" in line
    # The routine property is still not mentioned, even alongside real changes.
    assert "last event" not in line


def test_a_created_company_is_always_worth_a_line(monkeypatch):
    monkeypatch.setattr(hubspot, "COMPANY_URL_PREFIX", "https://crm.example/record/0-2")
    # About five companies would ever be created across the whole account.
    line = hubspot.summary_line(hubspot._result(hubspot.CREATED, "77", []))

    assert "Added to" in line
    assert "<https://crm.example/record/0-2/77|HubSpot company>" in line


def test_a_failure_is_always_worth_a_line():
    """Every failure here is swallowed, so without this it is permanently silent.

    A mistyped property name or a revoked scope would otherwise leave the CRM
    quietly going stale with nothing in the channel to say so.
    """
    line = hubspot.summary_line(
        hubspot._result(hubspot.FAILED, reason="the CRM rejected the write")
    )

    assert line.startswith("⚠️")
    assert "the CRM rejected the write" in line


@pytest.mark.parametrize("action", [hubspot.DECLINED, hubspot.UNCHANGED])
def test_declining_and_doing_nothing_are_not_news(action):
    # Declining to create a company for a free-mail buyer is the common and
    # correct outcome, not something to report.
    assert hubspot.summary_line(hubspot._result(action, reason="whatever")) == ""


def test_a_line_still_reads_without_a_url_configured(monkeypatch):
    monkeypatch.setattr(hubspot, "COMPANY_URL_PREFIX", "")
    line = hubspot.summary_line(hubspot._result(hubspot.CREATED, "77", []))

    assert "<" not in line and "HubSpot" in line


def test_summary_line_survives_a_result_that_is_not_one():
    assert hubspot.summary_line(None) == ""
    assert hubspot.summary_line({}) == ""


def test_a_create_does_not_immediately_rewrite_what_it_just_set(api):
    """One API call, not two. The create already wrote the account id and count."""
    hubspot.record("000000000012", domain="newbuyer.example")

    assert len(creates(api)) == 1
    assert patches(api) == []


def test_a_create_still_patches_the_facts_the_create_could_not_carry(api):
    hubspot.record(
        "000000000012",
        domain="newbuyer.example",
        fields={hubspot.IS_CUSTOMER: "true"},
        lists={hubspot.AGREEMENTS: ["agmt-first00000001"]},
    )

    written = patches(api)[0]["payload"]["properties"]
    assert written[hubspot.IS_CUSTOMER] == "true"
    assert written[hubspot.AGREEMENTS] == "agmt-first00000001"
    # ...but not the ones it set a moment ago.
    assert hubspot.PRIMARY_ACCOUNT not in written
    assert hubspot.ALL_ACCOUNTS not in written


# --- Regressions found in review -------------------------------------------


def test_backfilled_history_keeps_the_newest_agreement_in_front(api):
    """② writes the newest agreement, then ① backfills the rest behind it.

    Prepending only the *unseen* entries put every older id in front of the
    newest one, so the list claimed newest-first while being the reverse — and
    the cap would then drop the most recent agreement rather than the oldest.
    """
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: "agmt-newest",
                },
            }
        ]
    }

    hubspot.record(
        "000000000012",
        lists={hubspot.AGREEMENTS: ["agmt-newest", "agmt-middle", "agmt-oldest"]},
    )

    assert patches(api)[0]["payload"]["properties"][hubspot.AGREEMENTS].splitlines() == [
        "agmt-newest",
        "agmt-middle",
        "agmt-oldest",
    ]


def test_the_cap_drops_the_oldest_not_the_newest(api):
    older = "\n".join(f"agmt-{index:04d}" for index in range(40))
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: older,
                },
            }
        ]
    }

    hubspot.record("000000000012", lists={hubspot.AGREEMENTS: ["agmt-brand-new"]})

    entries = patches(api)[0]["payload"]["properties"][hubspot.AGREEMENTS].splitlines()
    assert entries[0] == "agmt-brand-new"
    assert len(entries) == hubspot.MAX_LIST_ENTRIES
    assert "agmt-0039" not in entries  # the oldest went, as intended


def test_a_rejected_create_is_a_failure_not_a_decline(api):
    """The failure this whole result type was added to surface.

    A missing portal property, or a missing `aws_data_source` option, fails
    exactly here — on exactly the first-time buyer the sync exists for.
    """
    api["responses"]["POST /crm/v3/objects/companies"] = None

    result = hubspot.record("000000000012", domain="newbuyer.example")

    assert result["action"] == hubspot.FAILED
    assert hubspot.notable(result) is True
    assert "⚠️" in hubspot.summary_line(result)


def test_declining_for_want_of_a_domain_is_still_a_decline(api):
    result = hubspot.record("000000000012", domain="gmail.com")

    assert result["action"] == hubspot.DECLINED
    assert hubspot.summary_line(result) == ""


def test_a_renewal_does_not_re_announce_the_customer_flag(api):
    """Auto-renew arrives as `Purchase Agreement Created` every month."""
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.IS_CUSTOMER: "true",
                },
            }
        ]
    }

    result = hubspot.record(
        "000000000012",
        fields={hubspot.IS_CUSTOMER: "true", hubspot.LAST_EVENT: "Purchase Agreement Created"},
    )

    assert hubspot.IS_CUSTOMER not in (patches(api)[0]["payload"]["properties"])
    # Only the routine timestamp moved, so the channel hears nothing.
    assert hubspot.notable(result) is False


def test_a_first_purchase_does_announce_the_customer_flag(api):
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                },
            }
        ]
    }

    result = hubspot.record("000000000012", fields={hubspot.IS_CUSTOMER: "true"})

    assert patches(api)[0]["payload"]["properties"][hubspot.IS_CUSTOMER] == "true"
    assert hubspot.notable(result) is True


def test_re_mentioning_a_stored_agreement_changes_nothing(api):
    """② passes one id per event, and an older one must not be reshuffled.

    A customer on more than one product has several live agreements — one real
    buyer holds three. An ending warning or a licence update naming the older of
    them used to move it to the front, write it back, and broadcast an
    "agreement" change when the set had not moved at all.
    """
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: "agmt-newer\nagmt-older",
                },
            }
        ]
    }

    result = hubspot.record("000000000012", lists={hubspot.AGREEMENTS: ["agmt-older"]})

    assert patches(api) == []
    assert hubspot.notable(result) is False


def test_a_genuinely_new_entry_still_sets_the_order(api):
    """The other half: a caller adding something new is telling us the order."""
    api["responses"]["search:primary_aws_account_id"] = {
        "results": [
            {
                "id": "77",
                "properties": {
                    "primary_aws_account_id": "000000000012",
                    "aws_account_ids_all": "000000000012",
                    hubspot.AGREEMENTS: "agmt-newer\nagmt-older",
                },
            }
        ]
    }

    hubspot.record(
        "000000000012",
        lists={hubspot.AGREEMENTS: ["agmt-newest", "agmt-older", "agmt-newer"]},
    )

    assert patches(api)[0]["payload"]["properties"][hubspot.AGREEMENTS].splitlines() == [
        "agmt-newest",
        "agmt-older",
        "agmt-newer",
    ]


# `preferred_domain()` — choosing one domain out of every address a buyer carries.
# Taking the first is how a usable domain got hidden behind a free-mail one, and
# once `_create()` learned to make placeholders that mistake became permanent:
# a placeholder's domain is deliberately never replaced.


def test_a_usable_domain_wins_over_a_free_mail_one_listed_first():
    assert hubspot.preferred_domain(["gmail.com", "acme.example"]) == "acme.example"


def test_the_first_usable_domain_wins_when_several_are_usable():
    assert hubspot.preferred_domain(["acme.example", "other.example"]) == "acme.example"


def test_free_mail_is_still_returned_when_it_is_all_there_is():
    """So `record()` still sees a domain and declines for the documented reason,
    rather than being handed "" and declining for a vaguer one."""
    assert hubspot.preferred_domain(["gmail.com", "aol.com"]) == "gmail.com"


def test_one_of_our_own_domains_wins_outright(monkeypatch):
    """`is_own()` is a stronger rejection than `usable_domain()` and must not be
    escaped by a second address. An account of ours carrying an external tax
    domain is still not a customer; creating it as one puts our own company on
    our own customer list."""
    monkeypatch.setattr(hubspot, "SKIP_DOMAINS", frozenset({"ours.example"}))
    assert hubspot.preferred_domain(["acme.example", "ours.example"]) == "ours.example"
    assert hubspot.preferred_domain(["ours.example", "acme.example"]) == "ours.example"


def test_domains_are_normalised_and_deduplicated():
    assert hubspot.preferred_domain(["  @ACME.example ", "acme.example"]) == "acme.example"


def test_no_domains_at_all():
    assert hubspot.preferred_domain([]) == ""
    assert hubspot.preferred_domain(None) == ""
    assert hubspot.preferred_domain(["", "   "]) == ""

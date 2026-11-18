"""Value formatters and the Block Kit builders.

Small functions, but three of the channel's worst bugs lived in this file: a bare
`0.00` that read as a real tax, `9999-01-01` printed as a date, and an account id
silently turned into a number.
"""

import formatting


class TestMoney:
    def test_renders_the_feed_s_raw_precision_as_currency(self):
        """Feeds ship `1200.000000` and `10.40437200000`."""
        assert formatting.money("1200.000000", "USD") == "$1,200.00"
        assert formatting.money("10.40437200000", "EUR") == "€10.40"

    def test_groups_thousands(self):
        assert formatting.money("1234567.89", "USD") == "$1,234,567.89"

    def test_puts_the_sign_before_the_symbol(self):
        """`$-385.12` is not how money is written."""
        assert formatting.money("-385.120000", "USD") == "-$385.12"

    def test_falls_back_to_the_currency_code_when_there_is_no_symbol(self):
        assert formatting.money("100", "AUD") == "100.00 AUD"

    def test_passes_unparseable_input_through(self):
        assert formatting.money("n/a", "USD") == "n/a USD"

    def test_empty_for_no_amount(self):
        assert formatting.money("", "USD") == ""
        assert formatting.money(None, "USD") == ""

    def test_a_zero_amount_still_renders(self):
        """The trap behind `*Tax item on 0.00*`: this is truthy and looks like a
        real figure, so callers must test the value, not the rendered string.
        `cards._money_if_nonzero()` is the guard."""
        rendered = formatting.money("0.00000000", "USD")
        assert rendered == "$0.00"
        assert bool(rendered) is True


class TestIsZero:
    def test_recognises_the_feed_s_zero_spellings(self):
        assert formatting.is_zero("0.00000000") is True
        assert formatting.is_zero("0") is True
        assert formatting.is_zero(0) is True

    def test_rejects_a_real_amount(self):
        assert formatting.is_zero("0.01") is False

    def test_unparseable_is_not_zero(self):
        """An amount we cannot read is not an amount we can call empty."""
        assert formatting.is_zero("") is False
        assert formatting.is_zero(None) is False
        assert formatting.is_zero("n/a") is False


class TestDay:
    def test_formats_an_iso_timestamp(self):
        assert formatting.day("2026-08-10T11:08:08Z") == "10 Aug 2026"

    def test_does_not_pad_the_day(self):
        assert formatting.day("2026-08-07T10:07:34Z") == "7 Aug 2026"

    def test_year_9999_means_perpetual(self):
        """AWS's sentinel for an agreement with no end. Printed as a date it reads
        as a real, absurd expiry."""
        assert formatting.day("9999-01-01T00:00:00Z") == "no end date"

    def test_keeps_the_date_part_of_something_unparseable(self):
        assert formatting.day("2026-08-10 weird") == "2026-08-10"

    def test_empty_for_no_value(self):
        assert formatting.day("") == ""
        assert formatting.day(None) == ""


class TestMinute:
    def test_formats_an_event_timestamp(self):
        assert formatting.minute("2026-08-16T15:37:52Z") == "16 Aug 2026 15:37 UTC"

    def test_passes_unparseable_input_through(self):
        assert formatting.minute("not a time") == "not a time"

    def test_empty_for_no_value(self):
        assert formatting.minute("") == ""


class TestHumanize:
    def test_splits_camel_case(self):
        assert formatting.humanize("FreeTrialPricingTerm") == "Free trial pricing"

    def test_splits_screaming_snake_case(self):
        assert formatting.humanize("LISTING_FEE") == "Listing fee"

    def test_drops_the_word_term(self):
        """Every value in these columns ends in `Term`; repeating it adds nothing."""
        assert "term" not in formatting.humanize("SupportTerm").lower()

    def test_returns_the_original_when_nothing_survives(self):
        assert formatting.humanize("Term") == "Term"

    def test_empty_for_no_value(self):
        assert formatting.humanize("") == ""


class TestFeedLabels:
    def test_names_a_known_feed(self):
        assert formatting.feed_label("BillingEventFeed_V1") == "Billing events"
        assert formatting.feed_emoji("BillingEventFeed_V1") == "💰"

    def test_an_unknown_feed_falls_back_to_its_raw_type(self):
        """New feeds appear without warning; a blank header is worse than an ugly one."""
        assert formatting.feed_label("SomeNewFeed_V2") == "SomeNewFeed_V2"
        assert formatting.feed_emoji("SomeNewFeed_V2") == "📄"


class TestBlockBuilders:
    def test_a_header_is_truncated_to_slack_s_limit(self):
        block = formatting.header("X" * 400)
        assert len(block["text"]["text"]) == 150
        assert block["text"]["type"] == "plain_text"

    def test_a_section_is_truncated_to_slack_s_limit(self):
        block = formatting.section("X" * 5000)
        assert len(block["text"]["text"]) == 3000
        assert block["text"]["type"] == "mrkdwn"

    def test_a_context_block_carries_its_text_in_elements(self):
        block = formatting.context("a note")
        assert block["elements"][0]["text"] == "a note"
        assert block["elements"][0]["type"] == "mrkdwn"

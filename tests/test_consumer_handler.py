"""The data feeds consumer: what it posts, what it stays silent about, and the
order in which it commits.

The ordering tests are the important ones. Every other feed saves its watermark
only after Slack accepts the message, so a failed post retries tomorrow.
AddressFeed deliberately inverts that, because its posts thread under cards that
are already in the channel and a replay would duplicate the ones that worked.
"""

import pytest

import cards
import consumer_handler as handler
import feeds


@pytest.fixture
def rig(monkeypatch):
    """Stubs Slack, the watermark table and S3; records everything."""
    calls = {"posts": [], "saves": [], "mark": (None, None), "csv": {}}

    def post(fallback, blocks, thread_ts=None):
        calls["posts"].append({"fallback": fallback, "blocks": blocks,
                               "thread_ts": thread_ts, "broadcast": bool(thread_ts)})
        return f"ts-{len(calls['posts'])}"

    monkeypatch.setattr(handler, "post", post)
    monkeypatch.setattr(handler.watermark, "get", lambda feed: calls["mark"])
    monkeypatch.setattr(handler.watermark, "save",
                        lambda feed, newest, count: calls["saves"].append(
                            (feed, newest, count)))
    monkeypatch.setattr(handler.feeds, "read_csv", lambda key: calls["csv"].get(key))
    monkeypatch.setattr(handler.feeds, "extract_s3_key", lambda path: path)
    return calls


def sns(feed, files=("data.csv",), status="COMPLETED", errors=None):
    message = {"feedType": feed, "executionStatus": status,
               "processedFiles": list(files), "executionId": "exec-1"}
    if errors:
        message["errors"] = errors
    return message


def row(insert_date, **extra):
    return dict({"insert_date": insert_date}, **extra)


class TestSelectNewRows:
    def test_first_sighting_announces_nothing(self):
        """A delivered file is a cumulative month snapshot, so on day one every
        row in it is pre-existing state. This is why a fresh deploy is quiet for
        ~24 h — and why the watermark table must never expire an item."""
        rows = [row("2026-09-01T00:00:00Z"), row("2026-09-02T00:00:00Z")]
        assert handler.select_new_rows(rows, None, None) == []

    def test_keeps_only_rows_past_the_mark(self):
        rows = [row("2026-09-01T00:00:00Z"), row("2026-09-03T00:00:00Z")]
        new = handler.select_new_rows(rows, "2026-09-02T00:00:00Z", 2)
        assert [r["insert_date"] for r in new] == ["2026-09-03T00:00:00Z"]

    def test_a_row_exactly_on_the_mark_is_not_new(self):
        """`>` not `>=` — the mark is the newest row already announced."""
        rows = [row("2026-09-02T00:00:00Z")]
        assert handler.select_new_rows(rows, "2026-09-02T00:00:00Z", 1) == []

    def test_falls_back_to_a_row_count_for_a_feed_without_insert_date(self):
        rows = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        assert handler.select_new_rows(rows, None, 2) == [{"id": "c"}]

    def test_no_rows_at_all(self):
        assert handler.select_new_rows([], "2026-09-01T00:00:00Z", 1) == []


class TestCollapse:
    def test_groups_identical_cards_preserving_order(self):
        """Tax and term rows repeat verbatim; ten copies of one card is not news
        ten times over."""
        assert handler.collapse(["a", "b", "a", "a"]) == [("a", 3), ("b", 1)]


class TestSilence:
    def test_a_skipped_delivery_says_nothing(self, rig):
        handler.process_delivery(sns("TaxItemFeed_V1", status="SKIPPED"))
        assert rig["posts"] == []
        assert rig["saves"] == []

    def test_a_completed_delivery_with_no_files_says_nothing(self, rig):
        """`DailyUsageFeed_V1` has no S3 prefix and notifies with `Files: 0` daily."""
        handler.process_delivery(sns("DailyUsageFeed_V1", files=()))
        assert rig["posts"] == []

    def test_nothing_new_still_advances_the_watermark(self, rig):
        rig["mark"] = ("2026-09-05T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [row("2026-09-05T00:00:00Z")]
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert rig["posts"] == []
        assert rig["saves"] == [("TaxItemFeed_V1", "2026-09-05T00:00:00Z", 1)]

    def test_a_lookup_only_feed_advances_the_watermark_and_posts_nothing(self, rig):
        """Re-enabling the feed later must not replay its history."""
        rig["mark"] = ("2026-01-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [row("2026-09-08T00:00:00Z")]
        handler.process_delivery(sns("AccountFeed_V1"))
        assert rig["posts"] == []
        assert rig["saves"] == [("AccountFeed_V1", "2026-09-08T00:00:00Z", 1)]

    def test_row_filters_can_silence_a_delivery_entirely(self, rig):
        """14 of 21 rows in one August delivery carried no tax figure at all."""
        rig["mark"] = ("2026-09-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [
            row("2026-09-08T00:00:00Z", tax_amount="0.00000",
                taxable_amount="0.00000", legal_amount="0.00000"),
        ]
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert rig["posts"] == []
        assert rig["saves"], "the watermark must still advance"


class TestFailure:
    def test_a_failed_delivery_pages_the_channel(self, rig):
        handler.process_delivery(sns("TaxItemFeed_V1", status="FAILED",
                                     errors=["quota exceeded"]))
        text = str(rig["posts"][0]["blocks"])
        assert handler.SLACK_ALERT_MENTION in text
        assert "quota exceeded" in text

    def test_a_failure_does_not_move_the_watermark(self, rig):
        handler.process_delivery(sns("TaxItemFeed_V1", status="FAILED"))
        assert rig["saves"] == []

    def test_a_failure_with_no_error_detail_still_reads(self, rig):
        handler.process_delivery(sns("TaxItemFeed_V1", status="FAILED"))
        assert "no error detail" in str(rig["posts"][0]["blocks"])

    def test_an_unreadable_file_leaves_the_watermark_alone(self, rig):
        """Announcing nothing and marking it announced would lose the month."""
        rig["csv"]["data.csv"] = None
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert rig["saves"] == []
        assert "too large" in str(rig["posts"][0]["blocks"])


class TestCommitOrder:
    def test_a_failed_post_leaves_the_watermark_for_tomorrow(self, rig, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("Slack rejected the message")

        monkeypatch.setattr(handler, "post", explode)
        rig["mark"] = ("2026-09-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [
            row("2026-09-08T00:00:00Z", tax_amount="17.28000",
                taxable_amount="72.00000", legal_amount="17.28000", tax_item_id="t1"),
        ]
        with pytest.raises(RuntimeError):
            handler.process_delivery(sns("TaxItemFeed_V1"))
        assert rig["saves"] == [], "rows would be lost"

    def test_a_successful_post_advances_the_watermark(self, rig):
        rig["mark"] = ("2026-09-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [
            row("2026-09-08T00:00:00Z", tax_amount="17.28000",
                taxable_amount="72.00000", legal_amount="17.28000", tax_item_id="t1"),
        ]
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert len(rig["posts"]) == 1
        assert rig["saves"] == [("TaxItemFeed_V1", "2026-09-08T00:00:00Z", 1)]

    def test_one_record_is_not_pluralised(self, rig):
        rig["mark"] = ("2026-09-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [
            row("2026-09-08T00:00:00Z", tax_amount="17.28000",
                taxable_amount="72.00000", legal_amount="17.28000", tax_item_id="t1"),
        ]
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert "1 new record" in rig["posts"][0]["fallback"]


class TestIdentifications:
    """AddressFeed's own path — one message per customer, each under a different
    parent card."""

    def address(self, fake_feeds, address_id="addr-unnamed-bbb="):
        """The newest fixture version of one address.

        Taken from the fixtures rather than invented, because `ROW_FILTERS` decides
        whether a row is a *first* identification by comparing it against every
        version of every address the account has held. A hand-built row is not in
        that history, so it is silently never the first.
        """
        rows = [r for r in fake_feeds["AddressFeed_V1"] if r["address_id"] == address_id]
        return max(rows, key=lambda r: r["insert_date"])

    def test_threads_under_the_remembered_card(self, rig, fake_feeds, monkeypatch):
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "ts-parent")
        posted = handler.post_identifications([self.address(fake_feeds)], sns(feeds.ADDRESS_FEED))
        assert posted == 1
        assert rig["posts"][0]["thread_ts"] == "ts-parent"
        assert "Customer identified" in str(rig["posts"][0]["blocks"])

    def test_is_also_sent_to_the_channel(self, rig, fake_feeds, monkeypatch):
        """Threaded *and* broadcast. The card it answers is a day old, so a reply
        visible only inside that thread reaches nobody; Slack keeps the link to
        the parent either way."""
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "ts-parent")
        handler.post_identifications([self.address(fake_feeds)], sns(feeds.ADDRESS_FEED))
        assert rig["posts"][0]["broadcast"] is True

    def test_an_unthreaded_delivery_is_not_broadcast(self, rig, fake_feeds):
        """`reply_broadcast` means nothing without a `thread_ts`, so it stays out
        of the payload entirely for a top-level card."""
        rig["mark"] = ("2026-01-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [row("2026-08-01T00:00:00Z", tax_amount="17.28000",
                                      tax_currency="USD", tax_item_id="tax-1")]
        handler.process_delivery(sns("TaxItemFeed_V1"))
        assert rig["posts"][0]["broadcast"] is False

    def test_says_nothing_when_there_is_no_card_to_answer(self, rig, fake_feeds,
                                                          monkeypatch):
        """An identification answers a card the reader has already seen. With no
        card there is no question, and an address on its own is the noise this
        feed was silenced for."""
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "")
        assert handler.post_identifications([self.address(fake_feeds)], sns(feeds.ADDRESS_FEED)) == 0
        assert rig["posts"] == []

    def test_a_failed_crm_write_is_not_silenced_by_the_missing_card(
        self, rig, fake_feeds, monkeypatch
    ):
        """The silence is for the identification, never for a failure.

        `hubspot.notable()` promises every failure reaches the channel precisely
        because they are all swallowed, and the buyers with no card are the
        first-time ones this sync exists for. Inheriting the silence here is how
        a bad token or a property missing from the portal would stay invisible.
        """
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "")
        monkeypatch.setattr(
            handler.hubspot, "record",
            lambda *a, **k: {"action": handler.hubspot.FAILED, "reason": "property missing"},
        )
        assert handler.post_identifications([self.address(fake_feeds)], sns(feeds.ADDRESS_FEED)) == 1
        assert len(rig["posts"]) == 1
        assert "property missing" in str(rig["posts"][0]["blocks"])
        assert rig["posts"][0]["broadcast"] is False

    def test_a_declined_crm_write_stays_silent_without_a_card(
        self, rig, fake_feeds, monkeypatch
    ):
        """Declining to create a company for a free-mail buyer is the common and
        correct outcome, not news — it must not start posting messages of its own."""
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "")
        monkeypatch.setattr(
            handler.hubspot, "record",
            lambda *a, **k: {"action": handler.hubspot.DECLINED, "reason": "free mail"},
        )
        assert handler.post_identifications([self.address(fake_feeds)], sns(feeds.ADDRESS_FEED)) == 0
        assert rig["posts"] == []

    def test_an_address_no_account_points_at_is_skipped(self, rig, fake_feeds,
                                                        monkeypatch):
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "ts-parent")
        orphan = self.address(fake_feeds, "addr-orphan-fff=")
        assert handler.post_identifications([orphan], sns(feeds.ADDRESS_FEED)) == 0
        assert rig["posts"] == []

    def test_one_bad_row_does_not_stop_the_others(self, rig, fake_feeds, monkeypatch):
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, account: "ts-parent")

        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Slack hiccup")
            return "ts-2"

        monkeypatch.setattr(handler, "post", flaky)
        rows = [self.address(fake_feeds), self.address(fake_feeds, "addr-revised-ggg=")]
        assert handler.post_identifications(rows, sns(feeds.ADDRESS_FEED)) == 1

    def test_the_watermark_is_saved_before_anything_is_posted(self, rig, fake_feeds,
                                                             monkeypatch):
        """Inverted deliberately: these posts thread under cards already in the
        channel, so replaying the delivery would duplicate the ones that worked."""
        order = []
        monkeypatch.setattr(handler.watermark, "save",
                            lambda *a: order.append("save"))
        monkeypatch.setattr(handler, "post_identifications",
                            lambda rows, message: order.append("post") or 1)
        monkeypatch.setattr(handler.event_cards, "thread_for", lambda kind, a: "ts-parent")
        # Before the fixture row's own insert_date, so it counts as new.
        rig["mark"] = ("2026-02-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [self.address(fake_feeds)]
        handler.process_delivery(sns(feeds.ADDRESS_FEED))
        assert order == ["save", "post"]

    def test_a_failure_after_the_watermark_does_not_escape(self, rig, fake_feeds,
                                                           monkeypatch):
        """A raise here would block nothing — the mark is already stored — but it
        would surface as a handler error and hide the real log line."""
        def explode(rows, message):
            raise RuntimeError("event card table gone")

        monkeypatch.setattr(handler, "post_identifications", explode)
        # Before the fixture row's own insert_date, so it counts as new.
        rig["mark"] = ("2026-02-01T00:00:00Z", 1)
        rig["csv"]["data.csv"] = [self.address(fake_feeds)]
        handler.process_delivery(sns(feeds.ADDRESS_FEED))
        assert rig["saves"], "the watermark was saved first"


class TestBlockKitLimits:
    def test_a_large_delivery_stays_inside_slack_s_block_limit(self, rig, fake_feeds):
        rows = [row(f"2026-09-08T00:00:{index:02d}Z", tax_amount="1.00000",
                    taxable_amount="10.00000", legal_amount="1.00000",
                    tax_item_id=f"t{index}", currency="USD")
                for index in range(60)]
        blocks = handler.build_blocks("TaxItemFeed_V1", rows, sns("TaxItemFeed_V1"))
        assert len(blocks) <= 50
        assert len(blocks) <= handler.MAX_CARDS + 3

    def test_it_admits_what_it_did_not_show(self, rig, fake_feeds):
        """Silently truncating reads as "that was everything"."""
        rows = [row(f"2026-09-08T00:00:{index:02d}Z", tax_amount=f"{index + 1}.00000",
                    taxable_amount="10.00000", legal_amount="1.00000",
                    tax_item_id=f"t{index}", currency="USD")
                for index in range(30)]
        blocks = handler.build_blocks("TaxItemFeed_V1", rows, sns("TaxItemFeed_V1"))
        assert "not shown" in str(blocks)

    def test_a_failing_aggregator_falls_back_to_row_cards(self, rig, fake_feeds,
                                                          monkeypatch):
        """A summary is a nicety; the records are the notification."""
        def explode(rows):
            raise ValueError("cannot group")

        monkeypatch.setitem(cards.AGGREGATORS, "TaxItemFeed_V1", explode)
        rows = [row("2026-09-08T00:00:00Z", tax_amount="1.00000",
                    taxable_amount="10.00000", legal_amount="1.00000",
                    tax_item_id="t1", currency="USD")]
        blocks = handler.build_blocks("TaxItemFeed_V1", rows, sns("TaxItemFeed_V1"))
        assert len(blocks) >= 2


class TestHandlerEnvelope:
    def test_one_bad_record_does_not_stop_the_batch(self, rig, fake_feeds):
        import json

        event = {"Records": [
            {"Sns": {"Message": "not json"}},
            {"Sns": {"Message": json.dumps(sns("TaxItemFeed_V1", status="SKIPPED"))}},
        ]}
        assert handler.handler(event, None)["statusCode"] == 200

    def test_names_are_re_resolved_every_invocation(self, rig, monkeypatch):
        """A warm container must never serve yesterday's names."""
        resets = []
        monkeypatch.setattr(handler.lookups, "reset", lambda: resets.append(1))
        handler.handler({"Records": []}, None)
        assert resets == [1]


class TestOutgoingSalesInvoices:
    """The invoice we raise to AWS when a payout lands, threaded under its card.

    It runs last and every failure is swallowed, for the same reason the VAT
    attachments do: this executes *after* the watermark is saved, so an escaping
    exception would replay a delivery whose message Slack already accepted and
    re-post the invoices that succeeded.
    """

    @pytest.fixture
    def invoiced(self, monkeypatch, rig):
        uploads = []
        monkeypatch.setattr(
            handler,
            "upload",
            lambda payload, filename, title, thread_ts=None: uploads.append(
                {"filename": filename, "thread_ts": thread_ts, "bytes": len(payload)}
            ),
        )
        rig["uploads"] = uploads
        return rig

    def payout(self, suffix="a0b1", **payout):
        # Every row carries its own `billing_event_id`: it is the feed's business
        # key, and lines sharing one would collapse into a single line.
        base = {
            "transaction_type": "DISBURSEMENT", "billing_event_id": f"{suffix}0000000000",
            "amount": "-1155.360000", "currency": "USD", "broker_id": "AWS_EUROPE",
            "action_date": "2026-09-24T02:14:00Z",
            "disbursement_reference_number": "DAS0000000000000",
            "bank_trace_id": "6000000T0000",
        }
        return [
            dict(base, **payout),
            {"transaction_type": "SELLER_REV_SHARE", "billing_event_id": f"{suffix}0000000001", "charge_side": "SELLING",
             "disbursement_billing_event_id": f"{suffix}0000000000", "amount": "-1200.000000",
             "currency": "USD", "broker_id": "AWS_EUROPE", "agreement_id": "agmt-0000000001",
             "invoice_id": "EUMPINXX26-0001"},
            {"transaction_type": "AWS_REV_SHARE", "billing_event_id": f"{suffix}0000000002", "charge_side": "BUYING",
             "disbursement_billing_event_id": f"{suffix}0000000000", "amount": "36.000000",
             "currency": "USD", "broker_id": "AWS_EUROPE", "invoice_id": "EUINEE26-00000"},
            {"transaction_type": "AWS_TAX_SHARE", "billing_event_id": f"{suffix}0000000003", "charge_side": "BUYING",
             "disbursement_billing_event_id": f"{suffix}0000000000", "amount": "8.640000",
             "currency": "USD", "broker_id": "AWS_EUROPE", "invoice_id": "EUINEE26-00000"},
        ]

    def test_a_payout_gets_an_invoice_threaded_under_its_card(self, invoiced):
        handler.post_sales_invoices(self.payout(), "ts-parent")
        posted = [p for p in invoiced["posts"] if "Invoice to AWS" in p["fallback"]]
        assert len(posted) == 1
        assert posted[0]["thread_ts"] == "ts-parent"
        assert posted[0]["broadcast"], "a reply nobody opens is not a notification"
        assert invoiced["uploads"][0]["filename"] == "AWS-20260924-a0b1.pdf"
        assert invoiced["uploads"][0]["bytes"] > 0

    def test_the_message_reconciles_the_gross_to_the_bank(self, invoiced):
        """The gap between what is invoiced and what arrived is the whole reason
        the document exists, and the first thing a reader queries."""
        handler.post_sales_invoices(self.payout(), "ts-parent")
        text = invoiced["posts"][0]["blocks"][0]["text"]["text"]
        assert "$1,200.00" in text and "$1,155.36" in text and "$36.00" in text
        assert "EUINEE26-00000" in text

    def test_one_failed_invoice_does_not_cost_the_others(self, invoiced, monkeypatch):
        calls = {"n": 0}

        def flaky(payload, filename, title, thread_ts=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Slack said no")
            invoiced["uploads"].append({"filename": filename})

        monkeypatch.setattr(handler, "upload", flaky)
        rows = self.payout("a0b1") + self.payout("b2c3", action_date="2026-09-25T02:00:00Z")
        handler.post_sales_invoices(rows, "ts-parent")
        assert [u["filename"] for u in invoiced["uploads"]] == ["AWS-20260925-b2c3.pdf"]

    def test_a_delivery_with_no_payout_raises_nothing(self, invoiced):
        handler.post_sales_invoices([{"transaction_type": "SELLER_REV_SHARE"}], "ts-parent")
        assert invoiced["uploads"] == []
        assert invoiced["posts"] == []

"""The month-end accounting pack.

Every test here encodes a mistake that was made building this schedule by hand,
not a happy path:

* revenue counted three times, because a sale appears once per stage of the cash
  cycle and only one of those rows is `balance_impacting`;
* the end of a month silently missing, because a partition is keyed by *insert*
  date and the feed lags its own business event by 15–32 h;
* VAT reclaimed in the billing currency, which is a different number from the
  one on the document and on the return;
* a commercial invoice booked as a VAT invoice, because AWS bills one listing fee
  as two documents and the feed carries the wrong one.

All fixture data is invented, in the shapes the real feeds use.
"""

import datetime
import io
import zipfile

import formatting
import month_end
import pytest
import sales_invoice


# --- fixture data ----------------------------------------------------------
#
# One August month: two sales, one refunded sale, and the three fee documents
# those produced (one Estonian, one US, and the US one's commercial twin).


def sale_row(invoice, day, amount, currency="USD", balance="1", kind="SELLER_REV_SHARE"):
    return {
        "billing_event_id": f"be-{invoice}-{kind}-{balance}-{day}",
        "transaction_type": kind,
        "charge_side": "SELLING",
        "balance_impacting": balance,
        "invoice_id": invoice,
        "invoice_date": f"2026-08-{day}T10:00:00Z",
        "insert_date": f"2026-08-{day}T22:00:00Z",
        "amount": f"{amount:.6f}",
        "currency": currency,
        "agreement_id": "agmt-000000000000001",
        "offer_id": "offer-00000000000001",
    }


def buyer_vat_row(invoice, day, amount):
    row = sale_row(invoice, day, amount, balance="0", kind="AWS_TAX_SHARE")
    row["billing_event_id"] = f"be-{invoice}-buyervat"
    row["action"] = "INVOICED"
    return row


def summary(invoice, day, total, before_tax, vat, entity, filing=None):
    """One `ListInvoiceSummaries` entry.

    `IssuedDate` is a real `datetime` because that is what botocore returns —
    every other timestamp in this repository arrives as an ISO string from a feed
    CSV or an EventBridge payload, and a fixture that wrote one here as a string
    passed while the live call raised `TypeError` on the first run.
    """
    document = {
        "InvoiceId": invoice,
        "IssuedDate": datetime.datetime(
            2026, 8, int(day), 20, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
        ),
        "ReceiverRole": "SELLER",
        "Entity": {"InvoicingEntity": entity},
        "BaseCurrencyAmount": {
            "CurrencyCode": "USD",
            "TotalAmount": total,
            "TotalAmountBeforeTax": before_tax,
            "AmountBreakdown": {"Taxes": {"TotalAmount": vat}},
        },
    }
    if filing:
        document["TaxCurrencyAmount"] = {
            "CurrencyCode": "EUR",
            "TotalAmount": filing[0],
            "AmountBreakdown": {"Taxes": {"TotalAmount": filing[1]}},
        }
    return document


EU = "Amazon Web Services EMEA SARL"
US = "Amazon Web Services, Inc."


@pytest.fixture
def august_summaries():
    return [
        summary("EUINEE26-10001", "09", "14.88", "12.00", "2.88", EU, filing=("12.81", "2.48")),
        summary("IINEE26-10002", "13", "72.00", "72.00", "0.00", US, filing=("62.11", "0.00")),
        # The same charge as IINEE26-10002, as a commercial document.
        summary("2800000001", "13", "72.00", "72.00", "0.00", US),
    ]


# --- the month boundary ----------------------------------------------------


class TestTargetMonth:
    def test_the_fifth_reports_on_the_month_before(self):
        assert month_end.previous_month(datetime.date(2026, 9, 5)) == (2026, 8)

    def test_january_reaches_back_into_the_previous_year(self):
        assert month_end.previous_month(datetime.date(2026, 1, 5)) == (2025, 12)

    def test_the_following_partition_is_read_as_well(self):
        """A row inserted on the 1st belongs to the month that has just closed.

        Partitions are keyed by insert date and the feed lags 15–32 h, so an
        invoice issued on the 31st is filed under the next month. Reading one
        partition drops the end of every month.
        """
        keys = month_end._partitions("BillingEventFeed_V1", 2026, 12)
        assert keys == [
            "BillingEventFeed_V1/year=2026/month=12/data.csv",
            "BillingEventFeed_V1/year=2027/month=01/data.csv",
        ]


class TestBillingRows:
    def _read(self, monkeypatch, partitions):
        monkeypatch.setattr(month_end.feeds, "read_csv", lambda key: partitions.get(key, []))
        return month_end.billing_rows(2026, 8)

    def test_a_late_inserted_row_is_kept(self, monkeypatch):
        late = sale_row("EUMPIN-1", "31", 400.0)
        late["insert_date"] = "2026-09-01T02:00:00Z"
        rows = self._read(
            monkeypatch,
            {"BillingEventFeed_V1/year=2026/month=09/data.csv": [late]},
        )
        assert [row["invoice_id"] for row in rows] == ["EUMPIN-1"]

    def test_a_row_belonging_to_another_month_is_dropped(self, monkeypatch):
        september = sale_row("EUMPIN-2", "02", 400.0)
        september["invoice_date"] = "2026-09-02T10:00:00Z"
        rows = self._read(
            monkeypatch,
            {"BillingEventFeed_V1/year=2026/month=09/data.csv": [september]},
        )
        assert rows == []

    def test_a_missing_partition_is_not_fatal(self, monkeypatch):
        def explode(key):
            raise RuntimeError("NoSuchKey")

        monkeypatch.setattr(month_end.feeds, "read_csv", explode)
        assert month_end.billing_rows(2026, 8) == []


# --- sales -----------------------------------------------------------------


class TestSales:
    def test_a_sale_is_counted_once_not_once_per_stage(self):
        """INVOICED, COLLECTED and DISBURSED restate the same money.

        Only the INVOICED row carries `balance_impacting=1`. Summing the others
        as well trebles the month's revenue.
        """
        rows = [
            sale_row("EUMPIN-1", "09", 1200.0, balance="1"),
            sale_row("EUMPIN-1", "10", 1200.0, balance="0"),
            sale_row("EUMPIN-1", "10", -1200.0, balance="0"),
        ]
        entries = month_end.sales(rows)
        assert len(entries) == 1
        assert entries[0]["amount"] == pytest.approx(1200.00)

    def test_a_refund_reduces_the_month(self):
        rows = [
            sale_row("EUMPIN-1", "09", 400.0),
            sale_row("EUMPIN-1", "20", 400.0, kind="SELLER_REV_SHARE_REFUND"),
        ]
        assert month_end.sales(rows)[0]["amount"] == pytest.approx(0.0)

    def test_buyer_vat_is_reported_but_never_becomes_revenue(self):
        """AWS charges it in its own name under Article 9a — not our income."""
        rows = [sale_row("EUMPIN-1", "09", 1200.0), buyer_vat_row("EUMPIN-1", "09", 300.0)]
        entry = month_end.sales(rows)[0]
        assert entry["amount"] == pytest.approx(1200.00)
        assert entry["buyer_vat"] == pytest.approx(300.00)

    def test_an_invoice_with_no_id_is_dropped(self):
        assert month_end.sales([sale_row("", "09", 400.0)]) == []

    def test_buyer_vat_is_not_added_again_at_each_stage(self):
        """`balance_impacting` cannot guard this sum: a buyer-VAT row is always 0,
        because the money never touches our balance.

        AWS emits only the INVOICED one today, but it restates the *buying* side
        of the same tax three times. Nothing documents that asymmetry as a
        guarantee, and if it closed, the VAT reported as charged to the buyer
        would silently treble.
        """
        rows = [sale_row("EUMPIN-1", "09", 1200.0)]
        for stage in ("INVOICED", "COLLECTED", "DISBURSED"):
            row = buyer_vat_row("EUMPIN-1", "09", 300.0)
            row["action"] = stage
            row["billing_event_id"] = f"be-vat-{stage}"
            rows.append(row)
        assert month_end.sales(rows)[0]["buyer_vat"] == pytest.approx(300.00)

    def test_a_reversal_still_reduces_the_buyer_vat(self):
        """FORGIVEN is a real movement, not a restatement — it must not be filtered."""
        reversal = buyer_vat_row("EUMPIN-1", "20", -300.0)
        reversal["action"] = "FORGIVEN"
        reversal["billing_event_id"] = "be-vat-forgiven"
        rows = [sale_row("EUMPIN-1", "09", 1200.0), buyer_vat_row("EUMPIN-1", "09", 300.0), reversal]
        assert month_end.sales(rows)[0]["buyer_vat"] == pytest.approx(0.0)


# --- fees ------------------------------------------------------------------


class TestFeeDocuments:
    def test_the_commercial_twin_becomes_a_cross_reference(self, august_summaries):
        """`2800000001` states on its face that it is not a VAT invoice.

        The feed carries that id, so booking from the feed would put a non-VAT
        document into a VAT return.
        """
        entries = month_end.fees(august_summaries)
        assert [entry["invoice"] for entry in entries] == ["EUINEE26-10001", "IINEE26-10002"]
        assert entries[1]["commercial"] == "2800000001"

    def test_a_commercial_invoice_with_no_twin_is_still_listed(self):
        """Losing a real charge is worse than listing an odd document."""
        orphan = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        assert [entry["invoice"] for entry in month_end.fees([orphan])] == ["2800000009"]

    def test_two_fees_of_the_same_amount_pair_one_twin_each(self):
        """Same day, same total, twice over — neither may claim both twins."""
        documents = [
            summary("IINEE26-1", "13", "72.00", "72.00", "0.00", US),
            summary("IINEE26-2", "13", "72.00", "72.00", "0.00", US),
            summary("2800000001", "13", "72.00", "72.00", "0.00", US),
            summary("2800000002", "13", "72.00", "72.00", "0.00", US),
        ]
        twins = sorted(entry["commercial"] for entry in month_end.fees(documents))
        assert twins == ["2800000001", "2800000002"]

    def test_the_filing_figures_are_kept_beside_the_billing_ones(self, august_summaries):
        """USD 2.88 is what AWS billed; EUR 2.48 is what goes on the return."""
        estonian = month_end.fees(august_summaries)[0]
        assert estonian["vat"] == "2.88"
        assert estonian["currency"] == "USD"
        assert estonian["filing_vat"] == "2.48"
        assert estonian["filing_currency"] == "EUR"

    def test_the_entity_decides_the_treatment_not_the_invoice_id(self, august_summaries):
        entries = month_end.fees(august_summaries)
        assert entries[0]["eu_vat"] is True
        assert entries[1]["eu_vat"] is False

    def test_the_issue_date_is_read_in_utc_not_the_local_timezone(self):
        """botocore returns `IssuedDate` in `tzlocal()` — the timezone of whoever
        runs the code. In Lambda that is UTC; on a European laptop it is UTC+2.

        The month filter compares against a window of naive UTC dates, so an
        invoice stamped 23:16 UTC on the last of a month would render as the 1st
        of the next one, fall out of this pack, and miss the next month's window
        as well. The closest real stamp clears that boundary by 44 minutes.
        """
        late = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        late["IssuedDate"] = datetime.datetime(
            2026, 8, 31, 23, 16, tzinfo=datetime.timezone.utc
        ).astimezone(datetime.timezone(datetime.timedelta(hours=2)))
        assert month_end.issued_date(late) == "2026-08-31"
        assert month_end.fees([late])[0]["date"][:7] == "2026-08"

    def test_a_naive_issue_date_is_left_alone(self):
        """Nothing to convert, and guessing a timezone would be worse."""
        naive = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        naive["IssuedDate"] = datetime.datetime(2026, 8, 21, 20, 0)
        assert month_end.issued_date(naive) == "2026-08-21"

    def test_a_string_issue_date_is_accepted_too(self):
        """Belt and braces: botocore returns a datetime, a replayed fixture may not."""
        as_string = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        as_string["IssuedDate"] = "2026-08-21T20:00:00+02:00"
        assert month_end.fees([as_string])[0]["date"] == "2026-08-21"

    def test_a_missing_filing_amount_falls_back_to_the_billing_one(self):
        no_filing = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        entry = month_end.fees([no_filing])[0]
        assert entry["filing_currency"] == "USD"
        assert entry["filing_total"] == "36.00"

    def test_a_filing_currency_with_no_amount_never_relabels_the_billing_figure(self):
        """AWS returns exactly this for a zero-VAT invoice: `TaxCurrencyAmount`
        naming EUR with no total. Keeping that currency beside the USD amount
        puts `EUR 36.00` in an accountant's schedule for a USD 36.00 charge — the
        one error in this file that cannot be caught by eye."""
        partial = summary("2800000009", "21", "36.00", "36.00", "0.00", US)
        partial["TaxCurrencyAmount"] = {
            "CurrencyCode": "EUR",
            "AmountBreakdown": {"Taxes": {"TotalAmount": "0.00"}},
        }
        entry = month_end.fees([partial])[0]
        assert (entry["filing_currency"], entry["filing_total"]) == ("USD", "36.00")


class TestFeeContext:
    """Attaching the buyer to a charge the invoicing API knows nothing about."""

    def fee_row(self, invoice, agreement, account, kind="AWS_REV_SHARE", side="BUYING", balance="1"):
        return {
            "billing_event_id": f"be-{invoice}-{kind}",
            "transaction_type": kind,
            "charge_side": side,
            "balance_impacting": balance,
            "invoice_id": invoice,
            "invoice_date": "2026-08-13T10:00:00Z",
            "agreement_id": agreement,
            "end_user_account_id": account,
        }

    def test_the_buyer_reaches_a_us_fee_through_its_commercial_twin(self, august_summaries):
        """The feed records an AWS Inc. fee under the numeric id only.

        A lookup by the VAT invoice id alone therefore misses every US fee, which
        in a normal month is most of them.
        """
        context = month_end.fee_context(
            [self.fee_row("2800000001", "agmt-00000000000000001", "hashedaccount01")]
        )
        entry = next(e for e in month_end.fees(august_summaries, context) if e["invoice"] == "IINEE26-10002")
        assert entry["agreement"] == "agmt-00000000000000001"
        assert entry["account"] == "hashedaccount01"

    def test_an_estonian_fee_is_found_under_its_own_id(self, august_summaries):
        context = month_end.fee_context(
            [self.fee_row("EUINEE26-10001", "agmt-00000000000000002", "hashedaccount02")]
        )
        entry = month_end.fees(august_summaries, context)[0]
        assert entry["agreement"] == "agmt-00000000000000002"

    def test_a_sale_is_not_mistaken_for_a_fee(self):
        """`SELLING` rows are the revenue side and carry the customer's own
        invoice id; indexing them would attach the wrong document."""
        context = month_end.fee_context(
            [self.fee_row("EUMPIN-1", "agmt-1", "acc", kind="AWS_TAX_SHARE", side="SELLING")]
        )
        assert context == {}

    def test_the_context_is_optional(self, august_summaries):
        """A fee schedule with no names still has the amounts, which are the point."""
        assert month_end.fees(august_summaries)[0]["agreement"] == ""


class TestCustomerOf:
    def test_a_real_company_name_is_used(self, monkeypatch):
        monkeypatch.setattr(month_end.lookups, "company_name", lambda account: "Northwind Traders")
        assert month_end.customer_of({"account": "hashed", "agreement": "agmt-1"}) == (
            "Northwind Traders"
        )

    def test_an_unnamed_buyer_shows_the_agreement_not_an_account_id(self, monkeypatch):
        """`lookups.customer()` falls back to the bare account id so a headline is
        never empty. In a customer column that reads as a company name, and ~47%
        of buyers have no `company_name` at all."""
        monkeypatch.setattr(month_end.lookups, "company_name", lambda account: "")
        label = month_end.customer_of({"account": "000000000012", "agreement": "agmt-1"})
        assert label == "`agmt-1`"
        assert "000000000012" not in label

    def test_an_unreadable_feed_degrades_rather_than_raising(self, monkeypatch):
        def explode(account):
            raise RuntimeError("S3 unavailable")

        monkeypatch.setattr(month_end.lookups, "company_name", explode)
        assert month_end.customer_of({"account": "hashed", "agreement": "agmt-1"}) == "`agmt-1`"

    def test_nothing_at_all_is_an_em_dash(self, monkeypatch):
        monkeypatch.setattr(month_end.lookups, "company_name", lambda account: "")
        assert month_end.customer_of({}) == "—"


class TestFeeBreakdown:
    @pytest.fixture(autouse=True)
    def _names(self, monkeypatch):
        monkeypatch.setattr(month_end.lookups, "company_name", lambda account: "Northwind Traders")

    def test_the_two_lists_split_on_the_entity(self, august_summaries):
        estonian, reverse = month_end.fee_breakdown(month_end.fees(august_summaries))
        assert "AWS EMEA SARL" in estonian and "EUINEE26-10001" in estonian
        assert "AWS Inc." in reverse and "IINEE26-10002" in reverse
        assert "IINEE26-10002" not in estonian

    def test_only_the_estonian_list_carries_a_vat_figure(self, august_summaries):
        """The US heading says "no VAT" in words; no *line* may carry an amount."""
        estonian, reverse = month_end.fee_breakdown(month_end.fees(august_summaries))
        assert "€2.48 VAT" in estonian
        us_lines = [row for row in reverse.splitlines() if row.startswith("`")]
        assert us_lines and not any("VAT" in row for row in us_lines)

    def test_each_line_carries_a_date_an_amount_and_a_company(self, august_summaries):
        estonian, _ = month_end.fee_breakdown(month_end.fees(august_summaries))
        line = next(row for row in estonian.splitlines() if row.startswith("`EUINEE26-10001`"))
        assert "9 Aug 2026" in line
        assert "$14.88" in line
        assert line.endswith("Northwind Traders")

    def test_an_empty_side_still_gets_its_heading(self):
        """"No Estonian invoices this month" is worth reading; a dropped section
        leaves the reader wondering whether it was dropped."""
        only_us = [summary("IINEE26-1", "13", "72.00", "72.00", "0.00", US)]
        estonian, reverse = month_end.fee_breakdown(month_end.fees(only_us))
        assert "None this month" in estonian
        assert "IINEE26-1" in reverse

    def test_a_long_month_defers_the_tail_to_the_schedule(self, monkeypatch):
        monkeypatch.setattr(month_end, "MAX_LISTED_FEES", 2)
        many = [
            summary(f"IINEE26-{index}", "13", "72.00", "72.00", "0.00", US) for index in range(5)
        ]
        _, reverse = month_end.fee_breakdown(month_end.fees(many))
        assert "and 3 more" in reverse

    def test_the_card_carries_both_lists(self, august_summaries):
        fee_entries = month_end.fees(august_summaries)
        _, blocks = month_end.card("2026-08", [], fee_entries, month_end.totals([], fee_entries), [])
        text = " ".join(str(block) for block in blocks)
        assert "AWS EMEA SARL" in text and "AWS Inc." in text


class TestTotals:
    def test_only_eu_vat_is_reclaimable_and_it_is_in_the_filing_currency(
        self, august_summaries
    ):
        figures = month_end.totals([], month_end.fees(august_summaries))
        assert figures["reclaimable"] == {"EUR": pytest.approx(2.48)}
        assert figures["reverse_charge"] == {"USD": pytest.approx(72.00)}

    def test_revenue_is_summed_per_currency(self):
        entries = month_end.sales(
            [sale_row("EUMPIN-1", "09", 400.0), sale_row("EUMPIN-2", "10", 300.0, currency="EUR")]
        )
        figures = month_end.totals(entries, [])
        assert figures["revenue"] == {"USD": pytest.approx(400.0), "EUR": pytest.approx(300.0)}

    def test_nothing_at_all_renders_as_a_dash_not_a_zero(self):
        assert month_end._money_list({}) == "—"
        assert month_end._money_list({"USD": 0.0}) == "—"


# --- the pack --------------------------------------------------------------


class TestPack:
    def test_both_schedules_ship_even_when_no_pdf_can_be_fetched(self, august_summaries):
        """AWS keeps invoice documents from 1 June 2025 only.

        A pack with the figures and no documents is still worth having; a pack
        with neither is not.
        """
        sale_entries = month_end.sales([sale_row("EUMPIN-1", "09", 400.0)])
        payload, missing, _skipped = month_end.build_pack(
            "2026-08", sale_entries, month_end.fees(august_summaries), lambda invoice: None
        )
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        assert names[:2] == ["2026-08-sales.csv", "2026-08-fees.csv"]
        assert missing == ["EUINEE26-10001", "IINEE26-10002"]
        # The purchase restatements are rendered from the summaries rather than
        # fetched, so a month whose documents AWS will not serve still has a
        # posting document for every fee.
        assert names[2:] == [
            "fees-as-purchase-invoices/EUINEE26-10001.pdf",
            "fees-as-purchase-invoices/IINEE26-10002.pdf",
        ]

    def test_documents_are_filed_by_side(self, august_summaries):
        sale_entries = month_end.sales([sale_row("EUMPIN-1", "09", 400.0)])
        payload, missing, _skipped = month_end.build_pack(
            "2026-08", sale_entries, month_end.fees(august_summaries), lambda invoice: b"%PDF-1.4"
        )
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        assert "fees/EUINEE26-10001.pdf" in names
        assert missing == []

    def test_a_sales_invoice_pdf_is_never_even_asked_for(self, august_summaries):
        """AWS addresses it to the buyer and refuses to serve it.

        `ListInvoiceSummaries` returns only documents addressed to this account
        and `GetInvoicePDF` enforces the same rule, so every sales invoice tried
        — back to 2025-10 — answers `AccessDeniedException`. Asking cost a round
        trip per sale and reported seven documents a month as missing under AWS's
        retention cutoff, which is a different failure entirely. The fetch failed
        on the first run, 5 October 2026, and every month after.
        """
        asked = []
        sale_entries = month_end.sales([sale_row("EUMPIN-1", "09", 400.0)])
        payload, missing, _skipped = month_end.build_pack(
            "2026-08",
            sale_entries,
            month_end.fees(august_summaries),
            lambda invoice: asked.append(invoice) or b"%PDF-1.4",
        )
        assert "EUMPIN-1" not in asked
        assert asked == ["EUINEE26-10001", "IINEE26-10002"]
        assert not any(
            name.startswith("sales/")
            for name in zipfile.ZipFile(io.BytesIO(payload)).namelist()
        )
        assert missing == []

    def test_the_heading_adds_up_to_the_lines_beneath_it(self, august_summaries, fake_feeds):
        """The September 2026 pack announced `AWS listing fees: $312.32` over a
        schedule of seven invoices summing to $350.64.

        The heading summed `TotalAmountBeforeTax` while each line printed
        `TotalAmount`, so the two disagreed by exactly the VAT — invisible on the
        US invoices, which carry none, and wrong on every Estonian one. A reader
        reconciling the schedule against the heading cannot tell which figure to
        book.
        """
        entries = month_end.fees(august_summaries)
        figures = month_end.totals([], entries)
        gross = sum(month_end._to_float(entry["total"]) for entry in entries)

        assert figures["fees_gross"]["USD"] == pytest.approx(gross)
        assert figures["fees"]["USD"] == pytest.approx(gross - 2.88), "net is still reported"

        _, blocks = month_end.card("2026-08", [], entries, figures, [], [])
        heading = next(
            str(block) for block in blocks if "AWS listing fees" in str(block)
        )
        assert "$86.88" in heading, "the gross, which is what the lines add up to"
        assert "$84.00 before VAT" in heading, "the net, which is what gets booked"

    def test_the_fee_schedule_labels_every_line_with_its_treatment(self, august_summaries):
        text = month_end.fees_csv(month_end.fees(august_summaries))
        assert "EU VAT - deductible input VAT" in text
        assert "No VAT - non-EU supplier, reverse charge" in text

    def test_the_fee_schedule_names_the_buyer_without_slack_markup(
        self, august_summaries, monkeypatch
    ):
        """Backticks are a Slack device. A CSV cell reading `agmt-…` helps nobody."""
        monkeypatch.setattr(month_end.lookups, "company_name", lambda account: "")
        context = month_end.fee_context(
            [
                {
                    "transaction_type": "AWS_REV_SHARE",
                    "charge_side": "BUYING",
                    "balance_impacting": "1",
                    "invoice_id": "EUINEE26-10001",
                    "agreement_id": "agmt-00000000000000002",
                    "end_user_account_id": "hashedaccount02",
                }
            ]
        )
        text = month_end.fees_csv(month_end.fees(august_summaries, context))
        assert "agmt-00000000000000002" in text
        assert "`" not in text

    def test_the_sales_schedule_states_that_we_charge_no_eu_vat(self):
        text = month_end.sales_csv(month_end.sales([sale_row("EUMPIN-1", "09", 400.0)]))
        assert "Art 9a / Art 28" in text


class TestCard:
    def test_the_amounts_are_in_the_message_not_only_in_the_zip(self, august_summaries):
        fee_entries = month_end.fees(august_summaries)
        sale_entries = month_end.sales([sale_row("EUMPIN-1", "09", 1200.0)])
        figures = month_end.totals(sale_entries, fee_entries)
        fallback, blocks = month_end.card("2026-08", sale_entries, fee_entries, figures, [])
        text = " ".join(str(block) for block in blocks)
        assert "August 2026" in text
        assert "$1,200.00" in text
        assert "€2.48" in text
        assert "2026-08" in fallback

    def test_a_quiet_month_still_posts(self):
        """Silence is the default in this repository and is wrong here: the
        absence is the thing the accountant needs told."""
        fallback, blocks = month_end.card("2026-08", [], [], month_end.totals([], []), [])
        assert blocks
        assert "—" in " ".join(str(block) for block in blocks)

    def test_missing_documents_are_named_rather_than_quietly_omitted(self):
        _, blocks = month_end.card(
            "2026-08", [], [], month_end.totals([], []), ["EUINEE26-10001"]
        )
        assert "EUINEE26-10001" in " ".join(str(block) for block in blocks)


class TestHandlerEntry:
    def test_a_failure_never_raises(self, monkeypatch):
        """EventBridge retries a raising invocation, which would post twice."""

        def explode(*args, **kwargs):
            raise RuntimeError("S3 unavailable")

        monkeypatch.setattr(month_end, "billing_rows", explode)
        assert month_end.handler_entry({}, None)["statusCode"] == 500

    def test_the_archive_attaches_under_the_card(self, monkeypatch):
        posted, uploaded = [], []
        monkeypatch.setattr(month_end, "billing_rows", lambda year, month, rows=None: [])
        monkeypatch.setattr(month_end.invoices, "seller_invoices", lambda *a: [])
        monkeypatch.setattr(month_end.invoices, "pdf", lambda invoice: None)
        monkeypatch.setattr(
            month_end.sts_client, "get_caller_identity", lambda: {"Account": "000000000001"}
        )
        monkeypatch.setattr(
            month_end, "post", lambda fallback, blocks: posted.append(fallback) or "ts-pack"
        )
        monkeypatch.setattr(
            month_end, "upload", lambda payload, **kwargs: uploaded.append(kwargs)
        )

        assert month_end.handler_entry({}, None)["statusCode"] == 200
        assert len(posted) == 1
        assert uploaded[0]["thread_ts"] == "ts-pack"
        assert uploaded[0]["filename"].endswith(".zip")

    def test_a_failed_upload_does_not_fail_the_invocation(self, monkeypatch):
        """The figures are already in the channel; a retry would repost them."""

        def explode(*args, **kwargs):
            raise RuntimeError("Slack rejected the upload")

        monkeypatch.setattr(month_end, "billing_rows", lambda year, month, rows=None: [])
        monkeypatch.setattr(month_end.invoices, "seller_invoices", lambda *a: [])
        monkeypatch.setattr(
            month_end.sts_client, "get_caller_identity", lambda: {"Account": "000000000001"}
        )
        monkeypatch.setattr(month_end, "post", lambda fallback, blocks: "ts-pack")
        monkeypatch.setattr(month_end, "upload", explode)
        assert month_end.handler_entry({}, None)["statusCode"] == 200


class TestMonthName:
    def test_a_period_becomes_a_month(self):
        assert formatting.month_name("2026-08") == "August 2026"

    def test_rubbish_survives_unchanged(self):
        assert formatting.month_name("") == ""
        assert formatting.month_name("not-a-month") == "not-a-month"


class TestUnbilledSales:
    """Sales invoiced in the month whose payout, and so our own invoice, was not.

    The one failure mode of raising the invoice at payout time. Measured over 12
    sales the lag is 0–6 days and none crossed a month boundary, but
    `EUMPINXX26-0002` took the full six, so a sale on the 28th could.
    """

    def sale(self, invoice, amount="1200.000000"):
        return {"transaction_type": "SELLER_REV_SHARE", "charge_side": "SELLING",
                "action": "INVOICED", "balance_impacting": "1", "amount": amount,
                "currency": "EUR", "invoice_id": invoice, "invoice_date": "2026-09-29T00:00:00Z",
                "agreement_id": "agmt-0000000003", "offer_id": "offer-0000000001"}

    def payout(self, invoice):
        return [
            {"transaction_type": "DISBURSEMENT", "billing_event_id": "be-paid",
             "amount": "-1164.000000", "currency": "EUR",
             "action_date": "2026-09-30T00:00:00Z"},
            {"transaction_type": "SELLER_REV_SHARE", "charge_side": "SELLING",
             "disbursement_billing_event_id": "be-paid", "amount": "-1200.000000",
             "currency": "EUR", "invoice_id": invoice, "agreement_id": "agmt-0000000003"},
        ]

    def test_a_sale_paid_in_the_same_month_is_not_reported(self):
        rows = [self.sale("INV-1")] + self.payout("INV-1")
        assert month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09") == []

    def test_a_sale_whose_payout_slipped_is_reported(self):
        rows = [self.sale("INV-1")]
        unbilled = month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09")
        assert [entry["invoice"] for entry in unbilled] == ["INV-1"]

    def test_only_the_unpaid_one_is_reported(self):
        rows = [self.sale("INV-1"), self.sale("INV-2")] + self.payout("INV-1")
        unbilled = month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09")
        assert [entry["invoice"] for entry in unbilled] == ["INV-2"]

    def test_the_section_names_the_month_and_says_what_to_do(self, fake_feeds):
        rows = [self.sale("INV-1")]
        section = month_end.unbilled_section(
            month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09"), "2026-09"
        )
        assert "September 2026" in section
        assert "INV-1" in section
        assert "following month" in section

    def test_a_clean_month_adds_no_section_at_all(self):
        """Silence is right here, unlike the pack as a whole: an empty warning is
        noise, where an empty invoice list is a fact the accountant needs."""
        assert month_end.unbilled_section([], "2026-09") is None

    def test_the_card_carries_the_warning_only_when_there_is_one(self, fake_feeds):
        rows = [self.sale("INV-1")]
        entries = month_end.sales(rows)
        figures = month_end.totals(entries, [])
        _, blocks = month_end.card("2026-09", entries, [], figures, [], [])
        assert not any("paid after it" in str(block) for block in blocks)
        _, blocks = month_end.card(
            "2026-09", entries, [], figures, [], month_end.unbilled_sales(rows, entries, "2026-09")
        )
        assert any("paid after it" in str(block) for block in blocks)

    def test_a_payout_is_dated_by_action_date_not_invoice_date(self):
        """`invoice_date` happens to carry the same stamp on a disbursement today,
        but `action_date` is the field that dates one. Depending on the wrong one
        means a payout with a blank `invoice_date` drops out silently and the
        whole month reports as unpaid."""
        rows = [self.sale("INV-1")] + self.payout("INV-1")
        for row in rows:
            if row["transaction_type"] == "DISBURSEMENT":
                row.pop("invoice_date", None)
        assert month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09") == []

    def test_a_payout_in_another_month_does_not_count_as_paid_here(self):
        """The window reads the next partition too, so a payout for a *later*
        month is in the rows. It must not mark this month's sale as settled."""
        rows = [self.sale("INV-1")] + self.payout("INV-1")
        for row in rows:
            if row["transaction_type"] == "DISBURSEMENT":
                row["action_date"] = "2026-10-03T00:00:00Z"
        unbilled = month_end.unbilled_sales(rows, month_end.sales(rows), "2026-09")
        assert [entry["invoice"] for entry in unbilled] == ["INV-1"]

    def test_the_filtered_slice_still_contains_its_payouts(self):
        """`billing_rows()` keeps rows dated in the month, and a disbursement
        carries an `invoice_date` — so the pack's own slice is not what decides
        this. Asserting it guards the path the handler actually takes."""
        rows = [self.sale("INV-1")] + self.payout("INV-1")
        for row in rows:
            if row["transaction_type"] == "DISBURSEMENT":
                row["invoice_date"] = "2026-09-30T00:00:00Z"
        kept = month_end.billing_rows(2026, 9, rows)
        assert any(r["transaction_type"] == "DISBURSEMENT" for r in kept)


# --- our own invoices to AWS -----------------------------------------------


class TestOurInvoicesToAws:
    """The side of the month AWS does not issue, and the pack used not to carry.

    Sales and listing fees both come from AWS, so a pack built from AWS's own
    records looks complete and is missing the only documents our books are
    actually built from: the invoices we raise *to* AWS for each payout. Those
    are posted under their payout card as the disbursement lands, days apart,
    scattered through the month — the October 2026 pack shipped a zip of AWS VAT
    invoices and not one of ours.
    """

    def payout(self, event_id="d0d1d2d3", day="15", amount="1200.000000"):
        """A disbursement and the three lines that rebuild it: 1200 - 36 - 8.64."""
        parent = {
            "transaction_type": "DISBURSEMENT", "billing_event_id": event_id,
            "amount": "-1155.360000", "currency": "USD", "broker_id": "AWS_EUROPE",
            "action_date": f"2026-08-{day}T02:14:00Z",
            "disbursement_reference_number": "DAS0000000000000",
        }
        lines = [
            {"transaction_type": "SELLER_REV_SHARE", "charge_side": "SELLING",
             "billing_event_id": f"{event_id}-rev", "amount": f"-{amount}",
             "invoice_id": "EUMPINXX26-0001", "agreement_id": "agmt-0000000003",
             "end_user_account_id": "aaaa0000000000000000000000000000"},
            {"transaction_type": "AWS_REV_SHARE", "charge_side": "BUYING",
             "billing_event_id": f"{event_id}-fee", "amount": "36.000000",
             "invoice_id": "EUINEE26-00000"},
            {"transaction_type": "AWS_TAX_SHARE", "charge_side": "BUYING",
             "billing_event_id": f"{event_id}-vat", "amount": "8.640000",
             "invoice_id": "EUINEE26-00000"},
        ]
        for line in lines:
            line.update(currency="USD", broker_id="AWS_EUROPE",
                        disbursement_billing_event_id=event_id)
        return [parent] + lines

    def test_the_pack_carries_them_as_pdfs_and_a_schedule(self, fake_feeds):
        raised = month_end.self_invoices(self.payout(), "2026-08")
        assert len(raised) == 1

        payload, missing, _skipped = month_end.build_pack(
            "2026-08", [], [], lambda invoice: None, raised
        )
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        assert "2026-08-invoices-to-aws.csv" in names
        assert f"invoices-to-aws/{raised[0]['number']}.pdf" in names
        assert missing == []

    def test_the_rebuilt_invoice_is_the_one_that_was_posted(self, fake_feeds):
        """Numbers are derived from the payout, never from a counter, so this is
        a copy of the document the delivery already issued rather than a second
        invoice for the same money."""
        rows = self.payout()
        posted = sales_invoice.invoices_for(rows, rows)
        rebuilt = month_end.self_invoices(rows, "2026-08")
        assert [invoice["number"] for invoice in rebuilt] == [
            invoice["number"] for invoice in posted
        ]

    def test_the_month_is_the_payout_s_not_the_sale_s(self, fake_feeds):
        """The window reads the next partition too. An invoice belongs to the
        month its payout moved money in, which is when it was raised — the other
        direction, a sale paid later, is what `unbilled_sales()` reports."""
        rows = self.payout() + self.payout(event_id="e0e1e2e3", day="02")
        for row in rows:
            if row["billing_event_id"] == "e0e1e2e3":
                row["action_date"] = "2026-09-02T02:14:00Z"
        assert [invoice["date"] for invoice in month_end.self_invoices(rows, "2026-08")] == [
            "2026-08-15"
        ]

    def test_a_payout_that_will_not_reconcile_raises_nothing(self, fake_feeds):
        rows = self.payout()
        rows[0]["amount"] = "-900.000000"
        assert month_end.self_invoices(rows, "2026-08") == []

    def test_a_render_that_fails_costs_one_document_not_the_pack(self, fake_feeds, monkeypatch):
        raised = month_end.self_invoices(self.payout(), "2026-08")

        def explode(invoice):
            raise RuntimeError("no font")

        monkeypatch.setattr(month_end.sales_invoice, "render", explode)
        payload, missing, _skipped = month_end.build_pack(
            "2026-08", [], [], lambda invoice: None, raised
        )
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        assert "2026-08-sales.csv" in names, "the schedules still ship"
        assert missing == [raised[0]["number"]]

    def test_a_failed_restatement_is_reported_too(self, fake_feeds, monkeypatch):
        """Same rule as the sales invoice above: this code is the source of the
        document, so a failure is a bug rather than an absent upstream file, and
        a pack that drops one silently looks complete."""
        fee_entries = [
            {"invoice": "IINEE26-0000", "date": "2026-08-01", "entity": "", "eu_vat": False,
             "currency": "USD", "fee": "1.00", "vat": "0.00", "total": "1.00",
             "filing_currency": "USD", "filing_total": "1.00", "filing_vat": "0.00",
             "commercial": "", "agreement": "", "account": ""}
        ]

        def explode(entry):
            raise RuntimeError("no font")

        monkeypatch.setattr(month_end.fee_invoice, "render", explode)
        _, missing, _skipped = month_end.build_pack(
            "2026-08", [], fee_entries, lambda invoice: b"%PDF-1.4"
        )
        assert missing == ["IINEE26-0000"]

    def test_the_card_states_what_we_raised(self, fake_feeds):
        raised = month_end.self_invoices(self.payout(), "2026-08")
        figures = month_end.totals([], [], raised)
        assert figures["raised"] == {"USD": pytest.approx(1200.00)}

        _, blocks = month_end.card("2026-08", [], [], figures, [], (), raised)
        line = next(
            str(block) for block in blocks if "Our invoices to AWS" in str(block)
        )
        assert "$1,200.00" in line, "the invoice total, which is what the PDFs say"
        assert "$1,155.36" not in line, "the payout is the settlement, not the total"
        assert "1 raised" in line

    def test_a_month_with_none_still_says_so(self, fake_feeds):
        """Same inversion as the two fee headings: a dropped section leaves the
        reader wondering whether it was dropped."""
        _, blocks = month_end.card("2026-08", [], [], month_end.totals([], [], []), [])
        assert any("Our invoices to AWS:* —" in str(block) for block in blocks)

    def test_an_unreadable_feed_costs_the_invoices_and_nothing_else(self, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("S3 unavailable")

        monkeypatch.setattr(month_end.sales_invoice, "invoices_for", explode)
        assert month_end.self_invoices([], "2026-08") == []

    def test_the_sales_schedule_points_at_the_invoice_we_raised(self, fake_feeds):
        """The column that replaced the dead `PDF` one, which named a file AWS
        had refused to hand over and that was therefore never in the zip."""
        raised = month_end.self_invoices(self.payout(), "2026-08")
        sale_entries = month_end.sales(
            [sale_row("EUMPINXX26-0001", "15", 1200.0), sale_row("EUMPINXX26-0009", "20", 400.0)]
        )
        rows = month_end.sales_csv(sale_entries, raised).splitlines()

        assert "Our invoice to AWS" in rows[0] and ".pdf" not in rows[0]
        assert raised[0]["number"] in rows[1], "the sale this payout settled"
        assert rows[2].endswith(","), "unpaid in the month, so no invoice of ours yet"

    def test_the_schedule_names_the_buyer_and_both_aws_documents(self, fake_feeds):
        raised = month_end.self_invoices(self.payout(), "2026-08")
        rows = month_end.self_invoices_csv(raised).splitlines()
        assert "Invoice (issued by us to AWS)" in rows[0]
        assert "EUMPINXX26-0001" in rows[1], "the AWS sales invoice this answers"
        assert "EUINEE26-00000" in rows[1], "the listing fee it settles by netting"
        assert "1200.00" in rows[1] and "1155.36" in rows[1]


class TestPackCap:
    def test_one_cap_covers_the_whole_pack_not_each_side(self, monkeypatch):
        """Applied once per side, a heavy month put 2x the cap in the zip.

        The bound exists to stop a surprise running the job to its timeout, so
        it has to count every document the archive holds.
        """
        monkeypatch.setattr(month_end, "MAX_PACK_INVOICES", 4)
        fee_entries = [
            {"invoice": f"IINEE26-{n}", "date": "2026-08-01", "entity": "", "eu_vat": False,
             "currency": "USD", "fee": "1.00", "vat": "0.00", "total": "1.00",
             "filing_currency": "USD", "filing_total": "1.00", "filing_vat": "0.00",
             "commercial": "", "agreement": "", "account": ""}
            for n in range(3)
        ]
        raised = [
            dict(number=f"AWS-2026080{n}-aaaa", date="2026-08-01", currency="USD", gross=1.0,
                 fee=0.0, fee_vat=0.0, net=1.0, taxable=1.0, vat=0.0, total=1.0,
                 broker="AWS_INC", reference="",
                 bank_trace="", fee_invoice="", sale_invoice="", agreement="", account="",
                 period_start="", period_end="")
            for n in range(3)
        ]
        monkeypatch.setattr(month_end.sales_invoice, "render", lambda invoice: b"%PDF-1.4")
        payload, _, _skipped = month_end.build_pack(
            "2026-08", [], fee_entries, lambda invoice: b"%PDF-1.4", raised
        )
        pdfs = [n for n in zipfile.ZipFile(io.BytesIO(payload)).namelist() if n.endswith(".pdf")]
        assert len(pdfs) == 4, pdfs
        assert sum(1 for n in pdfs if n.startswith("fees/")) == 3
        assert sum(1 for n in pdfs if n.startswith("invoices-to-aws/")) == 1
        # The budget was spent before the restatements, and they are the third
        # claim on it rather than a fourth exemption from it.
        assert sum(1 for n in pdfs if n.startswith("fees-as-purchase-invoices/")) == 0


class TestASkippedRestatementIsNotAMissingDocument:
    """`missing` means AWS would not serve a document and the card blames the
    1 June 2025 retention cutoff. A restatement this code declined to draw is
    our own decision, and AWS's invoice for the same charge is in the pack —
    so reporting it under that sentence sends the reader after a retention
    problem that does not exist, and lists the id twice when the fetch for it
    failed as well.
    """

    FEES = [
        {"invoice": "EUINEE26-00000", "date": "2026-08-01", "entity": "AWS EMEA SARL",
         "eu_vat": True, "currency": "USD", "fee": "86.19", "vat": "17.28",
         "total": "103.47", "filing_currency": "EUR", "filing_total": "89.28",
         "filing_vat": "17.28", "commercial": "", "agreement": "", "account": ""},
    ]

    def test_a_skipped_restatement_is_reported_separately(self, monkeypatch):
        monkeypatch.setitem(month_end.fee_invoice.SUPPLIERS, "AWS_EUROPE", [])
        monkeypatch.setitem(month_end.fee_invoice.NOTES, "AWS_EUROPE", "")
        _, missing, skipped = month_end.build_pack(
            "2026-08", [], self.FEES, lambda invoice_id: None
        )
        assert skipped == ["EUINEE26-00000"]
        assert missing.count("EUINEE26-00000") <= 1

    def test_the_card_does_not_blame_retention_for_it(self):
        _, blocks = month_end.card(
            "2026-08", [], self.FEES, month_end.totals([], self.FEES, []),
            [], (), (), ["EUINEE26-00000"],
        )
        text = str(blocks)
        assert "No purchase-invoice restatement for 1" in text
        assert "1 June 2025" not in text

    def test_it_does_not_claim_a_document_that_was_never_written(self):
        """The consolation — "AWS's own invoice is in the pack" — is false when
        the fee PDF fetch failed too, and that id is in `missing` as well."""
        _, blocks = month_end.card(
            "2026-08", [], self.FEES, month_end.totals([], self.FEES, []),
            ["EUINEE26-00000"], (), (), ["EUINEE26-00000"],
        )
        text = str(blocks)
        assert "no document in the pack" in text
        assert "is in the pack under fees/" not in text

    def test_it_does_say_so_when_aws_did_serve_its_invoice(self):
        _, blocks = month_end.card(
            "2026-08", [], self.FEES, month_end.totals([], self.FEES, []),
            [], (), (), ["EUINEE26-00000"],
        )
        assert "in the pack under fees/" in str(blocks)

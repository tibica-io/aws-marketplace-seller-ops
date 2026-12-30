"""The invoice we raise to AWS when a payout lands.

The fixtures below are the real shapes, with invented ids: a payout row carrying
no agreement and no customer, and component lines pointing back at it. Every row
carries its own `billing_event_id` because every real one does — 267 of 267 in
one five-month window are distinct — and that id is the feed's business key, so
a fixture sharing it between the lines of a payout would collapse them. The
numbers are the accountant's own worked example — 1200.00 gross, 36.00 fee,
8.64 VAT on that fee, 1155.36 to the bank — because that arithmetic is what the
whole feature has to reproduce.
"""

import importlib

import pdf
import pytest
import sales_invoice

PAYOUT = {
    "transaction_type": "DISBURSEMENT",
    "billing_event_id": "a0b1c2d3e4f5",
    "amount": "-1155.360000",
    "currency": "USD",
    "broker_id": "AWS_EUROPE",
    "action_date": "2026-09-24T02:14:00Z",
    "disbursement_reference_number": "DAS0000000000000",
    "bank_trace_id": "6000000T0000",
}
REVENUE = {
    "transaction_type": "SELLER_REV_SHARE",
    "billing_event_id": "a0b1c2d3e4f6",
    "charge_side": "SELLING",
    "disbursement_billing_event_id": "a0b1c2d3e4f5",
    "amount": "-1200.000000",
    "currency": "USD",
    "broker_id": "AWS_EUROPE",
    "agreement_id": "agmt-0000000001",
    "end_user_account_id": "aaaa0000000000000000000000000000",
    "invoice_id": "EUMPINXX26-0001",
    "usage_period_start_date": "2026-09-22T00:00:00Z",
    "usage_period_end_date": "2026-10-22T00:00:00Z",
}
FEE = {
    "transaction_type": "AWS_REV_SHARE",
    "billing_event_id": "a0b1c2d3e4f7",
    "charge_side": "BUYING",
    "disbursement_billing_event_id": "a0b1c2d3e4f5",
    "amount": "36.000000",
    "currency": "USD",
    "broker_id": "AWS_EUROPE",
    "invoice_id": "EUINEE26-00000",
}
FEE_TAX = {
    "transaction_type": "AWS_TAX_SHARE",
    "billing_event_id": "a0b1c2d3e4f8",
    "charge_side": "BUYING",
    "disbursement_billing_event_id": "a0b1c2d3e4f5",
    "amount": "8.640000",
    "currency": "USD",
    "broker_id": "AWS_EUROPE",
    "invoice_id": "EUINEE26-00000",
}


def rows(payout=None, children=None):
    return [dict(PAYOUT, **(payout or {}))] + [
        dict(row) for row in (children or [REVENUE, FEE, FEE_TAX])
    ]


def payout_rows(event_id, amount="-1155.360000", date="2026-09-24T02:14:00Z"):
    """A whole payout — the disbursement and its three lines — under one id.

    Each line gets its own `billing_event_id` derived from the payout's, because
    each real one has its own and that column is the feed's business key.
    """
    return [
        dict(PAYOUT, billing_event_id=event_id, amount=amount, action_date=date)
    ] + [
        dict(row, billing_event_id=f"{event_id}-{suffix}", disbursement_billing_event_id=event_id)
        for suffix, row in enumerate((REVENUE, FEE, FEE_TAX))
    ]


def one(payout=None, children=None):
    built = sales_invoice.invoices_for(rows(payout, children))
    assert len(built) == 1
    return built[0]


class TestReconciliation:
    """An invoice is only raised when the payout's own lines rebuild the payout.

    The decomposition has held for every payout in the feed's history, but an
    invoice built from one that does not add up would be wrong in the single
    direction nobody re-checks — the amount. Declining is the safe failure: the
    payout card is still in the channel and the figures stay in the feed.
    """

    def test_gross_less_fee_and_its_vat_is_what_reached_the_bank(self):
        invoice = one()
        assert invoice["gross"] == 1200.00
        assert invoice["fee"] == 36.00
        assert invoice["fee_vat"] == 8.64
        assert invoice["net"] == 1155.36
        assert invoice["gross"] - invoice["fee"] - invoice["fee_vat"] == invoice["net"]

    def test_a_payout_that_does_not_reconcile_raises_nothing(self):
        broken = dict(FEE, amount="99.000000")
        assert sales_invoice.invoices_for(rows(children=[REVENUE, broken, FEE_TAX])) == []

    def test_a_payout_with_no_seller_revenue_raises_nothing(self):
        """A refund or balance adjustment is a real disbursement and not a sale."""
        assert sales_invoice.invoices_for(rows(children=[FEE])) == []

    def test_a_payout_with_no_date_raises_nothing(self):
        assert (
            sales_invoice.invoices_for(
                rows({"action_date": "", "invoice_date": ""}, [dict(REVENUE, invoice_date="")])
            )
            == []
        )


class TestNumbering:
    """Derived from the payout itself, never from a counter or a position.

    A counter would have to be the only allocator of invoice numbers, and it is
    not: invoices to Amazon are also raised by hand for revenue that never came
    through the marketplace. A derived number cannot collide with a sequence it
    does not take part in, and it survives a replay.
    """

    def test_the_number_is_the_payout_date_and_its_own_id(self):
        assert one()["number"] == "AWS-20260924-a0b1"

    def test_rerunning_a_delivery_regenerates_the_same_number(self):
        """The invoice is raised after the watermark is saved and is never
        retried, so a replay must not burn a fresh number for the same payout."""
        assert one()["number"] == one()["number"]

    def test_two_payouts_on_one_day_do_not_collide(self):
        """Not hypothetical: 2026-09-01 carried two payouts in the real feed, and
        2026-07-13 carried two sharing an `action_date` to the second."""
        built = sales_invoice.invoices_for(payout_rows("a0b1c2d3e4f5") + payout_rows("b2c3d4e5f607"))
        assert [invoice["number"] for invoice in built] == [
            "AWS-20260924-a0b1",
            "AWS-20260924-b2c3",
        ]

    def test_a_payout_with_no_bank_trace_is_still_invoiced(self):
        """AWS fills `bank_trace_id` in when the transfer settles, after the row
        is written — the two most recent payouts in the feed have none. Deriving
        the number from it, or requiring it, would drop the newest payouts."""
        invoice = one({"bank_trace_id": ""})
        assert invoice["number"] == "AWS-20260924-a0b1"
        assert invoice["bank_trace"] == ""

    def test_the_date_falls_back_to_the_lines_rather_than_to_today(self):
        invoice = one({"action_date": "", "invoice_date": "2026-09-20T00:00:00Z"})
        assert invoice["number"] == "AWS-20260920-a0b1"


class TestWhichLineNamesTheSale:
    """Every line of a payout carries the agreement, so the sale line is picked
    by transaction type rather than by being the first with an `agreement_id`.

    AWS writes the lines in no fixed order. On one 2026-10-02 payout the
    fee row came first, and the card announced the AWS listing-fee invoice where
    the sale invoice belongs — the payout beside it was right only by luck.
    """

    def ordered_fee_first(self):
        return [
            dict(PAYOUT),
            dict(FEE, agreement_id="agmt-0000000001", invoice_id="EUINEE26-00000"),
            dict(FEE_TAX, agreement_id="agmt-0000000001", invoice_id="EUINEE26-00000"),
            dict(REVENUE, invoice_id="EUMPINXX26-0001"),
        ]

    def test_the_sale_invoice_is_not_the_fee_invoice(self):
        invoice = sales_invoice.invoices_for(self.ordered_fee_first())[0]
        assert invoice["sale_invoice"] == "EUMPINXX26-0001"
        assert invoice["fee_invoice"] == "EUINEE26-00000"

    def test_the_order_of_the_lines_changes_nothing(self):
        fee_first = sales_invoice.invoices_for(self.ordered_fee_first())[0]
        revenue_first = sales_invoice.invoices_for(
            [dict(PAYOUT), dict(REVENUE), dict(FEE), dict(FEE_TAX)]
        )[0]
        assert fee_first["sale_invoice"] == revenue_first["sale_invoice"]
        assert fee_first["period_start"] == revenue_first["period_start"]
        assert fee_first["account"] == revenue_first["account"]


class TestVatTreatment:
    """No VAT of ours until an operator configures one, and then in two forms.

    The payout's `8.64` is AWS's tax on AWS's fee — it arrives as a purchase
    invoice and is deductible there, so it is never ours to charge on. Whether we
    charge VAT on the supply to AWS is a determination the configuration carries;
    see the module note for why inclusive is the form that reconciles.
    """

    def test_the_total_is_the_sale_not_the_payout(self):
        """The accountant's correction of 2026-11-27, in one assertion.

        He books AWS's fee invoice as a purchase invoice, so a negative fee line
        here would deduct the same 36.00 twice — once against our revenue and
        once as his purchase. The invoice states the revenue; the settlement
        block states what AWS retained.
        """
        invoice = one()
        assert invoice["vat"] == 0
        assert invoice["taxable"] == invoice["total"] == invoice["gross"] == 1200.00
        assert invoice["net"] == 1155.36

    def test_the_withholding_explains_the_gap_to_the_bank(self):
        """The total less what AWS retained has to be what arrived, or the
        settlement block lies about a figure the reader can check."""
        invoice = one()
        assert invoice["total"] - invoice["fee"] - invoice["fee_vat"] == invoice["net"]

    def test_the_rate_can_be_overridden_without_a_code_change(self, monkeypatch):
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        assert one()["vat"] == 288.00

    def test_an_inclusive_rate_leaves_the_total_at_the_sale(self, monkeypatch):
        """1,200.00 at 24% is 967.74 + 232.26, and the three still add up."""
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        monkeypatch.setattr(sales_invoice, "VAT_INCLUSIVE", True)
        invoice = one()
        assert invoice["taxable"] == 967.74
        assert invoice["vat"] == 232.26
        assert invoice["total"] == invoice["gross"] == 1200.00
        assert round(invoice["taxable"] + invoice["vat"], 2) == invoice["total"]

    def test_an_inclusive_rate_keeps_the_settlement_reconciling(self, monkeypatch):
        """The whole argument for inclusive: the withholding still explains the
        bank line. Charged on top, the total exceeds even the sale, and AWS has
        no mechanism to settle VAT added after a payout it has already made.
        """
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        monkeypatch.setattr(sales_invoice, "VAT_INCLUSIVE", True)
        invoice = one()
        assert invoice["total"] - invoice["fee"] - invoice["fee_vat"] == invoice["net"]

    def test_an_exclusive_rate_does_not(self, monkeypatch):
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        monkeypatch.setattr(sales_invoice, "VAT_INCLUSIVE", False)
        invoice = one()
        assert invoice["taxable"] == 1200.00
        assert invoice["total"] == 1488.00
        assert invoice["total"] != invoice["gross"]

    def test_a_charged_note_says_where_the_vat_sits(self):
        note = sales_invoice.vat_note("AWS_EUROPE", 0.24, inclusive=True)
        assert "24%" in note
        assert "VAT inclusive" in note
        assert "Article 9a" not in note

    def test_a_fee_tax_row_does_not_change_the_treatment(self):
        """An `AWS_EUROPE` payout carries Estonian VAT on AWS's fee. That is
        AWS's tax on AWS's supply and says nothing about ours."""
        invoice = one()
        assert invoice["broker"] == "AWS_EUROPE"
        assert invoice["fee_vat"] == 8.64
        assert invoice["vat"] == 0

    def test_the_us_entity_has_no_fee_tax(self):
        us_rows = rows(
            {"broker_id": "AWS_INC", "amount": "-1164.000000"},
            [dict(REVENUE, broker_id="AWS_INC"), dict(FEE, broker_id="AWS_INC")],
        )
        invoice = sales_invoice.invoices_for(us_rows)[0]
        assert invoice["broker"] == "AWS_INC"
        assert invoice["fee_vat"] == 0
        assert invoice["net"] == 1164.00


class TestTheOneCustomer:
    """Both brokers are invoiced to Amazon Web Services, Inc.

    Three addressees were tried in a week and the bank is what settled it: every
    payout reaches the Payoneer statement as `Payment from Amazon`, in both
    currencies and for both brokers, with no entity on the line. The Luxembourg
    alternative needs a VAT number AWS states nowhere, and an unobtainable
    number raises no invoices at all.
    """

    def test_the_eu_broker_is_addressed_to_the_us_entity(self):
        block = sales_invoice.customer_block("AWS_EUROPE")
        assert block[0] == "Amazon Web Services, Inc."
        assert not any("Luxembourg" in line for line in block)
        assert not any("EE102528066" in line for line in block)

    def test_both_brokers_get_the_same_block_and_the_same_note(self):
        assert sales_invoice.customer_block("AWS_EUROPE") == sales_invoice.customer_block(
            "AWS_INC"
        )
        assert sales_invoice.vat_note("AWS_EUROPE") == sales_invoice.vat_note("AWS_INC")

    def test_the_ground_is_the_customer_being_outside_the_eu(self):
        note = sales_invoice.vat_note("AWS_EUROPE")
        assert note.startswith("VAT 0%")
        assert "outside the European Union" in note
        assert "Article 9a" not in note, "that one is about AWS's supply to the buyer"

    def test_an_eu_payout_is_invoiced_at_all(self):
        """It raised nothing for a day, while the Luxembourg route needed a VAT
        number that does not exist on any AWS document."""
        assert len(sales_invoice.invoices_for(rows())) == 1

    def test_the_seattle_address_reaches_the_rendered_document(self):
        assert b"410 Terry Avenue North" in sales_invoice.render(one())


class TestTheSettlementBlock:
    """It is where a 1,200.00 invoice comes down to the 1,155.36 that arrived.

    Once the deductions left the amount column this block is the only thing on
    the document that explains the bank line, and it has to say whose charge the
    retained amounts are — the accountant read `Less VAT on the listing fee
    withheld` as our own VAT, subtracted and then not charged.
    """

    def test_it_states_what_aws_paid_and_what_it_kept(self):
        document = sales_invoice.render(one())
        assert b"AWS paid 1 155,36 USD at source" in document
        assert b"retaining 36,00 USD of listing fee" in document

    def test_the_retained_amounts_are_named_as_aws_s_own_charge(self):
        """Not a reduction of the sale: that reading is what produced the
        duplicate deduction the gross total exists to end."""
        document = sales_invoice.render(one())
        assert b"invoiced separately" in document
        # Matched short of the line break the paragraph wraps at.
        assert b"not a reduction of the" in document

    def test_one_retained_amount_reads_as_one(self):
        """An `AWS_INC` payout has no VAT on the fee, so the sentence has a
        single amount to describe. Agreement matters on a document someone
        reads line by line and marks up by hand."""
        us_rows = rows(
            {"broker_id": "AWS_INC", "amount": "-1164.000000"},
            [dict(REVENUE, broker_id="AWS_INC"), dict(FEE, broker_id="AWS_INC")],
        )
        document = sales_invoice.render(sales_invoice.invoices_for(us_rows)[0])
        assert b"The retained amount is AWS's own charge" in document
        assert b"retained amounts are" not in document

    def test_the_sale_is_the_only_figure_in_the_amount_column(self):
        document = sales_invoice.render(one())
        assert b"Less AWS Marketplace listing fee withheld" not in document
        assert b"-36,00" not in document

    def test_an_inclusive_rate_leaves_nothing_outstanding(self, monkeypatch):
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        monkeypatch.setattr(sales_invoice, "VAT_INCLUSIVE", True)
        assert b"not covered by the payout" not in sales_invoice.render(one())

    def test_an_exclusive_rate_names_what_is_outstanding(self, monkeypatch):
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        monkeypatch.setattr(sales_invoice, "VAT_INCLUSIVE", False)
        document = sales_invoice.render(one())
        assert b"not covered by the payout" in document
        assert b"1 155,36" in document, "what AWS actually disbursed"
        assert b"288,00" in document, "the VAT the payout does not cover"


class TestCustomerName:
    def test_an_unnamed_buyer_shows_the_agreement_not_the_account_id(self, fake_feeds):
        """`lookups.customer()` falls back to a bare account id so a Slack
        headline is never empty. On an invoice that reads as a company name, and
        roughly 47% of buyers have no `company_name` at all."""
        invoice = one()
        name = sales_invoice.customer_name(invoice)
        assert name == "agmt-0000000001"
        assert invoice["account"] not in name

    def test_a_lookup_failure_does_not_cost_the_invoice(self, monkeypatch):
        def explode(_):
            raise RuntimeError("feed unreadable")

        monkeypatch.setattr(sales_invoice.lookups, "company_name", explode)
        assert sales_invoice.customer_name(one()) == "agmt-0000000001"


class TestMoney:
    @pytest.mark.parametrize(
        "value,expected",
        [(1200.0, "1 200,00"), (8.64, "8,64"), (0, "0,00"), (1234567.5, "1 234 567,50")],
    )
    def test_the_invoice_number_format(self, value, expected):
        assert sales_invoice.money(value) == expected

    def test_negatives_keep_their_sign(self):
        assert sales_invoice.money(-36.0) == "-36,00"


class TestRenderedDocument:
    def test_it_is_a_single_page_pdf(self):
        document = sales_invoice.render(one())
        assert document.startswith(b"%PDF-1.4")
        assert document.rstrip().endswith(b"%%EOF")
        assert document.count(b"/Type /Page ") == 1

    def test_the_figures_a_reader_checks_are_all_on_it(self):
        document = sales_invoice.render(one())
        for expected in (b"AWS-20260924", b"1 200,00", b"36,00", b"8,64", b"1 155,36"):
            assert expected in document, expected

    def test_it_names_the_fee_invoice_it_settles(self):
        assert b"EUINEE26-00000" in sales_invoice.render(one())

    def test_the_fee_invoice_carries_its_own_total(self):
        """The retained amounts are the fee and its VAT; the AWS document states
        only their sum, so without this the reader adds 36.00 and 8.64 by hand
        to recognise invoice 44.64 — which is what the accountant did, in red."""
        assert b"44,64" in sales_invoice.render(one())

    def test_the_withheld_vat_is_named_as_aws_s(self):
        """Labelled "VAT on the listing fee withheld" beside a VAT 0% line, this
        reads as our own tax subtracted and not charged, and was read that way:
        it is AWS's VAT on AWS's fee, which reaches us as deductible input tax."""
        document = sales_invoice.render(one())
        assert b"AWS's VAT on that fee" in document

    def test_the_sale_invoice_is_marked_as_a_document_aws_holds(self):
        """`GetInvoicePDF` refuses every `EUMPIN*`: it is addressed to the buyer,
        not to us. Printed as a bare "AWS invoice: <id>" it read as a document we
        were withholding, and was requested every month with no answer possible."""
        document = sales_invoice.render(one())
        assert b"AWS's invoice to the buyer" in document
        assert b"AWS invoice: " not in document

    def test_a_payout_with_no_reference_still_renders(self):
        document = sales_invoice.render(one({"disbursement_reference_number": "", "bank_trace_id": ""}))
        assert document.startswith(b"%PDF-1.4")

    def test_the_filename_is_the_invoice_number(self):
        assert sales_invoice.filename(one()) == "AWS-20260924-a0b1.pdf"


class TestPdfWriter:
    """The dependency-free writer underneath. Small enough to hold to its edges."""

    def test_wrapping_keeps_every_line_inside_the_width(self):
        text = " ".join(["Article 9a of Regulation 282/2011"] * 6)
        for line in pdf.wrap(text, 80, 8.5):
            assert pdf.text_width(line, 8.5) <= 80 * pdf.MM

    def test_an_overlong_word_is_left_whole_rather_than_split(self):
        """Hyphenating an invoice id or a legal reference makes it unreadable."""
        assert pdf.wrap("EUINEE26-00000", 5, 10) == ["EUINEE26-00000"]

    def test_digits_are_all_one_width_so_a_money_column_lines_up(self):
        assert pdf.text_width("1111", 10) == pdf.text_width("8888", 10)

    def test_string_literals_escape_the_three_characters_that_break_a_pdf(self):
        page = pdf.Page()
        page.text(10, 10, r"a (b) \c")
        assert rb"a \(b\) \\c" in page.stream()

    def test_estonian_characters_survive_the_encoding(self):
        page = pdf.Page()
        page.text(10, 10, "Perfsys OÜ, Sõpruse pst")
        stream = page.stream()
        assert "Ü".encode("cp1252") in stream
        assert "õ".encode("cp1252") in stream

    def test_the_xref_offsets_point_at_their_objects(self):
        """The table stores byte offsets, so an off-by-one here is a file no
        reader will open — and nothing else in the suite would notice."""
        document = pdf.render(pdf.Page())
        start = int(document.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
        table = document[start:].split(b"\n")
        assert table[0] == b"xref"
        # [1] is the subsection header, [2] the mandatory free entry for object
        # 0; object 1's offset is the first one this file actually computed.
        for index, entry in enumerate(table[3:9], start=1):
            offset = int(entry.split()[0])
            assert document[offset:].startswith(b"%d 0 obj" % index)

    def test_text_is_positioned_from_the_top_even_though_pdf_is_not(self):
        page = pdf.Page()
        page.text(0, 0, "top")
        assert b"0.00 %.2f Td" % pdf.PAGE_HEIGHT in page.stream()


class TestStableNumbering:
    """A number must be a function of the payout, not of the batch it arrives in.

    These invoices are raised after the watermark is saved and are never retried,
    so a number that moves is a number already sent to the accountant under a
    different value. A positional `-2` suffix cannot hold that: whichever
    same-date payout the current snapshot ranks first takes the bare number, and
    which payouts the snapshot contains depends on when each one landed.
    """

    def test_a_payout_keeps_its_number_whichever_delivery_announces_it(self):
        """The 15–32 h feed lag puts rows inserted either side of a nightly
        cutoff into different deliveries — the two 2026-07-13 payouts were
        inserted 13 h apart. So the same payout is numbered once against a
        snapshot holding only itself and again against one holding both."""
        first, second = payout_rows("f0a1b2c3d4e5"), payout_rows("0a1b2c3d4e5f")
        alone = sales_invoice.invoices_for(first)[0]["number"]

        # `0a1b…` sorts ahead of `f0a1…`, which is what took the bare number away.
        both = sales_invoice.invoices_for(first + second, first)[0]["number"]
        assert both == alone

    def test_a_declined_payout_changes_nobody_else_s_number(self):
        """A refund or balance adjustment raises no invoice. Under a counter it
        still took a slot, pushing the real invoice on that date to `-2` and
        moving it back the moment the two stopped arriving together."""
        refund = [
            dict(PAYOUT, billing_event_id="0000aaaabbbb", amount="-50.000000"),
            dict(FEE, billing_event_id="0000aaaabbbc", disbursement_billing_event_id="0000aaaabbbb"),
        ]
        real = payout_rows("c3d4e5f6a7b8")
        assert [i["number"] for i in sales_invoice.invoices_for(refund + real)] == [
            "AWS-20260924-c3d4"
        ]
        assert sales_invoice.invoices_for(real)[0]["number"] == "AWS-20260924-c3d4"

    def test_announcing_nothing_raises_nothing(self):
        assert sales_invoice.invoices_for(payout_rows("a0b1c2d3e4f5"), []) == []

    def test_a_replay_in_any_order_gives_the_same_invoices(self):
        everything = payout_rows("b2c3d4e5f607") + payout_rows("a0b1c2d3e4f5")
        first = [i["number"] for i in sales_invoice.invoices_for(everything)]
        second = [i["number"] for i in sales_invoice.invoices_for(list(reversed(everything)))]
        assert first == second == ["AWS-20260924-a0b1", "AWS-20260924-b2c3"]

    def test_a_resettled_payout_is_invoiced_once(self):
        """AWS fills `bank_trace_id` in when the transfer settles, which appends
        another version of the same `billing_event_id`. Undeduplicated, the
        snapshot grouped that payout twice and raised two invoices for it."""
        original = payout_rows("a0b1c2d3e4f5")
        settled = [
            dict(row, bank_trace_id="6000000T0001", insert_date="2026-09-26T01:00:00Z")
            for row in original
        ]
        built = sales_invoice.invoices_for(original + settled, settled)
        assert [i["number"] for i in built] == ["AWS-20260924-a0b1"]
        assert built[0]["gross"] == 1200.00


class TestVatNoteFollowsTheRate:
    def test_a_zero_rated_invoice_says_so(self):
        assert vat_note_for("AWS_EUROPE", 0).startswith("VAT 0%")
        assert "outside the scope" in vat_note_for("AWS_EUROPE", 0)

    def test_a_charged_invoice_does_not_still_claim_zero(self):
        """`InvoiceVatRate` exists for exactly this case, and it was the one
        setting that produced a document charging VAT and declaring none."""
        note = vat_note_for("AWS_EUROPE", 0.24)
        assert "VAT 0%" not in note
        assert "24%" in note

    def test_the_rendered_document_agrees_with_its_totals(self, monkeypatch):
        monkeypatch.setattr(sales_invoice, "VAT_RATE", 0.24)
        document = sales_invoice.render(one())
        assert b"VAT 0%" not in document
        assert b"288,00" in document and b"1 488,00" in document


def vat_note_for(broker, rate):
    return sales_invoice.vat_note(broker, rate)


class TestTheVatNoteIsTheSellersLaw:
    """A VAT note is a legal assertion about where the seller is registered, so
    it is configuration and the module declines without it.

    It was a literal naming Estonia for a year: right for the operator who wrote
    it, and silently wrong for anyone else who deployed this — a German seller's
    invoice declaring itself outside the scope of *Estonian* VAT under a German
    VAT number. Nothing failed and nothing logged. Declining to issue is the
    recoverable failure; a confidently wrong legal assertion is not.
    """

    def test_an_unconfigured_jurisdiction_raises_no_invoices(self, monkeypatch):
        monkeypatch.delenv("INVOICE_JURISDICTION", raising=False)
        monkeypatch.delenv("INVOICE_VAT_NOTE", raising=False)
        reloaded = importlib.reload(sales_invoice)
        try:
            assert reloaded.VAT_NOTE == ""
            assert reloaded.invoices_for(rows()) == []
        finally:
            monkeypatch.undo()
            importlib.reload(sales_invoice)

    def test_an_unknown_jurisdiction_raises_no_invoices(self, monkeypatch):
        """`DE` ships no note, so a German seller gets silence and a log line
        rather than Estonia's."""
        monkeypatch.setenv("INVOICE_JURISDICTION", "DE")
        monkeypatch.delenv("INVOICE_VAT_NOTE", raising=False)
        reloaded = importlib.reload(sales_invoice)
        try:
            assert reloaded.invoices_for(rows()) == []
        finally:
            monkeypatch.undo()
            importlib.reload(sales_invoice)

    def test_a_note_of_your_own_is_enough_without_a_shipped_jurisdiction(self, monkeypatch):
        monkeypatch.setenv("INVOICE_JURISDICTION", "DE")
        monkeypatch.setenv("INVOICE_VAT_NOTE", "Reverse charge under section 13b UStG.")
        reloaded = importlib.reload(sales_invoice)
        try:
            built = reloaded.invoices_for(rows())
            assert len(built) == 1
            document = reloaded.render(built[0])
            assert b"13b UStG" in document
            assert b"Estonian" not in document
        finally:
            monkeypatch.undo()
            importlib.reload(sales_invoice)

    def test_the_shipped_estonian_note_still_reaches_the_document(self):
        assert b"outside the scope of Estonian VAT" in sales_invoice.render(one())

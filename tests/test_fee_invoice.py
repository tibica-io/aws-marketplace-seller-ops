"""AWS's listing fee restated as a purchase invoice.

The entries are the shape `month_end.fees()` produces, with invented ids. The
two that matter are an EU fee assessed in a different currency from the one it
was billed in, and a US fee with no VAT and a commercial twin.
"""

import fee_invoice
import pytest

EU_FEE = {
    "invoice": "EUINEE26-00000",
    "date": "2026-10-01",
    "entity": "AWS EMEA SARL",
    "estonian_vat": True,
    "currency": "USD",
    "fee": "86.19",
    "vat": "17.28",
    "total": "103.47",
    "filing_currency": "EUR",
    "filing_total": "89.28",
    "filing_vat": "17.28",
    "commercial": "",
    "agreement": "agmt-0000000001",
    "account": "",
}
US_FEE = {
    "invoice": "IINEE26-0000",
    "date": "2026-10-03",
    "entity": "Amazon Web Services, Inc.",
    "estonian_vat": False,
    "currency": "USD",
    "fee": "36.00",
    "vat": "0.00",
    "total": "36.00",
    "filing_currency": "USD",
    "filing_total": "36.00",
    "filing_vat": "0.00",
    "commercial": "2800000000",
    "agreement": "",
    "account": "",
}


class TestAmounts:
    def test_the_filing_figures_win(self):
        """The euro amount is the one reclaimed; the dollar one is on the face."""
        assert fee_invoice.amounts(EU_FEE) == ("EUR", 72.00, 17.28, 89.28)

    def test_a_fee_with_no_vat_is_all_net(self):
        assert fee_invoice.amounts(US_FEE) == ("USD", 36.00, 0.00, 36.00)

    def test_an_unparseable_amount_does_not_raise(self):
        assert fee_invoice.amounts(dict(US_FEE, filing_total="", filing_vat=None)) == (
            "USD",
            0.0,
            0.0,
            0.0,
        )


class TestEntity:
    @pytest.mark.parametrize(
        "entry,expected", [(EU_FEE, "AWS_EUROPE"), (US_FEE, "AWS_INC")]
    )
    def test_the_estonian_vat_flag_picks_the_supplier(self, entry, expected):
        assert fee_invoice.entity_key(entry) == expected

    def test_the_eu_supplier_is_the_branch_that_charged_the_vat(self):
        """The opposite of our invoices *to* AWS, where the SARL is the customer.

        The branch is the one with the Estonian registration, and that
        registration is what makes the VAT deductible.
        """
        block = fee_invoice.SUPPLIERS["AWS_EUROPE"]
        assert block[0] == "Amazon Web Services EMEA SARL Eesti filiaal"
        assert any("EE102528066" in line for line in block)


class TestRenderedDocument:
    def test_it_is_a_single_page_pdf(self):
        document = fee_invoice.render(EU_FEE)
        assert document.startswith(b"%PDF-1.4")
        assert b"/Count 1" in document
        assert document.rstrip().endswith(b"%%EOF")

    def test_the_figures_a_booking_needs_are_on_it(self):
        document = fee_invoice.render(EU_FEE)
        for figure in (b"72,00", b"17,28", b"89,28"):
            assert figure in document

    def test_the_billing_currency_is_explained_rather_than_dropped(self):
        """103.47 appears on AWS's own document, so a reader holding it has to
        be able to see why this one says 89.28."""
        assert b"103,47" in fee_invoice.render(EU_FEE)

    def test_a_single_currency_fee_says_nothing_about_conversion(self):
        assert b"filing currency" not in fee_invoice.render(US_FEE)

    def test_it_declares_what_it_is(self):
        """It must not read as AWS's own document: that one exists, is in the
        pack under `fees/`, and is the tax document. Two indistinguishable
        papers for one charge is how a charge gets booked twice."""
        assert b"Restatement of AWS invoice" in fee_invoice.render(EU_FEE)

    def test_the_commercial_twin_is_a_cross_reference(self):
        assert b"AWS commercial invoice: 2800000000" in fee_invoice.render(US_FEE)

    def test_each_entity_gets_its_own_vat_note(self):
        assert b"Deductible as input tax" in fee_invoice.render(EU_FEE)
        assert b"reverse charge" in fee_invoice.render(US_FEE)

    def test_the_filename_is_the_invoice_id(self):
        assert fee_invoice.filename(EU_FEE) == "EUINEE26-00000.pdf"

"""AWS's listing fee restated as a purchase invoice.

The entries are the shape `month_end.fees()` produces, with invented ids. The
two that matter are an EU fee assessed in a different currency from the one it
was billed in, and a US fee with no VAT and a commercial twin.
"""

import importlib

import fee_invoice
import pytest
import sales_invoice

EU_FEE = {
    "invoice": "EUINEE26-00000",
    "date": "2026-10-01",
    "entity": "AWS EMEA SARL",
    "eu_vat": True,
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
    "eu_vat": False,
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
    def test_the_eu_vat_flag_picks_the_supplier(self, entry, expected):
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


class TestJurisdictionIsConfiguration:
    """AWS EMEA SARL bills from the seller's own member state, so the Estonian
    establishment is one jurisdiction's answer and not a constant.

    Keyed on the EU flag alone, a German seller's restatement named AWS's
    Estonian branch and `EE102528066` as the supplier of a 19%-German-VAT
    supply. The figures were right and only the identity was wrong, on the one
    document in the pack that exists to be posted to the books.
    """

    def test_a_jurisdiction_with_no_establishment_block_renders_nothing(self, monkeypatch):
        monkeypatch.setitem(fee_invoice.SUPPLIERS, "AWS_EUROPE", [])
        assert fee_invoice.renderable(EU_FEE) is False

    def test_a_jurisdiction_with_no_note_renders_nothing(self, monkeypatch):
        monkeypatch.setitem(fee_invoice.NOTES, "AWS_EUROPE", "")
        assert fee_invoice.renderable(EU_FEE) is False

    def test_the_us_side_is_judged_separately(self, monkeypatch):
        """An unconfigured EU establishment must not withdraw the AWS Inc.
        restatement: that supplier is Seattle for everybody."""
        monkeypatch.setitem(fee_invoice.SUPPLIERS, "AWS_EUROPE", [])
        assert fee_invoice.renderable(US_FEE) is True

    def test_a_configured_jurisdiction_renders(self):
        assert fee_invoice.renderable(EU_FEE) is True
        assert fee_invoice.renderable(US_FEE) is True

    def test_a_german_seller_never_sees_the_estonian_establishment(self, monkeypatch):
        """The regression itself, driven through configuration rather than by
        patching the table — patching it would pass against the bug too, since
        the old code read the same dict.

        Re-imported under `INVOICE_JURISDICTION=DE`, nothing Estonian may
        survive into the module, and with no `DE` notes shipped the restatement
        must decline rather than fall back to somebody else's registration.
        """
        monkeypatch.setenv("INVOICE_JURISDICTION", "DE")
        importlib.reload(sales_invoice)
        reloaded = importlib.reload(fee_invoice)
        try:
            assert reloaded.SUPPLIERS["AWS_EUROPE"] == []
            assert reloaded.NOTES["AWS_EUROPE"] == ""
            assert reloaded.renderable(EU_FEE) is False
        finally:
            monkeypatch.undo()
            importlib.reload(sales_invoice)
            importlib.reload(fee_invoice)

    def test_a_german_seller_who_configures_their_own_block_gets_it(self, monkeypatch):
        monkeypatch.setenv("INVOICE_JURISDICTION", "DE")
        monkeypatch.setenv(
            "INVOICE_FEE_EU_SUPPLIER",
            "Amazon Web Services EMEA SARL|Munich, Germany|VAT number: DE000000000",
        )
        monkeypatch.setenv("INVOICE_FEE_EU_NOTE", "German VAT, deductible as input tax.")
        importlib.reload(sales_invoice)
        reloaded = importlib.reload(fee_invoice)
        try:
            document = reloaded.render(EU_FEE)
            assert b"DE000000000" in document
            assert b"EE102528066" not in document
        finally:
            monkeypatch.undo()
            importlib.reload(sales_invoice)
            importlib.reload(fee_invoice)

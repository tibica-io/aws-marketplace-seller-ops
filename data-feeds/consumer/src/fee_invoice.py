"""AWS's listing fee, restated as a purchase invoice to us.

A listing fee is a supply *to* Perfsys: AWS withholds it from the payout and
bills it back on its own document. For an EU fee that document carries Estonian
VAT, which is deductible input tax — but only against a purchase invoice the
books actually hold, and the netting means no payment ever leaves the bank to
anchor one.

So the pack renders one page per fee invoice, in the shape the books want: AWS
as supplier, Perfsys as customer, one line for the listing fee service, the VAT
broken out, and the total. It is the counterpart to `sales_invoice.py`, which
does the same thing from the other direction.

**These are restatements and say so on the page.** The document a tax authority
wants is AWS's own invoice, and we have it — `invoicing:GetInvoicePDF` serves
every fee invoice addressed to this account and the pack already attaches them
under `fees/`. Rendering a page that looked like AWS's would be a second
document for one charge with nothing to tell them apart, and the obvious way for
a charge to be booked twice. The provenance line names the AWS invoice this
restates, and `pack_folder` keeps the two sets in separate folders.

**The figures are the filing ones where AWS gives them.** A fee invoice is
billed in one currency and assessed in another — USD 103.47 on the face,
EUR 89.28 payable, EUR 17.28 of VAT — and the figure reclaimed is the euro one.
`month_end.fees()` has already resolved that pair, falling back to the billing
currency when AWS states no filing total, so this module just prints what it is
handed and labels the billing amount underneath when the two differ.
"""

import pdf
import sales_invoice
import settings

DESCRIPTION = "AWS Marketplace listing fee service"

# **AWS EMEA SARL bills from the member state the seller is in, not from
# Estonia.** `month_end.EU_ENTITY_PREFIX` matches "Amazon Web Services EMEA" in
# every one of them, so keying this block on that flag alone produced, for a
# German seller, a purchase invoice naming AWS's *Estonian* branch and Estonian
# VAT number as the supplier of a 19%-German-VAT supply. The figures were right
# and only the identity was wrong, which is the shape of error nobody re-checks
# — and this document exists to be posted to the books as the input-VAT voucher.
#
# So the EU establishment is configuration, keyed by the seller's jurisdiction.
# `AWS_INC` is not: Amazon Web Services, Inc. bills from Seattle whoever you are,
# and that address is on the face of every invoice it issues.
EU_SUPPLIERS = {
    "EE": [
        "Amazon Web Services EMEA SARL Eesti filiaal",
        "Sõpruse pst 145, Kristiine linnaosa, Tallinn, Harju maakond 13425, Estonia",
        "Registry code: 16527376",
        "VAT number: EE102528066",
    ],
}

SUPPLIERS = {
    "AWS_EUROPE": (
        settings.lines("INVOICE_FEE_EU_SUPPLIER")
        or EU_SUPPLIERS.get(sales_invoice.JURISDICTION, [])
    ),
    "AWS_INC": [
        "Amazon Web Services, Inc.",
        "410 Terry Avenue North, Seattle, WA 98109-5210, USA",
    ],
}

# The deductibility note is tax law too, and the reverse charge on the `AWS_INC`
# side is an EU mechanism — a US seller buying from a US supplier accounts for
# nothing of the kind. Both are therefore the seller's to state.
EU_NOTES = {
    "EE": (
        "Estonian VAT charged by the Estonian establishment of Amazon Web Services "
        "EMEA SARL, VAT no. EE102528066. Deductible as input tax."
    ),
}

NON_EU_NOTES = {
    "EE": (
        "No VAT charged: the supplier is established outside the European Union. "
        "Account for this fee under the reverse charge."
    ),
}

NOTES = {
    "AWS_EUROPE": (
        settings.get("INVOICE_FEE_EU_NOTE")
        or EU_NOTES.get(sales_invoice.JURISDICTION, "")
    ),
    "AWS_INC": (
        settings.get("INVOICE_FEE_NON_EU_NOTE")
        or NON_EU_NOTES.get(sales_invoice.JURISDICTION, "")
    ),
}


def entity_key(entry):
    """`AWS_EUROPE` or `AWS_INC`, from the invoicing entity on the summary.

    `month_end.fees()` has already decided which entity charged EU VAT, and that
    flag is the same split. Reading it rather than re-parsing the entity name
    keeps one answer in one place.
    """
    return "AWS_EUROPE" if entry.get("eu_vat") else "AWS_INC"


def renderable(entry):
    """Whether this fee's restatement can be issued at all.

    An entry whose jurisdiction supplies no establishment block or no note is
    skipped rather than printed with somebody else's. The pack still carries
    AWS's own invoice for the charge under `fees/`, which is the document a tax
    authority wants; what is lost is the posting copy, and losing it is
    recoverable in a way that filing a misattributed one is not.
    """
    key = entity_key(entry)
    return bool(SUPPLIERS[key] and NOTES[key])


def amounts(entry):
    """`(currency, net, vat, total)` — the filing figures, else the billing ones.

    `month_end.fees()` guarantees `filing_currency` and `filing_total` move
    together, so an invoice AWS assesses in euros is never printed as the dollar
    amount relabelled.
    """
    currency = entry.get("filing_currency") or entry.get("currency") or ""
    total = _number(entry.get("filing_total"))
    vat = _number(entry.get("filing_vat"))
    return currency, round(total - vat, 2), vat, total


def _number(value):
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def filename(entry):
    return f"{entry['invoice']}.pdf"


def render(entry):
    """One fee invoice as a one-page PDF."""
    key = entity_key(entry)
    currency, net, vat, total = amounts(entry)
    page = pdf.Page()
    left, right, y = 20.0, 190.0, 22.0

    page.text(left, y, "Supplier", size=8, font=pdf.BOLD)
    y += 4.6
    for index, line in enumerate(SUPPLIERS[key]):
        page.text(left, y, line, size=9.5, font=pdf.BOLD if index == 0 else pdf.REGULAR)
        y += 4.6
    y += 3

    page.text(left, y, "Customer", size=8, font=pdf.BOLD)
    y += 4.6
    for index, line in enumerate(sales_invoice.SUPPLIER):
        page.text(left, y, line, size=9.5, font=pdf.BOLD if index == 0 else pdf.REGULAR)
        y += 4.6
    y += 8

    page.text(left, y, f"Invoice No. {entry['invoice']}", size=13, font=pdf.BOLD)
    page.text_right(right, y, f"Date: {entry['date']}", size=10)
    y += 10

    page.rule(left, y, right)
    y += 5
    page.text(left, y, "Description", size=9, font=pdf.BOLD)
    page.text_right(right, y, f"Amount, {currency}", size=9, font=pdf.BOLD)
    y += 3
    page.rule(left, y, right)
    y += 6.5

    page.text_right(right, y, sales_invoice.money(net), size=10)
    y = page.paragraph(left, y, DESCRIPTION, right - left - 35, size=10, leading=5)

    detail = []
    if entry.get("agreement"):
        detail.append(f"Against agreement {entry['agreement']}")
    if entry.get("commercial"):
        # The twin is a cross-reference, never the document: it states on its own
        # face that it is not a VAT invoice, and the feed records the charge
        # under it, so a reader holding one id needs the other.
        detail.append(f"AWS commercial invoice: {entry['commercial']}")
    for line in detail:
        page.text(left + 4, y, line, size=8.5)
        y += 4.4
    y += 3

    page.rule(left, y, right)
    y += 6
    page.text_right(right - 30, y, "Total excluding VAT", size=10)
    page.text_right(right, y, sales_invoice.money(net), size=10)
    y += 5.5
    page.text_right(right - 30, y, "VAT", size=10)
    page.text_right(right, y, sales_invoice.money(vat), size=10)
    y += 5.5
    page.text_right(right - 30, y, f"Total, {currency}", size=11, font=pdf.BOLD)
    page.text_right(right, y, sales_invoice.money(total), size=11, font=pdf.BOLD)
    y += 10

    y = page.paragraph(left, y, NOTES[key], right - left, size=8.5)
    y += 6

    page.text(left, y, "Settlement", size=9, font=pdf.BOLD)
    y += 5.5
    page.text(
        left,
        y,
        "Settled by netting: withheld by AWS from the related marketplace payout.",
        size=9,
    )
    y += 5.8

    billing_currency = entry.get("currency") or ""
    if billing_currency and billing_currency != currency:
        # The reason the two figures differ at all, stated rather than left for
        # the reader to work out from a rate they do not have.
        page.text(
            left,
            y,
            f"Billed by AWS as {sales_invoice.money(_number(entry.get('total')))} "
            f"{billing_currency}; the amounts above are the filing currency AWS "
            "assessed the VAT in.",
            size=8.5,
        )
        y += 4.4

    y += 8
    y = page.paragraph(
        left,
        y,
        f"Restatement of AWS invoice {entry['invoice']} for bookkeeping, generated "
        "from AWS's own invoicing records. The tax document is AWS's invoice of "
        "that number, filed alongside this one.",
        right - left,
        size=8,
    )
    return pdf.render(page)

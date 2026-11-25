"""The invoice we owe AWS for a payout, raised the moment the payout lands.

AWS never invoices on our behalf to *us*: it deems the sale to the end buyer to
be its own under Article 9a of Regulation 282/2011, pays us the proceeds net of
its listing fee, and bills that fee back separately. Nothing in that chain
produces the document our own books need — an invoice from us to AWS for what we
supplied. Until now that was written by hand, monthly, from the bank statement.

**The invoice is for what the bank received, and the deductions are line items.**
A payout of USD 1,155.36 is a USD 1,200.00 sale with a USD 36.00 fee and USD 8.64
of VAT on that fee withheld at source. All three figures are on the document: the
sale is the first line, the fee and its VAT are negative lines beneath it, and
the total is the 1,155.36 that actually arrived. So the invoice reconciles to the
bank statement by construction, and AWS's fee invoice is visibly settled by
netting rather than left looking unpaid — which is what the accountant found
across seven months: 28 purchase invoices with no matching payment.

**This replaced an invoice for the gross, on 2026-11-25.** That version put
1,200.00 in the total and carried the deductions in a settlement block below it.
It reconciled just as well arithmetically, and it meant the figure on our invoice
never matched the figure on the bank line, which is the first thing anyone
matching the two looks at.

**The customer is decided by `broker_id`, never by currency.** The two are
independent: of 128 payouts in the feed, 84 are USD through AWS Inc., 32 USD
through AWS Europe, 8 EUR through AWS Inc. and 4 EUR through AWS Europe. Keying
on the currency would address 32 payouts carrying Estonian VAT on the fee to the
US entity, and 8 that AWS Inc. handled to Luxembourg. `broker_id` names the legal
entity that actually transacted, and the fee invoice it issued agrees with it on
every payout in the history. The invoice is denominated in whatever currency the
payout arrived in.

**An EU supply is reverse charged, which is why the customer's VAT number is
mandatory.** `AWS_EUROPE` invoices are addressed to Amazon Web Services EMEA SARL
in Luxembourg and zero-rated under Article 44 of Directive 2006/112/EC, with the
customer accounting for the VAT. A reverse charge needs the customer's VAT number
on the face of the invoice, so `INVOICE_CUSTOMER_EU_VAT` is required and an EU
invoice **raises nothing at all** while it is empty. Note AWS's own fee invoices
never show that number — `EUINEE26-85580` carries only `EE102528066`, its Estonian
branch — so it has to be confirmed against VIES and configured by hand. `AWS_INC`
invoices need no such number: the customer is established outside the EU and the
supply is outside the scope of Estonian VAT.

`VAT_RATE` and `VAT_INCLUSIVE` remain for a determination that charges Estonian
VAT on these supplies after all. They apply to the **net** total, which is the
consideration now invoiced, and both default to off.

**The number is derived from the payout alone**, not from a counter. A counter
would have to be the only allocator of invoice numbers, and it is not — invoices
are also raised by hand for revenue that never came through the marketplace, and
three of one August's nine were exactly that. A derived number cannot collide
with a sequence it does not participate in. It is also idempotent: replaying a
delivery regenerates the same number for the same payout rather than burning the
next one.

**The date alone is not enough, and nothing about the payout's timing is.** Two
payouts land on one date often enough to matter — twice in five months — and the
2026-07-13 pair carries the *same* `action_date` down to the second, so neither a
finer timestamp nor a tie-break by position can separate them. A positional
suffix is worse than useless here: it is a function of the snapshot, so a payout
announced alone takes the bare number and a same-date payout arriving in a later
delivery can be ranked ahead of it and given that number a second time. The
discriminator therefore has to be intrinsic to the payout, and `billing_event_id`
is the only thing that is. Its first four characters go on every number, so one
payout has one number whatever else the delivery contains.

Note `bank_trace_id` is **not** usable as part of that number. AWS fills it in
when the transfer settles, which is after the row is written: the two most recent
payouts in the feed carry an empty one. `disbursement_reference_number` is
present on every payout from 2025-09 onward and goes on the invoice face instead.
"""

import cards
import feeds
import lookups
import pdf
import settings

SELLER_REVENUE = "SELLER_REV_SHARE"
LISTING_FEE = "AWS_REV_SHARE"
FEE_TAX = "AWS_TAX_SHARE"

EU_BROKER = "AWS_EUROPE"

# A configuration document carries JSON, but the environment override of any
# setting is a string, so both spellings of "on" have to be understood.
TRUE_VALUES = ("1", "true", "yes", "on")

# Zero until a tax determination says otherwise. See the module note: the VAT in
# the payout decomposition is AWS's on AWS's fee, and ours is a separate question
# that configuration answers rather than this file.
VAT_RATE = float(settings.get("INVOICE_VAT_RATE") or 0)

# Whether that rate sits inside the gross or is added to it. Inclusive is the
# only form that keeps the settlement block reconciling, because AWS has already
# paid the gross less its fee and will not pay VAT added afterwards.
VAT_INCLUSIVE = (settings.get("INVOICE_VAT_INCLUSIVE") or "").strip().lower() in TRUE_VALUES

NUMBER_PREFIX = settings.get("INVOICE_NUMBER_PREFIX") or "AWS"

# Payment instructions are optional because these invoices record a transfer that
# has already happened — the payout is what triggers them. Supplied as
# configuration so bank details stay out of the repository.
BANK_DETAILS = settings.lines("INVOICE_BANK_DETAILS")

# Our own legal identity: name and registry code, address, VAT number. Held in
# configuration because it is the operator's, not the code's. Empty raises no
# invoices at all — a document with no issuer is not an invoice.
SUPPLIER = settings.lines("INVOICE_SUPPLIER")

# Who signs. Configuration for the same reason the supplier is: a person's name
# is the operator's, and this one sat in the source as a literal while the entity
# above was already being read from SSM. Empty prints the signature rule alone.
SIGNATORY = settings.get("INVOICE_SIGNATORY")

# Which AWS entity a sale transacted through is the buyer's tax jurisdiction
# deciding, not us, and both are live in the same month. `broker_id` on the
# payout names it.
CUSTOMERS = {
    # The SARL itself, not its Estonian branch. Both have been in this position:
    # the branch was put here on 2026-11-21 because AWS quotes only its Estonian
    # VAT number, which made the document an EE→EE domestic supply declaring 0%
    # with no exemption to cite. Addressing the SARL is what makes the Article 44
    # reverse charge the treatment, and it needs the SARL's own VAT number, which
    # appears on none of AWS's paperwork and is configured instead.
    EU_BROKER: [
        "Amazon Web Services EMEA SARL",
        "38 Avenue John F. Kennedy, L-1855 Luxembourg",
        "R.C.S. Luxembourg: B186284",
    ],
    "AWS_INC": [
        "Amazon Web Services, Inc.",
        "410 Terry Avenue North, Seattle, WA 98109-5210, USA",
    ],
}

# The customer's VAT number, for the EU entity only. Configuration rather than a
# literal because it is not on anything AWS sends us and has to be verified
# before it is relied on. Empty raises no EU invoices: a reverse charge with no
# customer registration on the face of the invoice is not a reverse charge.
EU_CUSTOMER_VAT = settings.get("INVOICE_CUSTOMER_EU_VAT").strip()


def customer_block(broker):
    """The customer's name and address, with the EU VAT number when there is one."""
    lines = list(CUSTOMERS.get(broker, CUSTOMERS["AWS_INC"]))
    if broker == EU_BROKER and EU_CUSTOMER_VAT:
        lines.append(f"VAT number: {EU_CUSTOMER_VAT}")
    return lines

# Each note has to state the ground for not charging, and the ground differs by
# entity. The EU one used to cite Article 9a, which explains why AWS invoices the
# *end buyer* in its own name and says nothing about our supply to AWS — the
# accountant read the document on 2026-11-20 and said exactly that.
VAT_NOTES = {
    EU_BROKER: (
        # An em dash here renders as a gap: `pdf.py` encodes WinAnsi and drops
        # what it cannot map, so the punctuation on a legal note stays ASCII.
        "VAT 0%. Reverse charge: the customer accounts for the VAT under Article 44 "
        "of Directive 2006/112/EC (pöördmaksustamine). The supply to the end customer "
        "is separately invoiced by AWS in its own name under Article 9a of Regulation "
        "282/2011."
    ),
    "AWS_INC": (
        "VAT 0%. The customer is established outside the European Union, so the supply "
        "is outside the scope of Estonian VAT."
    ),
}


def vat_amounts(net, rate=None, inclusive=None):
    """`(taxable, vat, total)` for the amount invoiced — the figures the PDF prints.

    `net` is what AWS actually disbursed, which is the consideration this invoice
    is for. What a rate moves is which side of it the tax sits on:

    - inclusive: the net already contains the VAT, so the taxable amount is
      `net / (1 + rate)` and the total stays the net. 1,155.36 at 24% is
      931.74 plus 223.62.
    - exclusive: the VAT is added, so the taxable amount is the net and the total
      exceeds what AWS paid. 1,155.36 at 24% is 1,155.36 plus 277.29.

    At a zero rate the two agree and both return the net untouched, which is the
    state every environment is in until a determination says otherwise.
    """
    rate = VAT_RATE if rate is None else rate
    inclusive = VAT_INCLUSIVE if inclusive is None else inclusive
    if not rate:
        return net, 0.0, net
    if inclusive:
        vat = round(net - net / (1 + rate), 2)
        return round(net - vat, 2), vat, net
    vat = round(net * rate, 2)
    return net, vat, round(net + vat, 2)


def vat_note(broker, rate=None, inclusive=None):
    """The legal note under the totals, which has to agree with them.

    `VAT_NOTES` states the zero-rating these invoices normally carry. Printing it
    beside a non-zero total would be a document that charges VAT and declares
    none — and a non-zero rate is exactly the case `InvoiceVatRate` exists for,
    so the one configuration the parameter was added to support was the one that
    produced a contradictory invoice.

    A charged note names the establishment and says where the VAT sits. The
    second half is not decoration: at a given total, inclusive and exclusive are
    different amounts of tax, and a reader cannot tell which was meant from the
    figures alone.
    """
    rate = VAT_RATE if rate is None else rate
    inclusive = VAT_INCLUSIVE if inclusive is None else inclusive
    if not rate:
        return VAT_NOTES.get(broker, VAT_NOTES["AWS_INC"])

    placement = (
        "The amounts shown are VAT inclusive: AWS has already settled this payout, "
        "so no VAT is added for AWS to pay separately."
        if inclusive
        else "VAT is added to the invoice amount, which therefore exceeds the sum "
        "AWS disbursed against this sale."
    )
    if broker == EU_BROKER:
        registration = (
            f", VAT no. {EU_CUSTOMER_VAT}" if EU_CUSTOMER_VAT else ""
        )
        return (
            f"VAT {rate * 100:.0f}% charged to Amazon Web Services EMEA SARL"
            f"{registration}, in place of the Article 44 reverse charge this supply "
            f"otherwise carries. {placement}"
        )
    return (
        f"VAT {rate * 100:.0f}% charged as set by InvoiceVatRate. This overrides "
        "the zero-rating this supply otherwise carries; confirm the treatment "
        f"before issuing. {placement}"
    )

DESCRIPTION = "Software development services supplied through AWS Marketplace"

# A payout's components must reconstruct the payout. They always have, across
# every payout in the feed's history, but an invoice built from a decomposition
# that does not add up would be quietly wrong in the one direction nobody checks.
TOLERANCE = 0.01


def _amount(row):
    try:
        return abs(float(row.get("amount") or 0))
    except (TypeError, ValueError):
        return 0.0


def _sum(rows, transaction_type, side):
    return sum(
        _amount(row)
        for row in rows
        if (row.get("transaction_type") or "").strip() == transaction_type
        and (row.get("charge_side") or "").strip() == side
    )


def money(value):
    """`1200.0` -> `1 200,00`, the format the invoices have always used."""
    text = f"{abs(value):,.2f}".replace(",", " ").replace(".", ",")
    return f"-{text}" if value < 0 else text


def _payout_date(parent, children):
    """The day the money moved, which dates the invoice and names it.

    `action_date` is the disbursement's own stamp. A payout with none falls back
    to its lines' invoice date rather than to today: an invoice must not change
    its number because a delivery was replayed a day later.
    """
    for candidate in (parent.get("action_date"), parent.get("invoice_date")):
        if (candidate or "").strip():
            return candidate[:10]
    for row in children:
        if (row.get("invoice_date") or "").strip():
            return row["invoice_date"][:10]
    return ""


def number_for(date, parent):
    """`AWS-20260924-88ca` — the payout's date and the head of its own id.

    Both halves are read off the payout itself, so the number survives being
    computed from a delivery that knows about other payouts, from one that does
    not, and from a replay of either. Nothing positional goes in it: see the
    module note for the same-second pair that rules out every alternative.
    """
    discriminator = (parent.get("billing_event_id") or "").strip()[:4]
    stem = f"{NUMBER_PREFIX}-{date.replace('-', '')}"
    return f"{stem}-{discriminator}" if discriminator else stem


def invoice_from(parent, children):
    """One payout and its lines -> the invoice model, or None if it will not reconcile."""
    date = _payout_date(parent, children)
    if not date:
        print("Payout carries no date, no invoice raised")
        return None

    gross = _sum(children, SELLER_REVENUE, "SELLING")
    fee = _sum(children, LISTING_FEE, "BUYING")
    fee_vat = _sum(children, FEE_TAX, "BUYING")
    net = _amount(parent)

    if not gross:
        # A refund-only or balance-adjustment disbursement. Real, and not a sale.
        print(f"Payout {date} carries no seller revenue, no invoice raised")
        return None
    if abs(gross - fee - fee_vat - net) > TOLERANCE:
        print(
            f"Payout {date} does not reconcile: gross {gross:.2f} - fee {fee:.2f} "
            f"- vat {fee_vat:.2f} != net {net:.2f}; no invoice raised"
        )
        return None

    broker = (parent.get("broker_id") or "").strip() or next(
        ((row.get("broker_id") or "").strip() for row in children if row.get("broker_id")), ""
    )
    if broker == EU_BROKER and not EU_CUSTOMER_VAT:
        # Declining is the safe failure: the payout card is still in the channel
        # and the invoice can be raised later, whereas a reverse-charge invoice
        # that does not name the customer's registration is not one.
        print(
            f"Payout {date} is an {EU_BROKER} supply and INVOICE_CUSTOMER_EU_VAT "
            "is not set, so no invoice is raised"
        )
        return None

    detailed = cards.sale_line(children)
    fee_row = next(
        (
            row
            for row in children
            if (row.get("transaction_type") or "").strip() == LISTING_FEE
        ),
        {},
    )

    # Computed from the net, which is what this invoice is for. `gross` and the
    # two deductions are still carried, because they are the line items that
    # explain how the total was arrived at.
    taxable, vat, total = vat_amounts(net)

    return {
        "number": number_for(date, parent),
        "date": date,
        "currency": (parent.get("currency") or "").strip(),
        "gross": gross,
        "fee": fee,
        "fee_vat": fee_vat,
        "net": net,
        "taxable": taxable,
        "vat": vat,
        "total": total,
        "broker": broker,
        "reference": (parent.get("disbursement_reference_number") or "").strip(),
        "bank_trace": (parent.get("bank_trace_id") or "").strip(),
        "fee_invoice": (fee_row.get("invoice_id") or "").strip(),
        "sale_invoice": (detailed.get("invoice_id") or "").strip(),
        "agreement": (detailed.get("agreement_id") or "").strip(),
        "account": (detailed.get("end_user_account_id") or "").strip(),
        "period_start": (detailed.get("usage_period_start_date") or "")[:10],
        "period_end": (detailed.get("usage_period_end_date") or "")[:10],
    }


def invoices_for(rows, announce=None):
    """Every invoice the payouts in `announce` call for, oldest first.

    `rows` is the delivery's whole snapshot and `announce` the handful of payouts
    past the watermark. The snapshot is read because a payout's component lines
    are not necessarily new themselves — `INVOICED` rows for the same sale
    usually landed days earlier — while `announce` decides what actually gets
    raised, so a redelivered partition does not re-post what already went out.

    **The snapshot is deduplicated first.** It is handed to us raw, and the feed
    is bi-temporal: a payout whose `bank_trace_id` is filled in once the transfer
    settles arrives as another version of the same `billing_event_id`.
    Undeduplicated, one payout would group twice and be invoiced twice.
    `latest_per_entity` is the same collapse every other reader of this feed
    applies, and it is why the raw snapshot never reaches `disbursement_groups`.

    Ordering is by date then number, and both are properties of the payout, so a
    replay produces the same invoices with the same numbers in the same order.
    """
    if not SUPPLIER:
        print("INVOICE_SUPPLIER is not configured: raising no sales invoices")
        return []
    groups, _ = cards.disbursement_groups(feeds.latest_per_entity(feeds.BILLING_FEED, rows))

    wanted = None
    if announce is not None:
        wanted = {(row.get("billing_event_id") or "").strip() for row in announce}

    built = []
    for parent, children in groups:
        if wanted is not None and (parent.get("billing_event_id") or "").strip() not in wanted:
            continue
        invoice = invoice_from(parent, children)
        if invoice:
            built.append(invoice)
    return sorted(built, key=lambda invoice: (invoice["date"], invoice["number"]))


def customer_name(invoice):
    """The buyer behind the sale, or the agreement id when AWS has no name.

    `lookups.customer()` falls back to a bare account id so a Slack headline is
    never empty; on an invoice that reads as a company, and roughly 47% of buyers
    have no `company_name` at all. Same rule as the CRM and the month-end pack.
    """
    try:
        name = lookups.company_name(invoice.get("account") or "")
    except Exception as error:
        print(f"Could not resolve the buyer for {invoice.get('agreement')}: {error}")
        name = ""
    return name or invoice.get("agreement") or ""


def filename(invoice):
    return f"{invoice['number']}.pdf"


def render(invoice):
    """The invoice as a one-page PDF."""
    currency = invoice["currency"]
    page = pdf.Page()
    left, right, y = 20.0, 190.0, 22.0

    if BANK_DETAILS:
        for line in BANK_DETAILS:
            page.text(left, y, line, size=8.5)
            y += 4.2
        y += 4

    page.text(left, y, "Supplier", size=8, font=pdf.BOLD)
    y += 4.6
    for index, line in enumerate(SUPPLIER):
        page.text(left, y, line, size=9.5, font=pdf.BOLD if index == 0 else pdf.REGULAR)
        y += 4.6
    y += 3

    page.text(left, y, "Customer", size=8, font=pdf.BOLD)
    y += 4.6
    for index, line in enumerate(customer_block(invoice["broker"])):
        page.text(left, y, line, size=9.5, font=pdf.BOLD if index == 0 else pdf.REGULAR)
        y += 4.6
    y += 8

    page.text(left, y, f"Invoice No. {invoice['number']}", size=13, font=pdf.BOLD)
    page.text_right(right, y, f"Date: {invoice['date']}", size=10)
    y += 10

    page.rule(left, y, right)
    y += 5
    page.text(left, y, "Description", size=9, font=pdf.BOLD)
    page.text_right(right, y, f"Amount, {currency}", size=9, font=pdf.BOLD)
    y += 3
    page.rule(left, y, right)
    y += 6.5

    # The gross sale, which the deductions below subtract from. A non-zero rate
    # is the one case where the column does not then add to the total — the
    # taxable amount is printed again under the rule, where it does.
    page.text_right(right, y, money(invoice["gross"]), size=10)
    # Wrapped short of the amount column so a longer description can never run
    # into the figure beside it.
    y = page.paragraph(left, y, DESCRIPTION, right - left - 35, size=10, leading=5)

    detail = []
    customer = customer_name(invoice)
    if customer:
        detail.append(f"Customer: {customer}")
    if invoice["period_start"] and invoice["period_end"]:
        detail.append(f"Period: {invoice['period_start']} to {invoice['period_end']}")
    if invoice["sale_invoice"]:
        # Named as AWS's document, not ours, because a bare "AWS invoice: <id>"
        # reads as a document we are withholding. It is the invoice AWS issued
        # to the buyer under Article 9a; `GetInvoicePDF` refuses it to us — the
        # accountant asked for it monthly and no answer was possible.
        detail.append(f"AWS reference: {invoice['sale_invoice']} (AWS's invoice to the buyer)")
    for line in detail:
        page.text(left + 4, y, line, size=8.5)
        y += 4.4
    y += 3

    # The deductions are line items rather than a reconciliation printed below
    # the total, so the total is the figure on the bank statement. AWS withholds
    # both at source: they are shown here because they are what the gross was
    # reduced by, and the fee invoice they settle is named under the totals.
    page.text(left, y, "Less AWS Marketplace listing fee withheld", size=10)
    page.text_right(right, y, f"-{money(invoice['fee'])}", size=10)
    y += 5.5
    if invoice["fee_vat"]:
        page.text(left, y, "Less AWS's Estonian VAT on that fee, withheld", size=10)
        page.text_right(right, y, f"-{money(invoice['fee_vat'])}", size=10)
        y += 5.5
    y += 1

    page.rule(left, y, right)
    y += 6
    if invoice["vat"]:
        page.text_right(right - 30, y, "Total excluding VAT", size=10)
        page.text_right(right, y, money(invoice["taxable"]), size=10)
        y += 5.5
        page.text_right(right - 30, y, f"VAT {VAT_RATE * 100:.0f}%", size=10)
        page.text_right(right, y, money(invoice["vat"]), size=10)
        y += 5.5
    page.text_right(right - 30, y, f"Total, {currency}", size=11, font=pdf.BOLD)
    page.text_right(right, y, money(invoice["total"]), size=11, font=pdf.BOLD)
    y += 10

    y = page.paragraph(left, y, vat_note(invoice["broker"]), right - left, size=8.5)
    y += 6

    # No arithmetic here any more: the deductions are line items above and the
    # total is already the figure that reached the bank. What is left is the
    # references a reader needs to match this against AWS's own documents and
    # against the bank line.
    page.text(left, y, "Settlement", size=9, font=pdf.BOLD)
    y += 5.5
    page.text(left, y, "Settled in full by AWS at source, net of the deductions above.", size=9)
    y += 5.8

    settled = []
    if invoice["fee_invoice"]:
        # With its own total, because the two deductions above are the fee and
        # its VAT separately and the AWS document states only their sum. Without
        # it the reader has to add 12.00 and 2.88 to recognise invoice 14.88 —
        # which the accountant did by hand, in red, before asking which document
        # the deduction belonged to.
        total = money(invoice["fee"] + invoice["fee_vat"])
        settled.append(
            f"Listing fee invoice {invoice['fee_invoice']}, total {total} "
            f"{currency}, settled by netting."
        )
    if invoice["reference"]:
        settled.append(f"AWS disbursement reference {invoice['reference']}.")
    if invoice["bank_trace"]:
        settled.append(f"Bank trace {invoice['bank_trace']}.")
    for line in settled:
        page.text(left, y, line, size=8.5)
        y += 4.4

    y += 18
    page.text(left, y, f"Supplier: {SUPPLIER[0]}", size=9.5)
    y += 12
    page.text(left, y, f"____________________  {SIGNATORY}".rstrip(), size=9.5)

    return pdf.render(page)

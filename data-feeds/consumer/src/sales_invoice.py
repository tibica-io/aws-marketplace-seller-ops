"""The invoice we owe AWS for a payout, raised the moment the payout lands.

AWS never invoices on our behalf to *us*: it deems the sale to the end buyer to
be its own under Article 9a of Regulation 282/2011, pays us the proceeds net of
its listing fee, and bills that fee back separately. Nothing in that chain
produces the document our own books need — an invoice from us to AWS for what we
supplied. Until now that was written by hand, monthly, from the bank statement.

**The invoice is for the gross sale, and what AWS withheld is reconciliation.**
A payout of USD 1,155.36 is a USD 1,200.00 sale with a USD 36.00 fee and USD 8.64
of VAT on that fee withheld at source. All three figures are on the document, but
only the sale is in the amount column: the total is 1,200.00, and the settlement
block states what AWS retained, names the fee invoice that settles by netting,
and reconciles down to the 1,155.36 the bank received.

**The deductions were line items for a fortnight, and the accountant sent it
back.** His mark on `AWS-20261002-6035`, on 2026-11-27: *"The invoice total should
be EUR 1,300.00. The EUR 39.00 AWS fee is already recorded separately."* He books
AWS's own fee invoice as a purchase invoice, so a negative fee line here deducts
it a second time — once against our revenue and once as his purchase. Revenue is
the gross, the fee is an expense, and the two must not be netted on the document
that states the revenue. Matching our total to the bank line, which is why the
deductions moved into the column on 2026-11-25, bought legibility at the cost of
understating turnover; the settlement block buys it back for free.

**There is one customer: Amazon Web Services, Inc.** Three addressees were tried
in a week — AWS's issuer footer copied verbatim, the Eesti filiaal, then the SARL
in Luxembourg — and what settled it is the bank. Every marketplace payout reaches
the Payoneer statement as `Payment from Amazon`, in both currencies and for both
brokers, with no entity on the line: seven USD lines and two EUR lines in October
2026, the same label on all nine. Nothing downstream can tell the two entities
apart, so the invoice names the one that is always correct about the counterparty
being outside the EU, and the supply is outside the scope of Estonian VAT.

The alternative was the SARL in Luxembourg with an Article 44 reverse charge, and
it is undeliverable rather than wrong: a reverse charge has to name the customer's
VAT number, AWS states that number on nothing it sends us — `EUINEE26-10005`
carries only the Estonian branch's `EE102528066` — and an unobtainable number
raises no invoices at all. Evidence does point the other way: AWS's fee invoices
for the 36 `AWS_EUROPE` payouts are issued by the Estonian branch and charge 24%
Estonian VAT. That is a question for the accountant, not for this file.

`broker_id` is still carried on the model and still shapes the fee side. What no
longer varies by it is the customer. Currency never decided it either: the two
are independent — 84 payouts are USD through AWS Inc., 32 USD through AWS Europe,
8 EUR through AWS Inc. and 4 EUR through AWS Europe — so a currency rule would
have mis-addressed 40 of 128. The invoice is denominated in whatever currency the
payout arrived in.

`VAT_RATE` and `VAT_INCLUSIVE` remain for a determination that charges Estonian
VAT on these supplies after all. They apply to the **gross**, which is the
consideration invoiced, and both default to off.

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

# **One customer, whatever the payout's `broker_id` says.** Three addressees have
# been in this position in a week — AWS's issuer footer, the Eesti filiaal, then
# the SARL in Luxembourg — and the reason it settled here is the bank. Every
# marketplace payout arrives on the Payoneer statement as `Payment from Amazon`,
# in both currencies and for both brokers, with no entity on the line at all.
# Verified against the October 2026 USD and EUR statements: seven USD lines and
# two EUR lines, the same label on all nine, differing only in funding route.
#
# `broker_id` still decides what the *fee* side looks like, and it is still on
# the invoice model — it is the customer that no longer varies.
#
# Note AWS's own fee invoices for the `AWS_EUROPE` payouts are issued by the
# Estonian branch and charge Estonian VAT, which is evidence the other way, and
# is a question for the accountant rather than for this file. What decided it
# here is that the Luxembourg route needs a VAT number AWS states nowhere, and
# an unobtainable number raises no invoices at all.
CUSTOMER = [
    "Amazon Web Services, Inc.",
    "410 Terry Avenue North, Seattle, WA 98109-5210, USA",
]


def customer_block(broker=None):
    """The customer's name and address. `broker` is accepted and ignored."""
    return list(CUSTOMER)


# **A VAT note is the law where the seller is registered, so it cannot be a
# literal in a repository anyone can deploy.** It sat here as one for a year,
# naming Estonia, which was right for the operator who wrote it and silently
# wrong for everybody else: a German seller's invoice would have declared itself
# outside the scope of *Estonian* VAT under a German VAT number, and a US
# seller's domestic supply would have cited an EU place-of-supply rule. Nothing
# failed, nothing logged, and the document went to an accountant.
#
# So the note is configuration. `JURISDICTION` is the shorthand — one key naming
# a tax regime this file knows a note for — and `INVOICE_VAT_NOTE` overrides it
# outright for a regime it does not. Neither set means no invoices at all, the
# same gate `SUPPLIER` already stands behind: declining to issue is recoverable,
# and a confidently wrong legal assertion is not.
JURISDICTION = (settings.get("INVOICE_JURISDICTION") or "").strip().upper()

# The EU note used to cite Article 9a, which explains why AWS invoices the *end
# buyer* in its own name and says nothing about our supply to AWS — the
# accountant read the document on 2026-11-20 and said exactly that.
VAT_NOTES = {
    "EE": (
        "VAT 0%. The customer is established outside the European Union, so the "
        "supply is outside the scope of Estonian VAT."
    ),
}

VAT_NOTE = settings.get("INVOICE_VAT_NOTE") or VAT_NOTES.get(JURISDICTION, "")


def vat_amounts(gross, rate=None, inclusive=None):
    """`(taxable, vat, total)` for the amount invoiced — the figures the PDF prints.

    `gross` is the sale, which is the consideration this invoice is for. What a
    rate moves is which side of it the tax sits on:

    - inclusive: the sale already contains the VAT, so the taxable amount is
      `gross / (1 + rate)` and the total stays the gross. 1,200.00 at 24% is
      967.74 plus 232.26.
    - exclusive: the VAT is added, so the taxable amount is the gross and the
      total exceeds the sale. 1,200.00 at 24% is 1,200.00 plus 288.00.

    Inclusive is still the form that keeps the settlement block reconciling: AWS
    pays the sale less its fee and has no mechanism to settle VAT added
    afterwards, so an exclusive rate leaves a balance the payout does not cover
    and the block has to say so.

    At a zero rate the two agree and both return the gross untouched, which is
    the state every environment is in until a determination says otherwise.
    """
    rate = VAT_RATE if rate is None else rate
    inclusive = VAT_INCLUSIVE if inclusive is None else inclusive
    if not rate:
        return gross, 0.0, gross
    if inclusive:
        vat = round(gross - gross / (1 + rate), 2)
        return round(gross - vat, 2), vat, gross
    vat = round(gross * rate, 2)
    return gross, vat, round(gross + vat, 2)


def vat_note(broker=None, rate=None, inclusive=None):
    """The legal note under the totals, which has to agree with them.

    `VAT_NOTE` states the zero-rating these invoices normally carry. Printing it
    beside a non-zero total would be a document that charges VAT and declares
    none — and a non-zero rate is exactly the case `InvoiceVatRate` exists for,
    so the one configuration the parameter was added to support was the one that
    produced a contradictory invoice.

    A charged note says where the VAT sits. That half is not decoration: at a
    given total, inclusive and exclusive are different amounts of tax, and a
    reader cannot tell which was meant from the figures alone.

    `broker` is accepted and ignored, like everywhere else the customer used to
    vary by it.
    """
    rate = VAT_RATE if rate is None else rate
    inclusive = VAT_INCLUSIVE if inclusive is None else inclusive
    if not rate:
        return VAT_NOTE

    placement = (
        "The amounts shown are VAT inclusive: AWS has already settled this payout, "
        "so no VAT is added for AWS to pay separately."
        if inclusive
        else "VAT is added to the invoice amount, which therefore exceeds the sum "
        "AWS disbursed against this sale."
    )
    return (
        f"VAT {rate * 100:.0f}% charged as set by invoice.vat_rate. This overrides "
        "the zero-rating this supply otherwise carries; confirm the treatment "
        f"before issuing. {placement}"
    )

# What was actually supplied. Not a legal assertion like the VAT note, so a
# neutral default is safe — but it is still the operator's trade, and a seller
# shipping a database or a dataset is not supplying software development.
DESCRIPTION = settings.get("INVOICE_DESCRIPTION") or "Services supplied through AWS Marketplace"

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
    detailed = cards.sale_line(children)
    fee_row = next(
        (
            row
            for row in children
            if (row.get("transaction_type") or "").strip() == LISTING_FEE
        ),
        {},
    )

    # Computed from the gross, which is what this invoice is for. `net` and the
    # two deductions are still carried, because they are what the settlement
    # block reconciles the total down to.
    taxable, vat, total = vat_amounts(gross)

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
    if not VAT_NOTE:
        # Naming the right one of the two. A seller who set `DE` and no note is
        # not missing the jurisdiction key, and telling them they are sends them
        # to check a setting that is already correct.
        cause = (
            f"INVOICE_JURISDICTION is {JURISDICTION!r}, which this repository "
            "ships no VAT note for, and INVOICE_VAT_NOTE is empty"
            if JURISDICTION
            else "neither INVOICE_JURISDICTION nor INVOICE_VAT_NOTE is configured"
        )
        print(
            f"{cause}: raising no sales invoices. An invoice has to state why it "
            "charges the VAT it charges, and that is the law where you are "
            "registered, not something this code can assume."
        )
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

    # The sale, and the only figure in this column: what AWS withheld belongs in
    # the settlement block, not here. A non-zero rate is the one case where the
    # column does not equal the total — the taxable amount is printed again
    # under the rule, where it does.
    page.text_right(right, y, money(invoice["taxable"]), size=10)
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

    # This is where the total comes down to the bank line. The invoice states the
    # sale, because that is the revenue and the fee is a separate expense on
    # AWS's own invoice; the reader still needs to see why a 1,300.00 invoice
    # arrived as 1,261.00, and these two sentences are that.
    #
    # A VAT rate charged *on top* is the exception. The total then exceeds even
    # the gross, so the withholding alone no longer explains the difference and
    # the balance has to be stated — the same branch the Slack comment makes.
    page.text(left, y, "Settlement", size=9, font=pdf.BOLD)
    y += 5.5
    withheld = f"{money(invoice['fee'])} {currency} of listing fee"
    # An `AWS_INC` payout has no VAT on the fee, so the sentence that follows has
    # one retained amount to describe rather than two. Agreement matters on a
    # document an accountant reads line by line.
    retained = (
        "The retained amount is AWS's own charge to us and is invoiced separately "
        "by AWS; it is not a reduction of the sale above."
    )
    if invoice["fee_vat"]:
        withheld += (
            f" and {money(invoice['fee_vat'])} {currency} of AWS's VAT on that fee"
        )
        retained = (
            "The retained amounts are AWS's own charge to us and are invoiced "
            "separately by AWS; they are not a reduction of the sale above."
        )
    settlement = (
        f"AWS paid {money(invoice['net'])} {currency} at source, retaining "
        f"{withheld}. {retained}"
    )
    outstanding = round(invoice["total"] - invoice["gross"], 2)
    if outstanding > 0:
        settlement += (
            f" The {money(outstanding)} {currency} of VAT added above is not covered "
            "by the payout."
        )
    y = page.paragraph(left, y, settlement, right - left, size=9, leading=4.6)
    y += 1.2

    settled = []
    if invoice["fee_invoice"]:
        # With its own total, because the retained amounts above are the fee and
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

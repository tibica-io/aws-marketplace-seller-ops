"""The invoice we owe AWS for a payout, raised the moment the payout lands.

AWS never invoices on our behalf to *us*: it deems the sale to the end buyer to
be its own under Article 9a of Regulation 282/2011, pays us the proceeds net of
its listing fee, and bills that fee back separately. Nothing in that chain
produces the document our own books need — an invoice from us to AWS for what we
supplied. Until now that was written by hand, monthly, from the bank statement.

**The figure on the bank statement is the wrong figure to invoice.** A payout of
USD 1,155.36 is a USD 1,200.00 sale with a USD 36.00 fee and USD 8.64 of VAT on
that fee withheld at source. Invoicing what arrived understates revenue by the
fee and leaves AWS's own fee invoice looking unpaid, which is exactly what the
accountant found across seven months: 28 purchase invoices with no matching
payment, because the netting was never recorded.

So the invoice states the **gross**, and the fee is shown underneath as the
reconciliation to what the bank actually received.

**Whether these invoices carry VAT of ours is a determination, not arithmetic,
and the first reading of it was wrong.** The original argument here was that the
accountant's worked example `1155.36 + 36.00 + 8.64 = 1200.00` proves the total
is the gross sale, so the 8.64 is AWS's VAT on AWS's fee and nothing of ours is
due. That holds for the *reconciliation* and says nothing about the supply. On
2026-11-20 the accountant pointed out what the document actually claims: it names
a customer with an Estonian VAT number and charges 0%, grounded on an Article 9a
note that explains who supplies the *end buyer*, not why our supply to AWS is
untaxed. The two halves contradicted each other.

The alternative considered was to address the invoice to the Luxembourg entity
and apply the Article 44 reverse charge. AWS's own fee invoice `EUINEE26-85580`
rules that out: its issuer block shows **only** `EE102528066` on every page, with
no Luxembourg VAT number anywhere, and it charges us 24% Estonian VAT. AWS deals
with an Estonian seller through its Estonian fixed establishment, so a domestic
supply at 24% is the treatment the paperwork supports.

So `VAT_RATE` is the rate and `VAT_INCLUSIVE` says where it sits, and the second
one carries the money. AWS pays the gross less its fee and has no mechanism to
settle VAT added afterwards, so a rate charged **on top** makes the invoice total
1,488.00 against 1,155.36 received and the settlement block below stops tying to
the bank — which is the one job this document has. Charged **inside** the gross,
a 1,200.00 sale is 967.74 plus 232.26 of VAT, the total stays 1,200.00, and the
reconciliation is untouched. Both default to off: the figures do not move until
an operator sets them, because the ruling is the accountant's, not the code's.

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
    # The branch leads, the SARL follows as its parent. This block used to be a
    # verbatim copy of AWS's own issuer footer, which put Luxembourg in the name
    # position above an Estonian VAT number — a document that reads as though it
    # invoices one establishment while quoting another's registration. The
    # establishment named here is the one the treatment assumes, and it is the
    # only one AWS gives a VAT number for.
    EU_BROKER: [
        "Amazon Web Services EMEA SARL Eesti filiaal",
        "Sõpruse pst 145, Kristiine linnaosa, Tallinn, Harju maakond 13425, Estonia",
        "Registry code: 16527376",
        "VAT number: EE102528066",
        "Branch of Amazon Web Services EMEA SARL, 38 Avenue John F. Kennedy,",
        "L-1855 Luxembourg, R.C.S. Luxembourg: B186284",
    ],
    "AWS_INC": [
        "Amazon Web Services, Inc.",
        "410 Terry Avenue North, Seattle, WA 98109-5210, USA",
    ],
}

VAT_NOTES = {
    EU_BROKER: (
        "VAT 0%. The supply to the end customer is invoiced by AWS in its own name "
        "under Article 9a of Regulation 282/2011 and Article 28 of Directive "
        "2006/112/EC."
    ),
    "AWS_INC": "VAT 0%. Supply to a non-EU customer, outside the scope of Estonian VAT.",
}


def vat_amounts(gross, rate=None, inclusive=None):
    """`(taxable, vat, total)` for a gross sale — the three figures the PDF prints.

    `gross` is always the sale AWS settled against, so it anchors the settlement
    block whichever way the rate is applied. What moves is which side of it the
    tax sits on:

    - inclusive: the gross already contains the VAT, so the taxable amount is
      `gross / (1 + rate)` and the total stays the gross. 1,200.00 at 24% is
      967.74 plus 232.26.
    - exclusive: the VAT is added, so the taxable amount is the gross and the
      total exceeds what AWS paid. 1,200.00 at 24% is 1,200.00 plus 288.00.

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
        "The amounts shown are VAT inclusive: AWS settles the gross sale less its "
        "listing fee, so no VAT is added for AWS to pay separately."
        if inclusive
        else "VAT is added to the invoice amount, which therefore exceeds the sum "
        "AWS disbursed against this sale."
    )
    if broker == EU_BROKER:
        return (
            f"VAT {rate * 100:.0f}% on a domestic supply to the Estonian "
            "establishment of Amazon Web Services EMEA SARL, VAT no. EE102528066. "
            f"{placement}"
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
    detailed = cards.sale_line(children)
    fee_row = next(
        (
            row
            for row in children
            if (row.get("transaction_type") or "").strip() == LISTING_FEE
        ),
        {},
    )

    # Three figures rather than one, because the total is no longer always the
    # gross: `render()` and the settlement block each need to name the right one,
    # and recomputing `gross + vat` at every site is how the totals and the
    # reconciliation came to disagree.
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
    for index, line in enumerate(CUSTOMERS.get(invoice["broker"], CUSTOMERS["AWS_INC"])):
        page.text(left, y, line, size=9.5, font=pdf.BOLD if index == 0 else pdf.REGULAR)
        y += 4.6
    y += 8

    page.text(left, y, f"Invoice No.{invoice['number']}", size=13, font=pdf.BOLD)
    page.text_right(right, y, f"Date: {invoice['date']}", size=10)
    y += 10

    page.rule(left, y, right)
    y += 5
    page.text(left, y, "Description", size=9, font=pdf.BOLD)
    page.text_right(right, y, f"Amount, {currency}", size=9, font=pdf.BOLD)
    y += 3
    page.rule(left, y, right)
    y += 6.5

    # The taxable amount, not the gross: at a non-zero inclusive rate a line of
    # 1,200.00 above a total of 1,200.00 that also declares 232.26 of VAT is a
    # column that does not add up. At a zero rate the two are the same figure.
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

    # The reconciliation is the whole reason this document exists: it is what
    # ties an invoice for the gross to the smaller figure on the bank statement,
    # and what shows AWS's fee invoice as settled rather than unpaid.
    page.text(left, y, "Settlement", size=9, font=pdf.BOLD)
    y += 5.5
    page.text(left, y, f"Invoice total", size=9)
    page.text_right(right, y, money(invoice["total"]), size=9)
    y += 4.8
    page.text(left, y, "Less AWS Marketplace listing fee withheld", size=9)
    page.text_right(right, y, f"-{money(invoice['fee'])}", size=9)
    y += 4.8
    if invoice["fee_vat"]:
        # Whose VAT this is has to be on the face of the document. Labelled
        # "Less VAT on the listing fee withheld" beside a VAT 0% declaration, it
        # reads as our own tax subtracted and not charged — which is exactly how
        # the accountant read it, and why he concluded we must be charging VAT.
        # It is AWS's VAT on AWS's fee, deductible to us as input tax.
        page.text(left, y, "Less AWS's Estonian VAT on that fee, withheld", size=9)
        page.text_right(right, y, f"-{money(invoice['fee_vat'])}", size=9)
        y += 4.8
    page.rule(left + 110, y - 1.5, right, width=0.4)
    page.text(left, y + 2, "Paid to bank", size=9, font=pdf.BOLD)
    page.text_right(right, y + 2, money(invoice["net"]), size=9, font=pdf.BOLD)
    y += 11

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

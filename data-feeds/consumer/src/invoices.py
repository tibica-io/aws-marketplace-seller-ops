"""Fetching the tax-compliant listing fee invoice behind a 'tax on AWS fee' line.

A `BillingEventFeed_V1` row tells you VAT was charged on an AWS listing fee. It
does not carry the document, and a VAT return needs the document. That lives in
the AWS Invoicing API, which is a different service from anything else this stack
touches.

**Why fetching it at delivery time works.** The invoice is issued hours before the
feed row describing it even exists. Measured across every taxed fee invoice in this
account, the PDF preceded the row's `insert_date` by 6.9 h at the closest and about
11 h typically, with no exceptions. The data feed lag that makes everything else
here slow is what makes this safe.

**Why capturing it matters.** AWS retains invoice data from **1 June 2025 only**,
for the API, the console and the PDFs alike. Fee lines older than that are already
unrecoverable without a support request. The document URL is presigned and expires
in 15 minutes, so there is no fetching an old one later.

Every failure here is logged and swallowed. A missing PDF must never cost us the
billing notification it was attached to.
"""

import urllib.error
import urllib.request

import boto3

# Both operations exist only in us-east-1, like the Marketplace APIs.
INVOICING_REGION = "us-east-1"

# Observed invoices are ~71 KB. The cap only stops a surprise from exhausting memory.
MAX_PDF_BYTES = 10_000_000
FETCH_TIMEOUT_SECONDS = 20

# A busy month bills ~12 invoices, counting each fee's commercial twin. The caps
# only stop an unexpected page count from running a scheduled job forever.
MAX_SUMMARIES_PER_PAGE = 100
MAX_SUMMARIES = 500

try:
    invoicing_client = boto3.client("invoicing", region_name=INVOICING_REGION)
except Exception as error:
    # An older bundled botocore has no `invoicing` model. Degrade rather than
    # break the import and take the whole handler down with it.
    print(f"Invoicing client unavailable, VAT invoices will not be attached: {error}")
    invoicing_client = None


def _tax_currency_amount(summary):
    """Fee, VAT and rate in the currency the VAT is assessed in.

    `BaseCurrencyAmount` is the billing currency, usually USD. `TaxCurrencyAmount`
    restates the same invoice in the tax jurisdiction's currency using AWS's own
    rate — the figures printed on the PDF, and the ones a return is filed in.
    """
    amount = (summary or {}).get("TaxCurrencyAmount") or {}
    if not amount:
        return {}
    taxes = (amount.get("AmountBreakdown") or {}).get("Taxes") or {}
    rates = [entry.get("Rate") for entry in taxes.get("Breakdown") or [] if entry.get("Rate")]
    return {
        "currency": amount.get("CurrencyCode") or "",
        "fee": amount.get("TotalAmountBeforeTax") or "",
        "vat": taxes.get("TotalAmount") or "",
        "rate": rates[0] if rates else "",
        "entity": (summary.get("Entity") or {}).get("InvoicingEntity") or "",
    }


def summary(invoice_id):
    """Filing-currency figures for one invoice, or {} when unavailable.

    Best effort: the amounts are a convenience on top of the PDF, so a failure
    here still leaves a usable attachment.
    """
    if not invoicing_client:
        return {}
    try:
        response = invoicing_client.list_invoice_summaries(
            Selector={"ResourceType": "INVOICE_ID", "Value": invoice_id}
        )
    except Exception as error:
        print(f"Could not read invoice summary {invoice_id}: {error}")
        return {}
    summaries = response.get("InvoiceSummaries") or []
    return _tax_currency_amount(summaries[0]) if summaries else {}


def seller_invoices(account_id, start, end):
    """Every invoice AWS issued *to us* as a seller between two dates.

    The authority on what we were charged in a period, and better than the data
    feed for three reasons.

    **It carries the filing figures.** `TaxCurrencyAmount` restates the invoice in
    the currency the VAT is assessed in, which is what the PDF shows and what a
    return is filed in. The feed carries the billing currency only, and the two
    differ: one August fee invoice is USD 8.64 of VAT in the feed and EUR 7.40 on
    the document. Reclaiming the feed's number would be wrong.

    **It names the invoicing entity**, so the Estonian-VAT invoices separate from
    the reverse-charge ones without pattern-matching an invoice id.

    **It does not lag.** The feed takes 15–32 h to materialise a row, so an
    invoice issued on the last day of a month is not in that month's partition
    when the month closes. `EUINEE26-00002` of 20 September was in this API and
    not yet in the feed a day later.

    `ReceiverRole` separates the two kinds of invoice AWS sends this account:
    `SELLER` is a marketplace listing fee charged on a sale, `BUYER` is Perfsys's
    own AWS consumption bill. Only the first belongs in a seller's pack.

    The API refuses a window longer than a month, which suits a month-end job and
    makes this unusable for anything wider. Returns [] on any failure — a pack
    with no fee schedule is worth posting; a failed invocation is not.
    """
    if not invoicing_client:
        return []

    summaries, token = [], None
    try:
        while True:
            request = {
                "Selector": {"ResourceType": "ACCOUNT_ID", "Value": account_id},
                "Filter": {"TimeInterval": {"StartDate": start, "EndDate": end}},
                "MaxResults": MAX_SUMMARIES_PER_PAGE,
            }
            if token:
                request["NextToken"] = token
            response = invoicing_client.list_invoice_summaries(**request)
            summaries.extend(response.get("InvoiceSummaries") or [])
            token = response.get("NextToken")
            if not token or len(summaries) >= MAX_SUMMARIES:
                break
    except Exception as error:
        print(f"Could not list invoices for {start}–{end}: {error}")
        return []

    return [s for s in summaries if s.get("ReceiverRole") == "SELLER"]


def pdf(invoice_id):
    """Invoice PDF bytes, or None when it cannot be fetched.

    `GetInvoicePDF` returns a presigned URL rather than the document, so this is
    two hops: the API call, then an ordinary HTTPS fetch.
    """
    if not invoicing_client:
        return None
    try:
        document = invoicing_client.get_invoice_pdf(InvoiceId=invoice_id)["InvoicePDF"]
        url = document.get("DocumentUrl")
        if not url:
            print(f"Invoice {invoice_id} carries no document URL")
            return None
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
            payload = response.read(MAX_PDF_BYTES + 1)
    except (urllib.error.URLError, TimeoutError) as error:
        print(f"Could not download invoice PDF {invoice_id}: {error}")
        return None
    except Exception as error:
        # Most likely the 1 June 2025 retention floor, or a missing IAM action.
        print(f"Could not fetch invoice {invoice_id}: {error}")
        return None

    if len(payload) > MAX_PDF_BYTES:
        print(f"Invoice {invoice_id} exceeds {MAX_PDF_BYTES} bytes, not attaching")
        return None
    return payload

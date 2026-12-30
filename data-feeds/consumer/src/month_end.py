"""The month-end accounting pack: last month's invoices, both sides, with the PDFs.

Everything else in this repository announces an event. This is the one job that
answers a question somebody asks every month — *what did we sell, what were we
charged, and how much VAT can we reclaim* — and it exists because answering it by
hand took a day and produced the wrong currency.

**Both sides come from different places, and neither one alone is enough.**

| | Sales | Listing fees |
| :--- | :--- | :--- |
| Source | `BillingEventFeed_V1` | `invoicing:ListInvoiceSummaries` |
| Why | not in the invoicing API at all | carries the filing currency and does not lag |

**A sales invoice is addressed to the buyer, so AWS will neither list it nor hand
it over.** `ListInvoiceSummaries` returns only documents addressed to this
account — the listing fees as `ReceiverRole=SELLER`, our own consumption bills as
`BUYER` — and `GetInvoicePDF` enforces exactly the same restriction. Knowing an
invoice id is not being entitled to the document: every sales invoice tried, back
to 2025-10, answers `AccessDeniedException`. The feed is therefore the only
record of a sale we can hold, and the schedule is built entirely from it.

This file used to claim the opposite — *"Verified: 59 of 59 2026 sales invoices
returned a document"* — and fetched them anyway. That number cannot have measured
what it says; what it measured is that 59 of 59 sales have an invoice id in the
feed, which is true and is why the feed works as an index. The attempt failed on
the very first run, 5 October 2026, and every month after, and stayed invisible
because a failed fetch is not an error here: it joins `missing`, which the card
reported under AWS's 1 June 2025 retention cutoff. That sentence explains a
different failure, so the channel announced the bug monthly in words that read
like housekeeping.

**The document the books need was never AWS's copy anyway.** It is the invoice we
issue *to* AWS, which `self_invoices()` puts in the pack below.

**There is a third side, and AWS issues none of it.** Our own invoices to AWS for
each payout are raised by `sales_invoice.py` as the disbursement lands, threaded
under that payout's card — scattered through the month, days apart, among
everything else in the channel. Those are the documents our own books are
actually built from, and a pack that carries both of AWS's sides and not ours is
not the month. `self_invoices()` rebuilds them from the same payouts, by the same
code, so the pack holds all three; the numbers are derived from each payout
rather than from a counter, so rebuilding one reproduces the document that was
posted at the time instead of issuing a second one.

**Three things this gets right that a hand-built schedule got wrong.**

- **The VAT to reclaim is in EUR, and the feed says USD.** A fee invoice carries
  `BaseCurrencyAmount` in the billing currency and `TaxCurrencyAmount` in the
  currency the VAT is assessed in. For one September invoice those are USD 2.88
  and EUR 2.48. The filing figure is the second, and only the invoicing API has
  it — the feed has no idea the other currency exists.
- **Each AWS Inc. fee is two documents.** `IINEE26-0000` is the VAT invoice;
  `2800000000` is a commercial invoice that says on its face *"This is not a VAT,
  ST or GST invoice"*. The feed carries the numeric one. Booking from it would
  put a non-VAT document in a VAT return, so `_pair_documents()` keeps the VAT
  invoice and demotes its twin to a cross-reference.
- **A month's rows do not all live in that month's partition.** Partitions are by
  *insert* date and the feed lags 15–32 h, so an invoice issued on the 31st lands
  in the next month's file. Reading only `year=YYYY/month=MM` silently drops the
  end of every month, which is exactly where month-end pressure is. `_partitions()`
  reads the following month too and filters on `invoice_date`.

**Why the 5th.** The last feed delivery for a month lands on the 1st or 2nd, and
`AddressFeed_V1` is on its own slot near 05:56 UTC. The 5th leaves three days of
slack against a 32 h worst case, and still arrives before anyone closes the month.

Silence is the default everywhere else in this repository and is the wrong
default here, as it is for `src/sweep.py`: a month with no invoices is a fact the
accountant needs stated, not an absence to infer. The pack posts either way.
"""

import csv
import datetime
import io
import os
import zipfile

import boto3

import cards
import fee_invoice
import feeds
import formatting
import invoices
import lookups
import sales_invoice
import settings
from announce import SLACK_VAT_MENTION, post, upload

# EU VAT is reclaimable; everything from the US entity is reverse charge.
# Matched on the invoicing entity rather than an invoice id prefix, because the
# prefix is a numbering scheme and the entity is the tax fact.
#
# **This prefix matches AWS EMEA SARL in every member state, not just Estonia.**
# The flag it sets used to be called `estonian_vat`, which read as a statement
# about *which* country's VAT had been charged and was only ever true for one
# operator. It says what it means now: an EU establishment billed this, and the
# rate is that establishment's, which for a German seller is 19% German VAT.
EU_ENTITY_PREFIX = "Amazon Web Services EMEA"

# What to call the reclaimable tax in a heading. "EU VAT" is right everywhere
# and precise nowhere, so a seller who wants their own country named sets it.
VAT_LABEL = settings.get("INVOICE_VAT_LABEL") or "EU VAT"

SELLER_REVENUE = ("SELLER_REV_SHARE", "SELLER_REV_SHARE_REFUND")

# Stages that restate money already stated by an earlier row rather than moving
# any. `INVOICED` states the document and `FORGIVEN` reverses it; these two
# repeat the same amount as the charge works through the cash cycle.
RESTATED_STAGES = ("COLLECTED", "DISBURSED")

# Bounds the PDF fetching. A busy month has ~12 invoices; 60 is far past anything
# observed and keeps a surprise from running the job to its timeout.
MAX_PACK_INVOICES = 60

# Fee invoices listed per entity in the card before the rest is left to the
# attached schedule. A month runs to about seven in total; ten a side keeps the
# message inside Slack's 3000-character section limit with room to spare.
MAX_LISTED_FEES = 10

ZIP_NAME = "aws-marketplace-{period}.zip"

sts_client = boto3.client("sts")


def previous_month(today):
    """(year, month) of the month before `today`."""
    first = today.replace(day=1)
    last_month = first - datetime.timedelta(days=1)
    return last_month.year, last_month.month


def _next_month(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _partitions(feed_type, year, month):
    """The month's own partition plus the one after it.

    Partitions are keyed by the month a row was *inserted*, and the feed lags the
    business event by 15–32 h. An invoice issued on the 31st is therefore filed
    under the next month. Reading one partition drops the end of every month.
    """
    after_year, after_month = _next_month(year, month)
    return [
        f"{feed_type}/year={year:04d}/month={month:02d}/data.csv",
        f"{feed_type}/year={after_year:04d}/month={after_month:02d}/data.csv",
    ]


def read_billing(year, month):
    """Every deduplicated billing row in the month's partition and the next one.

    Unfiltered, because the two readers want different slices of it: the
    schedules want rows dated in the month, and `unbilled_sales()` wants the
    payouts whatever month they are dated in.
    """
    rows = []
    for key in _partitions(feeds.BILLING_FEED, year, month):
        try:
            partition = feeds.read_csv(key)
        except Exception as error:
            # The month after the current one does not exist yet, and a missing
            # partition is ordinary. Never fatal: a partial pack beats none.
            print(f"No rows from {key}: {error}")
            continue
        if partition:
            rows.extend(partition)
    return feeds.latest_per_entity(feeds.BILLING_FEED, rows)


def billing_rows(year, month, rows=None):
    """Deduplicated billing rows whose `invoice_date` falls in the target month."""
    rows = read_billing(year, month) if rows is None else rows
    period = f"{year:04d}-{month:02d}"
    return [row for row in rows if (row.get("invoice_date") or "")[:7] == period]


def _amount(row):
    try:
        return float(row.get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def sales(rows):
    """One entry per sales invoice AWS issued on our behalf, newest last.

    Only `balance_impacting=1` rows count. Every invoice also appears with
    `balance_impacting=0` when AWS collects from the buyer and again when it
    disburses to us — the same money, restated at each stage of the cycle.
    Counting those would treble the revenue.

    Buyer VAT is reported but never summed into a total. AWS charges it *in its
    own name* under Article 9a of Regulation 282/2011, which the invoice PDF says
    in as many words, so it is neither our income nor our liability.
    """
    invoices_by_id = {}
    for row in rows:
        if row.get("transaction_type") not in SELLER_REVENUE:
            continue
        if row.get("balance_impacting") != "1":
            continue
        entry = invoices_by_id.setdefault(
            row.get("invoice_id") or "",
            {
                "invoice": row.get("invoice_id") or "",
                "date": (row.get("invoice_date") or "")[:10],
                "currency": row.get("currency") or "",
                "amount": 0.0,
                "buyer_vat": 0.0,
                "agreement": row.get("agreement_id") or "",
                "offer": row.get("offer_id") or "",
            },
        )
        sign = -1 if row["transaction_type"].endswith("_REFUND") else 1
        entry["amount"] += sign * abs(_amount(row))

    for row in rows:
        if "TAX" not in (row.get("transaction_type") or "") or row.get("charge_side") != "SELLING":
            continue
        # `balance_impacting` cannot guard this sum the way it guards revenue:
        # a buyer-VAT row is *always* 0, because the money never touches our
        # balance. So the restated stages are excluded by name instead. AWS emits
        # only the INVOICED one today — 69 of 71 across all history, the other two
        # being FORGIVEN reversals, which are real movements and must stay — but
        # it restates the *buying* side of the very same tax three times
        # (INVOICED/COLLECTED/DISBURSED, 29/26/25 rows). Nothing documents that
        # asymmetry as a guarantee, and if it ever closes, this sum would silently
        # treble the VAT reported as charged to the buyer.
        if row.get("action") in RESTATED_STAGES:
            continue
        entry = invoices_by_id.get(row.get("invoice_id") or "")
        if entry:
            entry["buyer_vat"] += _amount(row)

    invoices_by_id.pop("", None)
    return sorted(invoices_by_id.values(), key=lambda entry: (entry["date"], entry["invoice"]))


def fee_context(rows):
    """invoice_id -> the agreement and buyer behind that listing fee.

    The invoicing API knows what we were charged and nothing about who the sale
    was to; the feed knows both but not the filing currency. This is the join.

    **Keyed on the id the feed uses, which for an AWS Inc. fee is the commercial
    one.** `IINEE26-0001` and `2800000001` are the same charge, and only the
    numeric id appears on a billing row — so a lookup by the VAT invoice id alone
    finds nothing for every US fee, which is more than half of them. Callers pass
    the commercial number as a fallback key.
    """
    context = {}
    for row in rows:
        transaction = row.get("transaction_type") or ""
        if not transaction.startswith(("AWS_REV_SHARE", "AWS_TAX_SHARE")):
            continue
        if row.get("charge_side") != "BUYING" or row.get("balance_impacting") != "1":
            continue
        invoice = (row.get("invoice_id") or "").strip()
        if invoice and invoice not in context:
            context[invoice] = {
                "agreement": row.get("agreement_id") or "",
                "account": row.get("end_user_account_id") or "",
            }
    return context


def customer_of(entry):
    """The company a fee's sale was to, or its agreement id when unnamed.

    `lookups.customer()` falls back to the bare account id so a Slack headline is
    never empty; that fallback is wrong here for the reason it is wrong in the
    CRM — an account id in a name column reads as a company. Roughly 47% of
    buyers have no `company_name` at all and never will, so the agreement id is
    the honest degradation: it identifies the sale, and it does not pretend to be
    anybody's name.
    """
    try:
        name = lookups.company_name(entry.get("account") or "")
    except Exception as error:
        print(f"Could not resolve the buyer for {entry.get('agreement')}: {error}")
        name = ""
    if name:
        return name
    return f"`{entry['agreement']}`" if entry.get("agreement") else "—"


def issued_date(summary):
    """`IssuedDate` as `YYYY-MM-DD`, whatever botocore handed back.

    The invoicing API returns a real `datetime` here, not the ISO string the data
    feeds carry — the same asymmetry `formatting.minute()` exists to absorb. A
    plain `[:10]` slice works on every fixture written by hand and raises
    `TypeError` on the first live response.

    **Normalised to UTC, because botocore hands it back in `tzlocal()`** — the
    timezone of whoever is running the code. In Lambda that is UTC and in Europe
    it is UTC+1 or +2, so the same invoice yields a different day depending on
    where this runs, and a local dry run cannot reproduce what production does.
    The month filter compares against a window expressed as naive UTC dates, so
    an invoice stamped 23:16 UTC on the last of a month — the closest observed is
    exactly that, 44 minutes clear — would render as the 1st of the next month,
    fall out of this month's pack, and never appear in the next month's window
    either. Dropped from both, silently.
    """
    value = summary.get("IssuedDate")
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.timezone.utc)
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime.date):
        return value.strftime("%Y-%m-%d")
    return str(value or "")[:10]


def _pair_documents(summaries):
    """Keep each fee's VAT invoice; demote its commercial twin to a reference.

    AWS bills one listing fee as two documents: a VAT invoice with an alphabetic
    id (`IINEE26-0000`), and a commercial invoice with a numeric one
    (`2800000000`) that states it is *not* a VAT document. They carry the same
    issue date and the same total, which is what pairs them.

    A numeric invoice with no alphabetic twin is kept rather than dropped. Losing
    a real charge is worse than listing an extra document, and the accountant can
    see what it is.
    """
    vat_documents = [s for s in summaries if not (s.get("InvoiceId") or "").isdigit()]
    commercial = [s for s in summaries if (s.get("InvoiceId") or "").isdigit()]

    def total(summary):
        return (summary.get("BaseCurrencyAmount") or {}).get("TotalAmount")

    twins, matched = {}, set()
    for document in vat_documents:
        for other in commercial:
            key = other["InvoiceId"]
            if key in matched:
                continue
            if issued_date(other) == issued_date(document) and total(other) == total(document):
                twins[document["InvoiceId"]] = key
                matched.add(key)
                break

    orphans = [s for s in commercial if s["InvoiceId"] not in matched]
    return vat_documents + orphans, twins


def fees(summaries, context=None):
    """One entry per listing fee invoice, with the figures a return is filed on.

    `context` comes from `fee_context()` and attaches the buyer. Optional, so the
    fee schedule still renders when the feed is unreadable — the amounts are the
    point and the names are the courtesy.
    """
    documents, twins = _pair_documents(summaries)
    context = context or {}

    entries = []
    for summary in documents:
        base = summary.get("BaseCurrencyAmount") or {}
        breakdown = base.get("AmountBreakdown") or {}
        filing = summary.get("TaxCurrencyAmount") or {}
        filing_taxes = (filing.get("AmountBreakdown") or {}).get("Taxes") or {}
        entity = (summary.get("Entity") or {}).get("InvoicingEntity") or ""
        # A zero-VAT invoice comes back with a `TaxCurrencyAmount` that names EUR
        # and carries no total. Taking the currency from there and the amount
        # from the billing block labels a USD figure as euros, which is the one
        # error in this file an accountant cannot catch by eye. The pair falls
        # back together or not at all.
        if filing.get("CurrencyCode") and filing.get("TotalAmount"):
            filing_currency = filing["CurrencyCode"]
            filing_total = filing["TotalAmount"]
        else:
            filing_currency = base.get("CurrencyCode") or ""
            filing_total = base.get("TotalAmount") or "0.00"
        entries.append(
            {
                "invoice": summary.get("InvoiceId") or "",
                "date": issued_date(summary),
                "entity": entity,
                "eu_vat": entity.startswith(EU_ENTITY_PREFIX),
                "currency": base.get("CurrencyCode") or "",
                "fee": base.get("TotalAmountBeforeTax") or "0.00",
                "vat": (breakdown.get("Taxes") or {}).get("TotalAmount") or "0.00",
                "total": base.get("TotalAmount") or "0.00",
                "filing_currency": filing_currency,
                "filing_total": filing_total,
                "filing_vat": filing_taxes.get("TotalAmount") or "0.00",
                "commercial": twins.get(summary.get("InvoiceId") or "", ""),
            }
        )
        invoice_id = entries[-1]["invoice"]
        # The VAT invoice id first, then its commercial twin: the feed records an
        # AWS Inc. fee under the twin, so the first lookup always misses there.
        found = context.get(invoice_id) or context.get(entries[-1]["commercial"]) or {}
        entries[-1]["agreement"] = found.get("agreement", "")
        entries[-1]["account"] = found.get("account", "")
    return sorted(entries, key=lambda entry: (entry["date"], entry["invoice"]))


def payout_date(parent):
    """The day a payout moved money, by its own stamp.

    `action_date` is what dates a disbursement; `invoice_date` happens to carry
    the same timestamp today but is the wrong field to depend on, and every real
    payout carries both. Reading the right one means a payout with a blank
    `invoice_date` cannot silently drop out and report a whole month's sales as
    unpaid.
    """
    for candidate in (parent.get("action_date"), parent.get("invoice_date")):
        if (candidate or "").strip():
            return candidate[:10]
    return ""


def unbilled_sales(rows, sale_entries, period):
    """Sales invoiced this month whose payout — and so our own invoice — was not.

    **The one failure mode the per-payout invoicing design has.** An invoice to
    AWS is raised when the `DISBURSEMENT` row lands, because the payout is the
    only independent figure the decomposition can be checked against: one sale in
    sixteen reaches the `INVOICED` stage with no fee row yet, and invoicing that
    one would claim the gross with no fee shown.

    The price of waiting is that a sale can be paid in a later month than it was
    invoiced, putting the revenue in the wrong period. The median lag is 0 days,
    which hides the case this exists for: one subscription is disbursed
    **~61 days** after it is invoiced, every month — AWS disburses only once it
    has collected from the buyer — so that customer's revenue is two months
    adrift on every cycle, not occasionally.

    Silence would make that invisible. Listing it turns a gap nobody would notice
    into a line the accountant can act on, which is the same inversion this whole
    job exists for.
    """
    groups, _ = cards.disbursement_groups(rows)
    paid = {
        (child.get("invoice_id") or "").strip()
        for parent, children in groups
        if payout_date(parent)[:7] == period
        for child in children
    }
    return [entry for entry in sale_entries if entry["invoice"] not in paid]


def unbilled_section(entries, period):
    """The straddling-sales warning, or None when every sale was paid in period."""
    if not entries:
        return None
    lines = [
        f"`{entry['invoice']}` · {formatting.day(entry['date'])} · "
        f"{formatting.money(f'{entry['amount']:.2f}', entry['currency'])} · "
        f"{customer_of(entry)}"
        for entry in entries[:MAX_LISTED_FEES]
    ]
    hidden = len(entries) - len(lines)
    if hidden > 0:
        lines.append(f"_… and {hidden} more_")
    body = "\n".join(lines)
    return (
        f"*⏳ Invoiced in {formatting.month_name(period)}, paid after it — "
        f"{len(entries)} sale(s)*\n{body}\n"
        "_Our invoice to AWS for these is raised when the payout lands, so it "
        "falls in the following month. Move them if the revenue belongs here._"
    )


def self_invoices(window, period):
    """Our own invoices to AWS for the payouts that moved money in the month.

    Dated by the payout, like the invoice itself: our invoice to AWS is raised
    when the disbursement lands, so it belongs to the month that payout fell in,
    not to the month the sale behind it was invoiced in. `unbilled_sales()` is
    the other half of that statement and reports the sales whose payout has not
    arrived yet.

    `window` carries the next month's partition too, so the set is filtered back
    down to the period by the payout's own date.

    Never fatal. An unconfigured issuer, an unreadable feed or a payout that will
    not reconcile each cost their own invoice and nothing else — the AWS
    documents and both schedules are already the larger half of the pack.
    """
    try:
        built = sales_invoice.invoices_for(window)
    except Exception as error:
        print(f"Could not rebuild our invoices to AWS: {error}")
        return []
    return [invoice for invoice in built if invoice["date"][:7] == period]


def self_invoices_csv(entries):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Invoice (issued by us to AWS)",
            "Date",
            "Currency",
            # "Gross invoiced" until the invoice stopped being for the gross.
            # The sale, the two deductions and the total are the document's own
            # four lines, in its own order.
            "Sale invoiced",
            "Listing fee withheld",
            "VAT on the listing fee withheld",
            # A column of its own rather than a repeat of the sale, because a
            # VAT rate charged on top separates the two. The fee columns beside
            # it are what AWS retained, not deductions from the sale: they are
            # AWS's charge to us and carry their own invoice.
            "Invoice total",
            "Paid to bank",
            "Customer",
            "AWS sales invoice",
            "Listing fee invoice settled by netting",
            "Disbursement reference",
            "PDF",
        ]
    )
    for entry in entries:
        writer.writerow(
            [
                entry["number"],
                entry["date"],
                entry["currency"],
                f"{entry['gross']:.2f}",
                f"{entry['fee']:.2f}",
                f"{entry['fee_vat']:.2f}",
                f"{entry['total']:.2f}",
                f"{entry['net']:.2f}",
                sales_invoice.customer_name(entry),
                entry["sale_invoice"],
                entry["fee_invoice"],
                entry["reference"] or entry["bank_trace"],
                f"{entry['number']}.pdf",
            ]
        )
    return output.getvalue()


def _to_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def totals(sale_entries, fee_entries, self_entries=()):
    """Per-currency sums for the card. Reclaimable VAT is in the filing currency."""
    revenue, fee_totals, fees_gross, reclaimable, reverse_charge = {}, {}, {}, {}, {}
    raised = {}
    for entry in sale_entries:
        revenue[entry["currency"]] = revenue.get(entry["currency"], 0) + entry["amount"]
    for entry in self_entries:
        # The invoice total, which is what the documents in `invoices-to-aws/`
        # state — the sale, not the payout. Reading `gross` instead agrees today
        # and would stop agreeing the moment a VAT rate is charged on top, which
        # is a heading announcing a figure no PDF beneath it carries.
        raised[entry["currency"]] = raised.get(entry["currency"], 0) + entry["total"]
    for entry in fee_entries:
        fee_totals[entry["currency"]] = fee_totals.get(entry["currency"], 0) + _to_float(entry["fee"])
        # The gross as well as the net, because the schedule lists one invoice
        # per line at its gross and a heading that does not add up to its own
        # lines is a heading nobody trusts. See `card()`.
        fees_gross[entry["currency"]] = (
            fees_gross.get(entry["currency"], 0) + _to_float(entry["total"])
        )
        if entry["eu_vat"]:
            currency = entry["filing_currency"]
            reclaimable[currency] = reclaimable.get(currency, 0) + _to_float(entry["filing_vat"])
        else:
            reverse_charge[entry["currency"]] = (
                reverse_charge.get(entry["currency"], 0) + _to_float(entry["fee"])
            )
    return {
        "revenue": revenue,
        "raised": raised,
        "fees": fee_totals,
        "fees_gross": fees_gross,
        "reclaimable": reclaimable,
        "reverse_charge": reverse_charge,
    }


def _money_list(amounts):
    """`$1,200.00 · €84.00`, largest first, or an em dash when there is nothing."""
    parts = [
        formatting.money(f"{value:.2f}", currency)
        for currency, value in sorted(amounts.items(), key=lambda item: -abs(item[1]))
        if round(value, 2)
    ]
    return " · ".join(parts) or "—"


def fee_lines(entries):
    """One Slack line per fee invoice: date, amount, and who the sale was to.

    Two columns of information an accountant asks for in the same breath, so the
    line leads with the date and ends with the company. The invoice id is in a
    code span because it is the thing that gets pasted into a ledger.

    The VAT is stated in its filing currency beside the billing amount whenever
    the two differ, because they usually do and only one of them is claimable.
    """
    lines = []
    for entry in entries[:MAX_LISTED_FEES]:
        amount = formatting.money(entry["total"], entry["currency"])
        parts = [f"`{entry['invoice']}`", formatting.day(entry["date"]), amount]
        if entry["eu_vat"] and _to_float(entry["filing_vat"]):
            vat = formatting.money(entry["filing_vat"], entry["filing_currency"])
            parts.append(f"{vat} VAT")
        parts.append(customer_of(entry))
        lines.append(" · ".join(parts))

    hidden = len(entries) - len(lines)
    if hidden > 0:
        lines.append(f"_… and {hidden} more, in the attached schedule_")
    return lines


def fee_breakdown(entries):
    """The two lists, split by invoicing entity — the split that decides the VAT.

    Entity, not invoice id prefix: the prefix is a numbering scheme and the
    entity is the tax fact. Both headings are emitted even when a list is empty,
    because "no EU invoices this month" is itself worth reading — the
    alternative is a reader wondering whether the section was dropped.
    """
    eu_billed = [entry for entry in entries if entry["eu_vat"]]
    reverse = [entry for entry in entries if not entry["eu_vat"]]

    sections = []
    for title, group, note in (
        (
            f"🇪🇺 Charged via AWS EMEA SARL — {len(eu_billed)} invoice(s), {VAT_LABEL} applies",
            eu_billed,
            "Deductible input VAT. Claim the VAT figure shown, which is in the filing currency.",
        ),
        (
            f"🇺🇸 Charged via AWS Inc. — {len(reverse)} invoice(s), no VAT",
            reverse,
            "Non-EU supplier. No input VAT to reclaim; account for it under the reverse charge.",
        ),
    ):
        body = "\n".join(fee_lines(group)) if group else "_None this month._"
        sections.append(f"*{title}*\n{body}\n_{note}_")
    return sections


def sales_csv(entries, raised=()):
    """The month's sales, each one carrying the invoice we raised to AWS for it.

    Blank in that last column means the payout had not landed when the pack was
    built, so our invoice falls in the following month — the same sale the
    `unbilled_sales()` section names, read from the other end.
    """
    ours = {
        entry["sale_invoice"]: entry["number"] for entry in raised if entry.get("sale_invoice")
    }
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Invoice (issued by AWS to the buyer)",
            "Date",
            "Currency",
            "Net revenue to us",
            "VAT charged to the buyer by AWS",
            f"{VAT_LABEL} on this supply",
            "Agreement",
            "Offer",
            # No PDF column. AWS addresses this document to the buyer and will
            # not serve it, so naming a file here pointed at nothing in the zip.
            "Our invoice to AWS",
        ]
    )
    for entry in entries:
        writer.writerow(
            [
                entry["invoice"],
                entry["date"],
                entry["currency"],
                f"{entry['amount']:.2f}",
                f"{entry['buyer_vat']:.2f}",
                "None - charged by AWS in its own name (Art 9a / Art 28)",
                entry["agreement"],
                entry["offer"],
                ours.get(entry["invoice"], ""),
            ]
        )
    return output.getvalue()


def fees_csv(entries):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "VAT invoice",
            "Date",
            "Supplier",
            "Currency",
            "Fee excl VAT",
            "VAT",
            "Total",
            "Filing currency",
            "Filing total",
            "Filing VAT",
            "VAT treatment",
            "Agreement",
            "Customer",
            "Commercial invoice no.",
            "PDF",
        ]
    )
    for entry in entries:
        writer.writerow(
            [
                entry["invoice"],
                entry["date"],
                entry["entity"],
                entry["currency"],
                entry["fee"],
                entry["vat"],
                entry["total"],
                entry["filing_currency"],
                entry["filing_total"],
                entry["filing_vat"],
                f"{VAT_LABEL} - deductible input VAT"
                if entry["eu_vat"]
                else "No VAT - non-EU supplier, reverse charge",
                entry["agreement"],
                # Stripped of the code span the Slack line wants; a CSV cell
                # showing `agmt-...` in backticks helps nobody.
                customer_of(entry).strip("`"),
                entry["commercial"],
                f"{entry['invoice']}.pdf",
            ]
        )
    return output.getvalue()


def build_pack(period, sale_entries, fee_entries, fetch_pdf, self_entries=()):
    """The zip an accountant opens: three schedules and every invoice PDF.

    One archive rather than N uploads because a month is a dozen documents and a
    dozen Slack attachments is not a pack, it is a wall. The schedules go in
    whether or not a single PDF fetches — AWS keeps invoice documents from 1 June
    2025 only, and a missing document must not cost the figures.

    **Our own invoices are rendered here rather than fetched**, because nobody
    hosts them: `sales_invoice.render()` writes the same PDF that was posted
    under the payout card when the disbursement landed. A render that raises
    costs that one document and is reported with the rest of the missing ones —
    it is the one side of the pack this code is itself the source of, so a
    failure here is a bug rather than an absent upstream file, and it says so in
    the log.
    """
    missing = []
    # **Skipped is not missing.** `missing` means a document AWS would not serve
    # and the card blames the 1 June 2025 retention cutoff for it. A restatement
    # this code declined to draw is our own decision, the AWS invoice for the
    # same charge is already in `fees/`, and the same id would otherwise appear
    # in that list twice — once for a failed fetch and once for the skip.
    skipped = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{period}-sales.csv", sales_csv(sale_entries, self_entries))
        archive.writestr(f"{period}-fees.csv", fees_csv(fee_entries))
        if self_entries:
            archive.writestr(f"{period}-invoices-to-aws.csv", self_invoices_csv(self_entries))
        # Fees only. A sales invoice is addressed to the buyer and AWS refuses to
        # serve it, so asking costs a round trip per sale and reports a document
        # as "missing" that was never ours to attach. See the module note.
        documents = [("fees", e["invoice"]) for e in fee_entries]
        for folder, invoice_id in documents[:MAX_PACK_INVOICES]:
            payload = fetch_pdf(invoice_id)
            if payload:
                archive.writestr(f"{folder}/{invoice_id}.pdf", payload)
            else:
                missing.append(invoice_id)
        # One cap across the whole pack, not one per side: applying it twice let
        # a heavy month put 2x MAX_PACK_INVOICES documents in the zip, which is
        # the bound this exists to hold.
        room = max(MAX_PACK_INVOICES - len(documents[:MAX_PACK_INVOICES]), 0)
        for invoice in list(self_entries)[:room]:
            try:
                archive.writestr(
                    f"invoices-to-aws/{sales_invoice.filename(invoice)}",
                    sales_invoice.render(invoice),
                )
            except Exception as error:
                print(f"{invoice['number']}: could not render our invoice: {error}")
                missing.append(invoice["number"])
        # The fees again, as purchase invoices. AWS's own documents are already
        # in `fees/` above and are the tax documents; these restate them in the
        # shape the books post — supplier, customer, net, VAT, total — because
        # the netting means no payment ever leaves the bank to anchor the entry.
        # They are rendered from the summaries rather than fetched, so a month
        # whose documents AWS no longer serves still gets them. Inside the same
        # budget as everything else: the cap bounds the archive, not one side.
        #
        # The accountant marked one *"a copy of the original AWS invoice, you
        # don't need to send this copy"* on 2026-11-27 and the operator kept
        # them deliberately. `Restatement of AWS invoice <id>` on every page is
        # what keeps the two distinguishable; the filename does not, so if this
        # is ever revisited, that is the thing to change.
        room = max(room - len(list(self_entries)[:room]), 0)
        for entry in fee_entries[:room]:
            if not fee_invoice.renderable(entry):
                # Naming which half is absent. `AWS_INC` always has its Seattle
                # issuer, so a US fee can only be skipped for a missing note,
                # and reporting that as a missing issuer sends the reader to
                # configure something that is already there.
                key = fee_invoice.entity_key(entry)
                lacking = "issuer" if not fee_invoice.SUPPLIERS[key] else "VAT note"
                # The consolation only holds if AWS actually served its own
                # document. The fee fetch runs earlier in this same function, so
                # a failure for this id is already in `missing`, and telling the
                # reader to look under `fees/` for a file that was never written
                # is the kind of confident wrong sentence this pack keeps
                # producing. Check before claiming it.
                served = entry["invoice"] not in missing
                consolation = (
                    "AWS's own invoice for this charge is still in the pack."
                    if served
                    else "AWS did not serve its own invoice for this charge either, "
                    "so the pack carries no document for it at all."
                )
                print(
                    f"{entry['invoice']}: no {lacking} configured for this "
                    f"jurisdiction ({key}), so no purchase-invoice restatement. "
                    f"{consolation}"
                )
                skipped.append(entry["invoice"])
                continue
            try:
                archive.writestr(
                    f"fees-as-purchase-invoices/{fee_invoice.filename(entry)}",
                    fee_invoice.render(entry),
                )
            except Exception as error:
                # Reported, not just logged, for the same reason a failed sales
                # invoice is: this code is the source of the document, so a
                # failure here is a bug rather than an absent upstream file, and
                # a pack that silently drops one looks complete.
                print(f"{entry['invoice']}: could not render the fee invoice: {error}")
                missing.append(entry["invoice"])
    return buffer.getvalue(), missing, skipped


def card(period, sale_entries, fee_entries, figures, missing, unbilled=(), self_entries=(), skipped=()):
    """The message the pack hangs off. Names the amounts, so the zip is optional."""
    headline = f"📊 Month-end accounting pack — {formatting.month_name(period)}"
    body = [
        f"*Sales invoiced:* {_money_list(figures['revenue'])}  _({len(sale_entries)} invoices)_",
        # Gross first, because that is what the lines below add up to and what
        # the invoice PDFs say; the net is what gets booked as the expense, and
        # the difference between them is the VAT already broken out on its own
        # line. Showing only the net under a list of gross amounts was a heading
        # that disagreed with its own schedule by exactly the VAT.
        f"*AWS listing fees:* {_money_list(figures['fees_gross'])}  "
        f"_({len(fee_entries)} invoices, {_money_list(figures['fees'])} before VAT)_",
        f"*{VAT_LABEL} to reclaim:* {_money_list(figures['reclaimable'])}",
        f"*Reverse-charge fees, no VAT:* {_money_list(figures['reverse_charge'])}",
    ]
    if sales_invoice.SUPPLIER:
        # Stated even at zero, like the two fee headings: a month in which we
        # raised nothing to AWS is a fact worth reading, and a missing line reads
        # as a section that was dropped. The figure is the invoice total, which
        # is also what the bank paid — it was the gross while the invoices were
        # raised for the gross, and a heading has to agree with its own PDFs.
        body.append(
            f"*Our invoices to AWS:* {_money_list(figures.get('raised') or {})}  "
            f"_({len(self_entries)} raised, in the attached pack)_"
        )
    if SLACK_VAT_MENTION:
        body.append(f"\n{SLACK_VAT_MENTION} — for the {formatting.month_name(period)} close.")

    blocks = [formatting.header(headline), formatting.section("\n".join(body))]
    blocks.extend(formatting.section(text) for text in fee_breakdown(fee_entries))
    straddling = unbilled_section(list(unbilled), period)
    if straddling:
        blocks.append(formatting.section(straddling))
    blocks.append(
        formatting.section(
            "_Reclaim the *filing* VAT column, not the billing one — AWS bills the fee "
            "in USD and assesses the VAT in EUR, and the two are different numbers. "
            f"Sales carry no {VAT_LABEL}: AWS charges the buyer in its own name under "
            "Article 9a of Regulation 282/2011._"
        )
    )
    if missing:
        # Only fee invoices and our own reach this list now, and both should
        # always attach — so this line means something is wrong, where it used to
        # name seven sales invoices a month that were never ours to fetch and
        # blame a retention cutoff for it.
        blocks.append(
            formatting.context(
                f"No PDF available for {len(missing)}: {', '.join(missing[:5])}"
                + (" …" if len(missing) > 5 else "")
                + ". AWS keeps invoice documents from 1 June 2025 only; anything "
                "newer than that failing here is worth looking into."
            )
        )
    if skipped:
        undocumented = [invoice_id for invoice_id in skipped if invoice_id in missing]
        blocks.append(
            formatting.context(
                f"No purchase-invoice restatement for {len(skipped)}: "
                + ", ".join(skipped[:5])
                + (" …" if len(skipped) > 5 else "")
                + ". This jurisdiction has no issuer or note configured for that "
                "AWS entity, so the posting copy was not drawn."
                + (
                    " AWS's own invoice for each is in the pack under fees/."
                    if not undocumented
                    else f" {len(undocumented)} of them have no document in the pack "
                    "at all, because AWS would not serve its invoice either: "
                    + ", ".join(undocumented[:5])
                    + (" …" if len(undocumented) > 5 else "")
                )
            )
        )
    return f"Month-end accounting pack: {period}", blocks


def handler_entry(event, context):
    """Scheduled monthly. Never raises — a retry would post the pack twice."""
    try:
        year, month = previous_month(datetime.date.today())
        period = f"{year:04d}-{month:02d}"
        print(f"Building the month-end pack for {period}")

        lookups.reset()
        # The whole window, then the month's slice of it. `unbilled_sales()`
        # needs the payouts regardless of how they are dated, so it reads the
        # unfiltered set rather than depending on a disbursement carrying an
        # `invoice_date` that happens to fall in the month.
        window = read_billing(year, month)
        rows = billing_rows(year, month, window)
        sale_entries = sales(rows)

        account_id = sts_client.get_caller_identity()["Account"]
        after_year, after_month = _next_month(year, month)
        summaries = invoices.seller_invoices(
            account_id, f"{period}-01", f"{after_year:04d}-{after_month:02d}-01"
        )
        fee_entries = [
            e for e in fees(summaries, fee_context(rows)) if e["date"][:7] == period
        ]

        raised = self_invoices(window, period)
        figures = totals(sale_entries, fee_entries, raised)
        print(
            f"{period}: {len(sale_entries)} sales invoices, {len(fee_entries)} fee invoices, "
            f"{len(raised)} invoices raised to AWS, reclaimable {figures['reclaimable']}"
        )

        unbilled = unbilled_sales(window, sale_entries, period)
        if unbilled:
            print(f"{period}: {len(unbilled)} sale(s) invoiced here but paid later")

        payload, missing, skipped = build_pack(
            period, sale_entries, fee_entries, invoices.pdf, raised
        )
        fallback, blocks = card(
            period, sale_entries, fee_entries, figures, missing, unbilled, raised, skipped
        )

        thread_ts = post(fallback, blocks)
        # The attachment is best effort and runs last, like every document in this
        # stack: the figures are already in the channel, and a Slack upload failure
        # must not fail an invocation whose message was accepted.
        try:
            upload(
                payload,
                filename=ZIP_NAME.format(period=period),
                title=f"AWS Marketplace invoices — {period}",
                thread_ts=thread_ts,
            )
        except Exception as error:
            print(f"{period}: pack posted but the archive did not attach: {error}")

        return {"statusCode": 200, "body": f"posted the {period} pack"}
    except Exception as error:
        print(f"Month-end pack failed: {error}")
        return {"statusCode": 500, "body": f"Error: {error}"}

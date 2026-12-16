"""Announces AWS Marketplace data feed deliveries that actually contain news.

A delivery is only posted when the feed CSV holds records newer than the feed's
stored watermark. Deliveries with no new records, no files, or a SKIPPED status
are logged and nothing else — CloudWatch keeps the full SNS payload either way.
Failures are the exception: they page the channel.
"""

import json

import cards
import event_cards
import feeds
import formatting
import hubspot
import invoices
import lookups
import sales_invoice
import watermark
from announce import SLACK_ALERT_MENTION, SLACK_VAT_MENTION, post, upload

MAX_CARDS = 10
# Rows rendered before identical cards are collapsed. Bounds the work when a
# backfill lands hundreds of rows at once.
MAX_ROWS_RENDER = 50
MAX_FILES_PER_DELIVERY = 5


def post_failure(message):
    feed = message.get("feedType", "-")
    errors = message.get("errors") or []
    detail = "; ".join(str(error) for error in errors) or "AWS reported no error detail"
    blocks = [
        formatting.header(f"❌ Feed delivery FAILED — {formatting.feed_label(feed)}"),
        formatting.section(f"{SLACK_ALERT_MENTION} `{feed}` was not delivered.\n> {detail}"),
        formatting.context(f"Execution `{message.get('executionId', '-')}`"),
    ]
    post(f"Feed delivery FAILED: {feed}", blocks)


def post_unreadable(message, key):
    feed = message.get("feedType", "-")
    blocks = [
        formatting.header(f"⚠️ Feed too large to read — {formatting.feed_label(feed)}"),
        formatting.section(
            f"`{feed}` was delivered but `{key}` exceeds the inline parse limit "
            f"({feeds.MAX_CSV_BYTES:,} bytes), so new records cannot be listed. "
            "The watermark was left untouched."
        ),
        formatting.context(f"Execution `{message.get('executionId', '-')}`"),
    ]
    post(f"Feed too large to read: {feed}", blocks)


def read_delivered_rows(processed_files):
    """(rows, unreadable_key) for a delivery — several files arrive at month boundaries."""
    rows = []
    for path in processed_files[:MAX_FILES_PER_DELIVERY]:
        key = feeds.extract_s3_key(path)
        if not key:
            continue
        file_rows = feeds.read_csv(key)
        if file_rows is None:
            return rows, key
        rows.extend(file_rows)
    return rows, None


def insert_date_of(row):
    return (row.get("insert_date") or "").strip()


def select_new_rows(rows, last_insert_date, last_row_count):
    """Records this delivery adds on top of what was already announced.

    First sighting of a feed returns nothing: the delivered file is a cumulative
    month snapshot, so on day one every row in it is pre-existing state. The mark
    is still stored, so tomorrow's genuinely new rows stand out.
    """
    if not rows:
        return []

    if "insert_date" in rows[0]:
        if last_insert_date is None:
            return []
        return [row for row in rows if insert_date_of(row) > last_insert_date]

    if last_row_count is None:
        return []
    return rows[last_row_count:]


def collapse(rendered):
    """Group identical cards, preserving order — tax and term rows repeat verbatim."""
    counts = {}
    for text in rendered:
        counts[text] = counts.get(text, 0) + 1
    return list(counts.items())


def build_blocks(feed, new_rows, message):
    count = len(new_rows)
    plural = "" if count == 1 else "s"
    aggregator = cards.AGGREGATORS.get(feed)
    if aggregator:
        try:
            # Every row is represented by a summary card, so nothing is "not shown"
            # unless there are more summaries than fit.
            groups = [(text, 1) for text in aggregator(new_rows)]
        except Exception as error:
            # A summary is a nicety; the records themselves are the notification.
            print(f"Aggregation failed for {feed}: {error}; falling back to row cards")
            aggregator = None

    if aggregator:
        shown = groups[:MAX_CARDS]
        omitted = len(groups) - len(shown)
        hidden_note = f"… and {omitted} more not shown" if omitted > 0 else ""
    else:
        groups = collapse(cards.render(feed, row) for row in new_rows[:MAX_ROWS_RENDER])
        shown = groups[:MAX_CARDS]
        omitted = count - sum(repeats for _, repeats in shown)
        hidden_note = f"… and {omitted} more not shown" if omitted > 0 else ""

    blocks = [
        formatting.header(
            f"{formatting.feed_emoji(feed)} {formatting.feed_label(feed)} — {count} new record{plural}"
        )
    ]
    blocks.extend(
        formatting.section(text if repeats == 1 else f"{text}\n_× {repeats} identical records_")
        for text, repeats in shown
    )
    if hidden_note:
        blocks.append(formatting.context(hidden_note))
    blocks.append(
        formatting.context(
            f"`{feed}` · execution `{message.get('executionId', '-')}` · "
            f"<{formatting.PORTAL_URL}|Marketplace portal>"
        )
    )
    return blocks


def _amount_of(row):
    try:
        return float(row.get("amount") or 0)
    except ValueError:
        return 0.0


def vat_invoice_comment(invoice_id, rows, figures):
    """The action item that goes with the attached PDF.

    Amounts come from the invoice's own tax currency where available, because that
    is what gets filed. The feed's own amount is the fallback — most fee invoices
    are issued in USD while the VAT is assessed in EUR, so the feed figure is not
    the one an accountant enters.
    """
    if figures.get("vat"):
        vat = formatting.money(figures["vat"], figures.get("currency"))
        fee = formatting.money(figures.get("fee"), figures.get("currency"))
        try:
            rate = f" · {float(figures['rate']) * 100:.0f}% VAT" if figures.get("rate") else ""
        except (TypeError, ValueError):
            rate = ""
        amounts = f"{vat} reclaimable on a {fee} listing fee{rate}"
    else:
        # abs(): the feed signs a cost negative against the AWS balance, but the
        # claim itself is a positive amount on a return.
        row = rows[0]
        vat = formatting.money(f"{abs(_amount_of(row)):.6f}", row.get("currency"))
        amounts = f"{vat} tax on AWS fee (feed currency — confirm the filing amount)"

    headline = "📄 *VAT invoice to forward to accounting*"
    if SLACK_VAT_MENTION:
        headline = f"{headline} — {SLACK_VAT_MENTION}"
    entity = figures.get("entity") or "AWS"
    return (
        f"{headline}\n"
        f"{amounts}\n"
        f"Invoice `{invoice_id}` from {entity}. Download and send on; "
        f"this is deductible input VAT, already deducted from a disbursement."
    )


def post_vat_invoices(rows, thread_ts):
    """Attach the tax invoice for every 'tax on AWS fee' line in this delivery.

    Threaded under the billing card so the channel stays readable, and mentioning
    the owner because the document is useless until someone forwards it.

    **The comment is a message and the PDF is an attachment, deliberately.**
    `files_upload_v2` accepts `thread_ts` but has no `reply_broadcast` — Slack
    offers no way to tick "Also send to #channel" on a file — so an upload
    carrying its own `initial_comment` buried the one line anybody had to act on
    inside a thread. Posting the comment through `post()` instead broadcasts it
    like every other threaded message, and the file sits under it in the thread
    where it belongs. Roughly four a month, so the extra message costs nothing.

    Entirely best effort. This runs *after* the notification is posted and the
    watermark is saved, so nothing here can cost us a billing message or replay a
    delivery. A failed attachment is logged and the invoice id stays in the card.
    """
    taxed = cards.fee_tax_invoices(rows)
    if not taxed:
        return

    for invoice_id, invoice_rows in sorted(taxed.items()):
        payload = invoices.pdf(invoice_id)
        if not payload:
            print(f"{invoice_id}: no PDF attached, invoice id remains in the card")
            continue
        try:
            comment = vat_invoice_comment(
                invoice_id, invoice_rows, invoices.summary(invoice_id)
            )
            post(
                f"VAT invoice to forward: {invoice_id}",
                [formatting.section(comment)],
                thread_ts=thread_ts,
            )
            upload(
                payload,
                filename=f"{invoice_id}.pdf",
                title=f"VAT invoice {invoice_id}",
                thread_ts=thread_ts,
            )
            print(f"{invoice_id}: attached VAT invoice ({len(payload):,} bytes)")
        except Exception as error:
            print(f"{invoice_id}: could not attach VAT invoice: {error}")


def sales_invoice_comment(invoice):
    """The line that goes with an outgoing invoice PDF.

    States what the invoice totals, what AWS withheld and what the bank
    therefore received, because the gap between the first and the last is the
    whole reason the document exists and the first thing a reader queries.

    The total is the sale, not the payout: the fee is AWS's own charge, invoiced
    separately by AWS, and netting it here would deduct it twice. A configured
    VAT rate charged on top is the one case where the total exceeds even the
    sale, and a line claiming a larger figure than the sale has to say so.
    """
    currency = invoice["currency"]
    total = formatting.money(f"{invoice['total']:.2f}", currency)
    net = formatting.money(f"{invoice['net']:.2f}", currency)
    fee = formatting.money(f"{invoice['fee']:.2f}", currency)

    withheld = f"{fee} listing fee"
    if invoice["fee_vat"]:
        fee_vat = formatting.money(f"{invoice['fee_vat']:.2f}", currency)
        withheld += f" + {fee_vat} AWS VAT on it"

    invoiced = f"{total} invoiced"
    if invoice["vat"]:
        vat = formatting.money(f"{invoice['vat']:.2f}", currency)
        if invoice["total"] == invoice["gross"]:
            invoiced = f"{total} invoiced, incl. {vat} VAT"
        else:
            gross = formatting.money(f"{invoice['gross']:.2f}", currency)
            invoiced = f"{total} invoiced ({gross} plus {vat} VAT)"

    customer = sales_invoice.customer_name(invoice)
    lines = [
        f"🧾 *Invoice to AWS — {total}*" + (f" · {customer}" if customer else ""),
        f"`{invoice['number']}` · {formatting.day(invoice['date'])} · "
        f"{invoiced}; AWS paid {net} after retaining {withheld}.",
    ]
    if invoice["fee_invoice"]:
        # With the fee invoice's own total, because the retained amounts are the
        # fee and its VAT separately while the AWS document states only their
        # sum — the reader otherwise adds them by hand to recognise the document.
        settled = formatting.money(f"{invoice['fee'] + invoice['fee_vat']:.2f}", currency)
        lines.append(
            f"Settles listing fee invoice `{invoice['fee_invoice']}` "
            f"({settled}) by netting."
        )
    return "\n".join(lines)


def post_sales_invoices(new_rows, thread_ts, all_rows=None):
    """Raise our invoice to AWS for every payout in this delivery.

    `all_rows` is the whole delivered partition and `new_rows` the payouts past
    the watermark. Both are needed: the second says what to invoice, while a
    payout's component lines usually landed days earlier and are only in the
    first. `invoices_for()` deduplicates the partition before reading it — it
    arrives raw here, and a payout re-stated once its transfer settles would
    otherwise be invoiced twice.

    **The payout is the trigger because it is the only independent check.** Both
    sides of the pair are in fact known earlier — 28 of 30 sales carry gross, fee
    and fee VAT at the `INVOICED` stage, hours after the sale. What the payout
    adds is a figure not derived from those rows: `gross - fee - fee_vat` has to
    equal the disbursed amount. Without it there is nothing to verify against,
    and the other two sales are why that matters — `EUMPINXX26-0002` reached
    `INVOICED` with no fee row at all, so invoicing it then would have claimed
    the gross with no fee shown and nothing would have caught it.

    The cost of waiting is usually nothing and occasionally two months. The
    median lag from sale to payout is 0 days and no payout has ever covered more
    than one customer, but one subscription is disbursed ~61 days after
    it is invoiced, every month, because AWS disburses only after collecting from
    the buyer. `month_end.unbilled_sales()` reports that drift rather than
    leaving it silent.

    Entirely best effort and run last, like the VAT attachments and for the same
    reason: this executes *after* the watermark is saved, so nothing here can
    cost a billing notification or replay a delivery. A failed invoice is not
    retried — the payout card is already in the channel and the figures stay
    recoverable from the feed, whereas a replay would re-post the invoices that
    did succeed. The number is derived from the payout itself rather than from a
    counter or a position in the batch, so a rerun regenerates the same one
    instead of burning the next.
    """
    for invoice in sales_invoice.invoices_for(all_rows or new_rows, new_rows):
        try:
            post(
                f"Invoice to AWS: {invoice['number']}",
                [formatting.section(sales_invoice_comment(invoice))],
                thread_ts=thread_ts,
            )
            upload(
                sales_invoice.render(invoice),
                filename=sales_invoice.filename(invoice),
                title=f"Invoice {invoice['number']} to AWS",
                thread_ts=thread_ts,
            )
            print(f"{invoice['number']}: raised for a {invoice['net']:.2f} payout")
        except Exception as error:
            print(f"{invoice['number']}: could not raise the sales invoice: {error}")


def marketplace_history(aws_id):
    """(fields, lists) describing everything this buyer has ever bought.

    **This exists because a first-time buyer's entire event burst is lost.** The
    ② cards for a new customer fire seconds after the sale, and their address —
    the only thing that makes a company creatable — lands ~17 h later. So there
    is no company to write to when the subscription, licence and offer events
    arrive, and by the time there is one, they are long gone. One business action
    produces a burst within seconds to minutes, so *all* of it predates the
    address; the next ② event might be a renewal a month away, or never.

    ① is the pipeline that still has the facts. By the time AddressFeed lands at
    ≈05:56, the agreement rows for that buyer arrived at ≈00:47 and the account
    at ≈00:37, so the history is complete and already in the dimension feeds this
    invocation has loaded anyway. Reading it back is cheaper than remembering the
    events would have been, and it repairs a record no matter how it got thin.
    """
    agreements = lookups.account_agreements(aws_id)
    if not agreements:
        return {}, {}

    offers, products = [], []
    for row in agreements:
        offer_id = (row.get("offer_id") or "").strip()
        if offer_id and offer_id not in offers:
            offers.append(offer_id)
            # AgreementFeed carries no product at all; the offer is what names one.
            for title in lookups.offer_products(offer_id):
                if title not in products:
                    products.append(title)

    # Oldest acceptance across every agreement. Auto-renew mints a new id each
    # month, so the newest one says nothing about when they became a customer.
    stamps = [
        (row.get("acceptance_time") or row.get("valid_from") or "").strip()
        for row in agreements
    ]
    first = min((stamp for stamp in stamps if stamp), default="")

    fields = {hubspot.IS_CUSTOMER: "true"}
    if first:
        fields[hubspot.FIRST_SUBSCRIPTION] = first[:10]
    lists = {
        hubspot.AGREEMENTS: [(row.get("agreement_id") or "").strip() for row in agreements],
        hubspot.OFFERS: offers,
        hubspot.PRODUCTS: products,
    }
    return fields, lists


def post_identifications(new_rows, message):
    """Reply to each unnamed customer's card with the name that just landed.

    One message per customer rather than the usual one per delivery, because each
    threads under a different parent. Safe only because the volume is tiny —
    AddressFeed has delivered 102 rows in its entire history, ~1.6 on an active
    day, and `cards.ROW_FILTERS` keeps at most one row per account.

    **A missing thread pointer means we say nothing at all.** An identification
    exists to answer a card the reader has already seen; with no card to answer
    there is no question, and posting an address on its own would be the noise
    this feed was silenced for in the first place. So an unknown account, an
    expired pointer, or a customer who never reached the channel all stay silent.

    Each row is isolated and every failure is swallowed, on the same reasoning as
    the VAT invoice attachments: this runs *after* the watermark is saved, so a
    thread must never replay a delivery. The cost is that a failed identification
    is not retried — acceptable, because the subscription card it answers is
    already in the channel and the name stays recoverable from the feed, whereas
    a replay would re-post the identifications that did succeed.

    Returns the number posted, for the log line.
    """
    posted = 0
    for row in new_rows:
        try:
            account = lookups.account_for_address(row.get("address_id")) or {}
            aws_id = (account.get("aws_account_id") or "").strip()
            if not aws_id:
                print(f"{feeds.ADDRESS_FEED}: address has no account, skipping")
                continue

            # Before the thread check, deliberately. This is the moment a
            # first-time buyer becomes nameable at all — the address lands ~17 h
            # after their agreement event and carries the only company name and
            # domain that ever arrive — so it is the one chance to create their
            # company. Whether a Slack card exists to reply to is a separate
            # question: an identification with no card to answer says nothing,
            # but the CRM record is worth having either way.
            crm = {}
            try:
                fields, lists = marketplace_history(aws_id)
                fields[hubspot.SOURCE_REF] = (account.get("account_id") or "").strip()
                crm = hubspot.record(
                    aws_id,
                    domain=hubspot.preferred_domain(lookups.customer_domains(aws_id)),
                    name=lookups.company_name(aws_id),
                    fields=fields,
                    lists=lists,
                    identified=True,
                )
            except Exception as error:
                print(f"{feeds.ADDRESS_FEED}: could not sync {aws_id} to HubSpot: {error}")

            thread_ts = event_cards.thread_for(event_cards.ACCOUNT, aws_id)
            if not thread_ts:
                # An identification with no card to answer stays silent — an
                # address on its own is the noise this feed was silenced for.
                # A *failed* CRM write is not that, and must not inherit the
                # silence: `hubspot.notable()` promises every failure reaches
                # the channel precisely because they are all swallowed, and the
                # buyers with no card are the first-time ones this sync exists
                # for. Dropping it here is how a bad token or a property missing
                # from the portal would stay invisible indefinitely.
                if hubspot.notable(crm) and crm.get("action") == hubspot.FAILED:
                    post(
                        f"HubSpot sync failed for {aws_id}",
                        [formatting.section(hubspot.summary_line(crm))],
                    )
                    posted += 1
                print(f"{feeds.ADDRESS_FEED}: no card to thread under for {aws_id}, staying silent")
                continue

            card = cards.render(feeds.ADDRESS_FEED, row)
            # Folded into this card rather than sent as its own message: the
            # company is created at exactly this moment, because an address
            # landing is what first makes a new buyer creatable at all. One line
            # on a card that is posting anyway costs nothing.
            crm_line = hubspot.summary_line(crm)
            post(
                f"Customer identified: {aws_id}",
                [
                    formatting.section(
                        f"🪪 *Customer identified*\n{card}"
                        + (f"\n{crm_line}" if crm_line else "")
                    ),
                    formatting.context(
                        f"`{feeds.ADDRESS_FEED}` · execution "
                        f"`{message.get('executionId', '-')}` · "
                        f"<{formatting.PORTAL_URL}|Marketplace portal>"
                    ),
                ],
                thread_ts=thread_ts,
            )
            posted += 1
        except Exception as error:
            print(f"{feeds.ADDRESS_FEED}: could not post identification: {error}")
    return posted


def group_by_parent(feed, new_rows):
    """(threaded groups, orphan rows) for a feed whose rows answer an earlier card.

    Pointers are looked up once per distinct identifier rather than once per row:
    a delivery carries at most 3–4 parents in practice, but `AgreementTermFeed`
    routinely brings several rows for one agreement.

    Rows whose parent cannot be found are not dropped. Unlike a customer
    identification — which says nothing without a card to answer — an agreement
    or offer row is a fact in its own right, so it falls back to the ordinary
    unthreaded delivery card.
    """
    kind, field = cards.THREADED_FEEDS[feed]
    pointers, groups, orphans = {}, {}, []
    for row in new_rows:
        identifier = (row.get(field) or "").strip()
        if identifier not in pointers:
            pointers[identifier] = (
                event_cards.thread_for(kind, identifier) if identifier else ""
            )
        thread_ts = pointers[identifier]
        if thread_ts:
            groups.setdefault(thread_ts, []).append(row)
        else:
            orphans.append(row)
    return groups, orphans


def post_threaded_delivery(feed, new_rows, message):
    """Post a delivery as replies to the cards that announced the same facts.

    One message per parent rather than the usual one per delivery. Affordable
    because a delivery carries a median of one parent and at most four: the whole
    point is that these are the same business events the channel already saw,
    and there are only ever a handful a day.

    Each group is isolated so one failed post cannot cost the others, on the same
    reasoning as the customer identifications and the VAT attachments. Returns
    the number of messages posted, for the log line.
    """
    groups, orphans = group_by_parent(feed, new_rows)

    posted = 0
    for thread_ts, rows in groups.items():
        count = len(rows)
        try:
            post(
                f"{formatting.feed_label(feed)}: {count} new record{'' if count == 1 else 's'}",
                build_blocks(feed, rows, message),
                thread_ts=thread_ts,
            )
            posted += 1
        except Exception as error:
            print(f"{feed}: could not post threaded card under {thread_ts}: {error}")

    if orphans:
        count = len(orphans)
        try:
            post(
                f"{formatting.feed_label(feed)}: {count} new record{'' if count == 1 else 's'}",
                build_blocks(feed, orphans, message),
            )
            posted += 1
        except Exception as error:
            print(f"{feed}: could not post unthreaded card: {error}")

    print(
        f"{feed}: {len(groups)} threaded card(s), {len(orphans)} row(s) with no parent"
    )
    return posted


def process_delivery(message):
    feed = message.get("feedType", "-")
    status = message.get("executionStatus", "UNKNOWN")
    processed_files = message.get("processedFiles") or []

    if status == "FAILED":
        post_failure(message)
        return

    if status != "COMPLETED" or not processed_files:
        print(f"{feed}: {status} with {len(processed_files)} file(s), nothing to announce")
        return

    if feed in cards.SILENT_FEEDS:
        # Lookup-only feed: keep the watermark current so re-enabling it later
        # does not replay history, but say nothing.
        rows, _ = read_delivered_rows(processed_files)
        newest = max((insert_date_of(row) for row in rows), default="")
        watermark.save(feed, newest, len(rows))
        print(f"{feed}: {len(rows)} row(s), lookup-only feed, nothing to announce")
        return

    rows, unreadable_key = read_delivered_rows(processed_files)
    if unreadable_key:
        post_unreadable(message, unreadable_key)
        return

    last_insert_date, last_row_count = watermark.get(feed)
    new_rows = select_new_rows(rows, last_insert_date, last_row_count)
    newest = max((insert_date_of(row) for row in rows), default="")

    # Drop rows that are not news, then collapse the bi-temporal versions of an
    # entity to its current state. Both happen before counting so the header and
    # the watermark log agree with what the reader sees.
    keep = cards.ROW_FILTERS.get(feed)
    if keep:
        new_rows = [row for row in new_rows if keep(row)]
    new_rows = feeds.latest_per_entity(feed, new_rows)

    if not new_rows:
        first_sighting = last_insert_date is None and last_row_count is None
        print(
            f"{feed}: {len(rows)} row(s), nothing to announce since {last_insert_date or last_row_count}"
            + (" (first sighting, watermark seeded)" if first_sighting else "")
        )
        watermark.save(feed, newest, len(rows))
        return

    new_rows.sort(key=insert_date_of, reverse=True)
    count = len(new_rows)

    # AddressFeed takes its own path: each identification threads under a
    # different parent card, so it cannot share the one-message-per-delivery
    # assembly the other feeds use.
    if feed == feeds.ADDRESS_FEED:
        # Watermark first, deliberately breaking this feed's usual "only after
        # Slack accepts" rule. These posts thread under other messages and are
        # answers to a card already in the channel, so replaying a delivery would
        # duplicate the ones that succeeded — a worse outcome than dropping one.
        watermark.save(feed, newest, len(rows))
        posted = 0
        try:
            posted = post_identifications(new_rows, message)
        except Exception as error:
            print(f"{feed}: identifications failed after the watermark was saved: {error}")
        print(
            f"{feed}: {count} identification(s) available, {posted} posted, "
            f"watermark now {newest}"
        )
        return

    # A feed whose rows answer an earlier EventBridge card posts one message per
    # parent, so like AddressFeed it cannot use the one-message-per-delivery
    # assembly — and for the same reason it saves the watermark first. These are
    # replies to messages already in the channel, so replaying a delivery would
    # duplicate the groups that succeeded, which is worse than dropping one: the
    # rows stay recoverable from the feed and the event card is still there.
    if feed in cards.THREADED_FEEDS:
        watermark.save(feed, newest, len(rows))
        posted = 0
        try:
            posted = post_threaded_delivery(feed, new_rows, message)
        except Exception as error:
            print(f"{feed}: threaded delivery failed after the watermark was saved: {error}")
        print(
            f"{feed}: {count} new record(s) in {posted} message(s), watermark now {newest}"
        )
        return

    thread_ts = post(
        f"{formatting.feed_label(feed)}: {count} new record{'' if count == 1 else 's'}",
        build_blocks(feed, new_rows, message),
    )
    # Only after Slack accepted the message, so a failed post is retried tomorrow.
    watermark.save(feed, newest, len(rows))
    print(f"{feed}: announced {count} new record(s), watermark now {newest}")

    # Last, and deliberately so: fetching a document must not be able to lose the
    # notification or hold back the watermark. Belt as well as braces — the
    # individual steps already degrade, and this stops an unforeseen one escaping
    # into the caller after the message has already been accepted.
    if feed == feeds.BILLING_FEED:
        try:
            post_vat_invoices(new_rows, thread_ts)
        except Exception as error:
            print(f"{feed}: VAT invoice attachment failed after posting: {error}")
        try:
            post_sales_invoices(new_rows, thread_ts, rows)
        except Exception as error:
            print(f"{feed}: sales invoices failed after posting: {error}")


def handler(event, context):
    lookups.reset()
    for record in event.get("Records", []):
        try:
            message = json.loads(record.get("Sns", {}).get("Message", "{}"))
            print(json.dumps(message))
            process_delivery(message)
        except Exception as error:
            print(f"Error handling SNS record: {error}; record={record}")
    return {"statusCode": 200, "body": "ok"}

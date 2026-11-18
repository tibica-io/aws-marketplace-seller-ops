"""VAT reconciliation for AWS Marketplace listing fees.

AWS charges us a listing fee on every sale and invoices it back to the seller
account. **Which AWS legal entity issues that invoice decides the VAT
treatment**, and both entities are active in the same month:

| `broker_id`  | Invoicing entity              | Fee invoice ids  | VAT on the fee |
| :----------- | :---------------------------- | :--------------- | :------------- |
| `AWS_EUROPE` | Amazon Web Services EMEA SARL | `EUINEE26-*`     | 24% charged    |
| `AWS_INC`    | Amazon Web Services, Inc.     | numeric, `IIN*`  | none           |

AWS's own docs state the rule: when a subscription transacts through the AWS
EMEA SARL, Japan or Australia entity, the operator must charge the seller VAT on
the listing fee and issue a tax-compliant invoice; transactions from AWS, Inc.
have no listing fee invoice id because it does not apply. So the two rows need
opposite handling on a VAT return:

- `AWS_EUROPE` — VAT was actually paid. Deductible input VAT, given a valid
  registration on the seller account.
- `AWS_INC` — a non-EU supplier billing an EU-registered business. No VAT was
  charged, so it is self-accounted under reverse charge.

This script is the only thing in the repository that reads a *full*
`BillingEventFeed_V1` history. That is fine offline and must never move into the
Lambda: single monthly partitions reach 445 KB.

Two feed traps this handles, both documented in CLAUDE.md:

- Rows are re-emitted across monthly partitions (2,906 rows collapse to 968
  unique `billing_event_id`), so every aggregation dedupes by business key first
  via `feeds.latest_per_entity()`. Skipping that overstates the VAT severalfold.
- A fee and its tax are separate rows sharing one `line_item_id`, and each is
  emitted three times with different `balance_impacting` / sign combinations.
  Only `balance_impacting=1` is a real movement, so the others are dropped.

Most EMEA SARL fee invoices are issued in **USD** even though the VAT is
Estonian, so the feed's own amounts are not what gets filed. `invoicing:
ListInvoiceSummaries` carries a `TaxCurrencyAmount` holding the same invoice in
the tax jurisdiction's currency, with AWS's own rate, which is what appears on
the PDF. Both are reported: the feed columns are the balance movement, the
`*_filing` columns are what the return needs. Amounts are never summed across
currencies.

Usage:

    export AWS_PROFILE=<profile>
    python3 data-feeds/reports/vat_report.py --out /tmp/vat
    python3 data-feeds/reports/vat_report.py --out /tmp/vat --from 2026-01-01 --pdfs

`--pdfs` fetches the tax-compliant PDF for every invoice that carried VAT, via
`invoicing:GetInvoicePDF`. AWS only retains invoice data from 1 June 2025
onward, for the PDFs and the summaries alike; earlier fee lines still appear in
the report from the feed, just without filing-currency figures.
"""

import argparse
import csv
import datetime
import decimal
import os
import pathlib
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "shared" / "python"))

import boto3

import feeds
import lookups

BILLING_FEED = "BillingEventFeed_V1"

# The seller-side fee line and its tax. Both arrive as AWS_*_SHARE rows on the
# BUYING side of a LISTING_FEE charge, sharing one line_item_id.
FEE_TYPES = ("AWS_REV_SHARE",)
TAX_TYPES = ("AWS_TAX_SHARE", "SELLER_TAX_SHARE")

TREATMENTS = {
    "AWS_EUROPE": "RECLAIM_INPUT_VAT",
    "AWS_INC": "REVERSE_CHARGE",
}

INVOICING_ENTITIES = {
    "AWS_EUROPE": "Amazon Web Services EMEA SARL",
    "AWS_INC": "Amazon Web Services, Inc.",
}

COLUMNS = (
    "invoice_id",
    "invoice_date",
    "broker_id",
    "invoicing_entity",
    "treatment",
    "currency",
    "fee_amount",
    "vat_amount",
    "vat_rate",
    "filing_currency",
    "fee_filing",
    "vat_filing",
    "vat_rate_filing",
    "tax_authority_status",
    "buyer_invoice_id",
    "agreement_id",
    "customer",
    "line_item_id",
)

# AWS retains no invoice data before this date; ListInvoiceSummaries rejects a
# ReceiverRole query that reaches further back.
INVOICE_API_EPOCH = "2025-06-01"


def money(value):
    return decimal.Decimal(value or "0")


def fee_lines(rows):
    """One record per listing fee line item, with its tax folded in.

    Keyed on (`invoice_id`, `line_item_id`) rather than `invoice_id` alone: one
    invoice can carry several line items, and a credit note reuses the shape.
    """
    lines = {}
    for row in rows:
        if (row.get("charge_side") or "").strip() != "BUYING":
            continue
        if (row.get("charge_variant") or "").strip() != "LISTING_FEE":
            continue
        # The same movement is emitted with balance_impacting 1 and 0 and with
        # both signs. Only the impacting row changes our balance.
        if (row.get("balance_impacting") or "").strip() != "1":
            continue

        key = (row.get("invoice_id") or "", row.get("line_item_id") or "")
        line = lines.setdefault(
            key,
            {
                "invoice_id": key[0],
                "line_item_id": key[1],
                "invoice_date": (row.get("invoice_date") or "")[:10],
                "broker_id": (row.get("broker_id") or "").strip(),
                "currency": (row.get("currency") or "").strip(),
                "buyer_invoice_id": (row.get("buyer_invoice_id") or "").strip(),
                "agreement_id": (row.get("agreement_id") or "").strip(),
                "end_user_account_id": (row.get("end_user_account_id") or "").strip(),
                "fee_amount": decimal.Decimal(0),
                "vat_amount": decimal.Decimal(0),
            },
        )
        transaction_type = (row.get("transaction_type") or "").strip()
        if transaction_type in FEE_TYPES:
            line["fee_amount"] += money(row.get("amount"))
        elif transaction_type in TAX_TYPES:
            line["vat_amount"] += money(row.get("amount"))

    return sorted(lines.values(), key=lambda line: (line["invoice_date"], line["invoice_id"]))


def invoice_summaries(client, account_id, date_from, date_to):
    """invoice_id -> summary, for every invoice AWS issued *to us as seller*.

    One paginated call rather than a lookup per line: an invoice can carry
    several fee line items, and 130 GetInvoicePDF-style round trips would be
    slower than fetching the lot.
    """
    start = max(date_from or INVOICE_API_EPOCH, INVOICE_API_EPOCH)
    end = date_to or datetime.date.today().isoformat()
    summaries = {}
    paginator = client.get_paginator("list_invoice_summaries")
    pages = paginator.paginate(
        Selector={"ResourceType": "ACCOUNT_ID", "Value": account_id},
        Filter={
            "ReceiverRole": "SELLER",
            "TimeInterval": {"StartDate": f"{start}T00:00:00Z", "EndDate": f"{end}T23:59:59Z"},
        },
    )
    for page in pages:
        for summary in page.get("InvoiceSummaries", []):
            summaries[summary["InvoiceId"]] = summary
    return summaries


def filing_amounts(summary):
    """Fee, VAT and rate in the tax jurisdiction's currency, per AWS's own conversion.

    `BaseCurrencyAmount` is the invoice's billing currency (usually USD);
    `TaxCurrencyAmount` restates it in the currency the VAT is assessed in, which
    is what the PDF shows and what a return is filed in.
    """
    amount = (summary or {}).get("TaxCurrencyAmount") or {}
    if not amount:
        return {}
    breakdown = amount.get("AmountBreakdown") or {}
    taxes = breakdown.get("Taxes") or {}
    rates = [entry.get("Rate") for entry in taxes.get("Breakdown") or [] if entry.get("Rate")]
    return {
        "filing_currency": amount.get("CurrencyCode") or "",
        "fee_filing": money(amount.get("TotalAmountBeforeTax")),
        "vat_filing": money(taxes.get("TotalAmount")),
        "vat_rate_filing": f"{money(rates[0]) * 100:.2f}%" if rates else "",
        "tax_authority_status": summary.get("TaxAuthorityStatus") or "",
    }


def decorate(lines, summaries):
    """Add treatment, names and filing-currency amounts to every fee line.

    `filing_amounts` returns an *invoice* total, so it is attached to one line
    per invoice only. Every invoice observed so far carries exactly one fee line
    item, but attaching it blindly would double-count the day that changes.
    """
    charged = set()
    shared = []
    for line in lines:
        broker = line["broker_id"]
        fee = line["fee_amount"]
        line["invoicing_entity"] = INVOICING_ENTITIES.get(broker, broker)
        line["treatment"] = TREATMENTS.get(broker, "UNKNOWN")
        # abs(): fee and VAT are both negative, so the ratio is positive — but a
        # zero VAT over a negative fee formats as "-0.00%".
        line["vat_rate"] = f"{abs(line['vat_amount'] / fee) * 100:.2f}%" if fee else ""
        line["customer"] = lookups.customer(line["end_user_account_id"]) or ""
        if line["invoice_id"] in charged:
            shared.append(line["invoice_id"])
        else:
            charged.add(line["invoice_id"])
            line.update(filing_amounts(summaries.get(line["invoice_id"])))
    return lines, sorted(set(shared))


def summarise(lines, currency_field, fee_field, vat_field):
    """Totals per month, currency and treatment — never across currencies."""
    totals = {}
    for line in lines:
        currency = line.get(currency_field) or ""
        if not currency:
            continue
        key = (line["invoice_date"][:7], currency, line["treatment"])
        bucket = totals.setdefault(key, {"lines": 0, "fee": decimal.Decimal(0), "vat": decimal.Decimal(0)})
        bucket["lines"] += 1
        bucket["fee"] += line.get(fee_field) or decimal.Decimal(0)
        bucket["vat"] += line.get(vat_field) or decimal.Decimal(0)
    return dict(sorted(totals.items()))


def print_table(title, totals):
    print(title)
    print(f"{'month':<8} {'cur':<4} {'treatment':<18} {'lines':>6} {'fee':>12} {'vat':>10}")
    print("-" * 62)
    for (month, currency, treatment), bucket in totals.items():
        print(
            f"{month:<8} {currency:<4} {treatment:<18} {bucket['lines']:>6} "
            f"{bucket['fee']:>12,.2f} {bucket['vat']:>10,.2f}"
        )

    grand = {}
    for (_, currency, treatment), bucket in totals.items():
        running = grand.setdefault(
            (currency, treatment), {"lines": 0, "fee": decimal.Decimal(0), "vat": decimal.Decimal(0)}
        )
        running["lines"] += bucket["lines"]
        running["fee"] += bucket["fee"]
        running["vat"] += bucket["vat"]
    print("-" * 62)
    for (currency, treatment), running in sorted(grand.items()):
        print(
            f"{'TOTAL':<8} {currency:<4} {treatment:<18} {running['lines']:>6} "
            f"{running['fee']:>12,.2f} {running['vat']:>10,.2f}"
        )
    print()


def write_csv(path, lines):
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(lines)


def download_pdfs(client, invoice_ids, directory):
    """Tax-compliant PDF per invoice. AWS retains these from 1 June 2025 only."""
    directory.mkdir(parents=True, exist_ok=True)
    saved, failed = [], []
    for invoice_id in invoice_ids:
        try:
            document = client.get_invoice_pdf(InvoiceId=invoice_id)["InvoicePDF"]
            with urllib.request.urlopen(document["DocumentUrl"]) as response:
                payload = response.read()
            target = directory / f"{invoice_id}.pdf"
            target.write_bytes(payload)
            saved.append(target)
            print(f"  {invoice_id}: {len(payload):,} bytes")
        except Exception as error:
            failed.append((invoice_id, error))
            print(f"  {invoice_id}: FAILED — {error}")
    return saved, failed


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--bucket",
        default=os.environ.get("DATA_FEEDS_BUCKET")
        or "perfsys-aws-seller-marketplace-commerce-analytics-customer-data",
    )
    parser.add_argument(
        "--account",
        default="",
        help="Seller AWS account id. Defaults to the account of the credentials in use.",
    )
    parser.add_argument("--out", required=True, help="Directory for the CSV and any PDFs.")
    parser.add_argument("--from", dest="date_from", default="", help="Earliest invoice date, YYYY-MM-DD.")
    parser.add_argument("--to", dest="date_to", default="", help="Latest invoice date, YYYY-MM-DD.")
    parser.add_argument(
        "--pdfs",
        action="store_true",
        help="Also fetch the tax-compliant PDF for every invoice that carried VAT.",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    feeds.DATA_FEEDS_BUCKET = args.bucket
    lookups.reset()

    print(f"Reading {BILLING_FEED} history from s3://{args.bucket}/ ...")
    rows = feeds.read_history(BILLING_FEED)
    unique = feeds.latest_per_entity(BILLING_FEED, rows)
    print(f"  {len(rows):,} rows -> {len(unique):,} unique billing events")

    lines = fee_lines(unique)
    if args.date_from:
        lines = [line for line in lines if line["invoice_date"] >= args.date_from]
    if args.date_to:
        lines = [line for line in lines if line["invoice_date"] <= args.date_to]
    print(f"  {len(lines):,} listing fee line items in range")

    if not lines:
        print("Nothing to report for that date range.")
        return

    account = args.account or boto3.client("sts").get_caller_identity()["Account"]
    client = boto3.client("invoicing", region_name="us-east-1")
    summaries = invoice_summaries(client, account, args.date_from, args.date_to)
    print(f"  {len(summaries):,} seller invoice(s) from the Invoicing API\n")

    lines, shared = decorate(lines, summaries)
    if shared:
        print(f"NOTE: invoice(s) {shared} carry several fee lines; filing amounts sit on the first only.\n")

    print_table(
        "Feed currency — movement against the AWS balance, so a cost is negative:",
        summarise(lines, "currency", "fee_amount", "vat_amount"),
    )
    print_table(
        "Filing currency — invoice totals as AWS issued them, positive, its own FX rate:",
        summarise(lines, "filing_currency", "fee_filing", "vat_filing"),
    )

    missing = [line for line in lines if not line.get("filing_currency")]
    if missing:
        earliest = min(line["invoice_date"] for line in missing)
        print(
            f"{len(missing)} line(s) have no filing figures — AWS retains invoice data from "
            f"{INVOICE_API_EPOCH} only (earliest missing: {earliest}).\n"
        )

    directory = pathlib.Path(args.out)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.date.today().isoformat()
    csv_path = directory / f"vat-listing-fees-{stamp}.csv"
    write_csv(csv_path, lines)
    print(f"\nWrote {csv_path}")

    unmapped = sorted({line["broker_id"] for line in lines if line["treatment"] == "UNKNOWN"})
    if unmapped:
        # A new invoicing entity means a VAT treatment nobody has decided yet.
        print(f"\nWARNING: unmapped broker_id {unmapped} — treatment undecided, review before filing.")

    if args.pdfs:
        with_vat = sorted({line["invoice_id"] for line in lines if line["vat_amount"]})
        print(f"\nFetching {len(with_vat)} invoice PDF(s) that carried VAT ...")
        _, failed = download_pdfs(client, with_vat, directory / "pdf")
        if failed:
            print(f"\n{len(failed)} PDF(s) unavailable. AWS retains these from 1 June 2025 only.")


if __name__ == "__main__":
    main()

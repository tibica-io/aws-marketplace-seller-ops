"""Repair what the Glue crawler gets wrong about the data feed tables.

The crawler cannot be configured into correctness here, so this runs after it.
Idempotent: re-run it any time, and always after a crawl that created a table.

Two independent defects, two remedies.

**Type inference is wrong, not merely imprecise.** The crawler types
`accountfeed_v1.aws_account_id` as `bigint`, and 4 of 57 buyer account ids begin
with a zero, so Athena returns 11-digit numbers that neither paste nor join
(012345678901 -> 12345678901). `taxitemfeed_v1.line_item_id`,
`customer_bill_id` and `agreementdetailsreport_v1.customer_id` suffer the same.
The inferred `array`/`struct` columns are worse: `agreementfeed_v1.license_ids`
came back as a one-element array holding the raw text `"[""arn:aws:...""]"`, and
`agreementtermfeed_v1.term_configuration.selectorValue` held the fragment
`"{""selectorValue"":""P1M""`, truncated at the comma inside its own JSON. So
every column becomes `string`, which also matches byte for byte what
`csv.DictReader` hands the Lambdas. Money then needs `CAST(amount AS double)`.

**Quote-aware parsing cannot be reached by classifier alone.** AWS documents the
feeds as RFC 4180, but Glue's CSV classifier only claims a file when quoting is
pervasive. Measured share of quoted fields: AddressFeed 98.6%, AgreementTermFeed
8.8%, AgreementFeed 1.5%, the other ten 0%. Only AddressFeed is claimed, so only
it gets OpenCSVSerde from the crawler — yet AgreementTermFeed is the *worst*
affected, shifting 64 of 322 rows where a comma sits inside a quoted JSON value.
Those two feeds therefore get their SerDe swapped here.

The remaining ten quote nothing at all, so LazySimpleSerDe parses them correctly
and is left alone. Only their column types are wrong.

Partitions carry their own StorageDescriptor and Athena reads *those*, so every
partition is patched alongside the table. Patching only the table looks like it
worked and changes nothing.

The crawler is configured `Tables: MergeNewColumns` with `DeleteBehavior: LOG`,
so a later crawl adds new columns without reverting these edits. Verify that
after any crawler change, because the alternative behaviour is silent.

    python3 fix_table_schemas.py            # dry run, prints what would change
    python3 fix_table_schemas.py --apply

Uses the profile named by `AWS_PROFILE`, the default credential chain when it is
unset, and no profile at all when credentials are already in the environment, as
they are in CI.
"""

import json
import os
import subprocess
import sys

DB = "marketplace_data_feeds"
REGION = os.environ.get("AWS_REGION", "us-east-1")

# Named profile for a laptop run, skipped when credentials are already in the
# environment as they are under the CI deploy role: `--profile <name>` against
# assumed credentials fails outright rather than being ignored.
#
# Detected from AWS_ACCESS_KEY_ID rather than by setting AWS_PROFILE to an empty
# string, because the AWS CLI reads AWS_PROFILE itself and an empty value makes
# it look for a profile literally named "" -- "The config profile () could not
# be found", which reads like a bug in this script and is not.
PROFILE = "" if os.environ.get("AWS_ACCESS_KEY_ID") else os.environ.get("AWS_PROFILE", "")

# Feeds that quote some fields but too few for the classifier to claim them,
# leaving LazySimpleSerDe to split rows on the commas inside those quotes.
NEEDS_OPENCSV = {"agreementfeed_v1", "agreementtermfeed_v1"}

OPENCSV = {
    "SerializationLibrary": "org.apache.hadoop.hive.serde2.OpenCSVSerde",
    "Parameters": {"quoteChar": '"', "separatorChar": ","},
}

# Whitelisted rather than blacklisted: get-table returns a growing set of
# read-only fields (IsRegisteredWithLakeFormation, IsMaterializedView, ...) and
# update-table rejects each one by name, so an exclusion list needs a new entry
# every time the API gains a field. This is the set update-table accepts.
KEEP = {
    "Name", "Description", "Owner", "LastAccessTime", "LastAnalyzedTime",
    "Retention", "StorageDescriptor", "PartitionKeys", "ViewOriginalText",
    "ViewExpandedText", "TableType", "Parameters", "TargetTable",
}

# batch-update-partition accepts 100 entries; stay under it.
PARTITION_BATCH = 90


def aws(*args, payload=None):
    cmd = ["aws", "glue", *args, "--region", REGION]
    if PROFILE:
        cmd += ["--profile", PROFILE]
    if payload is not None:
        cmd += ["--cli-input-json", json.dumps(payload)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)}: {result.stderr.strip()[:400]}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def stringify(descriptor):
    """Every column to `string`. Returns how many actually changed."""
    changed = 0
    for column in descriptor.get("Columns", []):
        if column.get("Type") != "string":
            column["Type"] = "string"
            changed += 1
    return changed


def force_opencsv(descriptor):
    """Swap the SerDe. Returns whether it needed swapping."""
    current = descriptor.get("SerdeInfo", {}).get("SerializationLibrary")
    if current == OPENCSV["SerializationLibrary"]:
        return False
    descriptor["SerdeInfo"] = json.loads(json.dumps(OPENCSV))
    return True


def patch(table, apply):
    name = table["Name"]
    wants_serde = name in NEEDS_OPENCSV

    columns = stringify(table["StorageDescriptor"])
    serde = force_opencsv(table["StorageDescriptor"]) if wants_serde else False
    if serde:
        table.setdefault("Parameters", {})["areColumnsQuoted"] = "true"
        table["Parameters"]["skip.header.line.count"] = "1"

    entries = []
    partitions = aws("get-partitions", "--database-name", DB, "--table-name", name)
    for partition in partitions.get("Partitions", []):
        descriptor = partition["StorageDescriptor"]
        touched = stringify(descriptor)
        if wants_serde and force_opencsv(descriptor):
            touched += 1
        if touched:
            # batch-update-partition names the locator `PartitionValueList`, not
            # `Values` -- while the nested PartitionInput *does* use `Values`.
            # A dry run cannot catch the difference because it never calls the API.
            entries.append({
                "PartitionValueList": partition["Values"],
                "PartitionInput": {
                    "Values": partition["Values"],
                    "StorageDescriptor": descriptor,
                    "Parameters": partition.get("Parameters", {}),
                },
            })

    print(f"{name:26} {columns:12} {str(serde):>7} {len(entries):10}")

    if not apply or not (columns or serde or entries):
        return

    aws("update-table", payload={
        "DatabaseName": DB,
        "TableInput": {key: value for key, value in table.items() if key in KEEP},
    })
    for start in range(0, len(entries), PARTITION_BATCH):
        aws("batch-update-partition", payload={
            "DatabaseName": DB,
            "TableName": name,
            "Entries": entries[start:start + PARTITION_BATCH],
        })


def main():
    apply = "--apply" in sys.argv
    tables = aws("get-tables", "--database-name", DB)["TableList"]

    print(f"{'table':26} {'cols->string':>12} {'serde':>7} {'partitions':>10}")
    print("-" * 62)
    for table in sorted(tables, key=lambda entry: entry["Name"]):
        patch(table, apply)

    print()
    print("APPLIED" if apply else "DRY RUN — rerun with --apply")


if __name__ == "__main__":
    main()

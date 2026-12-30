"""Verify a deployment: configuration, secrets, both APIs, the feeds, the tables.

    python scripts/smoke_test.py [--profile P] [--prefix NAME] [--post]

Run it after `docs/setup.md`, and again after any deploy that changes
configuration. Every check prints one line and the exit status is non-zero if
any of them failed, so a workflow can gate on it.

**Read-only unless you ask otherwise.** `--post` adds a single Slack card at the
end; everything else observes. That split exists because almost nothing here
needs a write to be proven, and a smoke test that announces itself in the
operators' channel on every deploy trains people to ignore the channel.

**It checks the things that fail quietly.** The loud failures — a bad template,
an unbuilt package — already stop a deploy. What does not stop a deploy is a
HubSpot property that does not exist in the portal (the PATCH fails silently and
the CRM goes stale), an unset `invoice.supplier` (no invoice is raised and a log
line says so to nobody), or a Slack channel the bot was removed from. Those are
the checks worth having.

**The permission checks speak for the Lambda, not for you.** Everything else
here runs with *your* credentials, so it can pass while production fails: an
operator usually has more access than an execution role, which is exactly how a
deploy role without `ssm:GetParameters` reached production once. So the last
check resolves each function's role and asks IAM, through
`SimulatePrincipalPolicy`, whether that role may do what the code does. It needs
`iam:SimulatePrincipalPolicy` itself and skips rather than failing without it —
a check that cannot run must never look like one that passed.

Nothing here prints a secret or a customer name. It is the first script an
operator runs against live data, and its output lands in terminals and CI logs.
"""

import argparse
import datetime
import json
import os
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"

REPO = Path(__file__).resolve().parent.parent

# The Company properties `shared/python/hubspot.py` writes. A name that does not
# exist in the portal fails at the PATCH, silently, which is the whole reason
# this list is checked rather than assumed.
HUBSPOT_PROPERTIES = (
    "primary_aws_account_id",
    "aws_account_ids_all",
    "aws_accounts_count",
    "aws_data_source",
    "aws_source_account_ref",
    "aws_marketplace_customer",
    "aws_marketplace_first_subscription",
    "aws_marketplace_last_event",
    "aws_marketplace_last_event_date",
    "aws_marketplace_agreements",
    "aws_marketplace_offers",
    "aws_marketplace_products",
)

# One dimension feed, read end to end: it proves the bucket name, the prefix
# layout, s3:GetObject and the KMS grant in one go, and it is 16 KB.
PROBE_FEED = "AccountFeed_V1"


def denied(error):
    """Is this the *caller* lacking permission, rather than something broken?

    The distinction is the difference between a useful result and a false alarm.
    Run from a workflow the script holds the deploy role, which deliberately
    cannot read the Slack token or the invoicing API — CI reaching the tokens is
    the thing this repository's configuration layout exists to prevent. Treating
    that as a failure would fail every deploy over a permission that is correct.

    So an access denial reports SKIP, and the summary states plainly that a
    skipped check proved nothing. A missing or empty value is still FAIL: that is
    about the deployment, not about who is asking.
    """
    if not isinstance(error, ClientError):
        return False
    code = error.response.get("Error", {}).get("Code", "")
    return code in {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}


class Report:
    """Collects results so the summary can be one line and the exit code honest."""

    def __init__(self):
        self.results = []

    def record(self, status, name, message):
        self.results.append((status, name, message))
        print(f"{status}  {name:<26} {message}")

    def failed(self):
        return [r for r in self.results if r[0] == FAIL]

    def summary(self):
        counts = {s: sum(1 for r in self.results if r[0] == s) for s in (PASS, FAIL, SKIP)}
        print(
            f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped."
            + ("" if counts[SKIP] == 0 else " A skipped check proved nothing.")
        )
        return 1 if counts[FAIL] else 0


def slack_call(token, method, params=None):
    """Slack Web API over urllib, so this script needs no dependency but boto3."""
    url = f"https://slack.com/api/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read())


def slack_post(token, channel, text, blocks=None):
    body = json.dumps({"channel": channel, "text": text, "blocks": blocks}).encode()
    request = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read())


def hubspot_get(token, path):
    request = urllib.request.Request(
        f"https://api.hubapi.com{path}", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


# --- the checks ------------------------------------------------------------
#
# Each takes the shared context and records one result. None raises: a check
# that cannot run reports SKIP, and the summary says a skip proved nothing.


def check_configuration(ctx, report):
    name = f"/{ctx['prefix']}/config"
    try:
        raw = ctx["ssm"].get_parameter(Name=name)["Parameter"]["Value"]
        document = json.loads(raw)
    except Exception as error:
        status = SKIP if denied(error) else FAIL
        report.record(status, "configuration", f"{name} unreadable: {error}")
        return
    ctx["config"] = document

    if not document.get("slack_channel"):
        report.record(FAIL, "configuration", "slack_channel is empty; nothing can post")
        return
    empty = sorted(key for key, value in document.items() if value in ("", [], None))
    report.record(
        PASS,
        "configuration",
        f"{len(document)} keys"
        + (f", empty by choice: {', '.join(empty)}" if empty else ", none empty"),
    )


def check_deploy_parameters(ctx, report):
    """The two ARNs CloudFormation resolves with the deployer's credentials."""
    missing = []
    for suffix in ("data-feeds/kms-key-arn", "data-feeds/topic-arn"):
        try:
            value = ctx["ssm"].get_parameter(Name=f"/{ctx['prefix']}/{suffix}")["Parameter"]["Value"]
            ctx.setdefault("arns", {})[suffix] = value
        except Exception:
            missing.append(suffix)
    if missing:
        report.record(FAIL, "deploy parameters", f"absent: {', '.join(missing)}")
    else:
        report.record(PASS, "deploy parameters", "KMS key and SNS topic ARNs resolve")


def secret_exists(ctx, secret_id, key, required):
    """Whether a secret is there, for a caller that may not read its value.

    Returns a record triple. `DescribeSecret` returns metadata and never
    `SecretString`, so this answers the question without touching the token.
    """
    try:
        ctx["secrets"].describe_secret(SecretId=secret_id)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            if required:
                return (FAIL, f"secret {key}", "does not exist; the Lambdas raise at import")
            return (SKIP, f"secret {key}", "absent, so the CRM sync is off")
        return (SKIP, f"secret {key}", "the caller may read neither the value nor the metadata")
    return (SKIP, f"secret {key}", "exists; this caller may not read the value")


def check_secrets(ctx, report):
    for key, required in (("slack-token", True), ("hubspot-token", False)):
        secret_id = f"{ctx['prefix']}/{key}"
        try:
            value = ctx["secrets"].get_secret_value(SecretId=secret_id)["SecretString"].strip()
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException" and not required:
                report.record(SKIP, f"secret {key}", "absent, so the CRM sync is off")
            elif denied(error):
                # The caller may not read the value -- in the workflow, by
                # design. Whether the secret *exists* is a different question and
                # a deployment fact, so ask it: a required secret that is simply
                # gone fails the Lambda at import, and this is the one chance to
                # say so before the next notification does not arrive.
                report.record(*secret_exists(ctx, secret_id, key, required))
            else:
                report.record(FAIL, f"secret {key}", f"unreadable: {code or error}")
            continue
        if not value:
            report.record(FAIL, f"secret {key}", "present but empty")
            continue
        ctx["tokens"][key] = value
        # Length and nothing else. The value reaches a terminal and a CI log.
        report.record(PASS, f"secret {key}", f"{len(value)} characters")


def check_slack(ctx, report):
    token = ctx["tokens"].get("slack-token")
    if not token:
        report.record(SKIP, "slack identity", "no token to test")
        return
    try:
        answer = slack_call(token, "auth.test")
    except Exception as error:
        report.record(FAIL, "slack identity", f"auth.test failed: {error}")
        return
    if not answer.get("ok"):
        report.record(FAIL, "slack identity", f"auth.test says {answer.get('error')}")
        return
    report.record(PASS, "slack identity", f"{answer.get('user')} in {answer.get('team')}")

    channel = (ctx.get("config") or {}).get("slack_channel", "")
    if not channel:
        report.record(SKIP, "slack channel", "no channel configured")
        return
    try:
        info = slack_call(token, "conversations.info", {"channel": channel})
    except Exception as error:
        report.record(FAIL, "slack channel", f"conversations.info failed: {error}")
        return
    if not info.get("ok"):
        # `channel_not_found` here usually means a private channel the app was
        # never invited to, not a wrong id.
        report.record(FAIL, "slack channel", f"{channel}: {info.get('error')}")
        return
    room = info["channel"]
    member = room.get("is_member")
    status = PASS if member else FAIL
    report.record(
        status,
        "slack channel",
        f"#{room.get('name')}" + ("" if member else " — the app is not a member, so posts fail"),
    )


def check_hubspot(ctx, report):
    token = ctx["tokens"].get("hubspot-token")
    if not token:
        report.record(SKIP, "hubspot properties", "no token, the CRM sync is off")
        return
    try:
        payload = hubspot_get(token, "/crm/v3/properties/companies")
    except urllib.error.HTTPError as error:
        report.record(FAIL, "hubspot properties", f"HTTP {error.code} — check the app's scopes")
        return
    except Exception as error:
        report.record(FAIL, "hubspot properties", f"unreachable: {error}")
        return

    present = {item["name"] for item in payload.get("results", [])}
    missing = [name for name in HUBSPOT_PROPERTIES if name not in present]
    if missing:
        # This is the failure the check exists for: a write to a property that
        # does not exist fails at the PATCH, and nothing upstream notices.
        report.record(FAIL, "hubspot properties", f"absent in the portal: {', '.join(missing)}")
    else:
        report.record(PASS, "hubspot properties", f"all {len(HUBSPOT_PROPERTIES)} exist")


def check_feeds(ctx, report):
    bucket = ctx.get("bucket")
    if not bucket:
        report.record(SKIP, "data feeds", "no bucket known; is the consumer deployed?")
        return
    try:
        listing = ctx["s3"].list_objects_v2(Bucket=bucket, Prefix=f"{PROBE_FEED}/", MaxKeys=5)
    except Exception as error:
        status = SKIP if denied(error) else FAIL
        report.record(status, "data feeds", f"cannot list s3://{bucket}/{PROBE_FEED}/: {error}")
        return
    keys = [item["Key"] for item in listing.get("Contents", [])]
    if not keys:
        report.record(
            SKIP,
            "data feeds",
            f"no {PROBE_FEED} partitions yet; expect none for ~24 h after subscribing",
        )
        return
    try:
        body = ctx["s3"].get_object(Bucket=bucket, Key=keys[0])["Body"].read()
    except Exception as error:
        # A KMS denial lands here rather than on the list above, and for the
        # Lambda roles that is a real fault -- but the caller may simply have no
        # grant on the key, which is not.
        status = SKIP if denied(error) else FAIL
        report.record(status, "data feeds", f"cannot read {keys[0]}: {error}")
        return
    rows = max(len(body.decode("utf-8", "replace").splitlines()) - 1, 0)
    report.record(
        PASS, "data feeds", f"{PROBE_FEED}: {len(keys)} partition(s) listed, {rows} rows in {keys[0]}"
    )


def check_tables(ctx, report):
    tables = {
        "watermarks": f"{ctx['prefix']}-data-feeds-watermarks",
        "event cards": f"{ctx['prefix']}-event-cards",
        "change sets": f"{ctx['prefix']}-change-sets",
    }
    missing, unreadable = [], []
    for label, table in tables.items():
        try:
            ctx["dynamodb"].describe_table(TableName=table)
        except Exception as error:
            (unreadable if denied(error) else missing).append(label)
    if missing:
        report.record(FAIL, "dynamodb tables", f"absent: {', '.join(missing)}")
    elif unreadable:
        report.record(SKIP, "dynamodb tables", f"the caller may not describe {', '.join(unreadable)}")
    else:
        report.record(PASS, "dynamodb tables", "watermarks, event cards, change sets")


def check_invoicing(ctx, report):
    """The `invoicing` API, which only exists from botocore 1.35.71."""
    try:
        client = ctx["session"].client("invoicing")
    except Exception as error:
        report.record(FAIL, "invoicing api", f"no client: {error}; upgrade botocore")
        return
    today = datetime.date.today()
    start = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    try:
        answer = client.list_invoice_summaries(
            Selector={"ResourceType": "ACCOUNT_ID", "Value": ctx["account"]},
            Filter={"TimeInterval": {
                "StartDate": start.strftime("%Y-%m-%d"),
                "EndDate": today.replace(day=1).strftime("%Y-%m-%d"),
            }},
        )
    except Exception as error:
        if denied(error):
            report.record(SKIP, "invoicing api", "the caller may not call ListInvoiceSummaries")
        else:
            report.record(FAIL, "invoicing api", f"ListInvoiceSummaries failed: {error}")
        return
    count = len(answer.get("InvoiceSummaries", []))
    report.record(PASS, "invoicing api", f"{count} document(s) for {start:%B %Y}")


def check_invoice_rendering(ctx, report):
    """Render one synthetic invoice, because an unset issuer raises nothing.

    `sales_invoice.invoices_for()` returns an empty list and logs a line when
    `invoice.supplier` is empty, so a misconfigured deployment simply stops
    invoicing AWS and says so to nobody. Importing the real module with the real
    configuration is the only way to see that from outside.
    """
    # The imported modules build their own boto3 clients from the default
    # session, not from ours, so the profile and region have to reach them
    # through the environment or they read a different account entirely — which
    # surfaces as a bewildering ParameterNotFound on a parameter that plainly
    # exists.
    #
    # Assigned, never setdefault: these are the values this run already resolved
    # and built its session from, so deferring to a stale AWS_PROFILE in the
    # operator's shell would point this one check at a different account while
    # the other fourteen report on the intended one. An ambient variable is only
    # left alone where no flag replaced it — `--profile` absent means the session
    # took the ambient default too, so the two still agree.
    os.environ["CONFIG_PARAMETER"] = f"/{ctx['prefix']}/config"
    os.environ["AWS_DEFAULT_REGION"] = ctx["region"]
    if ctx.get("profile"):
        os.environ["AWS_PROFILE"] = ctx["profile"]
    # The renderer resolves the buyer's name through `lookups`, which reads the
    # feed bucket from the environment. Without it the import still succeeds and
    # prints a lookup failure that has nothing to do with what is being checked.
    if ctx.get("bucket"):
        os.environ["DATA_FEEDS_BUCKET"] = ctx["bucket"]
    sys.path[:0] = [str(REPO / "shared/python"), str(REPO / "data-feeds/consumer/src")]
    try:
        import sales_invoice
    except Exception as error:
        report.record(FAIL, "invoice rendering", f"cannot import sales_invoice: {error}")
        return

    if not sales_invoice.SUPPLIER:
        report.record(
            FAIL, "invoice rendering", "invoice.supplier is empty, so no invoice is ever raised"
        )
        return

    # **`render()` succeeding does not mean an invoice is ever raised.** The two
    # are separate gates: `invoices_for()` declines without a VAT note, while
    # `render()` is handed a built invoice and will happily draw one. Checking
    # only the renderer would report a green deployment that silently issues
    # nothing — the exact failure this script exists to catch, and the reason it
    # already refuses to treat a skip as a pass.
    if not sales_invoice.VAT_NOTE:
        detail = (
            f"invoice.jurisdiction is {sales_invoice.JURISDICTION!r}, which ships no VAT "
            "note, and invoice.vat_note is empty"
            if sales_invoice.JURISDICTION
            else "neither invoice.jurisdiction nor invoice.vat_note is set"
        )
        report.record(FAIL, "invoice rendering", f"{detail}: no sales invoice is ever raised")
        return

    # Through `vat_amounts` rather than as three hand-written numbers, so this
    # renders under the treatment the environment is actually configured for and
    # a hand-written fixture cannot drift from what `invoice_from` builds.
    taxable, vat, total = sales_invoice.vat_amounts(96.28)
    invoice = {
        "number": "SMOKE-00000000-0000", "date": "2026-01-01", "currency": "USD",
        "gross": 100.0, "fee": 3.0, "fee_vat": 0.72, "net": 96.28,
        "taxable": taxable, "vat": vat, "total": total,
        "broker": "AWS_EUROPE", "reference": "SMOKETEST", "bank_trace": "",
        "fee_invoice": "", "sale_invoice": "", "agreement": "", "account": "",
        "period_start": "", "period_end": "",
    }
    try:
        document = sales_invoice.render(invoice)
    except Exception as error:
        report.record(FAIL, "invoice rendering", f"render failed: {error}")
        return
    signed = "signed" if sales_invoice.SIGNATORY else "unsigned — invoice.signatory is empty"
    rate = sales_invoice.VAT_RATE
    treatment = "zero-rated"
    if rate:
        inside = "included in" if sales_invoice.VAT_INCLUSIVE else "added to"
        treatment = f"VAT {rate * 100:.0f}% {inside} the payout"
    report.record(PASS, "invoice rendering", f"{len(document):,} byte PDF, {signed}, {treatment}")


# Each function's role, and what its code actually does, as (action, resource)
# pairs. **The resource matters.** Every policy here is scoped to named ARNs, so
# simulating against `*` reports every action as denied and reads as four broken
# roles — a false alarm that is worse than no check, because it is the shape of a
# real one. Kept short on purpose: one representative action per permission that
# has ever been wrong.
LAMBDA_ACTIONS = {
    "events-handler": [
        ("ssm:GetParameter", "config"), ("secretsmanager:GetSecretValue", "slack-token"),
        ("s3:GetObject", "feed-objects"), ("dynamodb:PutItem", "event-cards"),
    ],
    "data-feed-handler": [
        ("ssm:GetParameter", "config"), ("secretsmanager:GetSecretValue", "slack-token"),
        ("s3:GetObject", "feed-objects"), ("dynamodb:PutItem", "watermarks"),
        ("invoicing:GetInvoicePDF", "any"),
    ],
    "month-end-pack": [
        ("ssm:GetParameter", "config"), ("secretsmanager:GetSecretValue", "slack-token"),
        ("s3:ListBucket", "feed-bucket"), ("invoicing:ListInvoiceSummaries", "any"),
    ],
    "change-set-sweep": [
        ("ssm:GetParameter", "config"), ("secretsmanager:GetSecretValue", "slack-token"),
        ("dynamodb:UpdateItem", "change-sets"),
    ],
}


def resource_arns(ctx):
    """The ARNs the policies are actually written against."""
    region, account, prefix = ctx["region"], ctx["account"], ctx["prefix"]
    arns = {
        "config": f"arn:aws:ssm:{region}:{account}:parameter/{prefix}/config",
        "event-cards": f"arn:aws:dynamodb:{region}:{account}:table/{prefix}-event-cards",
        "change-sets": f"arn:aws:dynamodb:{region}:{account}:table/{prefix}-change-sets",
        "watermarks": f"arn:aws:dynamodb:{region}:{account}:table/{prefix}-data-feeds-watermarks",
        "any": "*",
    }
    if ctx.get("bucket"):
        arns["feed-bucket"] = f"arn:aws:s3:::{ctx['bucket']}"
        arns["feed-objects"] = f"arn:aws:s3:::{ctx['bucket']}/*"
    # Secret ARNs carry a random six-character suffix, so they are looked up
    # rather than built.
    try:
        arns["slack-token"] = ctx["secrets"].describe_secret(
            SecretId=f"{prefix}/slack-token"
        )["ARN"]
    except Exception:
        pass
    return arns


def check_lambda_permissions(ctx, report):
    """Ask IAM what each execution role may do, rather than inferring from ours."""
    iam = ctx["session"].client("iam")
    arns = resource_arns(ctx)
    for suffix, wanted in LAMBDA_ACTIONS.items():
        function = f"{ctx['prefix']}-{suffix}"
        try:
            role = ctx["lambda"].get_function_configuration(FunctionName=function)["Role"]
        except Exception:
            report.record(SKIP, f"role {suffix}", "function not deployed")
            continue

        denied, unknown = [], []
        for action, key in wanted:
            resource = arns.get(key)
            if not resource:
                unknown.append(action)
                continue
            try:
                # One action against its own resource. Simulating several at once
                # evaluates every action against every resource, which denies
                # most of them for reasons that are not real.
                answer = iam.simulate_principal_policy(
                    PolicySourceArn=role, ActionNames=[action], ResourceArns=[resource]
                )
            except ClientError as error:
                code = error.response.get("Error", {}).get("Code", "")
                report.record(
                    SKIP,
                    f"role {suffix}",
                    f"cannot simulate ({code}); grant iam:SimulatePrincipalPolicy to check this",
                )
                denied, unknown = None, None
                break
            if any(r["EvalDecision"] != "allowed" for r in answer["EvaluationResults"]):
                denied.append(action)
        if denied is None:
            continue

        if denied:
            report.record(FAIL, f"role {suffix}", f"denied: {', '.join(denied)}")
        elif unknown:
            report.record(
                SKIP, f"role {suffix}", f"no resource to test against for {', '.join(unknown)}"
            )
        else:
            report.record(PASS, f"role {suffix}", f"{len(wanted)} actions allowed")


def post_card(ctx, report):
    token = ctx["tokens"].get("slack-token")
    channel = (ctx.get("config") or {}).get("slack_channel", "")
    if not (token and channel):
        report.record(SKIP, "slack round trip", "no token or channel")
        return
    failures = len(report.failed())
    text = (
        f"✅ Smoke test passed — {ctx['prefix']}"
        if not failures
        else f"❌ Smoke test: {failures} check(s) failed — {ctx['prefix']}"
    )
    try:
        answer = slack_post(token, channel, text)
    except Exception as error:
        report.record(FAIL, "slack round trip", f"post failed: {error}")
        return
    if answer.get("ok"):
        report.record(PASS, "slack round trip", "card delivered")
    else:
        report.record(FAIL, "slack round trip", f"Slack says {answer.get('error')}")


CHECKS = (
    check_configuration,
    check_deploy_parameters,
    check_secrets,
    check_slack,
    check_hubspot,
    check_feeds,
    check_tables,
    check_invoicing,
    check_invoice_rendering,
    check_lambda_permissions,
)


def feed_bucket(ctx):
    """The bucket the deployed consumer reads, rather than a guess from a name."""
    try:
        env = ctx["lambda"].get_function_configuration(
            FunctionName=f"{ctx['prefix']}-data-feed-handler"
        )["Environment"]["Variables"]
        return env.get("DATA_FEEDS_BUCKET", "")
    except Exception:
        return ""


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", default="config.toml", type=Path)
    parser.add_argument("--prefix", help="project prefix; read from the config file when absent")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--region", default=None)
    parser.add_argument("--bucket", help="feed bucket, when the consumer is not deployed yet")
    parser.add_argument(
        "--post", action="store_true", help="also post one card, to prove the whole path"
    )
    args = parser.parse_args()

    config = tomllib.loads(args.config.read_text()) if args.config.exists() else {}
    prefix = (args.prefix or config.get("project_prefix") or "").strip("/")
    region = args.region or config.get("region") or "us-east-1"
    if not prefix:
        sys.exit("no project prefix: pass --prefix, or run from a directory with config.toml")

    session = boto3.Session(profile_name=args.profile, region_name=region)
    try:
        account = session.client("sts").get_caller_identity()["Account"]
    except (ClientError, BotoCoreError) as error:
        sys.exit(f"no usable AWS credentials: {error}")

    ctx = {
        "prefix": prefix,
        "region": region,
        "profile": args.profile,
        "session": session,
        "account": account,
        "ssm": session.client("ssm"),
        "secrets": session.client("secretsmanager"),
        "s3": session.client("s3"),
        "dynamodb": session.client("dynamodb"),
        "lambda": session.client("lambda"),
        "tokens": {},
    }
    ctx["bucket"] = args.bucket or feed_bucket(ctx)

    print(f"Smoke testing {prefix} in {region}, account {account}\n")
    report = Report()
    for check in CHECKS:
        try:
            check(ctx, report)
        except Exception as error:
            # A check that blows up is a failed check, never a failed run: the
            # ones after it are usually the ones that explain why.
            report.record(FAIL, check.__name__.replace("check_", ""), f"raised {error!r}")
    if args.post:
        post_card(ctx, report)

    sys.exit(report.summary())


if __name__ == "__main__":
    main()

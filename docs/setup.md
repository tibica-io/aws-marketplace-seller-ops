# Setup guide

Deploy the four stacks into the AWS account that owns your Marketplace seller
listings, and post to a Slack channel of your choice. Every operator-specific
value lives outside the repository:

| What | Where | Written by |
| :--- | :--- | :--- |
| Slack bot token | Secrets Manager `<prefix>/slack-token` | you, by hand |
| HubSpot private app token (optional) | Secrets Manager `<prefix>/hubspot-token` | you, by hand |
| KMS key ARN and SNS topic ARN of the feed bucket | SSM `/<prefix>/data-feeds/*` | `scripts/configure.py` |
| Channel, mentions, HubSpot portal link, invoice issuer | SSM `/<prefix>/config` (one JSON document) | `scripts/configure.py` |

`<prefix>` is the stacks' `ProjectPrefix` parameter, `perfsys-aws-seller-marketplace`
by default. The AWS account id appears nowhere: every template builds ARNs from
`${AWS::AccountId}`.

## Prerequisites

- An AWS account **registered as a Marketplace seller**, with at least one
  listing. This reports on a seller account; it is not useful on a buyer one.
- **`us-east-1`, and that is not a preference.** The Marketplace Catalog and
  Agreement APIs and `invoicing:GetInvoicePDF` exist only there. The `region`
  key in `config.toml` is there for completeness; changing it does not work.
- **A Seller Data Feeds subscription.** It is a prerequisite, not something
  these stacks set up — see step 3, and expect the first delivery the night
  after you subscribe.
- AWS CLI v2 and SAM CLI, with a profile that can deploy CloudFormation.
  `sam build` needs Docker unless you have a local Python 3.13.
- Python 3.13 (3.11 or later is enough for `configure.py`)
- A Slack workspace where you can install an app
- **Optional:** HubSpot, with a private app token and twelve custom Company
  properties you create yourself — step 2a. Without a token the CRM sync is
  off and everything else works.
- **If you want the invoicing half:** a VAT registration, and an accountant's
  wording for your jurisdiction. The repository ships legal notes for `EE`
  only, and raises no invoices at all until `invoice.jurisdiction` is set.

Running cost, so there are no surprises: four stacks, three DynamoDB tables of
a few hundred bytes, two Lambdas invoked a handful of times a day, and a Glue
crawler that runs once daily. The feed bucket grows by a few hundred KB a
month. Athena is pay-per-query and only if you use it.

## 1. Create the Slack app

1. Create an app at <https://api.slack.com/apps>, from scratch.
2. Under **OAuth & Permissions**, add the bot scopes `chat:write` and `files:write`.
3. Install the app to the workspace and copy the **Bot User OAuth Token** (`xoxb-…`).
4. Invite the bot to the target channel: `/invite @<app name>`.
5. Copy the channel id: channel name → **View channel details** → bottom of the dialog.

## 2. Store the tokens in Secrets Manager

Store each token as a plain string, not as JSON. Read it from a prompt, so it
reaches neither your shell history nor a file:

```bash
PREFIX=perfsys-aws-seller-marketplace
read -rs SLACK_TOKEN
aws secretsmanager create-secret --region us-east-1 --profile <profile> \
  --name "$PREFIX/slack-token" \
  --description "Slack bot token for AWS Marketplace notifications" \
  --secret-string "$SLACK_TOKEN"
unset SLACK_TOKEN
```

The HubSpot token is optional. Without the secret, the CRM sync is off and
everything else works. To enable it, create a HubSpot private app with
`crm.objects.companies.read` and `crm.objects.companies.write`, then:

```bash
read -rs HUBSPOT_TOKEN
aws secretsmanager create-secret --region us-east-1 --profile <profile> \
  --name "$PREFIX/hubspot-token" --secret-string "$HUBSPOT_TOKEN"
unset HUBSPOT_TOKEN
```

### 2a. Create the HubSpot Company properties

**The sync writes twelve custom properties and creates none of them.** A
property that does not exist in the portal makes the whole `PATCH` fail, and
the stack is built to swallow CRM failures so a slow HubSpot cannot cost you a
Slack notification. `scripts/smoke_test.py` reports any that are missing, but
only after you have deployed. Create them first, under **Settings → Properties
→ Company**:

| Property (internal name) | Field type |
| :--- | :--- |
| `primary_aws_account_id` | Single-line text |
| `aws_account_ids_all` | Multi-line text |
| `aws_accounts_count` | Number |
| `aws_data_source` | Single-line text |
| `aws_source_account_ref` | Single-line text |
| `aws_marketplace_customer` | Single checkbox (boolean) |
| `aws_marketplace_first_subscription` | Date picker |
| `aws_marketplace_last_event` | Single-line text |
| `aws_marketplace_last_event_date` | Date picker |
| `aws_marketplace_agreements` | Multi-line text |
| `aws_marketplace_offers` | Multi-line text |
| `aws_marketplace_products` | Multi-line text |

The internal name is what matters and the portal derives it from the label, so
check it rather than trusting the label to produce it.

Nothing outside that list is ever written — not `lifecyclestage`, not the
owner. Set `hubspot.skip_domains` in `config.toml` to your own domains before
the first run, or the sync will create a company for you, on your own customer
list.

To rotate a token, run `aws secretsmanager put-secret-value` with the same
name. The Lambdas read it at cold start, so publish a new version or wait for
the containers to recycle. A redeploy does both.

## 3. Set up Seller Data Feeds

Follow [`data-feeds/README.md`](../data-feeds/README.md) to deploy the infra
stack (bucket, KMS key, SNS topic) and subscribe to Data Feeds in the
Marketplace Management Portal. Note the KMS key ARN and the SNS topic ARN in
the stack's outputs.

## 4. Write the configuration

```bash
cp config.example.toml config.toml   # gitignored
$EDITOR config.toml
python scripts/configure.py push --profile <profile> --dry-run
python scripts/configure.py push --profile <profile>
```

`config.example.toml` documents every key. Required: `data_feeds.kms_key_arn`,
`data_feeds.topic_arn`, `slack.channel`. Leave `invoice.supplier` empty unless
you want an invoice to AWS raised for every payout.

SSM is the source of truth, not your laptop. On another machine, rebuild the
file with:

```bash
python scripts/configure.py pull --prefix "$PREFIX" --region us-east-1 --profile <profile>
```

A configuration change reaches the Lambdas at their next cold start. Redeploy
to apply it at once.

## 5. Deploy

### From GitHub Actions (recommended)

If you chose a `project_prefix` other than the default, change `PROJECT_PREFIX`
in `.github/workflows/deploy.yml` to match — **and that is now the only place**.
The four stack names and every bucket, table and SSM parameter name are derived
from it in the workflow.

This paragraph used to claim the prefix lived "in two places". It lived in
eight, and three of the others were template `Default:` lines the workflow never
overrode, which pointed a second adopter's Lambdas at the original operator's
bucket without failing. Those defaults are gone: the parameters are required
now, so a deploy that omits them stops rather than silently reading somebody
else's account. If you deploy by hand, pass them — see `samconfig.toml`.

1. Deploy the OIDC role once, by hand:
   ```bash
   aws cloudformation deploy --stack-name "$PREFIX-github-deploy-role" \
     --template-file .github/deploy-role.yaml --capabilities CAPABILITY_NAMED_IAM \
     --parameter-overrides GitHubRepository=<owner>/<repo> \
     --profile <profile> --region us-east-1
   ```
2. Set the repository variable `AWS_DEPLOY_ROLE_ARN` to the stack's `RoleArn` output.
3. Create the GitHub environments `production` and `production-infra`, each
   with a deployment branch policy that allows only `main`, and each with
   yourself as a **required reviewer** so a deploy waits for a human. That
   protection rule needs a public repository or GitHub Enterprise; on a private
   repository on the `team` plan the API answers `422 Please ensure the billing
   plan supports the required reviewers protection rule`, and the branch policy
   is the only gate you get.

   Leave `prevent_self_review` **off** while you are the only maintainer —
   turning it on makes every deploy unapprovable. For the same reason, protect
   `main` with required status checks `test` and `build` and `enforce_admins`
   on, but leave required approving reviews at `0`: GitHub does not let you
   approve your own pull request, so raising it would block every merge rather
   than add a reviewer.
4. Merge to `main`. The workflow needs no token secrets. Everything comes from
   steps 2 and 4.

### By hand

See "Break-glass: deploying by hand" in [`CLAUDE.md`](../CLAUDE.md). Remove the
`profile` line from `samconfig.toml`, or set it to your own profile.

## 6. Verify

```bash
python scripts/smoke_test.py --profile <profile>
```

Fifteen checks, read-only, one line each, non-zero exit if any fails. It covers
the configuration document, both secrets, the Slack token and channel, every
HubSpot property this stack writes, a real feed read, the three DynamoDB tables,
the invoicing API, and one rendered invoice PDF. Add `--post` to put a single
card in the channel and prove the whole path.

It also asks IAM, per function, whether the **execution role** may do what the
code does. That matters because every other check runs with your credentials,
which are usually broader than a role's — the way a deploy role missing
`ssm:GetParameters` once reached production. A check it cannot run reports
`SKIP`, never `PASS`.

> [!NOTE]
> Those four role checks need `iam:SimulatePrincipalPolicy` and
> `secretsmanager:DescribeSecret`. A deploy role created before 2026-11-10 has
> neither, so in the workflow they skip rather than run. Redeploy it (step 5.1)
> to turn them on. `DescribeSecret` returns a secret's name and ARN, never its
> value — CI still cannot reach a token.

Then, by hand:

- Edit any listing in the Marketplace Management Portal. A `Marketplace API
  write: StartChangeSet` card should post within seconds.
- Expect no data feed messages for about 24 hours. The first sighting of each
  feed seeds its watermark and posts nothing.

## Migrating an existing deployment

A deployment from before this change kept the token in a template parameter. To
move over:

1. Rotate the Slack token: **OAuth & Permissions → Revoke**, then reinstall the app.
2. Complete step 2 with the new token, and step 4.
3. Update the deploy role (step 5.1). It needs `ssm:GetParameters` so
   CloudFormation can resolve the ARNs.
4. Merge. Then delete the old `SLACK_TOKEN` and `HUBSPOT_TOKEN` repository
   secrets, which nothing reads any more.

## Troubleshooting a silent channel

Silence is this system's default, which makes a broken pipeline and a quiet
week look identical. Work down this list before assuming a fault.

1. **Is it the first 24 hours?** First sighting of a feed seeds its watermark
   and posts nothing. Expected, and it is the commonest false alarm.
2. **Has anything been delivered?** `aws s3 ls s3://<bucket>/ --recursive
   --profile <profile> | tail`. No objects at all means the Marketplace portal
   subscription is not wired to this bucket — step 3, not a code problem.
3. **Did the Lambda run?** `aws logs tail /aws/lambda/<prefix>-data-feed-handler
   --since 2d --profile <profile>`. No invocations means SNS is not reaching
   it; check the topic subscription.
4. **Did it run and decide to stay quiet?** The log says which: `SKIPPED`, a
   `COMPLETED` with no files, no rows past the watermark, or a feed in
   `SILENT_FEEDS`. All four are correct behaviour.
5. **Is the channel right, and is the bot still in it?** A bot removed from a
   channel fails every post, and `settings.require()` only catches an *empty*
   channel id, not a wrong one. `python scripts/smoke_test.py --post` puts one
   card in the channel and is the fastest way to be sure.
6. **Events, not feeds?** The EventBridge side is seconds, not hours. Edit any
   listing in the portal; a `Marketplace API write` card should appear almost
   at once. If feeds are silent but events work, the problem is in the feed
   half only, and the reverse.

To re-announce one feed's tail, delete its watermark item:
`aws dynamodb delete-item --table-name <prefix>-data-feeds-watermarks
--key '{"feed_type":{"S":"AgreementFeed_V1"}}'`. It posts to the live channel.

## Removing it

Deleting the four stacks does **not** leave a clean account, and two of the
leftovers are deliberate.

1. **Unsubscribe in the Marketplace Management Portal first.** The subscription
   outlives the stacks. Leave it and AWS keeps writing daily CSVs into a bucket
   nothing manages any more.
2. Delete the stacks in reverse dependency order: catalog, consumer, events,
   then infra.
3. **Retained on purpose, so delete them by hand if you mean to.** The feed
   bucket and its KMS key (`DeletionPolicy: Retain` — they hold the whole
   history), and the watermark table. An expired or absent watermark is
   indistinguishable from a never-seen feed, which is why it is retained rather
   than TTL'd.
4. Delete the two Secrets Manager secrets and the SSM parameters under
   `/<prefix>/`, and revoke the Slack and HubSpot tokens at their source — a
   deleted secret does not invalidate the token itself.
5. Delete the `<prefix>-github-deploy-role` stack, and the `AWS_DEPLOY_ROLE_ARN`
   repository variable.

The two DynamoDB pointer tables (`-event-cards`, `-change-sets`) have TTLs and
go with their stacks.

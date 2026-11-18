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

- An AWS account registered as a Marketplace seller, in `us-east-1`
- AWS CLI v2 and SAM CLI, with a profile that can deploy CloudFormation
- Python 3.13 (3.11 or later is enough for `configure.py`)
- A Slack workspace where you can install an app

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
in `.github/workflows/deploy.yml` to match. The workflow passes it to every
stack and builds each SSM parameter name from it. The templates carry the
default prefix in their own `Default:` lines, which CloudFormation cannot
`!Sub`, so a stack deployed without the override resolves someone else's
parameter names — this is the one value that has to be set in two places.

1. Deploy the OIDC role once, by hand:
   ```bash
   aws cloudformation deploy --stack-name "$PREFIX-github-deploy-role" \
     --template-file .github/deploy-role.yaml --capabilities CAPABILITY_NAMED_IAM \
     --parameter-overrides GitHubRepository=<owner>/<repo> \
     --profile <profile> --region us-east-1
   ```
2. Set the repository variable `AWS_DEPLOY_ROLE_ARN` to the stack's `RoleArn` output.
3. Create the GitHub environments `production` and `production-infra`, each
   with a deployment branch policy that allows only `main`.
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

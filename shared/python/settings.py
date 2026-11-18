"""Deployment settings: one JSON document in SSM, the two tokens in Secrets Manager.

Nothing that identifies an operator — the Slack channel, who gets mentioned, the
HubSpot portal, the legal entity printed on an invoice — lives in this repository
or in a template default. `scripts/configure.py` writes `config.toml` to a single
SSM parameter, and every Lambda reads it once per cold start.

**One parameter, not one per key.** SSM rejects an empty value, and half of these
settings are legitimately empty (no VAT mention, no HubSpot portal, no bank
details). A JSON document carries empties and lists without a sentinel, costs one
API call, and stays far inside the 4 KB standard tier.

**The environment wins over SSM.** That is what keeps the test suite offline —
`tests/conftest.py` sets the variables and `CONFIG_PARAMETER` stays unset — and it
lets an operator override one value from the Lambda console without a deploy.

**Tokens are fetched at runtime, not resolved into the environment.** A
`{{resolve:secretsmanager:…}}` reference would print the token in the Lambda
console to anyone with `lambda:GetFunctionConfiguration`. An absent secret reads
as empty, which for HubSpot is exactly "integration disabled".

A failure to read the configuration raises at import. Posting to a guessed
channel is worse than an invocation that fails and is retried.
"""

import json
import os

import boto3
from botocore.exceptions import ClientError

CONFIG_PARAMETER = os.environ.get("CONFIG_PARAMETER", "")


def _load():
    if not CONFIG_PARAMETER:
        return {}
    response = boto3.client("ssm").get_parameter(Name=CONFIG_PARAMETER)
    return json.loads(response["Parameter"]["Value"])


CONFIG = _load()


def get(name, default=""):
    """`NAME` from the environment, else `name` from the SSM document, else `default`."""
    if name in os.environ:
        return os.environ[name]
    value = CONFIG.get(name.lower())
    if value is None:
        return default
    if isinstance(value, list):
        return "|".join(str(item) for item in value)
    return str(value)


def lines(name):
    """A multi-line setting: a list in `config.toml`, pipe-separated in the environment."""
    return [line for line in get(name).split("|") if line.strip()]


def secret(name):
    """A token: `NAME` from the environment, else the secret named by `NAME_SECRET`.

    Empty when neither is set or the secret cannot be read, so an optional
    integration switches itself off instead of failing the invocation.

    **Every failure degrades, not just a missing secret.** This is called at
    module import by `announce.py`, `notify.py` and `hubspot.py`, so anything
    raising here kills the import and with it the notification that is the whole
    product — for a throttle, or a `KMSAccessDenied` on a customer-managed key,
    neither of which says the configuration is wrong. The predecessor was
    `os.environ.get()`, which could not fail at all, and losing a Slack card
    because HubSpot's secret was briefly unreadable is a plain regression.

    A required token reading as empty is caught at import by the caller instead,
    through `require()` below, which is the right place: only the caller knows
    whether it can work without one.
    """
    if os.environ.get(name):
        return os.environ[name]
    secret_id = os.environ.get(f"{name}_SECRET", "")
    if not secret_id:
        return ""
    try:
        return boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"].strip()
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            print(f"{secret_id}: no such secret, treating {name} as unset")
        else:
            print(f"{secret_id}: unreadable ({code or error}), treating {name} as unset")
        return ""
    except Exception as error:
        print(f"{secret_id}: unreadable ({error}), treating {name} as unset")
        return ""


def require(name, value):
    """`value`, or raise at import if it is empty.

    **The fail-fast these modules used to get for free.** `os.environ["…"]`
    raised `KeyError` the moment a Lambda with no Slack token cold-started, and
    the deploy's smoke test caught it there. `get()` and `secret()` both return
    `""` instead — deliberately, because an absent setting has to be able to mean
    "off", which is exactly what the HubSpot token's absence means.

    For the Slack token and channel it cannot mean that. An empty token builds a
    `WebClient` that raises on the first *real* notification instead, and an
    empty channel posts nowhere: the stack looks deployed, the smoke test looks
    plausible, and the channel is silently dead until somebody notices nothing
    has arrived. Failing at import turns that into a failure with a cause
    attached, at the moment the bad configuration ships.
    """
    if not value:
        where = f"the SSM document {CONFIG_PARAMETER}" if CONFIG_PARAMETER else "the environment"
        raise RuntimeError(
            f"{name} is empty. Set it in {where}, or for a token in Secrets "
            f"Manager as {name}_SECRET. See docs/setup.md."
        )
    return value

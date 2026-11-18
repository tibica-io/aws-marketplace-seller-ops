"""Posting to Slack, and the two text helpers every card in this stack uses.

Split out of `handler.py` so the scheduled sweep can post without importing it.
That is not tidiness: both stacks in this repository have a module named
`handler`, so `import handler` resolves to whichever directory sits earlier on
`sys.path` — under the test suite that is the data feeds consumer's, silently.
`tests/conftest.py` already loads the two by path to survive it. A module with an
unambiguous name is the version of that fix which does not need a workaround.
"""

from slack_sdk import WebClient

import settings

# Required, not optional: see settings.require(). An empty token or channel
# fails at the first real notification rather than here, with the channel
# silently dead in between.
SLACK_TOKEN = settings.require("SLACK_TOKEN", settings.secret("SLACK_TOKEN"))
SLACK_CHANNEL = settings.require("SLACK_CHANNEL", settings.get("SLACK_CHANNEL"))
SLACK_USERNAME = settings.get("SLACK_USERNAME", "AWS Marketplace")
SLACK_ICON_EMOJI = settings.get("SLACK_ICON_EMOJI")
SLACK_ALERT_MENTION = settings.get("SLACK_ALERT_MENTION", "<!here>")

client = WebClient(token=SLACK_TOKEN)


def lines(pairs):
    """`*Label:* value` per populated pair."""
    return "\n".join(f"*{label}:* {value}" for label, value in pairs if value)


def id_tag(value):
    """An identifier in a code span, or nothing at all when the event omits it."""
    value = (value or "").strip()
    return f"`{value}`" if value else ""


def post(fallback, blocks, thread_ts=None):
    """Post a card and return its timestamp, so a later card can reply to it.

    **Every threaded reply is also sent to the channel.** That is Slack's "Also
    send to #aws-marketplace" checkbox (`reply_broadcast`), and it is a property
    of `post()` rather than a flag each caller passes, because a caller that
    forgets it posts into a thread nobody opens — this channel's threads hang off
    cards that are hours to a day old, and no reader scrolls back. Making it
    structural means the mistake cannot be made.

    `reply_broadcast` means nothing without `thread_ts`, so it is sent as None
    rather than False and stays out of the payload for every unthreaded caller.
    """
    response = client.chat_postMessage(
        channel=SLACK_CHANNEL,
        text=fallback,
        blocks=blocks,
        username=SLACK_USERNAME,
        icon_emoji=SLACK_ICON_EMOJI,
        thread_ts=thread_ts,
        reply_broadcast=True if thread_ts else None,
    )
    return response.get("ts")

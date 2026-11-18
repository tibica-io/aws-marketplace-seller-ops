"""Posting to Slack for the data feeds stack.

Split out of `handler.py` for the same reason `src/notify.py` was split out of the
events stack's: the monthly pack Lambda needs to post, and `import handler` is
ambiguous in this repository — both stacks have a module named `handler`, so the
import resolves by `sys.path` order rather than by intent. A module with an
unambiguous name is the version of that fix which needs no workaround.

It also keeps one copy of the `reply_broadcast` rule. That flag belongs to
`post()` rather than to each caller, because a reply nobody opens is not a
notification: every thread here hangs off a card that is hours to a day old,
since the feeds lag EventBridge by 8–17 h, and nobody scrolls back that far. A
second `post()` elsewhere in the stack would eventually forget it and publish to
an empty room.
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
# Who owns the VAT reclaim. A person, not a channel mention: one named owner has
# to forward the document, and the channel does not need paging for it.
SLACK_VAT_MENTION = settings.get("SLACK_VAT_MENTION")

client = WebClient(token=SLACK_TOKEN)


def post(fallback, blocks, thread_ts=None):
    """Post a card and return its timestamp, so attachments can thread under it.

    **Every threaded reply is also sent to the channel** — Slack's "Also send to
    #aws-marketplace" checkbox (`reply_broadcast`). It belongs to `post()` rather
    than to each caller because a reply nobody opens is not a notification: every
    thread here hangs off a card that is hours to a day old, since the feeds lag
    EventBridge by 8–17 h, and nobody scrolls back that far. A caller that forgot
    the flag would silently publish to an empty room.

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


def upload(payload, filename, title, thread_ts=None):
    """Attach a file, optionally inside a thread.

    **A file cannot be broadcast.** `files_upload_v2` accepts `thread_ts` but has
    no `reply_broadcast` — Slack offers no way to tick "Also send to #channel" on
    an upload. So anything a reader has to *act* on goes through `post()` first
    and the file sits underneath it; an upload's own `initial_comment` would bury
    that line inside a thread. Callers own that ordering; this only carries the
    bytes.
    """
    client.files_upload_v2(
        channel=SLACK_CHANNEL,
        thread_ts=thread_ts,
        file=payload,
        filename=filename,
        title=title,
    )

"""Reports change sets still preparing long after they should have resolved.

Every other card in this stack answers an event. This one answers an absence: a
product edit can sit in `PREPARING` for hours with the channel showing nothing
but the submission card, which is worth saying out loud.

**It is not an alert, and the history is why.** This was built after three of six
edits on 2026-09-16 appeared to stall forever, and it paged the channel on the
belief that AWS emits nothing further for a change set in that state. Measured
later over all 66 change sets in the catalog from 2026-07-03 to 2026-09-30, that
belief is simply wrong: **every one resolved**, those three included — they came
back FAILED after 33.6 h. Nobody had waited long enough.

What the measurement does show is a long tail. 51 of 66 finished inside four
minutes; 12 took longer than half an hour, spread from 63 min to 5.2 days. The
two populations overlap continuously, so no threshold separates "slow" from
"stuck" and every one of those 12 would have paged. The outcome card always
arrives in the end, which makes a pending edit a thing to know about rather than
a thing to wake someone for — so this warns, without `SLACK_ALERT_MENTION`, and
does not claim the edit failed.

The warning replies to the submission card, so it appears against the product it
belongs to, and is broadcast because a reply nobody opens is not a notification.
`change_sets.claim_stuck()` keeps it to one per change set however often this
runs.
"""

import change_sets
import formatting
import lookups
from notify import id_tag, lines, post


def stuck_card(summary):
    product = change_sets.product_label((summary.get("EntityIdList") or [""])[0])
    title = change_sets.headline_name(product)
    headline = "⏳ Change set still preparing"
    body = lines(
        [
            ("Product", product),
            ("Change set", summary.get("ChangeSetName", "")),
            ("Submitted", formatting.minute(summary.get("StartTime"))),
        ]
    )
    blocks = [
        formatting.header(f"{headline} — {title}" if title else headline),
        formatting.section(
            f"{body}\n"
            "_Still preparing, with no outcome event yet. AWS usually resolves a"
            " change set within minutes but has taken up to five days, and every"
            " one measured did resolve eventually — so this is slow, not"
            " necessarily stuck. Check the portal if the edit is urgent._"
        ),
        formatting.context(
            " · ".join(
                [
                    id_tag(summary.get("ChangeSetId")),
                    f"<{formatting.PORTAL_URL}|Marketplace portal>",
                ]
            )
        ),
    ]
    return f"Change set still preparing: {title or summary.get('ChangeSetId', '')}", blocks


def handler_entry(event, context):
    """Scheduled sweep. Never raises: a failed sweep must not retry a posted card."""
    try:
        lookups.reset()
        stalled = change_sets.stuck()
        print(f"Change sets past the stall threshold: {len(stalled)}")

        posted = 0
        for summary in stalled:
            change_set_id = summary.get("ChangeSetId", "")
            # Claimed before posting, not after. A duplicate warning for a stall
            # that lasts hours is worse than a missed one, and the submission card
            # is still in the channel either way.
            if not change_sets.claim_stuck(change_set_id):
                continue
            fallback, blocks = stuck_card(summary)
            thread_ts = change_sets.thread_for(change_set_id)
            post(fallback, blocks, thread_ts=thread_ts or None)
            posted += 1

        return {"statusCode": 200, "body": f"warned about {posted} stuck change sets"}
    except Exception as error:
        print(f"Change set sweep failed: {error}")
        return {"statusCode": 500, "body": f"Error: {error}"}

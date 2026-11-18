"""Every threaded reply is also sent to the channel.

The rest of the suite stubs `post()`, so nothing else checks what actually
reaches Slack. These tests call the real one in both stacks and read the payload.

The rule is a property of `post()` rather than a flag each caller passes,
because a caller that forgets it publishes to an empty room: every thread in this
channel hangs off a card 8–17 h old — the feeds lag EventBridge by that much —
and nobody scrolls back to open one. Making it structural means it cannot be
forgotten in a renderer written six months from now.
"""

import inspect

import announce
import consumer_handler
import notify
import pytest


class Recorder:
    """Stands in for `WebClient`, keeping every call's keyword arguments."""

    def __init__(self):
        self.messages = []
        self.uploads = []

    def chat_postMessage(self, **kwargs):
        self.messages.append(kwargs)
        return {"ts": f"ts-{len(self.messages)}"}

    def files_upload_v2(self, **kwargs):
        self.uploads.append(kwargs)
        return {"ok": True}


@pytest.fixture(params=["events", "consumer"])
def stack(request, monkeypatch):
    """Both stacks own a `post()`; the rule has to hold in each."""
    module = notify if request.param == "events" else announce
    recorder = Recorder()
    monkeypatch.setattr(module, "client", recorder)
    return module, recorder


class TestPost:
    def test_a_threaded_reply_is_broadcast(self, stack):
        module, recorder = stack
        module.post("fallback", [], thread_ts="ts-parent")
        sent = recorder.messages[0]
        assert sent["thread_ts"] == "ts-parent"
        assert sent["reply_broadcast"] is True

    def test_a_top_level_card_carries_neither(self, stack):
        """`reply_broadcast` means nothing without `thread_ts`, and None keeps it
        out of the payload rather than sending a meaningless False."""
        module, recorder = stack
        module.post("fallback", [])
        sent = recorder.messages[0]
        assert sent["thread_ts"] is None
        assert sent["reply_broadcast"] is None

    def test_there_is_no_way_to_post_quietly_into_a_thread(self, stack):
        """The signature is the enforcement: no caller can opt out."""
        module, _ = stack
        assert "broadcast" not in inspect.signature(module.post).parameters

    def test_the_timestamp_comes_back_for_threading(self, stack):
        module, _ = stack
        assert module.post("fallback", []) == "ts-1"


class TestVatInvoiceAttachment:
    """`files_upload_v2` takes `thread_ts` but has no `reply_broadcast`.

    Slack offers no way to tick "Also send to #channel" on a file, so the
    actionable comment is posted as a message — which does broadcast — and the
    PDF is attached under it.
    """

    ROWS = [{
        "transaction_type": "AWS_TAX_SHARE", "charge_side": "BUYING",
        "balance_impacting": "1", "amount": "-17.280000", "currency": "USD",
        "invoice_id": "EUINEE26-00000",
    }]

    @pytest.fixture
    def rig(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(announce, "client", recorder)
        monkeypatch.setattr(consumer_handler.invoices, "pdf", lambda invoice_id: b"%PDF-1.4")
        monkeypatch.setattr(consumer_handler.invoices, "summary", lambda invoice_id: {})
        return recorder

    def test_the_comment_reaches_the_channel(self, rig):
        consumer_handler.post_vat_invoices(self.ROWS, "ts-billing")
        sent = rig.messages[0]
        assert sent["thread_ts"] == "ts-billing"
        assert sent["reply_broadcast"] is True
        assert "VAT invoice" in str(sent["blocks"])

    def test_the_pdf_is_attached_in_the_thread(self, rig):
        consumer_handler.post_vat_invoices(self.ROWS, "ts-billing")
        assert len(rig.uploads) == 1
        assert rig.uploads[0]["thread_ts"] == "ts-billing"
        assert rig.uploads[0]["filename"] == "EUINEE26-00000.pdf"

    def test_the_upload_carries_no_comment_to_bury(self, rig):
        """It used to, which is how the one line anybody had to act on ended up
        inside a thread nobody opened."""
        consumer_handler.post_vat_invoices(self.ROWS, "ts-billing")
        assert "initial_comment" not in rig.uploads[0]

    def test_no_pdf_means_no_message_either(self, rig, monkeypatch):
        monkeypatch.setattr(consumer_handler.invoices, "pdf", lambda invoice_id: None)
        consumer_handler.post_vat_invoices(self.ROWS, "ts-billing")
        assert rig.messages == [] and rig.uploads == []

    def test_a_failed_upload_is_swallowed(self, rig, monkeypatch):
        """This runs after the watermark is saved; a document must never replay a
        delivery."""
        def explode(**kwargs):
            raise RuntimeError("slack down")

        monkeypatch.setattr(rig, "files_upload_v2", explode)
        consumer_handler.post_vat_invoices(self.ROWS, "ts-billing")

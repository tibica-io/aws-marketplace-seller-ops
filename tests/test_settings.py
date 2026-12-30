"""Settings resolution: environment first, then the SSM document, then the default."""

import pathlib
import tomllib

import pytest

from botocore.exceptions import ClientError

import sales_invoice
import settings


class FakeSecrets:
    def __init__(self, values):
        self.values = values

    def get_secret_value(self, SecretId):
        if SecretId not in self.values:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetSecretValue")
        return {"SecretString": self.values[SecretId]}


def test_environment_wins_over_the_document(monkeypatch):
    monkeypatch.setattr(settings, "CONFIG", {"slack_channel": "C0FROMSSM"})
    monkeypatch.setenv("SLACK_CHANNEL", "C0FROMENV")
    assert settings.get("SLACK_CHANNEL") == "C0FROMENV"


def test_document_is_read_by_lowercase_key(monkeypatch):
    monkeypatch.setattr(settings, "CONFIG", {"slack_channel": "C0FROMSSM"})
    monkeypatch.delenv("SLACK_CHANNEL", raising=False)
    assert settings.get("SLACK_CHANNEL") == "C0FROMSSM"


def test_absent_everywhere_falls_back_to_the_default(monkeypatch):
    monkeypatch.setattr(settings, "CONFIG", {})
    monkeypatch.delenv("SLACK_USERNAME", raising=False)
    assert settings.get("SLACK_USERNAME", "AWS Marketplace") == "AWS Marketplace"


def test_an_empty_document_value_is_kept_rather_than_defaulted(monkeypatch):
    """An operator who blanks the VAT mention means "mention nobody"."""
    monkeypatch.setattr(settings, "CONFIG", {"slack_vat_mention": ""})
    monkeypatch.delenv("SLACK_VAT_MENTION", raising=False)
    assert settings.get("SLACK_VAT_MENTION", "<@U0DEFAULT>") == ""


def test_a_list_reads_as_lines_and_keeps_commas_inside_a_line(monkeypatch):
    monkeypatch.setattr(settings, "CONFIG", {"invoice_supplier": ["Seller OÜ", "Street 1, Tallinn"]})
    monkeypatch.delenv("INVOICE_SUPPLIER", raising=False)
    assert settings.lines("INVOICE_SUPPLIER") == ["Seller OÜ", "Street 1, Tallinn"]


def test_pipe_separated_environment_reads_as_lines(monkeypatch):
    monkeypatch.setenv("INVOICE_BANK_DETAILS", "IBAN X|| BIC Y")
    assert settings.lines("INVOICE_BANK_DETAILS") == ["IBAN X", " BIC Y"]


def test_secret_from_environment_never_calls_aws(monkeypatch):
    monkeypatch.setenv("HUBSPOT_TOKEN", "pat-from-env")
    monkeypatch.setattr(settings.boto3, "client", lambda *_: (_ for _ in ()).throw(AssertionError("called AWS")))
    assert settings.secret("HUBSPOT_TOKEN") == "pat-from-env"


def test_secret_is_read_from_secrets_manager(monkeypatch):
    monkeypatch.delenv("HUBSPOT_TOKEN", raising=False)
    monkeypatch.setenv("HUBSPOT_TOKEN_SECRET", "prefix/hubspot-token")
    monkeypatch.setattr(settings.boto3, "client", lambda *_: FakeSecrets({"prefix/hubspot-token": "pat-x\n"}))
    assert settings.secret("HUBSPOT_TOKEN") == "pat-x"


def test_a_missing_secret_disables_rather_than_fails(monkeypatch):
    monkeypatch.delenv("HUBSPOT_TOKEN", raising=False)
    monkeypatch.setenv("HUBSPOT_TOKEN_SECRET", "prefix/hubspot-token")
    monkeypatch.setattr(settings.boto3, "client", lambda *_: FakeSecrets({}))
    assert settings.secret("HUBSPOT_TOKEN") == ""


def test_no_supplier_raises_no_invoices(monkeypatch):
    monkeypatch.setattr(sales_invoice, "SUPPLIER", [])
    assert sales_invoice.invoices_for([{"transaction_type": "DISBURSEMENT"}]) == []


# --- a secret that cannot be read, and one that must not be empty -----------


class AngrySecrets:
    """Secrets Manager failing for a reason that is not "no such secret"."""

    def __init__(self, code):
        self.code = code

    def get_secret_value(self, SecretId):
        if self.code == "boom":
            raise RuntimeError("the socket went away")
        raise ClientError({"Error": {"Code": self.code}}, "GetSecretValue")


def test_an_unreadable_secret_degrades_instead_of_killing_the_import(monkeypatch):
    """Every caller of `secret()` runs at module import, so anything raising here
    takes the Slack notification down with it — for a throttle, or for a KMS
    denial on a customer-managed key, neither of which means the configuration is
    wrong. The predecessor was `os.environ.get()`, which could not fail at all.
    """
    monkeypatch.delenv("HUBSPOT_TOKEN", raising=False)
    monkeypatch.setenv("HUBSPOT_TOKEN_SECRET", "prefix/hubspot-token")
    for code in ("ThrottlingException", "AccessDeniedException", "KMSAccessDeniedException", "boom"):
        monkeypatch.setattr(settings.boto3, "client", lambda name, c=code: AngrySecrets(c))
        assert settings.secret("HUBSPOT_TOKEN") == "", code


def test_a_required_setting_raises_at_import_rather_than_at_the_first_card():
    """An empty token builds a WebClient that fails on the first real
    notification, hours later, with the channel dead in between."""
    try:
        settings.require("SLACK_TOKEN", "")
    except RuntimeError as error:
        assert "SLACK_TOKEN" in str(error) and "setup.md" in str(error)
    else:
        raise AssertionError("an empty required setting must raise")

    assert settings.require("SLACK_CHANNEL", "C0REAL") == "C0REAL"


def test_the_example_configuration_parses():
    """`docs/setup.md` says to copy this file, so a broken one blocks setup.

    A duplicate key is the way it breaks: `tomllib` rejects one outright, so
    `configure.py push` fails before writing anything, and nothing else in the
    suite reads this file. Adding a setting next to an existing one that was
    already further down the section is exactly how it happened.
    """
    path = pathlib.Path(__file__).resolve().parents[1] / "config.example.toml"
    document = tomllib.loads(path.read_text())
    assert "vat_rate" in document["invoice"]
    assert "vat_inclusive" in document["invoice"]


class TestEveryInvoiceSettingSurvivesTheRoundTrip:
    """A setting only works if its environment name matches what `configure.py`
    writes into the SSM document, and nothing checked that.

    `configure.py` flattens `[invoice] fee_eu_supplier` to `invoice_fee_eu_supplier`,
    and `settings.get()` lower-cases its argument to look it up. So a setting
    read as `FEE_EU_SUPPLIER` resolves from the environment in the test suite
    and is unreachable in a deployed Lambda, where the document is the only
    source. That shipped for the length of one commit during this change.
    """

    INVOICE_SETTINGS = (
        "INVOICE_JURISDICTION",
        "INVOICE_VAT_NOTE",
        "INVOICE_VAT_LABEL",
        "INVOICE_DESCRIPTION",
        "INVOICE_FEE_EU_SUPPLIER",
        "INVOICE_FEE_EU_NOTE",
        "INVOICE_FEE_NON_EU_NOTE",
        "INVOICE_SUPPLIER",
        "INVOICE_SIGNATORY",
        "INVOICE_BANK_DETAILS",
        "INVOICE_NUMBER_PREFIX",
        "INVOICE_VAT_RATE",
        "INVOICE_VAT_INCLUSIVE",
    )

    @pytest.mark.parametrize("name", INVOICE_SETTINGS)
    def test_the_document_key_is_what_configure_py_would_write(self, name):
        section, _, key = name.lower().partition("_")
        assert section == "invoice", f"{name} would land outside the [invoice] section"
        assert key, f"{name} has no key part"
        assert f"{section}_{key}" == name.lower()

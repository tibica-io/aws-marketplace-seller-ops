"""The operator smoke test's two pieces of real logic.

Both exist because getting them wrong produces a *false* result rather than no
result, which is worse than having no check at all: the first run of this script
reported four broken execution roles and an unreadable parameter, and every one
of those was the script's own fault.
"""

from botocore.exceptions import ClientError

import sales_invoice
import smoke_test


def error(code):
    return ClientError({"Error": {"Code": code}}, "Whatever")


class TestDenied:
    """"The caller may not look" is not "the deployment is broken".

    Run from the deploy workflow this script holds the deploy role, which
    deliberately cannot read the Slack token or call the invoicing API — CI
    reaching a token is what the configuration layout exists to prevent. Calling
    that a failure would fail every deploy over a permission that is correct.
    """

    def test_an_access_denial_is_the_callers_problem(self):
        for code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
            assert smoke_test.denied(error(code)), code

    def test_a_missing_or_broken_thing_is_not(self):
        """These are about the deployment, whoever is asking."""
        for code in ("ResourceNotFoundException", "ParameterNotFound", "ValidationException"):
            assert not smoke_test.denied(error(code)), code

    def test_anything_that_is_not_a_client_error_is_not_a_denial(self):
        assert not smoke_test.denied(RuntimeError("the socket went away"))
        assert not smoke_test.denied(None)


class TestResourceArns:
    """The simulation has to name the resource each policy is written against.

    Simulating against `*` denies every action, because every policy here is
    scoped to named ARNs — which is exactly how this script's first run claimed
    all four roles were broken.
    """

    def context(self, **overrides):
        return dict(
            {"region": "us-east-1", "account": "000000000001", "prefix": "example-marketplace",
             "bucket": "example-feeds", "secrets": None},
            **overrides,
        )

    def test_each_table_gets_its_own_arn(self):
        arns = smoke_test.resource_arns(self.context())
        assert arns["event-cards"].endswith("table/example-marketplace-event-cards")
        assert arns["watermarks"].endswith("table/example-marketplace-data-feeds-watermarks")
        assert arns["change-sets"].endswith("table/example-marketplace-change-sets")

    def test_the_bucket_and_its_objects_are_different_resources(self):
        """`s3:ListBucket` is granted on the bucket, `s3:GetObject` on its
        contents. One ARN cannot answer for both."""
        arns = smoke_test.resource_arns(self.context())
        assert arns["feed-bucket"] == "arn:aws:s3:::example-feeds"
        assert arns["feed-objects"] == "arn:aws:s3:::example-feeds/*"

    def test_no_bucket_means_no_claim_about_it(self):
        """Absent, rather than `*` — a check with no resource reports SKIP."""
        arns = smoke_test.resource_arns(self.context(bucket=""))
        assert "feed-bucket" not in arns and "feed-objects" not in arns

    def test_every_action_in_the_table_has_a_resource_to_test_against(self):
        """A pair naming a key that `resource_arns()` never builds would skip
        silently and look like coverage."""
        arns = smoke_test.resource_arns(self.context())
        for suffix, pairs in smoke_test.LAMBDA_ACTIONS.items():
            for action, key in pairs:
                assert key in arns or key == "slack-token", f"{suffix}: {action} -> {key}"


class TestSecretExists:
    """A caller that may not read a token can still say whether one is there.

    In the deploy workflow every secret read is denied on purpose, so the check
    used to skip with the text "the caller may not read it; exists?" — a
    question, printed where an answer belongs. `DescribeSecret` answers it
    without returning `SecretString`, which keeps CI away from the value while
    letting it catch the deployment fact underneath: a required secret that is
    simply gone fails the Lambdas at import, silently, and the first symptom is
    a notification that never arrives.
    """

    def context(self, outcome):
        class Secrets:
            def describe_secret(self, SecretId):
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        return {"secrets": Secrets()}

    def test_a_missing_required_secret_is_a_failure_not_a_skip(self):
        """About the deployment, not about who is asking."""
        status, name, message = smoke_test.secret_exists(
            self.context(error("ResourceNotFoundException")), "p/slack-token", "slack-token", True
        )
        assert status == smoke_test.FAIL
        assert "does not exist" in message

    def test_a_missing_optional_secret_only_means_the_crm_is_off(self):
        status, _, message = smoke_test.secret_exists(
            self.context(error("ResourceNotFoundException")),
            "p/hubspot-token",
            "hubspot-token",
            False,
        )
        assert status == smoke_test.SKIP
        assert "CRM" in message

    def test_a_secret_that_exists_reports_that_and_claims_nothing_else(self):
        """Still SKIP: the value was never read, so it could be empty."""
        status, _, message = smoke_test.secret_exists(
            self.context({"ARN": "arn:aws:secretsmanager:…"}), "p/slack-token", "slack-token", True
        )
        assert status == smoke_test.SKIP
        assert "exists" in message

    def test_a_denied_describe_falls_back_to_saying_nothing(self):
        """No metadata either — the honest report is that nothing was learned."""
        status, _, message = smoke_test.secret_exists(
            self.context(error("AccessDeniedException")), "p/slack-token", "slack-token", True
        )
        assert status == smoke_test.SKIP
        assert "neither" in message


class TestTheJurisdictionGateIsVerified:
    """`render()` succeeding is not the same question as "is an invoice ever
    raised". `invoices_for()` declines without a VAT note while `render()`,
    handed a built invoice, draws one happily — so a check that only renders
    reports a green deployment that silently issues nothing. That is the exact
    failure this script exists for, and the reason it refuses to count a skip
    as a pass.
    """

    def _report(self, monkeypatch, jurisdiction, note):
        monkeypatch.setattr(sales_invoice, "JURISDICTION", jurisdiction, raising=False)
        monkeypatch.setattr(sales_invoice, "VAT_NOTE", note, raising=False)
        report = smoke_test.Report()
        ctx = {"prefix": "example-prefix", "region": "us-east-1"}
        smoke_test.check_invoice_rendering(ctx, report)
        return [r for r in report.results if r[1] == "invoice rendering"]

    def test_an_unset_jurisdiction_fails_the_check(self, monkeypatch):
        rows = self._report(monkeypatch, "", "")
        assert rows and rows[0][0] == smoke_test.FAIL
        assert "neither invoice.jurisdiction nor invoice.vat_note" in rows[0][2]

    def test_an_unshipped_jurisdiction_says_which_one(self, monkeypatch):
        rows = self._report(monkeypatch, "DE", "")
        assert rows and rows[0][0] == smoke_test.FAIL
        assert "'DE'" in rows[0][2]

    def test_a_configured_jurisdiction_passes(self, monkeypatch):
        rows = self._report(monkeypatch, "EE", "VAT 0%. Outside the scope.")
        assert rows and rows[0][0] == smoke_test.PASS

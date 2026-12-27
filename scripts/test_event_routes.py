"""The live event routes check (T435, scripts/event_routes.py) against answers of the aws CLI written by hand from the
AWS docs (sns ListSubscriptionsByTopic, GetSubscriptionAttributes). No AWS call.
Run: python -m unittest discover -s scripts -p 'test_*.py'"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import event_routes as e  # noqa: E402

ACCOUNT = "111111111111"
TOPIC = f"arn:aws:sns:ap-south-1:{ACCOUNT}:onepeek-preprod-events"
QUEUES = f"arn:aws:sqs:ap-south-1:{ACCOUNT}:"
SERVICES = """version: 1
defaults: {image: backend}
services:
  api: {triggers: [request], modules: [web-only]}
  worker: {triggers: [event, job], modules: "*"}
  mcp: {image: mcp, triggers: [event], modules: [not-ours]}
"""
NEEDS = {"account": ["identity.signed_in.v1", "subject.erasure_requested.v1"], "audit": ["original.deleted.v1"], "chat": []}
DENIED = "An error occurred (AuthorizationError) when calling the GetSubscriptionAttributes operation: not authorized"


def subscription(module: str, n: int = 1, arn: str | None = None, protocol: str = "sqs") -> dict:
    return {"SubscriptionArn": arn or f"{TOPIC}:{module}-{n}", "Owner": ACCOUNT, "Protocol": protocol,
            "Endpoint": f"{QUEUES}onepeek-preprod-{module}-inbox", "TopicArn": TOPIC}


def attributes(module: str, policy: object = None, **extra: str) -> dict:
    found = {"SubscriptionArn": f"{TOPIC}:{module}-1", "PendingConfirmation": "false", "RawMessageDelivery": "true",
             "Endpoint": f"{QUEUES}onepeek-preprod-{module}-inbox", "Protocol": "sqs", "TopicArn": TOPIC, **extra}
    if policy is not None:
        found |= {"FilterPolicy": policy if isinstance(policy, str) else json.dumps(policy), "FilterPolicyScope": extra.get("FilterPolicyScope", "MessageAttributes")}
    return {"Attributes": found}


class Live:
    """The live state: what each aws call answers. A string is stdout as is, an Exception's text is a failed call."""

    def __init__(self):
        self.needs: object = {"modules": {m: {"subscribes": t} for m, t in NEEDS.items()}, "schema_version": 1}
        self.services: object = SERVICES
        self.caller: object = {"UserId": "x", "Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/r/s"}
        self.subscriptions = [subscription("account"), subscription("audit")]
        self.listing: object = None
        self.attributes: dict[str, object] = {
            f"{TOPIC}:{m}-1": attributes(m, {"type": [*NEEDS[m], e.PROBE]}) for m in ("account", "audit")}
        self.calls: list[list[str]] = []

    def filter(self, module: str, policy: object, **extra: str) -> None:
        self.attributes[f"{TOPIC}:{module}-1"] = attributes(module, policy, **extra)

    def aws(self, command, **_):
        self.calls.append(command)
        operation = command[2]
        if operation == "cp":
            answer = self.services
        elif operation == "get-caller-identity":
            answer = self.caller
        elif operation == "list-subscriptions-by-topic":
            answer = self.listing if self.listing is not None else {"Subscriptions": self.subscriptions}
        else:
            answer = self.attributes[command[command.index("--subscription-arn") + 1]]
        if isinstance(answer, subprocess.TimeoutExpired):
            raise answer
        if isinstance(answer, Exception):
            return subprocess.CompletedProcess(command, 254, "", f"\n{answer}\n")
        return subprocess.CompletedProcess(command, 0, answer if isinstance(answer, str) else json.dumps(answer), "")

    def check(self) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as d:
            needs = Path(d, "needs.json")
            if self.needs is not None:
                needs.write_text(self.needs if isinstance(self.needs, str) else json.dumps(self.needs), encoding="utf-8")
            printed = io.StringIO()
            with unittest.mock.patch.object(e.subprocess, "run", self.aws), contextlib.redirect_stdout(printed), \
                    unittest.mock.patch.dict(e.os.environ, {"GITHUB_STEP_SUMMARY": str(Path(d, "summary"))}):
                code = e.main(["--name", "onepeek-preprod", "--environment", "preprod", "--region", "ap-south-1", "--needs", str(needs)])
            return code, printed.getvalue()


class EventRoutes(unittest.TestCase):
    def setUp(self):
        self.live = Live()

    def passes(self) -> str:
        code, text = self.live.check()
        self.assertEqual(code, 0, text)
        self.assertNotIn("::error::", text)
        return text

    def refuses(self, *words: str, missing: bool) -> str:
        """Refused; a missing route says to release infra, a failed check says so and never says 'missing'."""
        code, text = self.live.check()
        self.assertEqual(code, 1, text)
        for word in words:
            self.assertIn(word, text)
        self.assertEqual("Event route missing" in text, missing, text)
        self.assertEqual("Release infra (onepeek-infra) with these routes first" in text, missing, text)
        self.assertEqual(e.UNCHECKED in text, not missing, text)
        return text

    def test_every_type_delivered_passes_without_a_notice(self):
        text = self.passes()
        self.assertIn("the 2 listening modules", text)
        self.assertNotIn("::notice::", text)   # the delivery probe in every filter is not news

    def test_only_read_calls_are_made(self):
        self.passes()
        self.assertEqual({tuple(c[1:3]) for c in self.live.calls},
                         {("sts", "get-caller-identity"), ("s3", "cp"), ("sns", "list-subscriptions-by-topic"), ("sns", "get-subscription-attributes")})
        copy = next(c for c in self.live.calls if c[2] == "cp")
        self.assertEqual(copy[3:5], ["s3://onepeek-preprod-deploy/services.preprod.yaml", "-"])
        self.assertIn(TOPIC, next(c for c in self.live.calls if c[2] == "list-subscriptions-by-topic"))

    def test_no_subscription_names_the_module_and_all_its_types(self):
        self.live.subscriptions = [subscription("audit")]
        self.refuses("account", *NEEDS["account"], "onepeek-preprod-account-inbox", missing=True)

    def test_a_subscription_that_is_not_the_confirmed_sqs_route_does_not_count(self):
        other = subscription("account") | {"Endpoint": f"{QUEUES}onepeek-preprod-account-inbox-dlq"}
        for bad in (subscription("account", arn="PendingConfirmation"), subscription("account", arn="Deleted"),
                    subscription("account", protocol="lambda"), other):
            self.live.subscriptions = [bad, subscription("audit")]
            self.refuses("account", *NEEDS["account"], missing=True)
        self.live.subscriptions = [subscription("account"), subscription("audit")]
        self.live.filter("account", None, PendingConfirmation="true")
        self.refuses("account", *NEEDS["account"], missing=True)

    def test_a_filter_without_a_type_names_the_module_and_only_that_type(self):
        self.live.filter("account", {"type": ["identity.signed_in.v1", e.PROBE]})
        text = self.refuses("account", "subject.erasure_requested.v1", missing=True)
        self.assertNotIn("identity.signed_in.v1", text)
        self.live.filter("account", {"type": []})
        self.refuses(*NEEDS["account"], missing=True)

    def test_no_filter_or_an_empty_one_delivers_everything(self):
        for policy in (None, {}):
            self.live.filter("account", policy)
            self.passes()

    def test_a_filter_it_does_not_fully_understand_is_refused_never_guessed(self):
        types = NEEDS["account"]
        for policy, extra in (({"type": types}, {"FilterPolicyScope": "MessageBody"}), ({"type": types, "tenant": ["a"]}, {}),
                              ({"$or": [{"type": types}]}, {}), ({"type": [*types, {"prefix": "x."}]}, {}), ({"type": [*types, 1]}, {}),
                              ({"type": {"anything-but": ["x"]}}, {}), (["type"], {}), ("not json", {})):
            self.live.filter("account", policy, **extra)
            self.refuses("account", "filter", missing=False)

    def test_more_types_and_queues_than_needed_are_one_notice(self):
        self.live.filter("account", {"type": [*NEEDS["account"], "old.type.v1"]})
        self.live.subscriptions += [subscription("gone"), subscription("chat")]
        text = self.passes()
        self.assertEqual(text.count("::notice::"), 1)
        for word in ("old.type.v1", "onepeek-preprod-gone-inbox", "onepeek-preprod-chat-inbox"):
            self.assertIn(word, text)
        # Only the routes this commit needs are read one by one.
        self.assertEqual(sum(c[2] == "get-subscription-attributes" for c in self.live.calls), 2)

    def test_any_aws_error_or_unreadable_answer_could_not_be_checked(self):
        arn = f"{TOPIC}:account-1"
        bad = (Exception(DENIED), subprocess.TimeoutExpired("aws", 30), "", "null", "{}", "[]", "not json")
        for answer in bad:
            for name in ("caller", "listing"):
                live = self.live = Live()
                setattr(live, name, answer)
                self.refuses(missing=False)
            self.live = Live()
            self.live.attributes[arn] = answer
            self.refuses("account", missing=False)
        for answer in (Exception(DENIED), subprocess.TimeoutExpired("aws", 30), "", "[]", "services: [a]", "a: {b", "services: {worker: 1}"):
            self.live = Live()
            self.live.services = answer
            self.refuses(missing=False)
        for listing in ({"Subscriptions": None}, {"Subscriptions": [{"Protocol": "sqs"}]}):
            self.live = Live()
            self.live.listing = listing
            self.refuses(missing=False)
        self.live = Live()
        self.live.attributes[arn] = {"Attributes": {"SubscriptionArn": arn}}
        self.refuses("account", missing=False)
        self.live = Live()
        self.live.attributes[arn] = Exception(DENIED)
        self.refuses("AuthorizationError", missing=False)

    def test_no_needs_file_or_an_unreadable_one_could_not_be_checked(self):
        for needs in (None, "", "{}", '{"modules": []}', '{"modules": {"a": {}}}', '{"modules": {"a": {"subscribes": "x.v1"}}}'):
            self.live.needs = needs
            self.refuses("needs.json", missing=False)

    def test_no_counted_module_could_not_be_checked(self):
        for services in (SERVICES.replace("[event, job]", "[job]"), SERVICES.replace('"*"', "[]"), SERVICES.replace("image: backend", "image: web")):
            self.live.services = services
            self.refuses("no module", missing=False)
        self.live = Live()
        self.live.needs = {"modules": {}}
        self.refuses("no module", missing=False)

    def test_a_module_counts_only_when_an_event_service_loads_it(self):
        self.live.subscriptions = [subscription("audit")]
        self.live.services = SERVICES.replace('"*"', "[audit]")
        self.passes()
        self.live.services = SERVICES.replace('"*"', "[account]")
        self.refuses("account", missing=True)
        self.live.services = SERVICES.replace('"*"', "[audit, removed]")
        self.refuses("removed", missing=False)
        self.live.services = SERVICES.replace('"*"', "all")
        self.refuses("worker", missing=False)

    def test_a_route_on_a_later_page_is_found_and_a_partial_list_is_refused(self):
        # The aws CLI joins the pages (100 subscriptions each) into one answer; NextToken in it means it did not.
        many = [subscription(f"other-{n}") for n in range(240)]
        self.live.subscriptions = [*many, subscription("account"), subscription("audit")]
        self.passes()
        self.live.listing = {"Subscriptions": many[:100], "NextToken": "next"}
        self.refuses("only in part", missing=False)
        self.assertFalse([c for c in self.live.calls if "--no-paginate" in c or "--max-items" in c])

    def test_every_fault_is_named_in_one_run(self):
        self.live.needs["modules"]["third"] = {"subscribes": ["third.v1"]}
        self.live.subscriptions.append(subscription("third"))
        self.live.attributes[f"{TOPIC}:third-1"] = Exception(DENIED)
        self.live.filter("account", {"type": ["identity.signed_in.v1"]})
        self.live.subscriptions = [s for s in self.live.subscriptions if "audit" not in s["Endpoint"]]
        code, text = self.live.check()
        self.assertEqual(code, 1)
        for word in ("subject.erasure_requested.v1", "original.deleted.v1", "third", "AuthorizationError", "Release infra", e.UNCHECKED):
            self.assertIn(word, text)
        self.live = Live()
        self.live.needs, self.live.services, self.live.listing = None, "", Exception("Throttling")
        self.refuses("needs.json", "services.preprod.yaml", "Throttling", missing=False)

    def test_a_second_subscription_of_the_same_queue_adds_its_types(self):
        self.live.subscriptions.append(subscription("account", 2))
        self.live.filter("account", {"type": ["identity.signed_in.v1"]})
        self.live.attributes[f"{TOPIC}:account-2"] = attributes("account", {"type": ["subject.erasure_requested.v1"]})
        self.passes()


if __name__ == "__main__":
    unittest.main()

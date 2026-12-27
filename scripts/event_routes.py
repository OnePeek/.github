#!/usr/bin/env python3
"""The live event routes of a backend release (T435; release-ecs.yml input `event-routes`, job prepare). Read only.

  event_routes.py --name onepeek-preprod --environment preprod --region ap-south-1 --needs contract/needs.json

Refuses (exit 1) when the live event bus does not deliver a type that a listening module of this commit subscribes to:
such a release would lose those notices without an error. It compares
- contract/needs.json of the release commit (each module's `subscribes`), for the modules that a backend service with
  the trigger `event` loads, by the services file infra's last apply published (s3://<name>-deploy/services.<env>.yaml);
- with the topic <name>-events: a module's route is the confirmed `sqs` subscription whose endpoint is the queue
  <name>-<module>-inbox, and that subscription's filter policy.

A filter is read only in the one form infra writes, {"type": ["a.v1", ...]} on the message attributes; no filter, or an
empty one, delivers everything. Any other form, any AWS error and any unreadable answer refuses with "could not be
checked": it is never guessed. Every fault is reported in one run. It checks the route only; the queue's key and policy
are proven by the event probe after the roll. More types or queues than needed are one notice.

Needs PyYAML and the aws CLI, which follows the pages of a list itself; an answer that still names a next page refuses.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

UNCHECKED = "could not be checked"
PROBE = "event_probe.sent.v1"  # infra adds the delivery probe to every filter (aws-stack §12.7): never news
CALL_SECONDS = 30  # one aws call with its retries; the step itself ends after 2 minutes
WORKERS = 8
AWS_ENV = {"AWS_RETRY_MODE": "standard", "AWS_MAX_ATTEMPTS": "5", "AWS_PAGER": ""}


class Unchecked(Exception):
    """Something could not be read or understood: the reason is the message."""


def aws(*args: str) -> str:
    command = ["aws", *args, "--cli-connect-timeout", "5", "--cli-read-timeout", "10"]
    what = " ".join(args[:2])
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=CALL_SECONDS, env={**os.environ, **AWS_ENV})
    except subprocess.TimeoutExpired:
        raise Unchecked(f"aws {what} gave no answer in {CALL_SECONDS} s") from None
    except OSError as e:
        raise Unchecked(f"aws {what} did not start: {e}") from None
    if out.returncode != 0:
        raise Unchecked(f"aws {what} failed: {' '.join(out.stderr.split())[:300] or f'exit {out.returncode}'}")
    return out.stdout


def aws_json(*args: str) -> dict:
    text = aws(*args, "--output", "json")
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not answer:
        raise Unchecked(f"aws {' '.join(args[:2])} gave an empty or unreadable answer")
    return answer


def is_names(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def read_needs(path: str) -> dict[str, set[str]]:
    """{module: the types it subscribes to}, every module of the commit."""
    try:
        modules = json.loads(Path(path).read_text(encoding="utf-8"))["modules"]
        needs = {name: m["subscribes"] for name, m in modules.items()}
    except OSError as e:
        raise Unchecked(f"{path} of this commit is not readable: {e.strerror}") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        needs = None
    if needs is None or not all(is_names(types) for types in needs.values()):
        raise Unchecked(f"{path} of this commit is not a needs file (modules.<module>.subscribes)")
    return {name: set(types) for name, types in needs.items()}


def read_event_modules(name: str, environment: str) -> set[str] | None:
    """The modules the backend's `event` services load, by the published services file; None is every module ("*")."""
    where = f"s3://{name}-deploy/services.{environment}.yaml"
    text = aws("s3", "cp", where, "-", "--only-show-errors")
    modules: set[str] = set()
    try:
        doc = yaml.safe_load(text)
        image = (doc.get("defaults") or {}).get("image")
        for service, s in doc["services"].items():
            if s.get("image", image) != "backend" or "event" not in (s.get("triggers") or []):
                continue
            if s.get("modules") == "*":
                return None
            if not is_names(s.get("modules")):
                raise Unchecked(f"{where}: the modules of {service} are neither a list of names nor \"*\"")
            modules |= set(s["modules"])
    except (yaml.YAMLError, KeyError, TypeError, AttributeError):
        raise Unchecked(f"{where} is not a readable services file") from None
    return modules


def read_topic(name: str, region: str) -> tuple[str, str, list[dict]]:
    """The topic's ARN, the start of every queue ARN, and the topic's subscriptions."""
    who = aws_json("sts", "get-caller-identity")
    account, arn = str(who.get("Account")), str(who.get("Arn"))
    if not re.fullmatch(r"\d{12}", account) or not arn.startswith("arn:"):
        raise Unchecked("aws sts get-caller-identity gave an unreadable answer")
    partition = arn.split(":")[1]
    topic = f"arn:{partition}:sns:{region}:{account}:{name}-events"
    answer = aws_json("sns", "list-subscriptions-by-topic", "--topic-arn", topic, "--region", region)
    subscriptions = answer.get("Subscriptions")
    if answer.get("NextToken"):
        raise Unchecked(f"the subscriptions of {name}-events were read only in part")
    if not isinstance(subscriptions, list) or not all(
            isinstance(s, dict) and all(isinstance(s.get(k), str) for k in ("SubscriptionArn", "Protocol", "Endpoint")) for s in subscriptions):
        raise Unchecked("aws sns list-subscriptions-by-topic gave an unreadable answer")
    return topic, f"arn:{partition}:sqs:{region}:{account}:", subscriptions


def delivered(attributes: dict) -> set[str] | None:
    """The types a subscription's filter lets through; None is everything. A form infra does not write is refused."""
    text = attributes.get("FilterPolicy")
    if text is None:
        return None
    try:
        policy = json.loads(text)
    except (ValueError, TypeError):
        raise Unchecked("its filter policy is not JSON") from None
    if policy == {}:  # how SNS removes a filter: the subscription gets every message
        return None
    scope = attributes.get("FilterPolicyScope", "MessageAttributes")
    if scope != "MessageAttributes":
        raise Unchecked(f"its filter policy has the scope {scope}, which this check does not read")
    if not isinstance(policy, dict) or set(policy) != {"type"}:
        raise Unchecked("its filter policy has other keys than `type`, which this check does not read")
    if not is_names(policy["type"]):
        raise Unchecked("its filter on `type` is not a list of plain names, which this check does not read")
    return set(policy["type"])


def read_route(subscription: str, region: str) -> tuple[bool, set[str] | None]:
    """Whether the subscription is confirmed, and what it delivers."""
    answer = aws_json("sns", "get-subscription-attributes", "--subscription-arn", subscription, "--region", region)
    attributes = answer.get("Attributes")
    pending = attributes.get("PendingConfirmation") if isinstance(attributes, dict) else None
    if pending not in ("true", "false"):
        raise Unchecked("aws sns get-subscription-attributes gave an unreadable answer")
    return (True, delivered(attributes)) if pending == "false" else (False, set())


def compare(needs: dict[str, set[str]], loaded: set[str] | None, name: str, region: str,
            topic: str, queues: str, subscriptions: list[dict]) -> tuple[list[str], list[str], list[str], int]:
    """(what is missing, what could not be checked, what is more than needed, the number of listening modules)."""
    counted = set(needs) if loaded is None else loaded
    unknown = sorted(counted - set(needs))
    unchecked = [f"{module}: an event service loads it, but this commit's needs file does not name it" for module in unknown]
    if not counted:
        unchecked.append("no module is loaded by a backend service with the trigger event")
    wanted = {m: needs[m] for m in sorted(counted - set(unknown)) if needs[m]}
    queue = {m: f"{name}-{m}-inbox" for m in wanted}
    routes = {m: [s["SubscriptionArn"] for s in subscriptions if s["Protocol"] == "sqs" and s["Endpoint"] == queues + queue[m]
                  and s["SubscriptionArn"].startswith(topic + ":")] for m in wanted}  # not PendingConfirmation or Deleted

    def read(arn: str):
        try:
            return read_route(arn, region)
        except Unchecked as e:
            return e

    arns = [arn for found in routes.values() for arn in found]
    with ThreadPoolExecutor(WORKERS) as pool:
        answers = dict(zip(arns, pool.map(read, arns)))

    missing, extra = [], []
    for module, types in wanted.items():
        read_ones = [answers[arn] for arn in routes[module]]
        errors = [str(a) for a in read_ones if isinstance(a, Unchecked)]
        if errors:
            unchecked.append(f"{module} ({queue[module]}): {'; '.join(errors)}")
            continue
        live = [gets for confirmed, gets in read_ones if confirmed]
        if not live:
            missing.append(f"{module}: no confirmed subscription of {name}-events delivers to {queue[module]}; not delivered: {', '.join(sorted(types))}")
        elif None not in live:
            gets = set().union(*live)
            if types - gets:
                missing.append(f"{module}: the filter of {queue[module]} does not let through: {', '.join(sorted(types - gets))}")
            more = gets - types - {PROBE}
            if more:
                extra.append(f"{module} also gets {', '.join(sorted(more))}")
    known = {queues + q for q in queue.values()}
    others = sorted({s["Endpoint"].rsplit(":", 1)[-1] for s in subscriptions if s["Protocol"] == "sqs" and s["Endpoint"] not in known})
    if others:
        extra.append(f"queues no listening module of this commit needs: {', '.join(others)}")
    return missing, unchecked, extra, len(wanted)


def check(args: argparse.Namespace) -> tuple[list[str], list[str], list[str], int]:
    unchecked, read = [], []
    for part in (lambda: read_needs(args.needs), lambda: read_event_modules(args.name, args.environment),
                 lambda: read_topic(args.name, args.region)):
        try:
            read.append(part())
        except Unchecked as e:
            unchecked.append(str(e))
    if unchecked:
        return [], unchecked, [], 0
    needs, loaded, (topic, queues, subscriptions) = read
    return compare(needs, loaded, args.name, args.region, topic, queues, subscriptions)


def escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refuse a backend release whose live event routes are missing.")
    for flag in ("--name", "--environment", "--region"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--needs", default="contract/needs.json")
    args = parser.parse_args(argv)
    missing, unchecked, extra, modules = check(args)
    if extra:
        print(f"::notice::Live event routes, more than this commit needs (fine): {escape('; '.join(extra))}.")
    if not missing and not unchecked:
        print(f"Live event routes: {args.name}-events delivers every type that the {modules} listening modules of this commit subscribe to.")
        return 0
    lines = [f"Event route missing. {m}" for m in missing] + [f"Event routes {UNCHECKED}. {u}" for u in unchecked]
    if missing:
        lines.append("Nothing was built, migrated or deployed. Release infra (onepeek-infra) with these routes first, then run this release again.")
    if unchecked:
        lines.append(f"Nothing was built, migrated or deployed: what {UNCHECKED} is not known to be missing. Mend the cause named above, then run "
                     "this release again; an AccessDenied or AuthorizationError on sns means the infra release with this role's right is not out yet.")
    for line in lines:
        print(f"::error::{escape(line)}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("".join(f"- {line}\n" for line in lines))
    return 1


if __name__ == "__main__":
    sys.exit(main())

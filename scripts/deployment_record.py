#!/usr/bin/env python3
"""The GitHub deployment of one release and its lines in the run summary (delivery-pipelines section 12: every run that got
past the version writes one). release-ecs.yml runs it: publish after a healthy release, put-back after any other end.

WATCH=success is a healthy release; ROLLBACK=success says that every service was put back. The two `gh` calls need
GH_TOKEN with deployments: write; a refused call fails the step. Standard library only.
"""
import datetime
import json
import os
import subprocess
import time

e = os.environ
ok = e["WATCH"] == "success"
now = int(time.time())
def minutes(seconds):
    return "%dm %02ds" % divmod(max(seconds, 0), 60)
merge_to_running = "not running (no stable rollout)"
if e.get("STABLE_AT") and e.get("MERGED_AT"):
    merged = datetime.datetime.fromisoformat(e["MERGED_AT"].replace("Z", "+00:00")).timestamp()
    merge_to_running = minutes(int(e["STABLE_AT"]) - int(merged))
run = "%s/%s/actions/runs/%s" % (e["GITHUB_SERVER_URL"], e["GITHUB_REPOSITORY"], e["GITHUB_RUN_ID"])
result = "success" if ok else ("failure, rolled back" if e["ROLLBACK"] == "success" else "failure")
notice = {
    "commit": e["COMMIT"], "next_version": e["NEXT_VERSION"], "environment": e["ENVIRONMENT"],
    "services": json.loads(e["SERVICES"] or "[]"), "digests": json.loads(e["DIGESTS"] or "{}"),
    "sboms": run + " (artifacts sbom-<image>; also attested on each digest)", "result": result,
    "duration": minutes(now - int(e["STARTED"])), "merge_to_running": merge_to_running, "run": run,
}
json.dump({"ref": e["GITHUB_SHA"], "environment": e["ENVIRONMENT"], "auto_merge": False, "required_contexts": [],
           "description": e["COMMIT"], "payload": notice}, open("deployment.json", "w"))
json.dump({"state": "success" if ok else "failure", "description": "%s %s" % (e["COMMIT"], result),
           "log_url": run}, open("status.json", "w"))
with open(e["GITHUB_STEP_SUMMARY"], "a") as s:
    s.write("Release %s to %s: %s.\n\n" % (e["COMMIT"], e["ENVIRONMENT"], result))
    for k in ("services", "digests", "duration", "merge_to_running", "sboms"):
        v = notice[k]
        s.write("- %s: %s\n" % (k, v if isinstance(v, str) else json.dumps(v)))
if not ok:
    print("::error::Release %s to %s: %s." % (e["COMMIT"], e["ENVIRONMENT"], result))
base = "repos/%s/deployments" % e["GITHUB_REPOSITORY"]
made = subprocess.run(["gh", "api", base, "--input", "deployment.json", "--jq", ".id"], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
subprocess.run(["gh", "api", "%s/%s/statuses" % (base, made), "--input", "status.json"], check=True, stdout=subprocess.DEVNULL)

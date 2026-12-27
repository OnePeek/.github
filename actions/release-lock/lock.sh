# shellcheck shell=bash
# The release lock, the put-back and the stability wait: the one copy (T411). action.yml runs its modes; a step that
# writes a phase between its own AWS calls sources this file from the same checkout (_gh, at the workflow's own commit):
#   . _gh/actions/release-lock/lock.sh
# It only defines functions and reads: NAME (onepeek-<env>), ENVIRONMENT, LOCK_SCOPE, LOCK_TOKEN, LOCK_GH_TOKEN and the
# limits below, which the workflows' `env` sets (scripts/check_lock_limits.py); the values here are the same ones, so a
# caller that sets none still has a cap.
# The record's format is a contract with every pinned version of these workflows: a field is never renamed or removed.
: "${LOCK_WAIT_SECONDS:=1800}" "${LOCK_WAIT_CAP_SECONDS:=7200}" "${LOCK_QUEUED_WAIT_SECONDS:=3600}"
: "${LOCK_MIGRATE_WAIT_SECONDS:=900}" "${LOCK_REMINT_SECONDS:=3000}" "${LOCK_POLL_SECONDS:=30}"
# Release locks per scope (foundation-playbook §5.4, §5.4a): one key per scope in s3://onepeek-<env>-deploy/locks/
# (infra.json, backend.json, web.json, mcp.json), taken with a conditional write (If-None-Match: *) and removed with a
# conditional delete on its ETag (If-Match). Contract step of the move off locks/release.json (T211): an app takes only
# its own scope's key, so backend, web and mcp releases run in parallel; infra still takes release.json (read by
# infra's release preflight), then infra.json, backend.json, web.json and mcp.json in that fixed order, so infra still
# blocks every app and every app blocks infra. Every take is try-or-release:
# when one key is held by a live run, the keys taken so far are deleted (in reverse order, each on the ETag of its own
# write) and the run waits holding nothing, so no run ever waits while it holds a key.
# The record names the repo, run ID, run attempt, commit, start time, a random token, the scope and the phase (locked,
# migrating, rolling or done). Only the holder (or the one repairer that claimed it) writes it, with If-Match on the
# ETag it read; a 412 means the key is lost, a 409 is re-read and retried up to 3 times while the ETag is unchanged. A key whose holder's run has
# finished is taken over by its phase: locked or done, removed; migrating, removed only once the migrate task has
# stopped; rolling, never (cancel-release.yml repairs it). Anything unreadable fails closed: no lock, no deploy.
# preprod-frozen: while s3://onepeek-<env>-deploy/locks/frozen.json exists (written from a hotfix/* branch, §5.6), it
# names that branch (repo and ref): any run from it may take the lock once freeze has recorded infra_head, every
# other take (infra's included) fails with the reason, and every take reads it again after taking its keys.
# Waits fit the runners (§5.4a): every wait counts towards LOCK_WAIT_CAP_SECONDS; a run of the same scope holding the key
# is waited for at most LOCK_WAIT_SECONDS; at a limit the step fails with "waiting for <holder> (<scope>, run <id>);
# re-run", holding nothing. Every LOCK_REMINT_SECONDS inside a wait the App token and the AWS role session are minted again.
LOCK_BUCKET="${NAME}-deploy"
LOCK_LEGACY_KEY="locks/release.json"
FROZEN_KEY="locks/frozen.json"
LOCK_ERR=$(mktemp)
LOCK_OWNER="${GITHUB_REPOSITORY%%/*}"
LOCK_MINTED=${SECONDS}
lock_url() {  # lock_url <repo> <run id>
  echo "${GITHUB_SERVER_URL}/$1/actions/runs/$2"
}
lock_scope_repo() {  # lock_scope_repo <scope> -> the scope's owning repo
  case "$1" in
    infra) echo "${LOCK_OWNER}/onepeek-infra" ;;
    backend) echo "${LOCK_OWNER}/backend-service" ;;
    web) echo "${LOCK_OWNER}/onepeek-web" ;;
    mcp) echo "${LOCK_OWNER}/mcp-athena" ;;
    *) return 1 ;;
  esac
}
lock_repo_scope() {  # lock_repo_scope <owner/repo> -> the scope that repo owns; 1 when it owns none
  case "${1#*/}" in
    onepeek-infra) echo infra ;;
    backend-service) echo backend ;;
    onepeek-web) echo web ;;
    mcp-athena) echo mcp ;;
    *) return 1 ;;
  esac
}
lock_keys() {  # the take set of LOCK_SCOPE, in take order
  case "${LOCK_SCOPE:-}" in
    infra) echo "${LOCK_LEGACY_KEY} locks/infra.json locks/backend.json locks/web.json locks/mcp.json" ;;
    backend|web|mcp) echo "locks/${LOCK_SCOPE}.json" ;;
    *) echo "::error::No lock scope (LOCK_SCOPE='${LOCK_SCOPE:-}'): it must be infra, backend, web or mcp." >&2; return 1 ;;
  esac
}
lock_reverse() {  # lock_reverse <words> -> the words in reverse order
  local out="" w words
  read -r -a words <<< "$1"
  for w in "${words[@]}"; do out="${w} ${out}"; done
  echo "${out}"
}
lock_read() {  # lock_read <key> <file> -> the ETag (the object is written to <file>), or "absent"; 1 on any other answer
  local etag msg
  if etag=$(aws s3api get-object --bucket "${LOCK_BUCKET}" --key "$1" "$2" --query ETag --output text 2>"${LOCK_ERR}"); then
    if [ -z "${etag}" ] || [ "${etag}" = "None" ]; then echo "s3://${LOCK_BUCKET}/$1 has no ETag." >&2; return 1; fi
    echo "${etag}"
    return 0
  fi
  msg=$(cat "${LOCK_ERR}")
  # Only NoSuchKey means absent. AccessDenied (for example without s3:ListBucket on locks/*) and every other answer fail closed.
  case "${msg}" in *"(NoSuchKey)"*) echo absent; return 0 ;; esac
  echo "${msg}" >&2
  return 1
}
lock_holder() {  # lock_holder <file> -> "<repo> <run id> <run attempt> <token> <scope> <phase> <migrate task> <repair run>"; 1 when not a record
  python3 -c '
import json, re, sys
try:
    record = json.load(open(sys.argv[1]))
    repo, run, attempt = record["repo"], str(record["run_id"]), str(record["run_attempt"])
    token, scope, phase = str(record.get("token", "-")), str(record.get("scope", "-")), str(record.get("phase", "locked"))
    task, repair = str(record.get("migrate_task") or "-"), str(record.get("repair_run") or "-")
except Exception as error:
    sys.exit("not a release lock record: %r" % error)
if not (re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and run.isdigit() and attempt.isdigit() and re.fullmatch(r"[0-9a-f]{32}|-", token)
        and scope in ("infra", "backend", "web", "mcp", "-") and phase in ("locked", "migrating", "rolling", "done")
        and re.fullmatch(r"arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task/[A-Za-z0-9_/-]+|-", task) and re.fullmatch(r"[0-9]+-[0-9]+|-", repair)):
    sys.exit("not a release lock record: " + json.dumps(record))
print(repo, run, attempt, token, scope, phase, task, repair)' "$1"
}
lock_put() {  # lock_put <key> <file> <etag | *> -> 0 written (LOCK_PUT_ETAG is the new ETag), 2 lost (412, or gone), 3 conflict (409), 1 any other answer
  local msg cond=(--if-match "$3")
  LOCK_PUT_ETAG=""
  if [ "$3" = "*" ]; then cond=(--if-none-match '*'); fi
  # No encryption flags: the bucket default applies (aws-stack §16).
  if LOCK_PUT_ETAG=$(aws s3api put-object --bucket "${LOCK_BUCKET}" --key "$1" --body "$2" "${cond[@]}" \
    --content-type application/json --query ETag --output text 2>"${LOCK_ERR}"); then
    return 0
  fi
  msg=$(cat "${LOCK_ERR}")
  case "${msg}" in
    *"(PreconditionFailed)"*|*"(NoSuchKey)"*) return 2 ;;
    *"(ConditionalRequestConflict)"*) return 3 ;;
  esac
  echo "::error::s3://${LOCK_BUCKET}/$1 could not be written: ${msg}"
  return 1
}
lock_delete() {  # lock_delete <key> <etag> -> 0 removed, 2 changed or gone meanwhile (read it again), 1 any other answer
  local msg
  if aws s3api delete-object --bucket "${LOCK_BUCKET}" --key "$1" --if-match "$2" >/dev/null 2>"${LOCK_ERR}"; then
    return 0
  fi
  msg=$(cat "${LOCK_ERR}")
  case "${msg}" in *"(PreconditionFailed)"*|*"(ConditionalRequestConflict)"*|*"(NoSuchKey)"*) return 2 ;; esac
  echo "::error::s3://${LOCK_BUCKET}/$1 could not be removed: ${msg}"
  return 1
}
lock_run_finished() {  # lock_run_finished <repo> <run id> -> 0 only when GitHub reports the run completed
  local status
  if ! status=$(GH_TOKEN="${LOCK_GH_TOKEN}" gh api "repos/$1/actions/runs/$2" --jq .status 2>"${LOCK_ERR}"); then
    echo "::warning::Cannot read the state of $(lock_url "$1" "$2"), so it counts as running: $(cat "${LOCK_ERR}")" >&2
    return 1
  fi
  [ "${status}" = "completed" ]
}
lock_record() {  # lock_record <file> [token]: this run's record (with a token: a lock record of LOCK_SCOPE, phase locked)
  python3 -c '
import datetime, json, os, sys
e = os.environ
record = {"repo": e["GITHUB_REPOSITORY"], "run_id": e["GITHUB_RUN_ID"], "run_attempt": e["GITHUB_RUN_ATTEMPT"],
          "commit": "sha-" + e["GITHUB_SHA"][:12], "started": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
          "run": "%s/%s/actions/runs/%s" % (e["GITHUB_SERVER_URL"], e["GITHUB_REPOSITORY"], e["GITHUB_RUN_ID"]),
          "who": e.get("GITHUB_ACTOR", ""), "why": "hotfix " + e.get("GITHUB_REF_NAME", ""), "ref": e.get("GITHUB_REF", "")}
if len(sys.argv) > 2:
    record.update(token=sys.argv[2], scope=e["LOCK_SCOPE"], phase="locked")
    del record["who"], record["why"], record["ref"]
json.dump(record, open(sys.argv[1], "w"))' "$@"
}
lock_is_mine() {  # lock_is_mine <holder line> -> 0 when the record is this run's own: its token, or (no token at hand) its run and attempt
  local repo run attempt token rest
  read -r repo run attempt token rest <<< "$1"
  if [ -n "${LOCK_TOKEN:-}" ]; then [ "${token}" = "${LOCK_TOKEN}" ]; return; fi
  [ "${repo}" = "${GITHUB_REPOSITORY}" ] && [ "${run}" = "${GITHUB_RUN_ID}" ] && [ "${attempt}" = "${GITHUB_RUN_ATTEMPT}" ]
}
lock_frozen_branch() {  # lock_frozen_branch <file> -> "<repo> <ref> <infra_head | ->" of a preprod-frozen record ("-": freeze has not recorded it yet); 1 when it is not one
  python3 -c '
import json, re, sys
try:
    record = json.load(open(sys.argv[1]))
    repo, ref = record["repo"], record["ref"]
    head, settled = record.get("infra_head"), record.get("infra_settled")
except Exception as error:
    sys.exit("not a preprod-frozen record: %r" % error)
if not (re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and re.fullmatch(r"refs/heads/hotfix/[A-Za-z0-9_./-]+", ref)):
    sys.exit("not a preprod-frozen record: " + json.dumps(record))
# Once recorded, infra_head is a commit SHA and infra_settled a boolean (§5.4a "Freeze and thaw"); anything else fails closed.
if head is not None and not (isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head) and isinstance(settled, bool)):
    sys.exit("not a preprod-frozen record (infra_head or infra_settled): " + json.dumps(record))
print(repo, ref, head or "-")' "$1"
}
lock_frozen_for_others() {  # 0 when preprod-frozen refuses this run (the reason is printed): it names another branch, or this branch before freeze recorded infra_head; 1 when not frozen for us, 2 unreadable
  local etag branch repo ref head
  if ! etag=$(lock_read "${FROZEN_KEY}" lock-frozen.json); then return 2; fi
  if [ "${etag}" = "absent" ]; then return 1; fi
  if ! branch=$(lock_frozen_branch lock-frozen.json); then return 2; fi
  read -r repo ref head <<< "${branch}"
  if [ "${repo}" = "${GITHUB_REPOSITORY}" ] && [ "${ref}" = "${GITHUB_REF:-}" ]; then
    if [ "${head}" != "-" ]; then return 1; fi
    # §5.4a "Freeze and thaw": a hotfix take refuses while frozen.json has no infra_head yet.
    echo "preprod is frozen for this hotfix branch ${repo} ${ref}, but freeze has not recorded infra_head yet (it waits while a live infra release holds infra.json); re-run once freeze has finished"
    return 0
  fi
  python3 -c 'import json,sys;r=json.load(open(sys.argv[1]));print("preprod is frozen by %s (%s) for the hotfix branch %s %s, first frozen by %s" % (r.get("who","?"), r.get("why","?"), r["repo"], r["ref"], r.get("run","?")))' lock-frozen.json
  return 0
}
lock_remint() {  # a new App installation token and a new role session (the same permissions, repositories, role and session name)
  local jwt installation repo creds
  if [ -n "${LOCK_APP_CLIENT_ID:-}" ] && [ -n "${LOCK_APP_PRIVATE_KEY:-}" ]; then
    # The key stays in this step's environment: it is signed from a file descriptor and never printed.
    if ! jwt=$(LOCK_APP_PRIVATE_KEY="${LOCK_APP_PRIVATE_KEY}" python3 -c '
import base64, json, os, subprocess, time
b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
now = int(time.time())
head = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "." + b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": os.environ["LOCK_APP_CLIENT_ID"]}).encode())
read, write = os.pipe()
os.write(write, os.environ["LOCK_APP_PRIVATE_KEY"].encode())
os.close(write)
signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", "/dev/fd/%d" % read], input=head.encode(), capture_output=True, check=True, pass_fds=(read,))
print(head + "." + b64(signed.stdout))'); then
      echo "::error::The App token could not be minted again (JWT)."; return 1
    fi
    repo="${LOCK_APP_REPOS%%,*}"
    # Every bearer token goes to curl as a header file (-H @file, written by the printf builtin), never on its command line.
    if ! installation=$(curl -sSf -H @<(printf 'Authorization: Bearer %s\n' "${jwt}") -H "Accept: application/vnd.github+json" \
        "${GITHUB_API_URL:-https://api.github.com}/repos/${LOCK_OWNER}/${repo}/installation" | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])') \
      || ! LOCK_GH_TOKEN=$(LOCK_APP_REPOS="${LOCK_APP_REPOS}" python3 -c 'import json,os;print(json.dumps({"repositories": os.environ["LOCK_APP_REPOS"].split(","), "permissions": json.loads(os.environ["LOCK_APP_PERMISSIONS"])}))' \
        | curl -sSf -X POST -H @<(printf 'Authorization: Bearer %s\n' "${jwt}") -H "Accept: application/vnd.github+json" --data @- \
          "${GITHUB_API_URL:-https://api.github.com}/app/installations/${installation}/access_tokens" | python3 -c 'import json,sys;print(json.load(sys.stdin)["token"])'); then
      echo "::error::The App token could not be minted again."; return 1
    fi
    echo "::add-mask::${LOCK_GH_TOKEN}"
    echo "Minted a new App token."
  fi
  if [ -n "${LOCK_ROLE_ARN:-}" ]; then
    if ! jwt=$(curl -sSf -H @<(printf 'Authorization: bearer %s\n' "${ACTIONS_ID_TOKEN_REQUEST_TOKEN}") "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=sts.amazonaws.com" \
        | python3 -c 'import json,sys;print(json.load(sys.stdin)["value"])') \
      || ! creds=$(aws sts assume-role-with-web-identity --role-arn "${LOCK_ROLE_ARN}" --role-session-name "${LOCK_ROLE_SESSION}" \
        --web-identity-token "${jwt}" --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text 2>"${LOCK_ERR}"); then
      echo "::error::The role ${LOCK_ROLE_ARN} could not be assumed again: $(cat "${LOCK_ERR}")"; return 1
    fi
    read -r AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN <<< "${creds}"
    echo "::add-mask::${AWS_SECRET_ACCESS_KEY}"
    echo "::add-mask::${AWS_SESSION_TOKEN}"
    export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
    echo "Assumed ${LOCK_ROLE_ARN} again (session ${LOCK_ROLE_SESSION})."
  fi
}
lock_remint_if_due() {  # every LOCK_REMINT_SECONDS after the last mint
  if [ $((SECONDS - LOCK_MINTED)) -lt "${LOCK_REMINT_SECONDS:-3000}" ]; then return 0; fi
  lock_remint || return 1
  LOCK_MINTED=${SECONDS}
}
lock_migrate_live() {  # lock_migrate_live <task arn | -> <run id> <run attempt> -> prints the task that has not stopped; 1 when none; 2 unreadable
  local arns found lookup
  if [ "$1" != "-" ]; then arns="$1"; else
    for lookup in 1 2; do
      # ECS allows startedBy only as the sole filter (no family); it lists tasks whose desired status is RUNNING.
      if ! arns=$(aws ecs list-tasks --cluster "${NAME}" --started-by "$2-$3" --query 'taskArns[]' --output text 2>"${LOCK_ERR}"); then
        echo "::error::The migrate task of run $2 (attempt $3) cannot be looked up: $(cat "${LOCK_ERR}")" >&2; return 2
      fi
      if [ -n "${arns}" ] && [ "${arns}" != "None" ]; then break; fi
      arns=""
      if [ "${lookup}" = 1 ]; then sleep "${LOCK_LOOKUP_GAP_SECONDS:-60}"; fi
    done
    if [ -z "${arns}" ]; then return 1; fi   # never started, or already stopping
  fi
  # shellcheck disable=SC2086
  if ! found=$(aws ecs describe-tasks --cluster "${NAME}" --tasks ${arns} --output json 2>"${LOCK_ERR}" | MIGRATE_FAMILY="${NAME}-migrate" python3 -c '
import json, os, sys
doc = json.load(sys.stdin)
family = ":task-definition/" + os.environ["MIGRATE_FAMILY"] + ":"
live = [t["taskArn"] for t in doc.get("tasks", []) if family in t.get("taskDefinitionArn", "") and t.get("lastStatus") != "STOPPED"]
print(live[0] if live else "")'); then
    echo "::error::The migrate task cannot be described: $(cat "${LOCK_ERR}")" >&2; return 2
  fi
  # STOPPED, or MISSING (ECS keeps a stopped task visible only about 1 hour): it has stopped.
  if [ -z "${found}" ]; then return 1; fi
  echo "${found}"
}
lock_migrate_exit() {  # lock_migrate_exit <task arn | -> -> the migrate task's exit code, or "unknown" (the log in app/migrate holds it)
  local code="unknown"
  if [ "$1" != "-" ]; then
    code=$(aws ecs describe-tasks --cluster "${NAME}" --tasks "$1" --query 'tasks[0].containers[0].exitCode' --output text 2>/dev/null) || code="unknown"
    if [ -z "${code}" ] || [ "${code}" = "None" ]; then code="unknown"; fi
  fi
  echo "${code}"
}
lock_migrate_wait() {  # lock_migrate_wait <task arn | -> -> 0 once the task has stopped; 1 when it still runs after LOCK_MIGRATE_WAIT_SECONDS (LOCK_LIVE_TASK names it) or cannot be read
  # A task of the migrate family is never stopped and a migration never rolled back: wait for it, and keep the key while it runs.
  local rc deadline=$((SECONDS + LOCK_MIGRATE_WAIT_SECONDS))
  while :; do
    rc=0
    LOCK_LIVE_TASK=$(lock_migrate_live "$1" "${GITHUB_RUN_ID}" "${GITHUB_RUN_ATTEMPT}") || rc=$?
    if [ "${rc}" -eq 2 ]; then return 1; fi
    if [ "${rc}" -eq 1 ]; then return 0; fi
    if [ "${SECONDS}" -ge "${deadline}" ]; then
      echo "::error::The migrate task ${LOCK_LIVE_TASK} has not stopped after ${LOCK_MIGRATE_WAIT_SECONDS} s; the key is kept while it runs (a migrate task is never stopped)."; return 1
    fi
    echo "Waiting for the migrate task ${LOCK_LIVE_TASK} to stop."
    sleep "${LOCK_POLL_SECONDS}"
  done
}
lock_task_output() {  # lock_task_output <task arn>: why a stopped task of the migrate family ended, and its log
  aws ecs describe-tasks --cluster "${NAME}" --tasks "$1" \
    --query 'tasks[0].{stopCode:stopCode,stoppedReason:stoppedReason,containerReason:containers[0].reason,lastStatus:lastStatus}' --output json
  # The family logs with awslogs to /onepeek/<env>/one-off, which this role may read (aws-stack §16 "One-off tasks").
  local group="/onepeek/${ENVIRONMENT}/one-off" stream="migrate/migrate/${1##*/}"   # awslogs: <stream prefix>/<container name>/<task id>
  echo "Output of migrate (${group}, ${stream}):"
  aws logs get-log-events --log-group-name "${group}" --log-stream-name "${stream}" --limit 200 \
    --query 'events[].[message]' --output text || echo "No output could be read: the container may never have started."
}
lock_fail_waiting() {  # lock_fail_waiting <holder> <scope> <run id>: the cap message; LOCK_CAPPED=1 lets a caller end at its "Wait cap reached (re-run)" step (§5.4a rule 2)
  echo "::error::waiting for $1 ($2, run $3); re-run"
  # A key that could not be given back may still name this run, so the run does not hold "nothing": no cap, the
  # step fails (§5.4a rule 2; ruling R-S2l0-2).
  if [ -n "${LOCK_GIVEBACK_FAILED:-}" ]; then echo "::error::A key could not be given back during the wait, so this is not a clean wait cap."; return 1; fi
  # shellcheck disable=SC2034  # read by release-lock.yml's EXIT trap; the other callers fail at this step
  LOCK_CAPPED=1
  return 1
}
LOCK_BLOCKER=""
lock_try_key() {  # lock_try_key <key> -> 0 taken (LOCK_PUT_ETAG), 4 held by a live run (LOCK_BLOCKER: holder scope run own|other), 1 refused or failed
  local held holder repo run attempt token scope phase task repair rc live
  while :; do
    rc=0
    lock_put "$1" lock-mine.json '*' || rc=$?
    case "${rc}" in
      0) return 0 ;;
      2|3) ;;   # held, or another write at the same moment: see who holds it
      *) echo "::error::The release lock could not be written, so nothing is deployed."; return 1 ;;
    esac
    if ! held=$(lock_read "$1" lock-held.json); then
      echo "::error::s3://${LOCK_BUCKET}/$1 is unreadable, so nothing is deployed."
      return 1
    fi
    if [ "${held}" = "absent" ]; then sleep 1; continue; fi   # released between the write and the read: write again
    if ! holder=$(lock_holder lock-held.json); then
      echo "::error::s3://${LOCK_BUCKET}/$1 holds no readable record, so nothing is deployed."
      return 1
    fi
    read -r repo run attempt token scope phase task repair <<< "${holder}"
    if [ "${scope}" = "-" ]; then scope=$(lock_repo_scope "${repo}") || scope="${repo#*/}"; fi
    if { [ "${repo}" = "${GITHUB_REPOSITORY}" ] && [ "${run}" = "${GITHUB_RUN_ID}" ] && [ "${attempt}" -lt "${GITHUB_RUN_ATTEMPT}" ]; } \
      || lock_run_finished "${repo}" "${run}"; then
      # An earlier attempt of this run (one attempt runs at a time), or a finished run: taken over by its phase.
      case "${phase}" in
        rolling)
          echo "::error::s3://${LOCK_BUCKET}/$1 is held rolling by $(lock_url "${repo}" "${run}"), whose run has ended with its services part-way between two versions: nothing deploys until cancel-release.yml in ${repo} puts them back and frees it (delivery-pipelines UC-DEL-009). Until cancel-release.yml exists (.github #55), the manual path: read the key with python3 .github/workspace/lock_status.py ${ENVIRONMENT}, then the founder only deletes it with the conditional delete (aws s3api delete-object --if-match <its ETag>)."
          return 1 ;;
        migrating)
          rc=0
          live=$(lock_migrate_live "${task}" "${run}" "${attempt}") || rc=$?
          if [ "${rc}" -eq 2 ]; then return 1; fi
          if [ "${rc}" -eq 0 ]; then   # never taken over while its migrate task has not stopped
            LOCK_BLOCKER="${live} ${scope} ${run} other"
            return 4
          fi
          echo "s3://${LOCK_BUCKET}/$1 was held migrating by $(lock_url "${repo}" "${run}"), whose migrate task has stopped; taking it over." ;;
        *) echo "s3://${LOCK_BUCKET}/$1 is held by $(lock_url "${repo}" "${run}") (attempt ${attempt}), which is not running; taking it over." ;;
      esac
      rc=0
      lock_delete "$1" "${held}" || rc=$?
      if [ "${rc}" -eq 1 ]; then return 1; fi
      continue
    fi
    # The 30-minute own-scope limit is an app's (§5.4a "Every wait and its limit"). Infra waits for any holder, another
    # infra run included, under the release-lock row's cap only.
    if [ "${scope}" = "${LOCK_SCOPE}" ] && [ "${LOCK_SCOPE}" != "infra" ]; then LOCK_BLOCKER="${repo} ${scope} ${run} own"; else LOCK_BLOCKER="${repo} ${scope} ${run} other"; fi
    return 4
  done
}
lock_edge_busy() {  # 0 while infra.json is held by a live run or an infra release run is queued or running (LOCK_BLOCKER set), 1 not, 2 unreadable
  local live etag holder repo run rest infra
  infra=$(lock_scope_repo infra)
  # A live run that holds infra.json counts towards the job's cap; only a run that is queued, or live but holding no
  # key yet, counts towards the 60-minute limit (§5.4a "Every wait and its limit"). So infra.json is read first.
  if ! etag=$(lock_read locks/infra.json lock-infra.json); then return 2; fi
  if [ "${etag}" != "absent" ]; then
    if ! holder=$(lock_holder lock-infra.json); then return 2; fi
    read -r repo run rest <<< "${holder}"
    if ! lock_run_finished "${repo}" "${run}"; then LOCK_BLOCKER="${repo} infra ${run} other"; return 0; fi
  fi
  if ! live=$(GH_TOKEN="${LOCK_GH_TOKEN}" gh api "repos/${infra}/actions/workflows/release.yml/runs?per_page=20" \
      --jq '[.workflow_runs[] | select(.status != "completed") | .id] | first // ""' 2>"${LOCK_ERR}"); then
    echo "::error::The infra release runs cannot be read: $(cat "${LOCK_ERR}")" >&2; return 2
  fi
  if [ -n "${live}" ]; then LOCK_BLOCKER="${infra} infra ${live} queued"; return 0; fi
  return 1
}
lock_take() {  # takes every key of LOCK_SCOPE try-or-release; waits holding nothing within the limits, then fails with the re-run message
  local key keys rc state reason start own=0 queued=0 taken holder scope run kind where
  LOCK_GIVEBACK_FAILED=""
  if [ -z "${LOCK_TOKEN:-}" ]; then echo "::error::No lock token."; return 1; fi
  if ! keys=$(lock_keys); then return 1; fi
  read -r -a keys <<< "${keys}"
  lock_record lock-mine.json "${LOCK_TOKEN}"
  start=${SECONDS}
  while :; do
    if ! lock_remint_if_due; then return 1; fi
    rc=0
    reason=$(lock_frozen_for_others) || rc=$?
    if [ "${rc}" -eq 0 ]; then echo "::error::The ${ENVIRONMENT} release lock is refused: ${reason}."; return 1; fi
    if [ "${rc}" -eq 2 ]; then echo "::error::s3://${LOCK_BUCKET}/${FROZEN_KEY} is unreadable, so nothing is deployed."; return 1; fi
    state=free   # free: take; held: wait; failed: stop
    taken=()
    if [ "${LOCK_INFRA_EDGE:-}" = "1" ]; then   # no take while an infra release run is queued or running (§5.4a)
      rc=0; lock_edge_busy || rc=$?
      case "${rc}" in 0) state=held ;; 1) ;; *) return 1 ;; esac
    fi
    if [ "${state}" = "free" ]; then
      for key in "${keys[@]}"; do
        rc=0
        lock_try_key "${key}" || rc=$?
        case "${rc}" in
          0) taken=("${key}=${LOCK_PUT_ETAG}" "${taken[@]}") ;;
          4) state=held; break ;;
          *) state=failed; break ;;
        esac
      done
    fi
    if [ "${state}" = "free" ] && [ "${LOCK_INFRA_EDGE:-}" = "1" ]; then   # once more after the take: an infra run that started meanwhile goes first
      rc=0; lock_edge_busy || rc=$?
      case "${rc}" in 0) state=held ;; 1) ;; *) state=failed ;; esac
    fi
    if [ "${state}" = "free" ]; then   # once more after the take: a freeze written meanwhile refuses it (§5.4a "Freeze and thaw")
      rc=0
      reason=$(lock_frozen_for_others) || rc=$?
      case "${rc}" in
        0) echo "::error::The ${ENVIRONMENT} release lock is refused: ${reason}."; state=failed ;;
        1) ;;
        *) echo "::error::s3://${LOCK_BUCKET}/${FROZEN_KEY} is unreadable, so nothing is deployed."; state=failed ;;
      esac
    fi
    if [ "${state}" = "free" ]; then
      echo "Took the ${ENVIRONMENT} release lock of ${LOCK_SCOPE}: ${keys[*]}."
      return 0
    fi
    for key in "${taken[@]}"; do   # try-or-release: give back what was taken, newest first, each on the ETag of its own write
      if ! lock_delete "${key%%=*}" "${key#*=}"; then echo "::warning::s3://${LOCK_BUCKET}/${key%%=*} changed before it could be given back."; LOCK_GIVEBACK_FAILED=1; fi
    done
    if [ "${state}" = "failed" ]; then return 1; fi
    read -r holder scope run kind <<< "${LOCK_BLOCKER}"
    case "${kind}" in
      own) own=$((own + LOCK_POLL_SECONDS)) ;;
      queued) queued=$((queued + LOCK_POLL_SECONDS)) ;;
    esac
    if [ $((SECONDS - start)) -ge "${LOCK_WAIT_CAP_SECONDS}" ] || [ "${own}" -gt "${LOCK_WAIT_SECONDS}" ] || [ "${queued}" -gt "${LOCK_QUEUED_WAIT_SECONDS}" ]; then
      lock_fail_waiting "${holder}" "${scope}" "${run}"
      return 1
    fi
    case "${holder}" in
      arn:*) where="the migrate task ${holder} of run ${run}, which has not stopped" ;;
      *) where="$(lock_url "${holder}" "${run}")" ;;
    esac
    if [ "${kind}" = "queued" ]; then where="${where} (an infra release, queued or running)"; fi
    echo "Waiting for the ${ENVIRONMENT} release lock of ${LOCK_SCOPE}: ${scope} is held by ${where}; holding nothing."
    sleep "${LOCK_POLL_SECONDS}"
  done
}
lock_write_phase() {  # lock_write_phase <phase> [JSON of fields to set; null removes one]: the holder's conditional write to every key it holds
  local key keys etag holder rc tries conflicted fields="${2:-}"
  if [ -z "${fields}" ]; then fields='{}'; fi
  if ! keys=$(lock_keys); then return 1; fi
  read -r -a keys <<< "${keys}"
  for key in "${keys[@]}"; do
    tries=0
    conflicted=""
    while :; do
      if ! etag=$(lock_read "${key}" lock-phase-held.json); then
        echo "::error::s3://${LOCK_BUCKET}/${key} is unreadable, so this run has lost the release lock and changes nothing more."; return 1
      fi
      if [ -n "${conflicted}" ] && [ "${etag}" != "${conflicted}" ]; then   # after a 409, a changed ETag means the key is lost
        echo "::error::s3://${LOCK_BUCKET}/${key} changed during a conflicting write, so this run has lost the release lock and changes nothing more."; return 1
      fi
      if [ "${etag}" = "absent" ] || ! holder=$(lock_holder lock-phase-held.json) || ! lock_is_mine "${holder}" || [ "$(echo "${holder}" | cut -d' ' -f8)" != "-" ]; then
        echo "::error::s3://${LOCK_BUCKET}/${key} is no longer this run's record, so this run has lost the release lock and changes nothing more."; return 1
      fi
      PHASE="$1" FIELDS="${fields}" python3 -c '
import json, os
record = json.load(open("lock-phase-held.json"))
record["phase"] = os.environ["PHASE"]
if record["phase"] in ("locked", "done"):
    for k in ("migrate_task", "previous", "previous_lambda"):
        record.pop(k, None)
for k, v in json.loads(os.environ["FIELDS"]).items():
    if v is None:
        record.pop(k, None)
    else:
        record[k] = v
json.dump(record, open("lock-phase-mine.json", "w"))'
      rc=0
      lock_put "${key}" lock-phase-mine.json "${etag}" || rc=$?
      if [ "${rc}" -eq 0 ]; then break; fi
      if [ "${rc}" -eq 3 ] && [ "${tries}" -lt 3 ]; then   # 409: another conditional write was in flight; re-read, retry only on the same ETag and still ours
        tries=$((tries + 1)); conflicted="${etag}"; sleep 1; continue
      fi
      if [ "${rc}" -eq 1 ]; then echo "::error::This run has lost the release lock and changes nothing more."; return 1; fi
      echo "::error::s3://${LOCK_BUCKET}/${key} changed under this run (a repairer claimed it, or it was taken again), so this run has lost the release lock and changes nothing more."
      return 1
    done
    echo "s3://${LOCK_BUCKET}/${key}: phase $1."
  done
}
lock_field() {  # lock_field <file> <field> -> a field of a record, or nothing
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$1" "$2"
}
lock_publish_rules() {  # lock_publish_rules <migrate revision> <migrating | rolling> <new | old>: runs this release's (new) or the earlier (old) image's `publish-rules` once; 1 when the rules may not be published
  # The record names the task while it runs. A record that is rolling stays rolling, or a lost run would never be put back;
  # it names the task as rules_task, which lock_finish waits for.
  local field=migrate_task task code
  if [ "$2" = "rolling" ]; then field=rules_task; fi
  lock_write_phase "$2" "{\"${field}\": null}" || return 1
  task=$(aws ecs run-task --cluster "${NAME}" --task-definition "$1" --started-by "${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" \
    --overrides '{"containerOverrides":[{"name":"migrate","command":["publish-rules"]}]}' --query 'tasks[0].taskArn' --output text) || task=""
  if [ -z "${task}" ] || [ "${task}" = "None" ]; then echo "::error::run-task started no publish-rules task."; return 1; fi
  lock_write_phase "$2" "{\"${field}\": \"${task}\"}" || return 1
  echo "Started publish-rules (${task##*/}, ${1##*/}); waiting."
  if ! aws ecs wait tasks-stopped --cluster "${NAME}" --tasks "${task}"; then echo "::error::publish-rules (${task##*/}) has not stopped."; return 1; fi
  if [ "$2" = "rolling" ]; then lock_write_phase rolling '{"rules_task": null}' || return 1; else lock_write_phase locked || return 1; fi
  code=$(lock_migrate_exit "${task}")
  case "${code}" in
    0) echo "publish-rules: done (${1##*/})." ;;
    2) # the image does not know the command: true of an old image; this release's own was said to have it
      if [ "$3" = "old" ]; then echo "::notice::The image of ${1##*/} has no command publish-rules (exit code 2): nothing to publish."; return 0; fi
      echo "::error::This release's image does not know publish-rules (exit code 2), but its caller switched it on."; lock_task_output "${task}"; return 1 ;;
    *) echo "::error::publish-rules ended with exit code ${code}."; lock_task_output "${task}"; return 1 ;;
  esac
}
lock_rules_back() {  # after a release that did not end well: the old image publishes its rules again (rules_back, which deploy records as its rules step starts)
  local key etag holder phase task back
  key=$(lock_keys) || return 1
  if ! etag=$(lock_read "${key}" lock-rules.json); then echo "::error::s3://${LOCK_BUCKET}/${key} is unreadable."; return 1; fi
  if [ "${etag}" = "absent" ]; then echo "No release lock of this run is held: nothing to publish."; return 0; fi
  holder=$(lock_holder lock-rules.json) || return 1
  if ! lock_is_mine "${holder}"; then echo "The release lock is not this run's: nothing to publish."; return 0; fi
  back=$(lock_field lock-rules.json rules_back) || return 1
  if [ -z "${back}" ]; then echo "The rules step never started, or no worker ran before this release: nothing to publish."; return 0; fi
  phase=$(echo "${holder}" | cut -d' ' -f6); task=$(echo "${holder}" | cut -d' ' -f7)
  if [ "${phase}" = "migrating" ] && ! lock_migrate_wait "${task}"; then
    echo "::warning::The release's own rules task may still save after the old rules are published."
    if [ -n "${LOCK_LIVE_TASK}" ]; then lock_write_phase migrating "{\"rules_task\": \"${LOCK_LIVE_TASK}\"}" || return 1; fi
  fi
  if [ "${phase}" != "rolling" ]; then phase=migrating; fi
  lock_publish_rules "${back}" "${phase}" old
}
lock_live_revision() {  # lock_live_revision <service> <recorded revision ARN> -> LOCK_LIVE_REVISION, a revision UpdateService accepts (F589)
  # A recorded revision deregistered since (an infra apply replacing a skeleton revision) is INACTIVE: ECS still describes
  # it but refuses UpdateService onto it, so it is registered again from its recorded definition (its tags too) and the
  # service goes to that new revision. Any other status, or any error, fails the put-back closed.
  local status arn family="${2##*/}"
  family="${family%:*}"
  LOCK_LIVE_REVISION=""
  if ! aws ecs describe-task-definition --task-definition "$2" --include TAGS --output json > lock-revision.json; then
    echo "::error::$1 could not be put back: ${2##*/} could not be described."; return 1
  fi
  if ! status=$(FAMILY="${family}" python3 -c '
import json, os, sys
described = json.load(open("lock-revision.json"))
td = described["taskDefinition"]
if td.get("family") != os.environ["FAMILY"]:
    sys.exit("the description names family %r" % td.get("family"))
if not td.get("containerDefinitions"):
    sys.exit("the description holds no container")
# What register-task-definition takes; the read-only fields ECS adds (ARN, revision, status, dates) are left out.
keep = ("family", "taskRoleArn", "executionRoleArn", "networkMode", "containerDefinitions", "volumes", "placementConstraints",
        "requiresCompatibilities", "cpu", "memory", "pidMode", "ipcMode", "proxyConfiguration", "inferenceAccelerators",
        "ephemeralStorage", "runtimePlatform", "enableFaultInjection")
body = {k: td[k] for k in keep if k in td and td[k] not in (None, [], {})}
if described.get("tags"):
    body["tags"] = described["tags"]
json.dump(body, open("lock-revision-register.json", "w"))
print(td.get("status", ""))'); then
    echo "::error::$1 could not be put back: the description of ${2##*/} is unreadable."; return 1
  fi
  case "${status}" in
    ACTIVE) LOCK_LIVE_REVISION="$2"; return 0 ;;
    INACTIVE) ;;
    *) echo "::error::$1 could not be put back: ${2##*/} is ${status:-of no status}, neither active nor inactive."; return 1 ;;
  esac
  if ! arn=$(aws ecs register-task-definition --cli-input-json file://lock-revision-register.json --query taskDefinition.taskDefinitionArn --output text); then
    echo "::error::$1 could not be put back: ${2##*/} is inactive and could not be registered again."; return 1
  fi
  if ! [[ "${arn}" =~ ^arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task-definition/${family}:[0-9]+$ ]]; then
    echo "::error::$1 could not be put back: registering ${2##*/} again answered '${arn}', not a revision of ${family}."; return 1
  fi
  echo "${2##*/} is inactive (deregistered since the release recorded it): registered again from its recorded definition as ${arn##*/}."
  LOCK_LIVE_REVISION="${arn}"
}
# --- stable-wait begin (only here; checked by scripts/check_service_list.py) ---
rollout_wait() {  # rollout_wait <cap seconds> <service>=<expected revision[@deployment id] | ->...: 0 once every service runs its expected revision, rolled out; 1 on a rollback, FAILED or the cap (F661)
  # ECS's own waiter (`aws ecs wait services-stable`, 40 x 15 s) is shorter than a preprod rollout plus the deploy-alarm bake
  # time, and it says nothing about why. This polls describe-services every LOCK_STABLE_POLL_SECONDS (15). A service is done
  # only when its PRIMARY deployment runs the expected revision (the one just registered, or the one put back), its
  # rolloutState is COMPLETED (without one: running = desired) and it is the only deployment left, so the old one has
  # drained (what ECS's own waiter asks). `-` instead of a revision: the service was scaled to 0, done once nothing runs.
  # The services run with circuit-breaker and deploy-alarm rollback: ECS then marks the new deployment FAILED and makes a
  # deployment of the OLD revision PRIMARY, which completes. So a deployment of the expected revision that is FAILED, or a
  # PRIMARY on another revision once the expected one was PRIMARY, is a rollback by ECS and fails at once. A poll before the
  # new deployment is PRIMARY waits: right after update-service a stale describe can still show the old PRIMARY with the
  # expected revision listed as an older deployment (a put-back), and that is not a rollback (F675). A forced redeploy
  # keeps its revision, so it passes `@<deployment id>` (from update-service's answer): then that deployment, not the
  # revision, must be PRIMARY and rolled out, and another PRIMARY once it was listed, or it FAILED, is a rollback. Any
  # failure, and the cap, print per service every deployment's revision, state and reason, the running, desired and
  # pending counts and the 15 newest events, and say which happened. An unreadable answer is never success: it is polled
  # again, and three in a row fail the wait.
  # LOCK_STABLE_UNTIL=healthy (T411, release-ecs.yml finish-when: healthy) ends the wait sooner, before ECS's alarm bake: a
  # service is then also done once its expected revision is PRIMARY, as many of its tasks as desired are RUNNING and
  # HEALTHY (the container health check) and no older deployment still runs a task. A task list that cannot be read, or a
  # service without a health check, is not healthy: the service is waited for until stable, as without the setting. The
  # caller must then wait again until stable, with LOCK_STABLE_SEEN=all: every expected revision was seen PRIMARY, so
  # another PRIMARY is a rollback by ECS even when it happened between the two waits.
  # Both together (T411) are the check right before "live" is said: then a service ECS calls COMPLETED must show its
  # tasks RUNNING and HEALTHY too, because rolloutState stays COMPLETED when a task dies after the rollout.
  local tasks
  local cap="$1" end unread=0 arg verdict names=()
  shift
  for arg in "$@"; do
    case "${arg}" in
      [a-z0-9]*=?*) names+=("${arg%%=*}") ;;
      *) echo "::error::rollout_wait: '${arg}' names no expected revision, so stability cannot be judged."; return 1 ;;
    esac
  done
  end=$((SECONDS + cap))
  rm -f lock-stable-*.json lock-stable-seen-*
  while :; do
    rm -f lock-stable-*.json
    for arg in "$@"; do
      if ! aws ecs describe-services --cluster "${NAME}" --services "${arg%%=*}" --output json > "lock-stable-${arg%%=*}.json"; then
        rm -f "lock-stable-${arg%%=*}.json"
      fi
      if [ "${LOCK_STABLE_UNTIL:-stable}" = "healthy" ]; then
        tasks=$(aws ecs list-tasks --cluster "${NAME}" --service-name "${arg%%=*}" --query taskArns --output text) || tasks=""
        if [ -n "${tasks}" ] && [ "${tasks}" != "None" ]; then
          # shellcheck disable=SC2086
          aws ecs describe-tasks --cluster "${NAME}" --tasks ${tasks} --output json > "lock-stable-tasks_${arg%%=*}.json" \
            || rm -f "lock-stable-tasks_${arg%%=*}.json"
        fi
      fi
    done
    verdict=$(python3 -c '
import json, os, sys
out, verdicts = [], []
rev = lambda arn: str(arn or "?").split("/")[-1]
for arg in sys.argv[1:]:
    svc, want = arg.split("=", 1)
    want, _, dep_id = want.partition("@")
    try:
        described = json.load(open("lock-stable-%s.json" % svc))
        s = [x for x in described["services"] if x["serviceName"] == svc][0]
        deployments = s["deployments"]
        primary = [d for d in deployments if d["status"] == "PRIMARY"][0]
    except Exception:
        out.append("%s: describe-services unreadable" % svc)
        verdicts.append("unreadable")
        continue
    if dep_id:   # a redeploy: that deployment, by id
        mine = [d for d in deployments if d.get("id") == dep_id]
        on_mine = primary.get("id") == dep_id
        listed = bool(mine)
    else:   # F675: the expected revision counts as seen only once it is PRIMARY
        mine = [d for d in deployments if want != "-" and rev(d.get("taskDefinition")) == rev(want)]
        on_mine = rev(primary.get("taskDefinition")) == rev(want)
        listed = on_mine
    if listed and want != "-":
        open("lock-stable-seen-" + svc, "w").close()
    seen = os.path.exists("lock-stable-seen-" + svc) or os.environ.get("LOCK_STABLE_SEEN") == "all"
    state = primary.get("rolloutState")
    failed = [d for d in mine if d.get("rolloutState") == "FAILED"]
    if want == "-":
        verdict = "done" if len(deployments) == 1 and primary.get("desiredCount") == 0 and primary.get("runningCount") == 0 else "waiting"
    elif failed or (seen and not on_mine):
        verdict = "rolledback"
        reason = (failed or [primary])[0].get("rolloutStateReason") or primary.get("rolloutStateReason") or "no reason given"
        out.append("::error::%s was rolled back by ECS (circuit breaker/alarm): %s" % (svc, reason))
    elif not on_mine:
        verdict = "waiting"   # the new deployment is not PRIMARY yet
    else:
        steady = state == "COMPLETED" if state else primary.get("runningCount") == primary.get("desiredCount")
        verdict = "done" if steady and len(deployments) == 1 else "waiting"
        healthy = os.environ.get("LOCK_STABLE_UNTIL") == "healthy" and not dep_id
        again = healthy and os.environ.get("LOCK_STABLE_SEEN") == "all"
        if healthy and (again or verdict == "waiting"):
            try:
                tasks = json.load(open("lock-stable-tasks_%s.json" % svc))["tasks"]
            except Exception:
                tasks = []   # not readable: not healthy, so the service is waited for until stable
            good = [t for t in tasks if rev(t.get("taskDefinitionArn")) == rev(want) and t.get("lastStatus") == "RUNNING" and t.get("healthStatus") == "HEALTHY"]
            older = sum(d.get("runningCount") or 0 for d in deployments if d is not primary)
            if primary.get("desiredCount") and len(good) >= primary["desiredCount"] and not older:
                verdict = "done"
            elif again and primary.get("desiredCount"):
                verdict = "waiting"   # COMPLETED, but a task is gone or not healthy
    verdicts.append(verdict)
    out.append("%s (wants %s): %s" % (svc, rev(want) if want != "-" else "scaled to 0", verdict))
    for d in deployments:
        out.append("    %s %s rolloutState %s (%s); running %s, desired %s, pending %s" % (d.get("status"), rev(d.get("taskDefinition")),
            d.get("rolloutState") or "none", d.get("rolloutStateReason") or "no reason given", d.get("runningCount"), d.get("desiredCount"), d.get("pendingCount")))
    for e in (s.get("events") or [])[:15]:
        out.append("    %s %s" % (e.get("createdAt", "?"), e.get("message", "")))
open("lock-stable-report.txt", "w").write("\n".join(out) + "\n")
for v in ("rolledback", "unreadable", "waiting", "done"):
    if v in verdicts:
        print(v)
        break' "$@") || verdict=unreadable
    case "${verdict}" in
      done)
        if [ "${LOCK_STABLE_UNTIL:-stable}" = "healthy" ]; then
          echo "Healthy (each on its expected revision, every task healthy, no older task left): ${names[*]}."
        else
          echo "Stable (each on its expected revision, rolled out, the only deployment): ${names[*]}."
        fi
        return 0 ;;
      rolledback) echo "::error::Not stable: ECS rolled back or failed a rollout among ${names[*]}."; cat lock-stable-report.txt; return 1 ;;
      unreadable)
        unread=$((unread + 1))
        if [ "${unread}" -ge 3 ]; then
          echo "::error::describe-services was unreadable 3 times in a row, so the stability of ${names[*]} is unknown: treated as not stable."
          cat lock-stable-report.txt 2>/dev/null || true; return 1
        fi ;;
      *) unread=0 ;;
    esac
    if [ "${SECONDS}" -ge "${end}" ]; then
      echo "::error::Timed out: ${names[*]} not all on their expected revision, rolled out, after ${cap} s (no rollback or FAILED rollout seen)."
      cat lock-stable-report.txt 2>/dev/null || true; return 1
    fi
    sleep "${LOCK_STABLE_POLL_SECONDS:-15}"
  done
}
# --- stable-wait end ---
lock_put_back() {  # lock_put_back <record file>: every service in previous back to its revision (first-deploy: to 0), services-stable, the sandbox aliases, an issue
  local kind svc td fn ver stable=""
  if ! python3 -c '
import json, re, sys
r = json.load(open(sys.argv[1]))
prev, lam = r.get("previous") or {}, r.get("previous_lambda") or {}
for s, td in prev.items():
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", s):
        sys.exit("bad previous entry: %r" % s)
    if td == "first-deploy":   # first deployed by this release: no revision to go back to, so it is scaled to 0
        print("first", s, "-")
    elif re.fullmatch(r"arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task-definition/[A-Za-z0-9_-]+:[0-9]+", td):
        print("service", s, td)
    else:
        sys.exit("bad previous entry: %r" % s)
for f, v in lam.items():
    if not (re.fullmatch(r"[A-Za-z0-9_-]+", f) and str(v).isdigit()):
        sys.exit("bad previous_lambda entry: %r" % f)
    print("lambda", f, v)' "$1" > lock-put-back.txt; then
    echo "::error::The record's previous revisions are unreadable: nothing can be put back."; return 1
  fi
  while read -r kind svc td; do
    case "${kind}" in
      service)
        if ! lock_live_revision "${svc}" "${td}"; then return 1; fi
        td="${LOCK_LIVE_REVISION}"
        if ! aws ecs update-service --cluster "${NAME}" --service "${svc}" --task-definition "${td}" >/dev/null; then
          echo "::error::${svc} could not be put back on ${td##*/}."; return 1
        fi
        echo "Put ${svc} back on ${td##*/}." ;;
      first)
        if ! aws ecs update-service --cluster "${NAME}" --service "${svc}" --desired-count 0 >/dev/null; then
          echo "::error::${svc}, first deployed by this release, could not be scaled to 0."; return 1
        fi
        echo "Scaled ${svc} to 0: this release deployed it first, so it has no revision to go back to." ;;
      *) continue ;;
    esac
    stable="${stable} ${svc}=${td}"   # the revision put back, or - for one scaled to 0 (rollout_wait)
  done < lock-put-back.txt
  if [ -n "${stable}" ]; then
    # shellcheck disable=SC2086
    if ! rollout_wait 1200 ${stable}; then
      echo "::error::The services put back did not become stable (see above):${stable}."; return 1
    fi
  fi
  while read -r kind fn ver; do
    if [ "${kind}" != "lambda" ]; then continue; fi
    if ! aws lambda update-alias --function-name "${fn}" --name live --function-version "${ver}" >/dev/null; then
      echo "::error::The live alias of ${fn} could not be put back on version ${ver}."; return 1
    fi
    echo "Put the live alias of ${fn} back on version ${ver}."
  done < lock-put-back.txt
  gh issue create --repo "${GITHUB_REPOSITORY}" --title "Release $(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("commit","?"))' "$1") to ${ENVIRONMENT} put back" \
    --body "The release did not confirm an end, so every service was put back on the revision recorded before it (foundation-playbook §5.4a). Run: $(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("run","?"))' "$1")" >/dev/null \
    || echo "::warning::The issue naming the put-back could not be opened."
}
lock_finish() {  # acts on this run's record by its phase, then unlocks; a record that is not this run's is left alone
  local key keys etag holder phase="" task="" first="" repair rc code rules mine=()
  if ! keys=$(lock_keys); then return 1; fi
  read -r -a keys <<< "$(lock_reverse "${keys}")"
  for key in "${keys[@]}"; do   # the scope keys first, release.json last
    if ! etag=$(lock_read "${key}" "lock-finish-${key##*/}"); then
      echo "::error::s3://${LOCK_BUCKET}/${key} is unreadable; it stays until a later release sees this run has finished."; return 1
    fi
    if [ "${etag}" = "absent" ]; then continue; fi
    if ! holder=$(lock_holder "lock-finish-${key##*/}"); then
      echo "::error::s3://${LOCK_BUCKET}/${key} holds no readable record; it is left in place."; return 1
    fi
    if ! lock_is_mine "${holder}"; then
      echo "s3://${LOCK_BUCKET}/${key} is held by $(lock_url "$(echo "${holder}" | cut -d' ' -f1)" "$(echo "${holder}" | cut -d' ' -f2)") under another token, not this call; it is left in place."
      continue
    fi
    repair=$(echo "${holder}" | cut -d' ' -f8)
    if [ "${repair}" != "-" ]; then
      echo "s3://${LOCK_BUCKET}/${key} is being repaired by run ${repair}; this run changes nothing."
      return 0
    fi
    mine+=("${key}=${etag}")
    if [ -z "${first}" ]; then first="lock-finish-${key##*/}"; phase=$(echo "${holder}" | cut -d' ' -f6); task=$(echo "${holder}" | cut -d' ' -f7); fi
  done
  if [ "${#mine[@]}" -eq 0 ]; then echo "No release lock of this run is held."; return 0; fi
  echo "The release lock of this run is in phase ${phase}."
  if [ -n "${LOCK_RELEASE_ONLY:-}" ] && { [ "${phase}" = "migrating" ] || [ "${phase}" = "rolling" ]; }; then
    echo "::error::Phase ${phase} is not an end, so mode release frees nothing: mode put-back ends it."; return 1
  fi
  case "${phase}" in
    migrating)
      if ! lock_migrate_wait "${task}"; then return 1; fi
      code=$(lock_migrate_exit "${task}")
      echo "The migrate task ${task} has stopped; exit code ${code}." | tee -a "${GITHUB_STEP_SUMMARY}" ;;
    rolling)
      echo "The rollout began and nothing confirmed an end: every service goes back to its recorded revision."
      if ! lock_put_back "${first}"; then
        echo "::error::The put-back failed, so the key stays rolling: run cancel-release.yml in ${GITHUB_REPOSITORY} to put the services back and free it. Until cancel-release.yml exists (.github #55), the manual path: read the key with python3 .github/workspace/lock_status.py ${ENVIRONMENT}, then the founder only deletes it with the conditional delete (aws s3api delete-object --if-match <its ETag>)."; return 1
      fi
      echo "put-back=true" >> "${GITHUB_OUTPUT:-/dev/null}" ;;   # for the release notice
  esac
  rules=$(lock_field "${first}" rules_task) || return 1
  if [ -n "${rules}" ] && ! lock_migrate_wait "${rules}"; then   # phase migrating: the next release waits for it too
    lock_write_phase migrating "{\"migrate_task\": \"${rules}\"}" || true
    return 1
  fi
  for key in "${mine[@]}"; do
    rc=0
    lock_delete "${key%%=*}" "${key#*=}" || rc=$?
    case "${rc}" in
      0) echo "Released s3://${LOCK_BUCKET}/${key%%=*}." ;;
      2) echo "::warning::s3://${LOCK_BUCKET}/${key%%=*} changed while it was being released; it is left in place." ;;
      *) return 1 ;;
    esac
  done
}
lock_frozen_mine() {  # lock_frozen_mine -> 0 frozen.json names this branch (LOCK_FROZEN_HEAD: its infra_head or -; LOCK_FROZEN_ETAG), 1 another branch or absent, 2 unreadable
  local branch repo ref
  LOCK_FROZEN_HEAD=""
  if ! LOCK_FROZEN_ETAG=$(lock_read "${FROZEN_KEY}" lock-frozen.json); then return 2; fi
  if [ "${LOCK_FROZEN_ETAG}" = "absent" ]; then return 1; fi
  if ! branch=$(lock_frozen_branch lock-frozen.json); then return 2; fi
  read -r repo ref LOCK_FROZEN_HEAD <<< "${branch}"
  if [ "${repo}" = "${GITHUB_REPOSITORY}" ] && [ "${ref}" = "${GITHUB_REF}" ]; then return 0; fi
  echo "::error::${ENVIRONMENT} is already frozen for ${repo} ${ref}."
  return 1
}
lock_freeze() {  # preprod-frozen (§5.4a "Freeze and thaw", §5.6): only a hotfix/* run writes it, naming its branch (repo and ref)
  # 1. frozen.json without infra_head: from then on every infra take is refused, and so is every hotfix take.
  # 2. While infra.json is held by a live run, wait (the wait rules of §5.4a: the cap, the re-mint); that run keeps
  #    its keys until its own unlock. A holder whose run has finished is not waited for.
  # 3. settled() for infra (LOCK_ORDER_SCRIPT, the release order at this workflow's own commit): infra_head, the
  #    head of infra's latest successful release run, and infra_settled, true only on a clean settled verdict.
  local etag rc held holder hrepo hrun rest start tries
  case "${GITHUB_REF:-}" in refs/heads/hotfix/*) ;; *) echo "::error::Only a hotfix/* run freezes ${ENVIRONMENT} (playbook §5.6), not ${GITHUB_REF:-?}."; return 1 ;; esac
  lock_record lock-frozen-mine.json
  rc=0
  lock_put "${FROZEN_KEY}" lock-frozen-mine.json '*' || rc=$?
  case "${rc}" in
    0) etag="${LOCK_PUT_ETAG}"
       echo "Froze ${ENVIRONMENT} for ${GITHUB_REPOSITORY} ${GITHUB_REF} (s3://${LOCK_BUCKET}/${FROZEN_KEY}); every infra take is refused from now on." ;;
    2|3)
      rc=0; lock_frozen_mine || rc=$?
      if [ "${rc}" -eq 2 ] || { [ "${rc}" -eq 1 ] && [ "${LOCK_FROZEN_ETAG}" = "absent" ]; }; then echo "::error::preprod-frozen could not be read back."; return 1; fi
      if [ "${rc}" -ne 0 ]; then return 1; fi
      if [ "${LOCK_FROZEN_HEAD}" != "-" ]; then echo "${ENVIRONMENT} is already frozen for this branch (infra_head ${LOCK_FROZEN_HEAD})."; return 0; fi
      etag="${LOCK_FROZEN_ETAG}"
      cp lock-frozen.json lock-frozen-mine.json
      echo "${ENVIRONMENT} is already frozen for this branch, without infra_head yet: this run records it." ;;
    *) return 1 ;;
  esac
  start=${SECONDS}
  while :; do
    if ! lock_remint_if_due; then return 1; fi
    rc=0; lock_frozen_mine || rc=$?
    if [ "${rc}" -ne 0 ] || [ "${LOCK_FROZEN_ETAG}" != "${etag}" ]; then
      echo "::error::preprod-frozen changed while freeze waited (thawed, or written again), so freeze stops and records nothing."; return 1
    fi
    if ! held=$(lock_read locks/infra.json lock-infra.json); then
      echo "::error::s3://${LOCK_BUCKET}/locks/infra.json is unreadable, so infra_head is not recorded and every hotfix take stays refused."; return 1
    fi
    if [ "${held}" = "absent" ]; then break; fi
    if ! holder=$(lock_holder lock-infra.json); then
      echo "::error::s3://${LOCK_BUCKET}/locks/infra.json holds no readable record, so infra_head is not recorded and every hotfix take stays refused."; return 1
    fi
    read -r hrepo hrun rest <<< "${holder}"
    if lock_run_finished "${hrepo}" "${hrun}"; then
      echo "s3://${LOCK_BUCKET}/locks/infra.json is held by $(lock_url "${hrepo}" "${hrun}"), which is not running: not waited for (the next infra take removes it)."
      break
    fi
    if [ $((SECONDS - start)) -ge "${LOCK_WAIT_CAP_SECONDS}" ]; then
      lock_fail_waiting "${hrepo}" infra "${hrun}"
      return 1
    fi
    echo "Freeze waits: s3://${LOCK_BUCKET}/locks/infra.json is held by $(lock_url "${hrepo}" "${hrun}"), a live infra release, which keeps its keys until its own unlock."
    sleep "${LOCK_POLL_SECONDS}"
  done
  # settled() for infra; a read error, or no verdict at all, records infra_settled false with the error, never true.
  if ! GH_TOKEN="${LOCK_GH_TOKEN}" python3 -c '
import json, os, re, subprocess, sys
script, head, settled, reason = os.environ.get("LOCK_ORDER_SCRIPT", ""), None, False, ""
try:
    if not script or not os.path.isfile(script):
        raise RuntimeError("no release-order script at %r" % script)
    out = subprocess.run([sys.executable, script, "settled", "--scope", "infra", "--json"], capture_output=True, text=True, timeout=900)
    lines = out.stdout.strip().splitlines()
    doc = json.loads(lines[-1]) if out.returncode == 0 and lines else None
    if not isinstance(doc, dict):
        raise RuntimeError("settled --scope infra gave no verdict (exit %d): %s" % (out.returncode, (out.stderr or out.stdout).strip()[:300]))
    head, reason = doc.get("success_head"), str(doc.get("reason", ""))
    settled = doc.get("verdict") == "settled" and doc.get("error") is False
except Exception as error:
    reason = "the release order could not be read: %s" % error
if not (isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head)):
    print("::error::infra_head cannot be recorded (the head of the latest successful infra release run is %r; %s), so every hotfix take stays refused; re-run freeze." % (head, reason))
    sys.exit(1)
record = json.load(open("lock-frozen-mine.json"))
record.update(infra_head=head, infra_settled=settled, infra_settled_reason=reason)
json.dump(record, open("lock-frozen-record.json", "w"))
print("infra_head %s, infra_settled %s: %s" % (head, "true" if settled else "false", reason))'; then
    return 1
  fi
  tries=0
  while :; do
    rc=0
    lock_put "${FROZEN_KEY}" lock-frozen-record.json "${etag}" || rc=$?
    if [ "${rc}" -eq 0 ]; then echo "Recorded infra_head and infra_settled in s3://${LOCK_BUCKET}/${FROZEN_KEY}."; return 0; fi
    if [ "${rc}" -eq 1 ]; then return 1; fi
    rc=0; lock_frozen_mine || rc=$?
    if [ "${rc}" -eq 0 ] && [ "${LOCK_FROZEN_HEAD}" != "-" ]; then echo "Another freeze run of this branch has recorded infra_head ${LOCK_FROZEN_HEAD}."; return 0; fi
    if [ "${rc}" -eq 0 ] && [ "${LOCK_FROZEN_ETAG}" = "${etag}" ] && [ "${tries}" -lt 3 ]; then tries=$((tries + 1)); sleep 1; continue; fi   # a 409 on an unchanged record
    echo "::error::preprod-frozen changed before infra_head could be recorded (thawed, or written again), so freeze records nothing."
    return 1
  done
}
lock_thaw() {  # removes preprod-frozen (the push that merges release back into dev, §5.6)
  local etag rc
  if ! etag=$(lock_read "${FROZEN_KEY}" lock-frozen.json); then echo "::error::preprod-frozen is unreadable; it is left in place."; return 1; fi
  if [ "${etag}" = "absent" ]; then echo "${ENVIRONMENT} is not frozen."; return 0; fi
  rc=0
  lock_delete "${FROZEN_KEY}" "${etag}" || rc=$?
  case "${rc}" in
    0) echo "Thawed ${ENVIRONMENT}." ;;
    2) echo "::error::preprod-frozen changed while it was being removed; it is left in place."; return 1 ;;
    *) return 1 ;;
  esac
}

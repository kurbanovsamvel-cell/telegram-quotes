"""Owner-dispatched GitHub-only, single-attempt TEXT pilot. No cron or retry.
Network only after exact release SHA and runtime guards. Strict safe diagnostics.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import ssl
import subprocess
from datetime import datetime, timezone, timedelta
from uuid import uuid4

from . import content, remote_sharded_trial as trial, github_trial_witness as witness
from . import state, schedule_rules as rules, scheduler
from .https_adapters import GitHubGraphQLExecutor, TelegramHttpsTransport, _Wire
from .telegram_client import TelegramClient, prepare_publication, _target
from .service import PublisherService

REPO = "kurbanovsamvel-cell/telegram-quotes"
RULESET = 30204489
RULESET_UPDATED = datetime.fromisoformat("2026-12-22T10:56:09.652+01:00")
STATE_GENESIS = "2f0585c8d5cd14c82a28c60a4b22edbc7779b4c3"
WITNESS_GENESIS = "f23e8fa608b80270f7a791067c1c4c43c5b4ae18"
CATALOG_SHA = "8cbd397fcb562e6aa510fd03977eabe9d3219064b43eb28bbabf10d435738b39"
CHANNEL = "psy_support_office"
CONFIRM = "PUBLISH ONE TEXT"
TEXT = "Усталость не отменяет твоих достоинств. Сегодня можно выбирать задачи по силам."
LEGACY_SHA = "c3e10c3109880c7a9aa9e10606e27c9e621feaaa"


class TrialError(RuntimeError):
    pass


class RestFailure(TrialError):
    """Fixed diagnostic only; response bodies and credentials never logged."""
    def __init__(self, code):
        allowed = {"HTTP_INVALID", "REST_ENCODING", "REST_SIZE", "REST_JSON", "REST_TRANSPORT"}
        self.code = code if type(code) is str and (code in allowed or re.fullmatch(r"HTTP_[1-5][0-9]{2}", code)) else "REST_UNKNOWN"


def _noop(_stage):
    pass


def check(ok):
    if not ok:
        raise TrialError("trial gate failed; HOLD")


def guard(env, checkout_sha, *, mark=_noop):
    mark("RUNTIME_IDENTITY")
    check(env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_REPOSITORY") == REPO
          and env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
          and env.get("GITHUB_RUN_ATTEMPT") == "1"
          and env.get("GITHUB_WORKFLOW_REF") == REPO + "/.github/workflows/post-trial.yml@refs/heads/main")
    mark("RELEASE_SHA")
    release = env.get("TRIAL_RELEASE_SHA")
    trial.sha(release)
    check(release == checkout_sha == env.get("GITHUB_SHA"))
    mark("TRIAL_MODE")
    mode = env.get("TRIAL_MODE")
    check(mode in ("inspect", "publish"))
    if mode == "publish":
        mark("OWNER_CONFIRMATION")
        check(env.get("TRIAL_CONFIRM") == CONFIRM and env.get("TRIAL_LEGACY_VERIFIED") == "true")
    return mode


def catalog(root):
    p = root / "content/trial/posts.json"
    check(p.is_file() and not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest() == CATALOG_SHA)
    c = content.load_catalog(p, root)
    post = next((p for p in c["posts"] if p["id"] == trial.PILOT_POST), None)
    check(post is not None and post["type"] == "text" and post["media"] is None
          and post["status"] == "approved" and post["cta_policy"] == "never")
    one = {"schema_version": 1, "posts": [post]}
    rendered = prepare_publication(one, root, post_id=trial.PILOT_POST, cta_planned=False)
    check(rendered.digest == trial.PILOT_DIGEST and rendered.text == TEXT and rendered.method == "sendMessage")
    return one


def _get(path, token=None):
    """Fixed REST paths, no redirects, no payload/header logging."""
    allowed = {f"/repos/{REPO}/rulesets/{RULESET}", f"/repos/{REPO}/actions/workflows/460348097",
               f"/repos/{REPO}/git/ref/heads/main", f"/repos/{REPO}/git/ref/heads/bot-witness",
               f"/repos/{REPO}/git/ref/heads/bot-state", f"/repos/{REPO}/rules/branches/main",
               *(f"/repos/{REPO}/actions/workflows/460348097/runs?status={st}&per_page=1"
                 for st in ("in_progress", "queued", "waiting", "pending", "requested"))}
    check(path in allowed)
    conn = None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
        conn = http.client.HTTPSConnection("api.github.com", timeout=15, context=ctx)
        headers = {"Accept":"application/vnd.github+json","User-Agent":"telegram-quotes-trial",
                   "X-GitHub-Api-Version":"2022-11-28","Connection":"close"}
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request("GET", path, headers=headers)
        r = conn.getresponse()
        if r.status != 200:
            status = r.status
            code = "HTTP_" + str(status) if type(status) is int and 100 <= status <= 599 else "HTTP_INVALID"
            raise RestFailure(code)
        if r.getheader("Content-Encoding") not in (None, "identity"):
            raise RestFailure("REST_ENCODING")
        raw = r.read(256*1024+1)
        if not 0 < len(raw) <= 256*1024:
            raise RestFailure("REST_SIZE")
        try:
            return content.parse_json(raw)
        except Exception:
            raise RestFailure("REST_JSON") from None
    except RestFailure:
        raise
    except Exception:
        raise RestFailure("REST_TRANSPORT") from None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def validate_protection(rule, *, mark=_noop):
    mark("STATE_RULESET_IDENTITY")
    check(rule.get("id") == RULESET and rule.get("source") == REPO
          and rule.get("enforcement") == "active" and rule.get("target") == "branch")
    mark("STATE_RULESET_BYPASS")
    check(rule.get("bypass_actors", []) == [])
    mark("STATE_RULESET_TIMESTAMP")
    check(datetime.fromisoformat(rule["updated_at"].replace("Z", "+00:00")) == RULESET_UPDATED)
    mark("STATE_RULESET_TARGETS")
    names = rule.get("conditions", {}).get("ref_name", {})
    check(names.get("exclude") == [] and set(names.get("include", [])) ==
          {"refs/heads/bot-state", "refs/heads/bot-witness"})
    mark("STATE_RULESET_RULES")
    check({r.get("type") for r in rule.get("rules", [])} ==
          {"deletion", "non_fast_forward", "required_linear_history"})


def preflight(release, *, get, mark=_noop):
    base = f"/repos/{REPO}"
    mark("STATE_RULESET_GET")
    validate_protection(get(base + f"/rulesets/{RULESET}"), mark=mark)
    mark("MAIN_PROTECTION")
    main_rules = get(base + "/rules/branches/main")
    check(type(main_rules) is list and {"pull_request", "non_fast_forward", "deletion"} <=
          {r.get("type") for r in main_rules})
    mark("LEGACY_DISABLED")
    check(get(base + "/actions/workflows/460348097").get("state") == "disabled_manually")
    for status in ("in_progress", "queued", "waiting", "pending", "requested"):
        mark("LEGACY_RUNS_" + status.upper())
        check(get(base + f"/actions/workflows/460348097/runs?status={status}&per_page=1").get("total_count") == 0)
    mark("MAIN_REF")
    check(get(base + "/git/ref/heads/main")["object"]["sha"] == release)
    mark("STATE_GENESIS_REF")
    check(get(base + "/git/ref/heads/bot-state")["object"]["sha"] == STATE_GENESIS)
    mark("WITNESS_GENESIS_REF")
    check(get(base + "/git/ref/heads/bot-witness")["object"]["sha"] == WITNESS_GENESIS)


def verify_target(token, target):
    """One read-only getChat before any journal mutation; exact known channel."""
    try:
        import re
        check(type(token) is str and re.fullmatch(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}", token))
        chat_id = _target(target)
        w = _Wire(factory=http.client.HTTPSConnection, offline_simulation=False, live_release=True)
        status, raw = w._post("api.telegram.org", "/bot"+token+"/getChat",
                              {"Content-Type":"application/json","Accept":"application/json"},
                              json.dumps({"chat_id":chat_id}).encode(), 1_000_000)
        result = content.parse_json(raw)
        c = result.get("result", {})
        check(status == 200 and result.get("ok") is True and c.get("type") == "channel"
              and str(c.get("username", "")).lower() == CHANNEL
              and (chat_id == c.get("id") if type(chat_id) is int else chat_id.lower() == "@"+CHANNEL))
    except Exception:
        raise TrialError("Telegram target not verified; HOLD") from None


def run_trial(store, client, root, *, now):
    """Called only after guards and actual preflight; no continuation from non-genesis."""
    one = catalog(root)
    a = store.read()
    check(a.state["revision"] == 0 and a.sha == STATE_GENESIS)
    start = now()
    local = start.astimezone(rules.MSK)
    check((local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1) - local).total_seconds() > 600)
    run = str(uuid4())
    a = store.compare_and_swap(a.sha, state.upgrade_schedule(a.state, owner_approved=True,
                               at=state._utc(start), run_id=run))
    at = now()
    check(rules.local_hour(start) == rules.local_hour(at))
    profile = rules.profile_defaults()
    profile.update(allowed_hours=[at.astimezone(rules.MSK).hour], min_per_hour=1, max_per_hour=1,
                   daily_limit=1, cta_percent=0, max_branded_cards_per_day=0, max_branded_videos_per_day=0,
                   max_lateness_seconds=300)
    assignment = scheduler._assignment(one["posts"][0], None, root, content_commit=trial.PILOT_COMMIT,
                                       cta=False, slot_id=str(uuid4()), due=at)
    candidate = state.schedule_day(a.state, date=rules.local_day(at), profile=profile, seed=0,
                                   assignments=[assignment], at=state._utc(at), run_id=run)
    store.compare_and_swap(a.sha, candidate)
    return PublisherService(store=store, client=client, clock=now).send_once(
        one, root, slot_id=assignment["slot_id"], attempt_id=str(uuid4()), post_id=trial.PILOT_POST,
        content_commit=trial.PILOT_COMMIT, run_id=run, cta_planned=False, schedule_assignment=assignment)


def main():
    stage = "CHECKOUT"
    def mark(value):
        nonlocal stage
        stage = value

    try:
        root = Path(__file__).resolve().parents[2]
        checkout = subprocess.run(["git","rev-parse","HEAD"], cwd=root, check=True,
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        mode = guard(os.environ, checkout, mark=mark)
        token = os.environ.get("GH_TOKEN", "")
        mark("GITHUB_CREDENTIAL")
        check(type(token) is str and bool(token))
        # GitHub-hosted runners can exhaust the shared anonymous REST limit.
        # Metadata:read on the existing installation token suffices for rulesets;
        # use authenticated GET consistently. No unauthenticated fallback.
        preflight(checkout, get=lambda p: _get(p, token), mark=mark)
        mark("CATALOG")
        catalog(root)
        mark("GRAPHQL_SETUP")
        executor = GitHubGraphQLExecutor(token=token, factory=http.client.HTTPSConnection,
                                         live_release=True).execute

        def exec_graphql(query, variables):
            # Labels derive solely from fixed query constants, never response data.
            label = {witness.READ:"WITNESS", trial.READ:"STATE",
                     witness.CAS:"WITNESS_WRITE", trial.CAS:"STATE_WRITE"}.get(query, "UNKNOWN")
            mark("GRAPHQL_" + label + "_REQUEST")
            result = executor(query, variables)
            if type(result) is dict and "errors" in result:
                mark("GRAPHQL_" + label + "_ERROR_RESPONSE")
            else:
                mark("GRAPHQL_" + label + "_VALIDATION")
            return result

        watch = witness.GitHubTrialWitness(exec_graphql)
        store = trial.GitHubShardedTrialStore(execute=exec_graphql, witness_store=watch, live_release=True)
        snap = store.read()
        mark("JOURNAL_GENESIS")
        check(snap.sha == STATE_GENESIS and snap.state["revision"] == 0)
        if mode == "inspect":
            print("PASS: protections, code pin, journal and witness verified; no Telegram call or mutation.")
            return 0
        bot_token, target = os.environ.get("BOT_TOKEN", ""), os.environ.get("CHANNEL_ID", "")
        mark("TELEGRAM_TARGET")
        verify_target(bot_token, target)
        client = TelegramClient(token=bot_token, target=target,
                                transport=TelegramHttpsTransport(factory=http.client.HTTPSConnection, live_release=True))
        mark("PILOT_EXECUTION")
        result = run_trial(store, client, root, now=lambda:datetime.now(timezone.utc))
        if result.status == "confirmed":
            print("CONFIRMED: one text, recorded message_id =", result.message_id)
            return 0
        print("HOLD: terminal non-confirmed outcome; no retry.")
        return 2
    except Exception as error:
        # Never log exception strings, tracebacks, paths, input values or response bodies.
        # REST status/format labels are constructed only by _get above.
        suffix = " / " + error.code if type(error) is RestFailure else ""
        print("HOLD: pilot not verified at " + stage + suffix + "; inspect durable journal and witness; do not retry.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

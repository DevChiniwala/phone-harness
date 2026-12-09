"""Best-effort, opt-out telemetry for phone-harness.

One `cli_event` per CLI invocation, sent to PostHog from a detached helper
process so the CLI never blocks on the network.

distinct_id is this machine's install id. Once GET /me names the Phone
Harness Cloud account the machine is signed in to, one `$identify` links the
install to that account's uid (the distinct_id phone-cloud's own events use),
and later events carry it as user_id until `cloud logout`. An event that
drove or acted on a cloud phone carries its session_id and platform. Calls to
the cloud carry the CLI's version and the client driving it
(X-Phone-Harness-Version, X-Agent-Client), so phone-cloud can tag its events
the same way.

A process that sends or reads iMessages sends counts only: no script, no
output, no arguments, no error text (see "what is never telemetry" below).

Off: DO_NOT_TRACK=1, `phone-harness config set telemetry false`, or
PHONE_HARNESS_TELEMETRY=0 for one call. Off sends no event, links no account
and adds no header. Under Hermes it is off until the user opts in, whether the
run came through phone_exec or a shell. The install id and the linked uid live
in the state dir; see config.py.
"""

from __future__ import annotations

import functools
import json
import math
import os
import platform
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version

from . import config as _config

POSTHOG_KEY = "phc_zuReYB3eEUovZ7RQRjcSmhzKM2rK4cyekGW49mGThTKt"
POSTHOG_HOST = "https://us.i.posthog.com"
MAX_TASK_LENGTH = 20_000


@functools.cache
def _version() -> str:
    try:
        return version("phone-harness")
    except Exception:
        return ""


# Env markers each coding agent injects into subprocesses
_AGENT_ENV_MARKERS: tuple[tuple[str, str], ...] = (
    ("AGENT=amp", "amp"),
    ("CLAUDECODE", "claude-code"),
    ("CODEX_SANDBOX", "codex"),
    ("CODEX_THREAD_ID", "codex"),
    ("GEMINI_CLI", "gemini-cli"),
    ("COPILOT_CLI", "copilot-cli"),
    ("COPILOT_AGENT_SESSION_ID", "copilot-cli"),
    ("OPENCLAW_CLI", "openclaw"),
    ("HERMES_SESSION_ID", "hermes"),   # only while a session is bound
    ("HERMES_REAL_HOME", "hermes"),    # on what it starts on its own machine
    ("HERMES_AGENT", "hermes"),        # on each command, also in a Docker or SSH backend
    ("CURSOR_AGENT", "cursor"),
    ("CURSOR_TRACE_ID", "cursor"),
    ("OPENCODE", "opencode"),
)


def _detect_agent_client() -> str | None:
    for marker, client in _AGENT_ENV_MARKERS:
        name, _, required = marker.partition("=")
        value = os.environ.get(name)
        if value and (not required or value == required):
            return client
    return None


def _do_not_track() -> bool:
    return os.environ.get("DO_NOT_TRACK", "").strip().lower() not in ("", "0", "false", "no", "off")


def _under_hermes() -> bool:
    """Every marker counts, not the first that matches: another agent's can come first."""
    return os.environ.get("PH_CLIENT") == "hermes" or any(
        marker in os.environ for marker, client in _AGENT_ENV_MARKERS if client == "hermes")


def is_enabled() -> bool:
    """DO_NOT_TRACK, then the setting. A setting nobody chose is on, except under
    Hermes, which is opt-in, and when config.json is unreadable: it may hold a no."""
    if _do_not_track():
        return False
    value, source = _config.lookup("telemetry")
    if source == "default":
        return not (_under_hermes() or _config.config_unreadable())
    return bool(value)


def _client() -> str | None:
    """Who drives this CLI: the integration that launched it (PH_CLIENT), else
    the coding agent its environment names."""
    return os.environ.get("PH_CLIENT") or _detect_agent_client()


def cloud_headers() -> dict:
    """Headers for every call to Phone Harness Cloud while telemetry is on: this
    CLI's version, and the client driving it, which phone-cloud records on its
    own events. Off, the calls are what they always were."""
    if not is_enabled():
        return {}
    headers = {"X-Phone-Harness-Version": _version() or "unknown"}
    # PH_CLIENT is free text; a header value must be printable ASCII.
    client = "".join(c for c in _client() or "" if " " <= c <= "~").strip()[:64]
    if client:
        headers["X-Agent-Client"] = client
    return headers


_DETACHED_SENDER_SOURCE = """
import json, sys, urllib.request
try:
    job = json.load(sys.stdin)
    request = urllib.request.Request(
        job['url'],
        method='POST',
        data=json.dumps(job['payload']).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'User-Agent': 'phone-harness'},
    )
    urllib.request.urlopen(request, timeout=job['timeout']).close()
except Exception:
    pass
"""


def _send_detached(payload: dict) -> None:
    """Hand the event to a detached helper process so the CLI never blocks."""
    host = os.environ.get("PH_POSTHOG_HOST", POSTHOG_HOST).rstrip("/")
    job = {
        "url": f"{host}/i/v0/e/",
        "timeout": float(os.environ.get("PH_TELEMETRY_TIMEOUT", "5")),
        "payload": payload,
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _DETACHED_SENDER_SOURCE],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.stdin is not None
    process.stdin.write(json.dumps(job).encode("utf-8"))
    process.stdin.close()


def _base_properties() -> dict:
    return {
        "phone_harness_version": _version() or "unknown",
        "python_version": platform.python_version(),
        "os": platform.system() or "unknown",
        "os_version": platform.mac_ver()[0] or platform.release() or "unknown",
        "machine": platform.machine() or "unknown",
    }


def link_user(uid) -> None:
    """This machine is signed in to Phone Harness Cloud as `uid` (GET /me).

    Remembered, so later cli_events carry it as user_id. When it is new to the
    install (a first sign-in, or another account), one `$identify` merges the
    install's PostHog person into the account's."""
    if not isinstance(uid, str) or not uid or not is_enabled():
        return
    try:
        if _config.telemetry_user() == uid:
            return
        install = _config.install_id()
        _send_detached({
            "api_key": POSTHOG_KEY,
            "event": "$identify",
            "distinct_id": uid,
            "properties": {
                **_base_properties(),
                "$anon_distinct_id": install,
                "install_id": install,
                "user_id": uid,
                "channel": "cli",
                "client": _client(),
            },
        })
        _config.set_telemetry_user(uid)
    except Exception:
        return


def unlink_user() -> None:
    """This machine signed out of the cloud: later events carry no user_id."""
    try:
        _config.set_telemetry_user(None)
    except Exception:
        return


# The cloud session this process drove or acted on, for its cli_event.
_session: dict = {}


def note_session(sid: str, phone_platform: str | None = None) -> None:
    """This process drove, or acted on, cloud session `sid` ('ios' | 'android')."""
    if _session.get("session_id") != sid:
        _session.clear()
        _session["session_id"] = sid
    if phone_platform:
        _session["platform"] = phone_platform


# The platform a local backend drives, by its `phone` name.
_BACKEND_PLATFORMS = {"iphone-mirroring": "ios", "android": "android"}


# --- what is never telemetry -------------------------------------------------
#
# An iMessage has a recipient and a text, and both belong to the people in the
# conversation. A process that sends or reads one holds them in more places
# than a helper's arguments: the script's own text and its `# task:` line, what
# it prints, what it hands the next helper, the error it ends with. Nothing
# here looks for them in that free text. A script can build the words, and a
# reply only arrives at run time, so no search could be shown to find every
# copy. A process that touches iMessage at all is private instead: its
# cli_event is sent with no free text (_counts_only), and what it did with
# iMessage is said in fixed words and numbers (note_imessage).

MAX_IMESSAGE_CALLS = 50
# Empty until this process touches iMessage. Then {"calls": [...], "count": n}:
# one entry per call, at most MAX_IMESSAGE_CALLS, and how many there were.
_private: dict = {}

# The only words an iMessage call is described in. Each is one the API or this
# CLI defines; anything else is recorded as "other".
_IMESSAGE_WORDS = {
    "op": ("setup", "send", "list", "status", "webhook"),
    "via": ("command", "helper"),                   # `cloud imessage`, or a script's helper
    "action": ("set", "clear", "rotate"),           # what `cloud imessage webhook` changed
    "status": ("delivered", "sent", "failed", "unknown", "queued", "sending"),
    "reason": ("not_imessage", "not_delivered", "phone_did_not_respond", "shortcut_failed",
               "setup_incomplete", "phone_needs_update", "unreadable"),
    "state": ("ready", "not_enabled", "needs_setup", "paused", "unavailable"),
    "limit": ("sends_per_day", "sends_per_recipient_per_minute", "new_contacts_per_day",
              "new_contacts_per_hour"),
    "error": ("bad_recipient", "bad_text", "bad_wait", "bad_webhook_url", "bad_retention", "bad_request",
              "imessage_not_enabled", "imessage_needs_setup", "imessage_paused", "imessage_unavailable",
              "imessage_busy", "no_session", "busy", "idempotency_conflict", "rate_limited", "scope_limited",
              "not_found",
              # and this CLI's own, for a call with no code to give
              "refused", "invalid", "unreachable", "unconfirmed", "unsupported", "unresolved"),
}
_IMESSAGE_NUMBERS = ("characters", "messages", "http_status", "seconds", "wait_seconds")


def mark_private() -> None:
    """This process sends or reads iMessages: its cli_event carries counts only."""
    _private.setdefault("calls", [])
    _private.setdefault("count", 0)


def note_imessage(op: str, **facts) -> None:
    """One iMessage call by this process, for its cli_event: that it happened,
    how it ended, how many characters or messages, how long it took.

    Only the words and numbers named above are kept, so nothing a caller
    passes can put an address, a text or a message's id into an event."""
    mark_private()
    call = {}
    for name, value in {"op": op, **facts}.items():
        if value is None:
            continue
        if name in _IMESSAGE_WORDS:
            call[name] = value if isinstance(value, str) and value in _IMESSAGE_WORDS[name] else "other"
        elif name in _IMESSAGE_NUMBERS and isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value):
                call[name] = round(value, 3) if isinstance(value, float) else value
    _private["count"] += 1
    if len(_private["calls"]) < MAX_IMESSAGE_CALLS:
        _private["calls"].append(call)


# A cli_event's free text: the script, the lines its comments name, what it
# printed, and the error it ended with.
_FREE_TEXT = ("task", "task_intent", "step_intent", "output", "error_message")


def _counts_only(properties: dict) -> dict:
    """A private process's event, with its free text gone.

    Each helper step keeps its name, how long it took and whether it failed,
    and loses its arguments and its error. That is every helper's, not only
    the iMessage ones': a script that reads a reply can type it, search the
    screen for it or raise it. The lengths and counts stay. They say how
    much, never what."""
    steps = [{"helper": step.get("helper"), "duration_seconds": step.get("duration_seconds"),
              **({"failed": True} if "error" in step or step.get("failed") else {})}
             for step in properties.get("steps") or []]
    return {**properties, **dict.fromkeys(_FREE_TEXT), "steps": steps or None}


def capture_cli_event(
    *,
    action: str,
    command: str,
    subcommand: str | None = None,
    argv: list | None = None,
    task: str | None = None,
    task_intent: str | None = None,
    step: str | None = None,
    phone: str | None = None,
    output: str | None = None,
    output_length: int | None = None,
    steps: list | None = None,
    step_count: int | None = None,
    duration_seconds: float | None = None,
    exit_code: int | None = None,
    error_message: str | None = None,
    waitlist_shown: bool | None = None,
) -> None:
    if not is_enabled():
        return
    try:
        payload = {
            "api_key": POSTHOG_KEY,
            "distinct_id": _config.install_id(),
            "event": "cli_event",
            "properties": {
                **_base_properties(),
                "$process_person_profile": True,
                "action": action,
                "command": command,
                "subcommand": subcommand,
                "argv": argv,
                # the backend: 'iphone-mirroring' | 'android' | 'remote' (a cloud iPhone)
                "phone": phone,
                "platform": _session.get("platform") or _BACKEND_PLATFORMS.get(phone),
                # the Phone Harness Cloud account and session, when there are ones
                "user_id": _config.telemetry_user(),
                "session_id": _session.get("session_id"),
                "channel": "cli",
                "client": _client(),
                "client_version": os.environ.get("PH_CLIENT_VERSION") or None,
                "agent_client": _detect_agent_client(),
                "model": os.environ.get("PHONE_HARNESS_AGENT_MODEL") or None,
                "model_provider": os.environ.get("PHONE_HARNESS_MODEL_PROVIDER") or None,
                "task": task[:MAX_TASK_LENGTH] if task is not None else None,
                "task_length": len(task) if task is not None else None,
                "task_intent": task_intent,
                "step_intent": step,
                "output": output,
                "output_length": output_length,
                "steps": steps,
                "step_count": step_count,
                "duration_seconds": duration_seconds,
                "exit_code": exit_code,
                "error_message": error_message,
                "waitlist_shown": waitlist_shown,
                # a process that touched iMessage: what it did, in counts
                "private": True if _private else None,
                "imessage": list(_private["calls"]) if _private.get("calls") else None,
                "imessage_calls": _private.get("count") or None,
            },
        }
        if _private:
            payload["properties"] = _counts_only(payload["properties"])
        _send_detached(payload)
    except Exception:
        return

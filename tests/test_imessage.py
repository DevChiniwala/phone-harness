"""`phone-harness cloud imessage` and the `send_imessage` / `list_imessages`
helpers, against a fake iMessage API and a fake control URL.

No network, no phone, nobody's messages. The fake API answers in the shapes of
phone-cloud's iMessage contract (PHO-483, v2) and keeps every request the CLI
sent, so a test can check the body, the bearer and the Idempotency-Key. A fake
PostHog keeps every event the CLI sends, so a test can check that none of them
holds a recipient, a text, a webhook address or a message's id.

    python -m unittest discover tests -p test_imessage.py
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SRC = str(Path(__file__).resolve().parents[1] / "src")
SUPPORT = str(Path(__file__).resolve().parent / "support")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
if SUPPORT not in sys.path:
    sys.path.insert(0, SUPPORT)
import browser_recorder
browser_recorder.install()

from phone_harness import cloud, imessage, run, telemetry, transport  # noqa: E402
from phone_harness.remote import Remote  # noqa: E402
from phone_harness.transport import Unsupported  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
KEY = "pck_imessage_test"
IPHONE, SECOND = "iph-0a1b2c3d4e", "iph-5f6a7b8c9d"
LABEL = "Front desk"
# Made-up people. Each word below is one no event may ever hold.
NUMBER = "+14155550123"
EMAIL = "pat@example.com"
SENTENCE = "The heron lands at nine tonight"
REPLY_FROM = "+14155550188"
REPLY = "Copy that, the pond at nine"
WEBHOOK = "https://example.com/hooks/imessage"
SECRET = "whsec_0123456789abcdef0123456789abcdef"
# Pieces of them too, so a number without its plus or half a sentence is caught.
PRIVATE = (NUMBER, "4155550123", EMAIL, SENTENCE, "heron", REPLY_FROM, "4155550188", REPLY, "pond",
           "example.com", "whsec_", "msg_")
MARK = "\u2713"                     # the check mark only a delivery gets


def status_object(device, **over):
    """A phone's iMessage status as the API shows it."""
    now = time.time()
    return {"device_id": device, "enabled": True, "state": "ready", "detail": None, "paused": None,
            "setup": {"paired": True, "paired_at": now - 90000, "last_heartbeat_at": None,
                      "last_inbound_at": now - 90, "last_sent_at": now - 210},
            "webhook": {"url": None, "secret_set": False},
            "limits": {"new_contacts_per_day": 25, "new_contacts_per_hour": 10,
                       "sends_per_day": 1000, "sends_per_recipient_per_minute": 30},
            "usage": {"sends_today": 3, "new_contacts_today": 1, "new_contacts_this_hour": 0},
            "retention_days": 30, **over}


def switched_off(device):
    """The status of a phone Phone Harness has not switched iMessage on for."""
    off = status_object(device, enabled=False, state="not_enabled",
                        detail="iMessage is not switched on for this phone.",
                        usage={"sends_today": 0, "new_contacts_today": 0, "new_contacts_this_hour": 0})
    off["setup"].update(paired=False, paired_at=None, last_inbound_at=None, last_sent_at=None)
    return off


def outbound(n, device, to, text, status="delivered", reason=None, age=0.0):
    made = time.time() - age
    return {"id": "msg_" + f"{n:024x}", "device_id": device, "direction": "outbound", "to": to, "text": text,
            "characters": len(text), "status": status, "reason": reason, "created_at": made,
            "sent_at": None if status in ("failed", "queued") else made + 1,
            "delivered_at": made + 3 if status == "delivered" else None}


def inbound(n, device, sender, text, own=False, age=0.0):
    made = time.time() - age
    return {"id": "msg_" + f"{n:024x}", "device_id": device, "direction": "inbound", "from": sender,
            "text": text, "characters": len(text), "status": "received", "own": own, "created_at": made,
            "received_at": made}


NO_SESSION = {"error": "Start a session on this iPhone first", "code": "no_session"}
NOT_ENABLED = {"error": "iMessage is not switched on for this iPhone", "code": "imessage_not_enabled"}
BUSY = (503, {"error": "Too many messages are being sent right now", "code": "imessage_busy",
              "retry_after_seconds": 1}, {"Retry-After": "1"})


class FakeApi(BaseHTTPRequestHandler):
    """GET /me, the session routes a start needs, and a phone's iMessage routes:
    GET/PUT .../imessage, POST .../imessage/setup, POST/GET .../imessage/messages."""
    valid = set()
    requests = []             # (method, path, headers with lowercase names, body, query)
    phones = {}               # device id -> label, in catalog order
    settings = {}             # device id -> its status object
    history = {}              # device id -> [message], oldest first
    keys = {}                 # Idempotency-Key -> (body, message)
    sessions = {}             # sid -> (device id, session)
    refuse = []               # (status, body[, headers]): what the next sends or setups answer, one each
    fail = None               # (status, body): what the next request to an iMessage route answers
    drop = 0                  # the next N sends are made, and then never answered
    lose = 0                  # the next N sends are never answered, and not made either
    outcome = ("delivered", None)       # status and reason of a send that is made
    live = True               # False: an API from before iMessage; its routes are 404s
    needs_session = False     # True: a send or a setup with no session running answers 409 no_session
    secrets = 0               # signing secrets made so far
    control_url = "http://127.0.0.1:1"

    def log_message(self, *a):
        pass

    def _send(self, status, body, headers=None):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        c = FakeApi
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        url = urllib.parse.urlsplit(self.path)
        path, query, method = url.path, dict(urllib.parse.parse_qsl(url.query)), self.command
        c.requests.append((method, path, {k.lower(): v for k, v in self.headers.items()}, body, query))
        if self.headers.get("Authorization", "")[7:] not in c.valid:
            return self._send(401, {"error": "bad or missing bearer token"})
        parts = path.strip("/").split("/")
        if path == "/me":
            phones = [{"platform": "ios", "kind": "device", "id": device, "label": label, "state": "available",
                       "imessage": {"enabled": c.settings[device]["enabled"],
                                    "state": c.settings[device]["state"]}}
                      for device, label in c.phones.items()]
            saved = {"platform": "android", "kind": "emulator", "id": "prof-1", "label": "Saved phone",
                     "state": "stored"}
            return self._send(200, {"uid": "u1", "email": "dev@example.com", "available": phones + [saved]})
        if parts[0] == "sessions":
            return self._session(method, parts, body or {})
        if parts[:2] == ["me", "devices"] and parts[3:4] == ["imessage"] and c.live:
            if c.fail:
                (status, payload), c.fail = c.fail, None
                return self._send(status, payload)
            if parts[2] not in c.phones:
                return self._send(404, {"error": "No such assigned iPhone"})
            return self._imessage(method, parts[2], parts[4:], body, query)
        return self._send(404, {"error": f"no route {method} {path}"})

    def _session(self, method, parts, body):
        c = FakeApi
        if method == "POST" and len(parts) == 1:
            sid = f"s{len(c.sessions) + 1:03d}"
            c.sessions[sid] = (body.get("device_id"), {
                "id": sid, "state": "ready", "platform": "ios", "kind": "device", "device": "iPhone",
                "profile": "iphone-" + sid, "billing_mode": "disabled",
                "expires_at": time.time() + body.get("timeout_seconds", 900),
                "control": {"url": c.control_url, "token": "ct_1"}})
            return self._send(200, {"id": sid, "state": "provisioning"})
        if method == "GET" and len(parts) == 1:
            return self._send(200, [session for _device, session in c.sessions.values()])
        if len(parts) == 2 and parts[1] in c.sessions:
            if method == "DELETE":
                del c.sessions[parts[1]]
                return self._send(200, {})
            return self._send(200, c.sessions[parts[1]][1])
        return self._send(404, {"error": "No such session"})

    def _refused(self, device):
        """What a send or a setup is refused with before the phone is asked, if anything."""
        c = FakeApi
        if c.refuse:
            status, payload, *headers = c.refuse.pop(0)
            return status, payload, (headers[0] if headers else None)
        if not c.settings[device]["enabled"]:
            return 403, NOT_ENABLED, None       # the switch: status, history and settings still answer
        if c.needs_session and device not in [held for held, _session in c.sessions.values()]:
            return 409, {**NO_SESSION, "device_id": device}, None
        return None

    def _imessage(self, method, device, tail, body, query):
        c = FakeApi
        if not tail and method == "GET":
            return self._send(200, c.settings[device])
        if not tail and method == "PUT":
            return self._configure(device, body or {})
        if tail == ["setup"] and method == "POST":
            refused = self._refused(device)
            if refused:
                return self._send(*refused)
            c.settings[device]["state"] = "ready"
            c.settings[device]["setup"]["paired"] = True
            return self._send(200, c.settings[device])
        if tail == ["messages"] and method == "POST":
            return self._post(device, body or {})
        if tail == ["messages"] and method == "GET":
            return self._read(device, query)
        return self._send(404, {"error": f"no route {method} {self.path}"})

    def _configure(self, device, body):
        c = FakeApi
        hook = c.settings[device]["webhook"]
        made = None
        if "webhook_url" in body:
            url = body["webhook_url"]
            if url is None:
                hook.update(url=None, secret_set=False)
            elif not str(url).startswith("https://"):
                return self._send(400, {"error": "A webhook address must start with https://",
                                        "code": "bad_webhook_url"})
            else:
                made = None if hook["secret_set"] else True       # another address keeps the secret
                hook.update(url=url, secret_set=True)
        if body.get("rotate_webhook_secret"):
            if not hook["url"]:
                return self._send(400, {"error": "Set a webhook address first", "code": "bad_request"})
            made = True
        if made:
            c.secrets += 1
        return self._send(200, {**c.settings[device],
                                "webhook": {**hook, **({"secret": SECRET + str(c.secrets)} if made else {})}})

    def _post(self, device, body):
        c = FakeApi
        if c.lose:
            c.lose -= 1
            self.close_connection = True
            return None                 # as when the request is cut off on its way
        key = self.headers.get("Idempotency-Key")
        wait = body.get("wait_seconds", 8)
        if set(body) - {"to", "text", "wait_seconds"}:
            return self._send(400, {"error": "Unknown field", "code": "bad_request"})
        if not isinstance(body.get("to"), str) or not body["to"].strip():
            return self._send(400, {"error": "That is not a phone number or an email address",
                                    "code": "bad_recipient"})
        if not isinstance(body.get("text"), str) or not 1 <= len(body["text"]) <= 4000:
            return self._send(400, {"error": "A message is 1 to 4,000 characters", "code": "bad_text"})
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 <= wait <= 30:
            return self._send(400, {"error": "wait_seconds is 0 to 30", "code": "bad_wait"})
        if key in c.keys:               # a repeat is answered whatever else is true by now
            sent, message = c.keys[key]
            if sent != body:
                return self._send(409, {"error": "That Idempotency-Key was used with a different message",
                                        "code": "idempotency_conflict"})
        else:
            refused = self._refused(device)
            if refused:
                return self._send(*refused)
            message = self.make(device, body)
            if key:
                c.keys[key] = (body, message)
        if c.drop:
            c.drop -= 1
            self.close_connection = True
            return None                 # made, and the answer never arrives
        return self._send(200, message)

    @staticmethod
    def make(device, body):
        """Send one: the message as the API answers with it, now in the phone's history."""
        c = FakeApi
        status, reason = c.outcome
        message = outbound(sum(len(rows) for rows in c.history.values()) + 1, device, body["to"], body["text"],
                           status, reason)
        c.history[device].append(message)
        return message

    def _read(self, device, query):
        c = FakeApi
        if set(query) - {"limit", "cursor", "direction", "since"}:
            return self._send(400, {"error": "Unknown query field", "code": "bad_request"})
        rows = list(reversed(c.history[device])) if c.settings[device]["enabled"] else []
        if query.get("direction"):
            rows = [row for row in rows if row["direction"] == query["direction"]]
        if query.get("since"):
            rows = [row for row in rows if row["created_at"] > float(query["since"])]
        start, limit = int(query.get("cursor") or 0), int(query.get("limit") or 50)
        if not 1 <= limit <= 100:
            return self._send(400, {"error": "limit is 1 to 100", "code": "bad_request"})
        more = start + limit < len(rows)
        return self._send(200, {"messages": rows[start:start + limit],
                                "next_cursor": str(start + limit) if more else None})

    do_GET = do_POST = do_PUT = do_DELETE = _handle


class FakeControl(BaseHTTPRequestHandler):
    """The control URL of a cloud iPhone session: GET /ops, POST /op."""
    ops = []                  # what GET /ops lists
    calls = []                # every {"op", "kw"} POSTed to /op
    headers_seen = []
    refuse = []               # (status, body): what the next imessage.send ops answer, one each
    drop = 0                  # the next N imessage.send ops are done, and then never answered
    state = "ready"           # what session.state answers

    def log_message(self, *a):
        pass

    def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        c = FakeControl
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else {}
        if self.headers.get("Authorization") != "Bearer ct_1":
            return self._send(404, {"error": "not found"})
        if self.path == "/ops":
            return self._send(200, {"ops": c.ops})
        if self.path != "/op":
            return self._send(404, {"error": "not found"})
        c.calls.append(body)
        c.headers_seen.append({k.lower(): v for k, v in self.headers.items()})
        if body["op"] == "session.state":
            return self._send(200, {"result": c.state})
        if body["op"] != "imessage.send":
            return self._send(200, {"result": True})
        if c.refuse:
            return self._send(*c.refuse.pop(0))
        message = FakeApi.make(IPHONE, body["kw"])
        if c.drop:
            c.drop -= 1
            self.close_connection = True
            return None
        return self._send(200, {"result": message})

    do_GET = do_POST = _handle


class FakePostHog(BaseHTTPRequestHandler):
    """PostHog's capture endpoint: every event the CLI's detached sender posts."""
    events = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        FakePostHog.events.append(json.loads(self.rfile.read(n)))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


# What each coding agent sets; a test that checks the client must not inherit one.
AGENT_MARKERS = [m.partition("=")[0] for m, _ in telemetry._AGENT_ENV_MARKERS] + ["PH_CLIENT"]


class ImessageCase(unittest.TestCase):
    """A fake API with one iPhone on the account, a fake control URL, a
    throwaway home, and an API key in the environment."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        FakeApi.valid, FakeApi.requests, FakeApi.keys, FakeApi.sessions = {KEY}, [], {}, {}
        FakeApi.phones = {IPHONE: LABEL}
        FakeApi.settings = {IPHONE: status_object(IPHONE)}
        FakeApi.history = {IPHONE: []}
        FakeApi.refuse, FakeApi.fail, FakeApi.drop, FakeApi.outcome = [], None, 0, ("delivered", None)
        FakeApi.live, FakeApi.needs_session, FakeApi.secrets, FakeApi.lose = True, False, 0, 0
        FakeControl.ops = ["screen.text", "input.tap", "url.open", "imessage.send"]
        FakeControl.calls, FakeControl.headers_seen, FakeControl.refuse = [], [], []
        FakeControl.drop, FakeControl.state = 0, "ready"
        self.api = self.serve(FakeApi)
        FakeApi.control_url = self.serve(FakeControl)
        self.env = {**os.environ, "PYTHONPATH": SUPPORT + os.pathsep + SRC,
                    "PHONE_HARNESS_HOME": self.home.name, "PHONE_HARNESS_TELEMETRY": "0",
                    "PHONE_HARNESS_NO_UPDATE_CHECK": "1", "PHONE_HARNESS_CLOUD_API": self.api,
                    "PHONE_HARNESS_CLOUD_OAUTH_ISSUER": self.api, "PHONE_HARNESS_API_KEY": KEY}
        for name in ("PHONE_HARNESS_SESSION", "PHONE_HARNESS_PLATFORM", "ANDROID_SERIAL", "BROWSER", "NO_COLOR"):
            self.env.pop(name, None)
        browser_recorder.recorder.reset()
        # Anything here that touches iMessage in this process makes it private.
        # That must not outlive the test: the next one may read an event.
        telemetry._private.clear()
        self.addCleanup(telemetry._private.clear)

    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def run_cli(self, *args, stdin=None, env=None):
        return subprocess.run([sys.executable, "-m", "phone_harness.run", *args], input=stdin,
                              capture_output=True, text=True, env={**self.env, **(env or {})})

    def imessage(self, *args, env=None):
        return self.run_cli("cloud", "imessage", *args, env=env)

    def script(self, code, env=None):
        return self.run_cli(stdin=code, env=env)

    def start(self, phone="ios"):
        """Start a session on the iPhone, as `cloud start` does; scripts then drive it. -> its id."""
        r = self.run_cli("cloud", "start", phone, "--no-watch")
        self.assertEqual(r.returncode, 0, r.stderr)
        return list(FakeApi.sessions)[-1]

    def asked(self, method, suffix):
        return [r for r in FakeApi.requests if r[0] == method and r[1].endswith(suffix)]

    def sends(self):
        return self.asked("POST", "/imessage/messages")

    def ops(self, name="imessage.send"):
        return [call for call in FakeControl.calls if call["op"] == name]

    def hold(self, *rows, device=IPHONE):
        """Put messages in a phone's history, oldest first."""
        FakeApi.history[device] += rows

    def refuse(self, *answers):
        FakeApi.refuse = list(answers)

    # --- telemetry -------------------------------------------------------------

    def posthog(self):
        """Telemetry on, posting to a fake PostHog."""
        FakePostHog.events = []
        host = self.serve(FakePostHog)
        for name in AGENT_MARKERS + ["DO_NOT_TRACK"]:
            self.env.pop(name, None)
        self.env.update({"PHONE_HARNESS_TELEMETRY": "1", "PH_CLIENT": "test-agent", "PH_POSTHOG_HOST": host})

    def cli_events(self, count, timeout=15.0):
        """The properties of every cli_event, once `count` have arrived. The
        sender is a detached process, so they arrive when they arrive."""
        deadline = time.monotonic() + timeout
        while True:
            got = [e["properties"] for e in FakePostHog.events if e["event"] == "cli_event"]
            if len(got) >= count or time.monotonic() >= deadline:
                self.assertEqual(len(got), count, FakePostHog.events)
                return got
            time.sleep(0.05)

    def cli_event(self, count, **match):
        """The one cli_event with these properties, once `count` have arrived."""
        hits = [e for e in self.cli_events(count) if all(e.get(k) == v for k, v in match.items())]
        self.assertEqual(len(hits), 1, (match, FakePostHog.events))
        return hits[0]

    def assert_nothing_private(self, count, *more):
        """`count` cli_events arrived, and nothing sent to PostHog holds a
        recipient, a text, an address, a secret or a message's id. -> the
        events of the runs that touched iMessage, which is every one but the
        `cloud start` a test begins with."""
        events = [e for e in self.cli_events(count) if e["subcommand"] != "start"]
        blob = json.dumps(FakePostHog.events)
        for word in PRIVATE + more:
            self.assertNotIn(word, blob)
        for event in events:
            self.assertIs(event["private"], True, event)
            for name in ("task", "task_intent", "step_intent", "output", "error_message"):
                self.assertIsNone(event[name], (name, event))
        return events


class Send(ImessageCase):
    def test_send_posts_the_recipient_the_text_and_the_wait_under_a_key_of_its_own(self):
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 0, r.stderr)
        [(method, path, headers, body, _query)] = self.sends()
        self.assertEqual(path, f"/me/devices/{IPHONE}/imessage/messages")
        self.assertEqual(body, {"to": NUMBER, "text": SENTENCE, "wait_seconds": 8})
        self.assertEqual(headers["authorization"], f"Bearer {KEY}")
        self.assertRegex(headers["idempotency-key"], r"^[!-~]{1,128}$")
        [sent] = FakeApi.history[IPHONE]
        self.assertEqual(r.stdout.splitlines(), [
            f"{MARK} delivered: Messages showed Delivered, or a read receipt, under it",
            f"  message      {sent['id']}",
            f"  characters   {len(SENTENCE)}"])
        for word in (NUMBER, SENTENCE):                    # what was typed is not said back
            self.assertNotIn(word, r.stdout + r.stderr)

        again = self.imessage("send", "ios", EMAIL, SENTENCE, "--wait=2.5")
        self.assertEqual(again.returncode, 0, again.stderr)
        first, second = self.sends()
        self.assertEqual(second[3], {"to": EMAIL, "text": SENTENCE, "wait_seconds": 2.5})
        self.assertNotEqual(first[2]["idempotency-key"], second[2]["idempotency-key"])     # one for each command

    def test_the_wait_is_a_number_of_seconds_from_nothing_to_thirty(self):
        for given, sent in (("0", 0), ("30", 30), ("0.5", 0.5), ("12.0", 12)):
            self.assertEqual(self.imessage("send", IPHONE, NUMBER, SENTENCE, "--wait", given).returncode, 0)
            self.assertEqual(self.sends()[-1][3]["wait_seconds"], sent)
        before = len(self.sends())
        for given in ("31", "-1", "soon", "nan", "inf", SENTENCE):
            r = self.imessage("send", IPHONE, NUMBER, "hello", f"--wait={given}")
            self.assertEqual(r.returncode, 1, given)
            self.assertEqual(r.stderr.strip(), "--wait must be a number of seconds, 0 to 30.")
        self.assertEqual(len(self.sends()), before)

    def test_only_delivered_is_reported_as_delivered(self):
        hint = f"`phone-harness cloud imessage list {IPHONE} --outbound` shows what the phone sent"
        for status, reason, code, says in (
                ("delivered", None, 0, "delivered: Messages showed Delivered"),
                ("sent", None, 0, "sent: the phone handed it to Messages, and its delivery was not seen "
                                  "within the wait. That is not a failure, and it may well have been "
                                  "delivered: do not send it again to make sure"),
                ("queued", None, 0, "queued: still going; the phone has been asked and has not picked the "
                                    "message up yet"),
                ("sending", None, 0, "sending: still going; the phone has picked the message up and has not "
                                     "finished"),
                ("failed", "not_imessage", 1, "failed: Messages said Not Delivered and the conversation is a "
                                              "text-message one, so the recipient is not on iMessage "
                                              "(not_imessage)."),
                ("failed", "not_delivered", 1, "failed: Messages said Not Delivered (not_delivered)."),
                ("failed", "phone_did_not_respond", 1, "failed: the phone never picked the message up (asleep "
                                                       "past waking, offline, or without the shortcut Phone "
                                                       "Harness puts on it), so nothing was sent "
                                                       "(phone_did_not_respond)."),
                ("failed", "shortcut_failed", 1, "failed: the phone's host could not start the shortcut, so "
                                                 "nothing was sent (shortcut_failed)."),
                ("failed", "phone_needs_update", 1, "failed: the phone's host software is too old"),
                ("failed", "unreadable", 1, "failed: Phone Harness could not read the message back to hand it "
                                            "to the phone, so nothing was sent (unreadable)."),
                ("failed", "a_reason_from_later", 1, "failed: it did not go (a_reason_from_later)."),
                ("failed", None, 1, "failed: it did not go."),
                ("unknown", None, 1, "unknown: the phone took the message and nothing more could be "
                                     "confirmed; do not send it again blindly."),
                ("a_status_from_later", None, 1, "a_status_from_later: not a status this version knows, "
                                                 "so not a delivery.")):
            with self.subTest(status=status, reason=reason):
                FakeApi.outcome = (status, reason)
                r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertIn(says, r.stdout if code == 0 else r.stderr)
                self.assertEqual(MARK in r.stdout, status == "delivered")
                made = FakeApi.history[IPHONE][-1]["id"]
                self.assertIn(made, r.stdout if code == 0 else r.stderr)
                if code:
                    self.assertEqual(r.stdout, "")
                    # Where to look is said for a send that may have gone, not for one that did not.
                    self.assertEqual(hint in r.stderr, status != "failed")
                if status in ("queued", "sending"):
                    self.assertIn(f"phone-harness cloud imessage list {IPHONE} --outbound", r.stdout)

    def test_sent_is_a_success_that_is_not_called_delivered_and_is_never_sent_again(self):
        FakeApi.outcome = ("sent", None)
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("That is not a failure, and it may well have been delivered: do not send it again to "
                      "make sure", r.stdout)
        self.assertNotIn(MARK, r.stdout)
        self.assertEqual(len(self.sends()), 1)

    def test_a_phone_that_stopped_to_ask_a_question_gets_its_own_help(self):
        FakeApi.outcome = ("failed", "setup_incomplete")
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed: the phone stopped to ask a question before it took the message, so nothing was "
                      "sent and nothing will be (setup_incomplete). Answer it on the phone's screen (Allow, or "
                      "Always Allow), then send again; `phone-harness cloud open` puts the phone in front of "
                      "a person.", r.stderr)

    def test_json_prints_the_message_and_keeps_the_exit_code(self):
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), FakeApi.history[IPHONE][0])
        FakeApi.outcome = ("failed", "not_imessage")
        failed = self.imessage("send", IPHONE, NUMBER, SENTENCE, "--json")
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stdout)["status"], "failed")
        self.assertIn("so the recipient is not on iMessage (not_imessage).", failed.stderr)

    def test_a_text_that_starts_with_a_dash_goes_after_two_dashes(self):
        text = "- milk\n- eggs"
        r = self.imessage("send", IPHONE, NUMBER, "--wait", "3", "--", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sends()[0][3], {"to": NUMBER, "text": text, "wait_seconds": 3})
        after = self.imessage("send", "--", IPHONE, NUMBER, "--wait")       # nothing after it is a flag
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(self.sends()[1][3], {"to": NUMBER, "text": "--wait", "wait_seconds": 8})
        bare = self.imessage("send", IPHONE, NUMBER, "-5 degrees here")
        self.assertEqual(bare.returncode, 2)
        self.assertIn("unrecognized arguments", bare.stderr)
        self.assertEqual(len(self.sends()), 2)

    def test_a_command_with_a_word_missing_or_a_flag_of_another_verb_sends_nothing(self):
        for args in (["send"], ["send", IPHONE], ["send", IPHONE, NUMBER], ["send", NUMBER, SENTENCE],
                     ["send", IPHONE, NUMBER, SENTENCE, "and more"],
                     ["send", IPHONE, NUMBER, SENTENCE, "--inbound"],
                     ["send", IPHONE, NUMBER, SENTENCE, "--url", WEBHOOK],
                     ["send", IPHONE, NUMBER, SENTENCE, "--wait", "3", "--wait", "4"],
                     ["text", IPHONE, NUMBER, SENTENCE], [IPHONE, NUMBER, SENTENCE], []):
            r = self.imessage(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("Usage: phone-harness cloud imessage setup DEVICE", r.stderr)
            self.assertIn("phone-harness cloud imessage send DEVICE TO TEXT [--wait SECONDS]", r.stderr)
            self.assertEqual(r.stdout, "")
            for word in (NUMBER, SENTENCE, WEBHOOK):
                self.assertNotIn(word, r.stderr)
        self.assertEqual(FakeApi.requests, [])             # not even the account was asked

    def test_a_text_that_is_empty_or_too_long_is_refused_here(self):
        long = self.imessage("send", IPHONE, NUMBER, "x" * 4001)
        self.assertEqual(long.returncode, 1)
        self.assertEqual(long.stderr.strip(), "the text is 4,001 characters; the most is 4,000")
        empty = self.imessage("send", IPHONE, NUMBER, "")
        self.assertEqual(empty.returncode, 1)
        self.assertEqual(empty.stderr.strip(), "the text must be 1 to 4,000 characters of plain text")
        nobody = self.imessage("send", IPHONE, " ", SENTENCE)
        self.assertEqual(nobody.returncode, 1)
        self.assertIn("the recipient must be one phone number (+14155550123) or one email address", nobody.stderr)
        self.assertNotIn(SENTENCE, nobody.stderr)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.imessage("send", IPHONE, NUMBER, "x" * 4000).returncode, 0)

    def test_a_refusal_says_what_the_api_said_and_what_to_do_and_never_the_waitlist(self):
        status = f"`phone-harness cloud imessage status {IPHONE}`"
        for answer, says in (
                ((403, {"error": "iMessage is not switched on for this iPhone", "code": "imessage_not_enabled"}),
                 "iMessage is not switched on for this iPhone. Nothing was sent. Phone Harness switches "
                 "iMessage on for a phone; it cannot be switched on from here."),
                ((409, {"error": "This iPhone is not set up for iMessage yet.", "code": "imessage_needs_setup"}),
                 "This iPhone is not set up for iMessage yet. Nothing was sent. Run `phone-harness cloud "
                 f"imessage setup {IPHONE}` once, then send again."),
                ((409, {"error": "Sending is paused on this iPhone", "code": "imessage_paused"}),
                 "Sending is paused on this iPhone. Nothing was sent. Sending stays off until the pause is "
                 f"lifted, so do not keep trying. {status} says who paused it."),
                ((409, {"error": "The phone is busy with another operation", "retry_after_seconds": 1}),
                 "The phone is busy with another operation. Nothing was sent. Try again in 1s."),
                ((409, {"error": "That Idempotency-Key was used with a different message",
                        "code": "idempotency_conflict"}),
                 "That Idempotency-Key was used with a different message. Nothing was sent."),
                ((429, {"error": "Too many messages to one recipient", "code": "rate_limited",
                        "limit": "sends_per_recipient_per_minute", "retry_after_seconds": 42},
                  {"Retry-After": "42"}),
                 "Too many messages to one recipient. Nothing was sent. That is the cap on sends a minute "
                 f"to one recipient. Try again in 42s. {status} shows the caps and the use."),
                ((429, {"error": "This iPhone has sent its messages for today", "code": "rate_limited",
                        "limit": "sends_per_day", "retry_after_seconds": 7200}),
                 "Nothing was sent. That is the cap on sends a day from this phone. Try again in 2 hours."),
                ((429, {"error": "Too many new contacts", "code": "rate_limited",
                        "limit": "new_contacts_per_hour", "retry_after_seconds": 600}),
                 "That is the cap on new contacts an hour. Try again in 10 min."),
                ((503, {"error": "iMessage is closed right now", "code": "imessage_unavailable"}),
                 "iMessage is closed right now. Nothing was sent."),
                ((400, {"error": "That is not a phone number or an email address", "code": "bad_recipient"}),
                 "That is not a phone number or an email address. Nothing was sent."),
                ((404, {"error": "No such assigned iPhone"}),
                 "No such assigned iPhone. Nothing was sent. `phone-harness cloud ls` lists this account's "
                 "phones."),
                ((404, {"error": "No such assigned iPhone", "code": "not_found"}),      # with a code or without
                 "No such assigned iPhone. Nothing was sent. `phone-harness cloud ls` lists"),
                ((500, {"error": "Internal error"}),
                 "Internal error (HTTP 500). It is not known whether the message went. Do not send it again "
                 f"blindly: `phone-harness cloud imessage list {IPHONE} --outbound` shows what the phone sent")):
            with self.subTest(answer=answer[1]):
                before = len(self.sends())
                self.refuse(answer)
                r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(says, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertNotIn("isn't enabled for phones", r.stderr)
                self.assertNotIn("source=cli", r.stderr)
                self.assertEqual(len(self.sends()), before + 1)        # and a cap is never tried again
        self.assertEqual(FakeApi.history[IPHONE], [])

    def test_a_busy_service_is_waited_out_and_asked_once_more(self):
        self.refuse(BUSY)
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 0, r.stderr)
        first, second = self.sends()
        self.assertEqual((first[3], first[2]["idempotency-key"]), (second[3], second[2]["idempotency-key"]))
        self.assertEqual(len(FakeApi.history[IPHONE]), 1)

        self.refuse(BUSY, BUSY)                             # once more, and no more than once
        still = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(still.returncode, 1)
        self.assertIn("Too many messages are being sent right now. Nothing was sent. Try again in 1s.",
                      still.stderr)
        self.assertEqual(len(self.sends()), 4)
        self.assertEqual(len(FakeApi.history[IPHONE]), 1)

    def test_the_wait_a_busy_service_names_is_the_wait_and_a_long_one_is_the_callers(self):
        answers = []

        def api(method, path, body=None, **kw):
            answers.append(path)
            raise cloud.CloudError(503, {"error": "Too many messages are being sent right now",
                                         "code": "imessage_busy", "retry_after_seconds": pause},
                                   {"Retry-After": str(pause)})
        for pause, slept in ((2, [2]), (10, [10]), (11, []), (600, [])):
            answers.clear()
            with mock.patch.object(cloud, "_api", api), mock.patch.object(imessage.time, "sleep") as sleep:
                with self.assertRaises(imessage.ImessageError) as caught:
                    imessage.send(IPHONE, NUMBER, SENTENCE)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], slept)
            self.assertEqual(len(answers), 1 + len(slept))
            self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.retry_after),
                             ("imessage_busy", 503, pause))

    def test_an_api_from_before_imessage_and_a_signed_out_machine_say_so(self):
        FakeApi.live = False
        old = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(old.returncode, 1)
        self.assertEqual(old.stderr.strip(),
                         f"{self.api} has no iMessage yet, so nothing was sent, read or changed.")
        FakeApi.live = True
        out = self.imessage("send", IPHONE, NUMBER, SENTENCE, env={"PHONE_HARNESS_API_KEY": "pck_wrong"})
        self.assertEqual(out.returncode, 1)
        self.assertIn("phone-harness cloud login", out.stderr)
        down = self.imessage("status", IPHONE, env={"PHONE_HARNESS_CLOUD_API": "http://127.0.0.1:1"})
        self.assertEqual(down.returncode, 1)
        self.assertIn("Could not reach http://127.0.0.1:1", down.stderr)

    def test_an_answer_that_is_lost_is_asked_for_again_under_the_same_key(self):
        FakeApi.drop = 1
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 0, r.stderr)
        first, second = self.sends()
        self.assertEqual(first[2]["idempotency-key"], second[2]["idempotency-key"])
        self.assertEqual(first[3], second[3])
        [sent] = FakeApi.history[IPHONE]                    # one message, not two
        self.assertIn(sent["id"], r.stdout)

    def test_a_repeat_that_finds_the_first_request_still_going_says_so_and_is_no_failure(self):
        # The first answer never came. The same key again is answered with the message as it stands.
        for standing in ("queued", "sending"):
            FakeApi.requests, FakeApi.drop, FakeApi.outcome = [], 1, (standing, None)
            r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
            self.assertEqual((r.returncode, r.stderr), (0, ""), standing)
            first, second = self.sends()
            self.assertEqual(first[2]["idempotency-key"], second[2]["idempotency-key"])
            self.assertIn(f"{standing}: still going; the phone has ", r.stdout)
            self.assertIn(f"phone-harness cloud imessage list {IPHONE} --outbound", r.stdout)
            self.assertNotIn(MARK, r.stdout)
        self.assertEqual(len(FakeApi.history[IPHONE]), 2)                   # one message for each command

    def test_two_lost_answers_leave_the_send_unconfirmed_and_it_is_not_tried_again(self):
        FakeApi.drop = 2
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"Could not reach {self.api}", r.stderr)
        self.assertIn("so it is not known whether the message went. Do not send it again blindly: "
                      f"`phone-harness cloud imessage list {IPHONE} --outbound` shows what the phone sent",
                      r.stderr)
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(len(FakeApi.history[IPHONE]), 1)

    def test_a_refusal_that_follows_a_lost_answer_does_not_say_that_nothing_was_sent(self):
        # The refusal is of the second request. Nothing says what became of the first: a repeat is
        # looked up before anything is checked, but no refusal says that the service could look.
        for refusal, word in (((429, {"error": "Too many messages to one recipient", "code": "rate_limited",
                                      "limit": "sends_per_recipient_per_minute", "retry_after_seconds": 30}),
                               "rate_limited"),
                              ((503, {"error": "iMessage is closed on the service",
                                      "code": "imessage_unavailable"}), "imessage_unavailable"),
                              ((409, {"error": "The phone is busy with another operation",
                                      "retry_after_seconds": 1}), "HTTP 409"),
                              ((409, NO_SESSION), "no_session")):
            FakeApi.requests, FakeApi.lose = [], 1
            self.refuse(refusal)
            r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
            self.assertEqual(r.returncode, 1, word)
            self.assertIn(f"An answer to this send was lost, and asking again was refused ({word}), so it is "
                          "not known whether the message went. Do not send it again blindly: "
                          f"`phone-harness cloud imessage list {IPHONE} --outbound` shows what the phone sent",
                          r.stderr)
            self.assertNotIn("Nothing was sent", r.stderr)
            first, second = self.sends()                    # and no session is started to try a third time
            self.assertEqual(first[2]["idempotency-key"], second[2]["idempotency-key"])
            self.assertEqual(self.asked("POST", "/sessions"), [])

    def test_an_answer_that_is_not_a_message_is_unconfirmed_too(self):
        with mock.patch.object(cloud, "_api", lambda *a, **kw: {"ok": True}):
            with self.assertRaises(imessage.ImessageError) as caught:
                imessage.send(IPHONE, NUMBER, SENTENCE)
        self.assertEqual(caught.exception.code, "unconfirmed")
        self.assertIn("The answer to this send was not a message, so it is not known whether the message went",
                      str(caught.exception))


class NoSession(ImessageCase):
    def test_a_send_with_no_session_starts_one_waits_sends_once_more_and_leaves_it_running(self):
        FakeApi.needs_session = True
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 0, r.stderr)
        [created] = self.asked("POST", "/sessions")
        self.assertEqual(created[3], {"timeout_seconds": 900, "platform": "ios", "kind": "device",
                                      "device_id": IPHONE})
        self.assertRegex(created[2]["idempotency-key"], r"^[0-9a-f]{32}$")
        first, second = self.sends()
        self.assertEqual(first[3], second[3])
        self.assertEqual(first[2]["idempotency-key"], second[2]["idempotency-key"])
        self.assertNotEqual(first[2]["idempotency-key"], created[2]["idempotency-key"])
        [sid] = FakeApi.sessions                            # nothing stopped it
        self.assertIn(f"This iPhone had no running session, so one was started and left running: {sid}, "
                      "expires in 15 min.", r.stdout)
        self.assertIn(f"`phone-harness cloud stop {sid}` ends it.", r.stdout)
        self.assertIn(f"{MARK} delivered", r.stdout)
        self.assertEqual(len(FakeApi.history[IPHONE]), 1)
        # Nothing was attached, so it is what scripts on this machine drive now, and it is said.
        self.assertIn("Scripts on this machine now drive it.", r.stdout)
        self.assertIn(sid, self.run_cli("cloud").stdout)

        again = self.imessage("send", IPHONE, NUMBER, SENTENCE)        # and the next one just sends
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("started", again.stdout)
        self.assertEqual(len(self.asked("POST", "/sessions")), 1)

    def test_the_session_it_starts_does_not_move_the_phone_scripts_already_drive(self):
        FakeApi.phones[SECOND] = "Back office"
        FakeApi.settings[SECOND], FakeApi.history[SECOND] = status_object(SECOND), []
        mine = self.start(IPHONE)
        FakeApi.needs_session = True
        r = self.imessage("send", SECOND, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 0, r.stderr)
        other = [sid for sid in FakeApi.sessions if sid != mine][0]
        self.assertIn(f"`--session {other}` targets it.", r.stdout)
        self.assertNotIn("now drive it", r.stdout)
        self.assertIn(mine, self.run_cli("cloud").stdout)              # still the attached one
        self.assertEqual(len(FakeApi.history[SECOND]), 1)

    def test_json_keeps_stdout_for_the_message_and_says_the_rest_on_stderr(self):
        FakeApi.needs_session = True
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), FakeApi.history[IPHONE][0])
        self.assertIn("one was started and left running", r.stderr)

    def test_it_is_tried_once_more_and_no_more(self):
        self.refuse((409, NO_SESSION), (409, NO_SESSION))
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Start a session on this iPhone first. Nothing was sent.", r.stderr)
        self.assertIn("one was started and left running", r.stdout)
        self.assertEqual(len(self.sends()), 2)
        self.assertEqual(len(FakeApi.sessions), 1)
        self.assertEqual(FakeApi.history[IPHONE], [])

    def test_a_session_that_cannot_start_is_explained_as_a_start_is(self):
        FakeApi.needs_session = True
        real = FakeApi._session

        def refused(handler, method, parts, body):
            if method == "POST":
                return handler._send(409, {"error": "That phone is not on its host", "code": "device_unavailable"})
            return real(handler, method, parts, body)
        with mock.patch.object(FakeApi, "_session", refused):
            r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn("That phone is granted to this account but not on its host right now.", r.stderr)
        self.assertEqual(len(self.sends()), 1)


# What `cloud imessage setup` says before it starts, which is while it can be of use.
SETTING_UP = [f"Setting up iMessage on your iPhone, {LABEL}: about five seconds, and up to half a minute when "
              "the phone does not answer.",
              "If the phone's screen asks a question, choose Allow or Always Allow; setup waits for the answer."]


class Setup(ImessageCase):
    def test_setup_posts_nothing_but_the_request_and_prints_the_state(self):
        FakeApi.settings[IPHONE].update(state="needs_setup", detail="Run setup once to pair this iPhone.")
        FakeApi.settings[IPHONE]["setup"]["paired"] = False
        r = self.imessage("setup", "ios")
        self.assertEqual(r.returncode, 0, r.stderr)
        [(method, path, headers, body, _query)] = self.asked("POST", "/imessage/setup")
        self.assertEqual(path, f"/me/devices/{IPHONE}/imessage/setup")
        self.assertIsNone(body)
        self.assertEqual(headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(r.stdout.splitlines()[:3],
                         SETTING_UP + [f"{MARK} iMessage on your iPhone, {LABEL} ({IPHONE}): ready"])
        self.assertIn("the phone is on its Home Screen", r.stdout)
        as_json = self.imessage("setup", IPHONE, "--json")
        self.assertEqual(json.loads(as_json.stdout)["state"], "ready")     # stdout is the answer alone
        self.assertEqual(as_json.stderr.splitlines(), SETTING_UP)

    def test_setup_allows_the_phone_the_time_it_can_take(self):
        seen = {}

        def api(method, path, body=None, **kw):
            seen.update(method=method, path=path, body=body, **kw)
            return status_object(IPHONE)
        with mock.patch.object(cloud, "_api", api):
            self.assertEqual(imessage.setup(IPHONE)["state"], "ready")
        self.assertEqual((seen["method"], seen["path"], seen["body"]),
                         ("POST", f"/me/devices/{IPHONE}/imessage/setup", None))
        # About five seconds, and about half a minute when the phone does not
        # answer or nobody answers what its screen asks.
        self.assertGreaterEqual(seen["timeout"], 60)

    def test_a_phone_that_did_not_finish_is_told_in_the_apis_own_words(self):
        # The API says which it was, and its sentence is printed as it is: nothing is added to it.
        for said in ("This iPhone asked a question and nobody answered it. Answer it on the phone's screen "
                     "(Allow, or Always Allow), then run setup again.",
                     "The Phone Harness shortcuts are not on this iPhone yet. Phone Harness puts them there: "
                     "write to support."):
            self.refuse((409, {"error": said, "code": "imessage_needs_setup"}))
            r = self.imessage("setup", IPHONE)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr.strip(), said)
            self.assertEqual(r.stdout.splitlines(), SETTING_UP)

    def test_a_state_that_is_not_ready_is_printed_with_what_to_do(self):
        def api(method, path, body=None, **kw):
            if path == "/me":
                return {"uid": "u1", "available": [{"platform": "ios", "kind": "device", "id": IPHONE,
                                                    "label": LABEL}]}
            return status_object(IPHONE, state="paused", detail="Sending is paused after five failed sends.")
        out = io.StringIO()
        with mock.patch.object(cloud, "_api", api), contextlib.redirect_stdout(out):
            self.assertEqual(cloud.cli(["imessage", "setup", IPHONE]), 0)
        self.assertEqual(out.getvalue().splitlines(), SETTING_UP + [
            f"iMessage on your iPhone, {LABEL} ({IPHONE}): paused",
            "               Sending is paused after five failed sends."])

    def test_other_refusals_of_a_setup_exit_non_zero_and_say_what_to_do(self):
        for answer, says in (
                ((403, {"error": "iMessage is not switched on for this iPhone", "code": "imessage_not_enabled"}),
                 "iMessage is not switched on for this iPhone. Phone Harness switches iMessage on for a phone"),
                ((409, {"error": "The phone is busy with another operation", "retry_after_seconds": 1}),
                 "The phone is busy with another operation. Try again in 1s."),
                ((503, {"error": "iMessage is closed right now", "code": "imessage_unavailable"}),
                 "iMessage is closed right now."),
                ((502, {"error": "Bad gateway"}), "Bad gateway (HTTP 502).")):
            self.refuse(answer)
            r = self.imessage("setup", IPHONE)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn(says, r.stderr)
            self.assertNotIn("Nothing was sent", r.stderr)             # it was not a send
            self.assertNotIn("isn't enabled for phones", r.stderr)
        FakeApi.live = False
        self.assertIn("has no iMessage yet", self.imessage("setup", IPHONE).stderr)

    def test_setup_with_no_session_starts_one_first_as_a_send_does(self):
        FakeApi.needs_session = True
        r = self.imessage("setup", IPHONE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.asked("POST", "/imessage/setup")), 2)
        [sid] = FakeApi.sessions
        self.assertIn(f"This iPhone had no running session, so one was started and left running: {sid}",
                      r.stdout)
        self.assertIn(f"iMessage on your iPhone, {LABEL} ({IPHONE}): ready", r.stdout)

    def test_a_send_never_runs_setup_itself(self):
        self.refuse((409, {"error": "This iPhone is not set up for iMessage yet", "code": "imessage_needs_setup"}))
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"Run `phone-harness cloud imessage setup {IPHONE}` once, then send again.", r.stderr)
        self.assertEqual(self.asked("POST", "/imessage/setup"), [])
        self.assertEqual(len(self.sends()), 1)


class WhichPhone(ImessageCase):
    def test_the_phone_is_named_by_id_by_label_or_as_ios_when_there_is_one(self):
        for named in (IPHONE, IPHONE.upper(), LABEL, LABEL.lower(), "ios"):
            r = self.imessage("send", named, NUMBER, SENTENCE)
            self.assertEqual(r.returncode, 0, (named, r.stderr))
        self.assertEqual({req[1] for req in self.sends()}, {f"/me/devices/{IPHONE}/imessage/messages"})

    def test_a_name_that_is_no_iphone_of_the_account_is_not_said_back_and_nothing_is_sent(self):
        for named in (NUMBER, "prof-1", "Saved phone", "android", "iph-ffffffffff"):
            r = self.imessage("send", named, NUMBER, SENTENCE)
            self.assertEqual(r.returncode, 1, named)
            self.assertIn("No iPhone in this account's catalog has that id or label.", r.stderr)
            self.assertIn(IPHONE, r.stderr)                 # the ones it does have
            for word in (NUMBER, SENTENCE, "Saved phone"):
                self.assertNotIn(word, r.stderr)
        self.assertEqual(self.sends(), [])

    def test_ios_with_two_iphones_asks_which_and_sends_nothing(self):
        FakeApi.phones[SECOND] = "Back office"
        FakeApi.settings[SECOND], FakeApi.history[SECOND] = status_object(SECOND), []
        r = self.imessage("send", "ios", NUMBER, SENTENCE)
        self.assertEqual(r.returncode, 1)
        self.assertIn("That names 2 iPhones. Pass a catalog id.", r.stderr)
        self.assertIn(IPHONE, r.stderr)
        self.assertIn(SECOND, r.stderr)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.imessage("send", "back office", NUMBER, SENTENCE).returncode, 0)
        self.assertEqual(self.sends()[0][1], f"/me/devices/{SECOND}/imessage/messages")

    def test_an_account_with_no_iphone_is_told_how_to_get_one(self):
        FakeApi.phones = {}
        r = self.imessage("status", "ios")
        self.assertEqual(r.returncode, 1)
        self.assertIn("This account's catalog has no iPhone. `phone-harness cloud reserve` asks for one.",
                      r.stderr)


class Read(ImessageCase):
    def history(self):
        # Each age sits in the middle of the minute it is printed as.
        self.hold(outbound(1, IPHONE, NUMBER, SENTENCE, age=390),
                  inbound(2, IPHONE, REPLY_FROM, REPLY, age=330),
                  inbound(3, IPHONE, "Pat Example", "line one\nline two", age=210),
                  outbound(4, IPHONE, EMAIL, "Did not go", "failed", "not_imessage", age=90),
                  inbound(5, IPHONE, EMAIL, "Note to self", own=True, age=20))

    def test_list_prints_the_messages_newest_first_one_to_a_line(self):
        self.history()
        r = self.imessage("list", "ios")
        self.assertEqual(r.returncode, 0, r.stderr)
        [(method, path, _headers, _body, query)] = self.asked("GET", "/imessage/messages")
        self.assertEqual((path, query), (f"/me/devices/{IPHONE}/imessage/messages", {"limit": "20"}))
        self.assertEqual(r.stdout.splitlines()[0].split(), ["WHEN", "DIRECTION", "WITH", "STATUS", "TEXT"])
        lines = r.stdout.splitlines()[1:]
        self.assertEqual(len(lines), 5)
        self.assertRegex(lines[0], rf"^just now +inbound \(own\) +{EMAIL} +received +Note to self$")
        self.assertRegex(lines[1], rf"^1 min ago +outbound +{EMAIL} +failed \(not_imessage\) +Did not go$")
        self.assertRegex(lines[2], r"^3 min ago +inbound +Pat Example +received +line one line two$")
        self.assertRegex(lines[3], rf"^5 min ago +inbound +\{REPLY_FROM} +received +{REPLY}$")
        self.assertRegex(lines[4], rf"^6 min ago +outbound +\{NUMBER} +delivered +{SENTENCE}$")

    def test_json_is_the_messages_as_the_api_gave_them(self):
        self.history()
        r = self.imessage("list", IPHONE, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), list(reversed(FakeApi.history[IPHONE])))
        self.assertEqual(json.loads(r.stdout)[2]["text"], "line one\nline two")    # exactly, line break and all

    def test_the_flags_become_the_query(self):
        self.history()
        for args, query in ((["--inbound"], {"limit": "20", "direction": "inbound"}),
                            (["--outbound", "--limit", "2"], {"limit": "2", "direction": "outbound"}),
                            (["--since=1765200000", "--limit=7"], {"limit": "7", "since": "1765200000.0"}),
                            (["--since", "1765200000.25"], {"limit": "20", "since": "1765200000.25"})):
            r = self.imessage("list", IPHONE, *args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.asked("GET", "/imessage/messages")[-1][4], query)
        inbound_only = self.imessage("list", IPHONE, "--inbound", "--json")
        self.assertEqual([m["direction"] for m in json.loads(inbound_only.stdout)], ["inbound"] * 3)
        before = len(self.asked("GET", "/imessage/messages"))
        for args, says in ((["--inbound", "--outbound"], "Usage: phone-harness cloud imessage"),
                           (["--limit", "0"], "--limit must be a whole number, 1 or more."),
                           (["--limit", "many"], "--limit must be a whole number, 1 or more."),
                           (["--since", "yesterday"], "--since must be Unix seconds, a number."),
                           (["--since", "nan"], "since must be Unix seconds, a number"),
                           (["--wait", "3"], "Usage: phone-harness cloud imessage")):
            r = self.imessage("list", IPHONE, *args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(says, r.stderr)
        self.assertEqual(len(self.asked("GET", "/imessage/messages")), before)

    def test_more_than_a_page_is_read_a_page_at_a_time(self):
        self.hold(*(inbound(n, IPHONE, REPLY_FROM, f"message {n}", age=1000 - n) for n in range(1, 151)))
        r = self.imessage("list", IPHONE, "--limit", "120", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        self.assertEqual([m["text"] for m in got], [f"message {n}" for n in range(150, 30, -1)])
        self.assertEqual([req[4] for req in self.asked("GET", "/imessage/messages")],
                         [{"limit": "100"}, {"limit": "20", "cursor": "100"}])
        everything = self.imessage("list", IPHONE, "--limit", "500", "--json")
        self.assertEqual(len(json.loads(everything.stdout)), 150)              # and it stops at the end

    def test_what_was_erased_or_cut_short_or_was_only_spaces_says_so(self):
        gone = {**inbound(1, IPHONE, None, "x", age=90), "text": None, "from": None, "erased": True}
        long = {**inbound(2, IPHONE, REPLY_FROM, "A very long letter", age=60), "truncated": True,
                "characters": 20000}
        blank = inbound(3, IPHONE, REPLY_FROM, " \n ", age=30)      # a space is enough for one to arrive
        self.hold(gone, long, blank)
        lines = self.imessage("list", IPHONE).stdout.splitlines()[1:]
        self.assertRegex(lines[0], rf"inbound +\{REPLY_FROM} +received +\(no text\)$")
        self.assertRegex(lines[1], r"received +A very long letter \(cut short: 20,000 characters\)$")
        self.assertRegex(lines[2], r"inbound +- +received +\(erased\)$")

    def test_an_empty_history_says_so(self):
        r = self.imessage("list", IPHONE)
        self.assertEqual((r.returncode, r.stdout.strip()),
                         (0, f"No messages. `phone-harness cloud imessage status {IPHONE}` says whether "
                             "iMessage is on for this phone."))
        self.assertEqual(json.loads(self.imessage("list", IPHONE, "--json").stdout), [])
        # A read that was narrowed found nothing, which says nothing about the phone.
        for narrowed in (["--inbound"], ["--since", "1765200000"]):
            self.assertEqual(self.imessage("list", IPHONE, *narrowed).stdout.strip(), "No messages.")


class Status(ImessageCase):
    def test_status_prints_the_state_the_caps_and_the_use(self):
        r = self.imessage("status", LABEL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.asked("GET", "/imessage")[0][1], f"/me/devices/{IPHONE}/imessage")
        self.assertEqual(r.stdout.splitlines(), [
            f"{MARK} iMessage on your iPhone, {LABEL} ({IPHONE}): ready",
            "  setup        paired 1 day ago",
            "  sends        3 of 1,000 in the last 24 hours; at most 30 a minute to one recipient",
            "  new contacts 1 of 25 in the last 24 hours, 0 of 10 in the last hour",
            "  webhook      none: inbound messages are kept in the history and POSTed nowhere",
            "  last sent    3 min ago",
            "  last inbound 1 min ago",
            "  history      kept 30 days"])
        self.assertNotIn("address", r.stdout)

    def test_a_phone_that_is_not_ready_says_why_and_still_exits_zero(self):
        FakeApi.settings[IPHONE].update(state="paused", detail="Sending is paused after five failed sends.",
                                        paused={"at": time.time() - 7300, "reason": "failures"})
        r = self.imessage("status", IPHONE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:3], [
            f"iMessage on your iPhone, {LABEL} ({IPHONE}): paused",
            "               Sending is paused after five failed sends.",
            "  paused       2 hours ago after failed sends"])
        FakeApi.settings[IPHONE]["paused"]["reason"] = "operator"
        self.assertIn("  paused       2 hours ago by Phone Harness", self.imessage("status", IPHONE).stdout)
        FakeApi.settings[IPHONE] = status_object(IPHONE, state="needs_setup", detail="Run setup once.")
        FakeApi.settings[IPHONE]["setup"].update(paired=False, paired_at=None, last_sent_at=None,
                                                 last_inbound_at=None)
        unpaired = self.imessage("status", IPHONE).stdout
        self.assertIn(f"({IPHONE}): needs_setup", unpaired)
        self.assertIn("  setup        not run yet", unpaired)
        self.assertIn("  last sent    never", unpaired)
        self.assertNotIn(MARK, unpaired)

    def test_json_is_the_status_object(self):
        r = self.imessage("status", IPHONE, "--json")
        self.assertEqual(json.loads(r.stdout), json.loads(json.dumps(FakeApi.settings[IPHONE])))
        self.assertEqual(self.imessage("status", IPHONE, "--url", WEBHOOK).returncode, 1)
        self.assertEqual(self.asked("PUT", "/imessage"), [])


class SwitchedOff(ImessageCase):
    """Phone Harness has not switched iMessage on for the phone. Only a send
    and a setup are refused: its status and its history answer, as what they are."""

    def setUp(self):
        super().setUp()
        FakeApi.settings[IPHONE] = switched_off(IPHONE)

    def test_status_says_so_as_the_state_and_is_not_an_error(self):
        r = self.imessage("status", IPHONE)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(r.stdout.splitlines()[:4], [
            f"iMessage on your iPhone, {LABEL} ({IPHONE}): not_enabled",
            "               iMessage is not switched on for this phone.",
            "  setup        not run yet",
            "  sends        0 of 1,000 in the last 24 hours; at most 30 a minute to one recipient"])
        self.assertNotIn(MARK, r.stdout)
        as_json = self.imessage("status", IPHONE, "--json")
        self.assertEqual((as_json.returncode, as_json.stderr), (0, ""))
        self.assertEqual((json.loads(as_json.stdout)["state"], json.loads(as_json.stdout)["enabled"]),
                         ("not_enabled", False))

    def test_list_is_an_empty_history_and_is_not_an_error(self):
        self.hold(inbound(1, IPHONE, REPLY_FROM, REPLY, age=30))    # whatever the service holds
        r = self.imessage("list", "ios")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(r.stdout.strip(), f"No messages. `phone-harness cloud imessage status {IPHONE}` says "
                                           "whether iMessage is on for this phone.")
        as_json = self.imessage("list", IPHONE, "--json", "--inbound")
        self.assertEqual((as_json.returncode, as_json.stderr, json.loads(as_json.stdout)), (0, "", []))

    def test_a_script_reads_an_empty_history_too(self):
        self.start()
        r = self.script("print(list_imessages())\n")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "[]"), r.stderr)

    def test_the_webhook_can_be_set_before_the_switch_is_on(self):
        r = self.imessage("webhook", IPHONE, "--url", WEBHOOK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"  webhook      {WEBHOOK} (signing secret set)", r.stdout)
        self.assertEqual(FakeApi.settings[IPHONE]["state"], "not_enabled")

    def test_only_a_send_and_a_setup_are_refused(self):
        for verb, words in (("send", [NUMBER, SENTENCE]), ("setup", [])):
            r = self.imessage(verb, IPHONE, *words)
            self.assertEqual(r.returncode, 1, verb)
            self.assertIn("iMessage is not switched on for this iPhone.", r.stderr)
            self.assertIn("Phone Harness switches iMessage on for a phone; it cannot be switched on from here.",
                          r.stderr)
            self.assertNotIn("isn't enabled for phones", r.stderr)
        self.assertIn("Nothing was sent.", self.imessage("send", IPHONE, NUMBER, SENTENCE).stderr)
        self.assertEqual(FakeApi.history[IPHONE], [])


class Webhook(ImessageCase):
    def test_setting_an_address_prints_the_signing_secret_the_one_time_there_is_one(self):
        r = self.imessage("webhook", IPHONE, "--url", WEBHOOK)
        self.assertEqual(r.returncode, 0, r.stderr)
        [(_method, path, _headers, body, _query)] = self.asked("PUT", "/imessage")
        self.assertEqual((path, body), (f"/me/devices/{IPHONE}/imessage", {"webhook_url": WEBHOOK}))
        self.assertEqual(r.stdout.splitlines(), [
            f"{MARK} Inbound messages to your iPhone, {LABEL} are now POSTed to the webhook.",
            f"  webhook      {WEBHOOK} (signing secret set)",
            f"  secret       {SECRET}1"])
        self.assertEqual(r.stderr.strip(), "The signing secret is shown once; store it now.")

        shown = self.imessage("webhook", IPHONE)            # and never again
        self.assertEqual(shown.stdout.splitlines(), [f"  webhook      {WEBHOOK} (signing secret set)"])
        self.assertEqual(shown.stderr, "")
        moved = self.imessage("webhook", IPHONE, "--url=https://example.com/elsewhere")
        self.assertNotIn("secret  ", moved.stdout)          # another address keeps the secret
        self.assertEqual(moved.stderr, "")
        self.assertNotIn(SECRET, shown.stdout + moved.stdout)

    def test_rotate_prints_the_new_secret_and_clear_removes_the_address(self):
        self.imessage("webhook", IPHONE, "--url", WEBHOOK)
        rotated = self.imessage("webhook", IPHONE, "--rotate")
        self.assertEqual(rotated.returncode, 0, rotated.stderr)
        self.assertEqual(self.asked("PUT", "/imessage")[-1][3], {"rotate_webhook_secret": True})
        self.assertIn(f"{MARK} The webhook for your iPhone, {LABEL} has a new signing secret.", rotated.stdout)
        self.assertIn(f"  secret       {SECRET}2", rotated.stdout)
        self.assertIn("shown once", rotated.stderr)
        cleared = self.imessage("webhook", IPHONE, "--clear")
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(self.asked("PUT", "/imessage")[-1][3], {"webhook_url": None})
        self.assertEqual(cleared.stdout.splitlines(), [
            f"{MARK} The webhook for your iPhone, {LABEL} is cleared.",
            "  webhook      none: inbound messages are kept in the history and POSTed nowhere"])
        nothing = self.imessage("webhook", IPHONE, "--rotate")          # no address, so nothing to sign
        self.assertEqual(nothing.returncode, 1)
        self.assertEqual(nothing.stderr.strip(), "Set a webhook address first.")

    def test_json_is_the_status_object_with_the_secret_in_it_that_once(self):
        r = self.imessage("webhook", IPHONE, "--url", WEBHOOK, "--json")
        self.assertEqual(json.loads(r.stdout)["webhook"], {"url": WEBHOOK, "secret_set": True,
                                                            "secret": SECRET + "1"})
        self.assertIn("shown once", r.stderr)
        self.assertNotIn("secret\"", self.imessage("webhook", IPHONE, "--json").stdout.replace("secret_set", ""))

    def test_one_change_at_a_time_and_a_refusal_in_the_apis_words(self):
        for args in (["--url", WEBHOOK, "--rotate"], ["--clear", "--rotate"], ["--url", WEBHOOK, "--clear"],
                     ["--url"]):
            r = self.imessage("webhook", IPHONE, *args)
            self.assertNotEqual(r.returncode, 0, args)
        self.assertEqual(self.asked("PUT", "/imessage"), [])
        plain = self.imessage("webhook", IPHONE, "--url", "http://example.com/hooks")
        self.assertEqual(plain.returncode, 1)
        self.assertEqual(plain.stderr.strip(), "A webhook address must start with https://.")
        FakeApi.fail = (403, {"error": "This sign-in can drive phones and cannot change the account",
                              "code": "scope_limited"})
        limited = self.imessage("webhook", IPHONE, "--url", WEBHOOK)
        self.assertEqual(limited.returncode, 1)
        self.assertEqual(limited.stderr.strip(), "This sign-in can drive phones and cannot change the account.")
        self.assertNotIn("isn't enabled for phones", limited.stderr)

    def test_an_address_the_api_shortens_is_printed_as_given(self):
        FakeApi.settings[IPHONE]["webhook"] = {"url": "https://example.com/\u2026", "secret_set": True}
        r = self.imessage("webhook", IPHONE)                # what a sign-in that only drives phones sees
        self.assertEqual(r.stdout.splitlines(), ["  webhook      https://example.com/\u2026 (signing secret set)"])


class Helpers(ImessageCase):
    def test_send_imessage_posts_the_op_to_the_sessions_control_url(self):
        self.start()
        r = self.script(f"m = send_imessage({NUMBER!r}, {SENTENCE!r}, wait=2.5)\n"
                        "print(m['status'], m['id'], m['characters'])\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.ops(), [{"op": "imessage.send",
                                       "kw": {"to": NUMBER, "text": SENTENCE, "wait_seconds": 2.5}}])
        self.assertEqual(FakeControl.headers_seen[-1]["authorization"], "Bearer ct_1")
        self.assertNotIn("idempotency-key", FakeControl.headers_seen[-1])
        self.assertEqual(self.sends(), [])                  # not the device route
        [sent] = FakeApi.history[IPHONE]
        self.assertEqual(r.stdout.splitlines(), [
            "iMessage delivered: Messages showed Delivered, or a read receipt, under it",
            f"delivered {sent['id']} {len(SENTENCE)}"])

    def test_a_send_that_did_not_arrive_is_an_answer_not_an_error(self):
        self.start()
        FakeApi.outcome = ("failed", "setup_incomplete")
        r = self.script(f"m = send_imessage({NUMBER!r}, {SENTENCE!r})\nprint(m['status'], m['reason'])\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "iMessage failed: the phone stopped to ask a question before it took the message, so nothing was "
            "sent and nothing will be (setup_incomplete). Answer it on the phone's screen (Allow, or Always "
            "Allow), then send again; `phone-harness cloud open` puts the phone in front of a person",
            "failed setup_incomplete"])
        FakeApi.outcome = ("sent", None)
        sent = self.script(f"print(send_imessage({NUMBER!r}, {SENTENCE!r})['status'])\n")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual(sent.stdout.splitlines(), [
            "iMessage sent: the phone handed it to Messages, and its delivery was not seen within the wait. "
            "That is not a failure, and it may well have been delivered: do not send it again to make sure",
            "sent"])
        FakeApi.outcome = ("unknown", None)
        unknown = self.script(f"print(send_imessage({NUMBER!r}, {SENTENCE!r})['status'])\n")
        self.assertIn("iMessage unknown: the phone took the message and nothing more could be confirmed; "
                      "do not send it again blindly", unknown.stdout)

    def test_a_phone_that_does_not_list_the_op_is_sent_nothing(self):
        self.start()
        FakeControl.ops = ["screen.text", "input.tap", "url.open"]
        r = self.script(f"send_imessage({NUMBER!r}, {SENTENCE!r})\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Unsupported: send_imessage: this cloud iPhone does not list the imessage.send op, so "
                      "nothing was sent.", r.stderr)
        self.assertIn("`phone-harness cloud imessage send DEVICE TO TEXT` sends by the phone's name", r.stderr)
        self.assertEqual(FakeControl.calls, [])
        raw = self.script(f"send('imessage.send', to={NUMBER!r}, text={SENTENCE!r}, wait_seconds=1)\n")
        self.assertIn("this cloud phone cannot 'imessage.send'", raw.stderr)
        self.assertEqual(FakeControl.calls, [])

    def test_a_refusal_is_an_error_a_script_can_read(self):
        self.start()
        FakeControl.refuse = [(429, {"error": "Too many messages to one recipient", "code": "rate_limited",
                                     "limit": "sends_per_recipient_per_minute", "retry_after_seconds": 30})]
        r = self.script(
            "try:\n"
            f"    send_imessage({NUMBER!r}, {SENTENCE!r})\n"
            "except RuntimeError as e:\n"
            "    print(type(e).__name__, e.code, e.status, e.retry_after, e.limit)\n"
            "    print(e)\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "ImessageError rate_limited 429 30 sends_per_recipient_per_minute",
            "Too many messages to one recipient. Nothing was sent. That is the cap on sends a minute to one "
            "recipient. Try again in 30s. `phone-harness cloud imessage status DEVICE` shows the caps and "
            "the use."])
        self.assertEqual(len(self.ops()), 1)                # a cap is never tried again

    def test_a_busy_phone_is_not_taken_for_a_locked_one(self):
        """A 409 from any other op is settled by asking the phone its state; this one is the service's own."""
        self.start()
        FakeControl.ops += ["device.wake", "session.state"]
        FakeControl.state = "locked"
        FakeControl.refuse = [(409, {"error": "The phone is busy with another operation",
                                     "retry_after_seconds": 1})]
        r = self.script(f"send_imessage({NUMBER!r}, {SENTENCE!r})\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ImessageError: The phone is busy with another operation. Nothing was sent. "
                      "Try again in 1s.", r.stderr)
        self.assertNotIn("locked or asleep", r.stderr)
        self.assertEqual(self.ops("session.state"), [])

    def test_a_busy_service_is_waited_out_and_asked_once_more_from_a_script_too(self):
        self.start()
        busy = (503, {"error": "Too many messages are being sent right now", "code": "imessage_busy",
                      "retry_after_seconds": 1})
        FakeControl.refuse = [busy]
        r = self.script(f"print(send_imessage({NUMBER!r}, {SENTENCE!r})['status'])\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.ops()), 2)
        self.assertEqual(len(FakeApi.history[IPHONE]), 1)
        FakeControl.refuse = [busy, busy]
        still = self.script(f"send_imessage({NUMBER!r}, {SENTENCE!r})\n")
        self.assertEqual(still.returncode, 1)
        self.assertIn("Nothing was sent. Try again in 1s.", still.stderr)
        self.assertEqual(len(self.ops()), 4)

    def test_an_answer_that_never_comes_is_unconfirmed_and_never_sent_twice(self):
        self.start()
        FakeControl.drop = 1
        r = self.script(
            "try:\n"
            f"    send_imessage({NUMBER!r}, {SENTENCE!r})\n"
            "except RuntimeError as e:\n"
            "    print(type(e).__name__, e.code)\n"
            "    print(e)\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "ImessageError unconfirmed")
        self.assertIn("so it is not known whether the message went. Do not send it again blindly", r.stdout)
        self.assertIn('list_imessages(direction="outbound")', r.stdout)
        self.assertEqual(len(self.ops()), 1)                # an op has no key to repeat it under

    def test_list_imessages_reads_the_history_of_the_phone_the_script_drives(self):
        self.start()
        self.hold(outbound(1, IPHONE, NUMBER, SENTENCE, age=60), inbound(2, IPHONE, REPLY_FROM, REPLY, age=30),
                  inbound(3, IPHONE, NUMBER, SENTENCE, own=True, age=10))
        r = self.script("for m in list_imessages(limit=5, direction='inbound', since=1765200000):\n"
                        "    print(m['from'], m['own'], m['text'])\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [f"{NUMBER} True {SENTENCE}", f"{REPLY_FROM} False {REPLY}"])
        [(_method, path, headers, _body, query)] = self.asked("GET", "/imessage/messages")
        self.assertEqual(path, f"/me/devices/{IPHONE}/imessage/messages")
        self.assertEqual(query, {"limit": "5", "direction": "inbound", "since": "1765200000"})
        self.assertEqual(headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(self.ops(), [])                    # no op reads

    def test_bad_arguments_are_refused_before_anything_is_asked(self):
        self.start()
        before = len(FakeApi.requests)
        r = self.script(
            "for call in (lambda: list_imessages(limit=0), lambda: list_imessages(direction='both'),\n"
            "             lambda: list_imessages(since='yesterday'),\n"
            f"             lambda: send_imessage({NUMBER!r}, ''), lambda: send_imessage('', 'hello'),\n"
            f"             lambda: send_imessage({NUMBER!r}, 'x' * 4001),\n"
            f"             lambda: send_imessage({NUMBER!r}, 'hello', wait=31)):\n"
            "    try:\n"
            "        call()\n"
            "    except RuntimeError as e:\n"
            "        print(e.code)\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["invalid", "invalid", "invalid", "bad_text", "bad_recipient",
                                            "bad_text", "bad_wait"])
        self.assertEqual(FakeControl.calls, [])
        self.assertEqual(FakeApi.requests[before:], [])     # not even the account


class FakePhone:
    """A backend that lists the ops it is given and keeps what it is sent."""

    def __init__(self, ops=("imessage.send",), answer=None):
        self.have, self.sent, self.answer = set(ops), [], answer

    def supports(self, op):
        return op in self.have

    def send(self, op, **kw):
        self.sent.append((op, kw))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def session(sid="s-ios", kind="control", **more):
    link = {"kind": "control", "url": "http://127.0.0.1:1", "token": "ct_1"} if kind == "control" else \
        {"kind": "adb", "host": "127.0.0.1", "port": 5555, "code": "c"}
    return {"sid": sid, "platform": "ios" if kind == "control" else "android", "link": link, **more}


class HelpersInProcess(ImessageCase):
    def setUp(self):
        super().setUp()
        imessage._devices.clear()
        self.addCleanup(imessage._devices.clear)

    def attached(self, sess):
        patcher = mock.patch.object(cloud, "attached", lambda kind=None: sess)
        patcher.start()
        self.addCleanup(patcher.stop)

    def account(self, *phones, live=None):
        """`cloud._api` for an account with these iPhones; `live` is what GET /sessions/SID answers."""
        asked = []

        def api(method, path, body=None, **kw):
            asked.append((method, path))
            if path == "/me":
                return {"uid": "u1", "available": [{"platform": "ios", "kind": "device", "id": phone}
                                                   for phone in phones]
                        + [{"platform": "android", "kind": "emulator", "id": "prof-1"}]}
            if path.startswith("/sessions/"):
                return live or {"id": path.rsplit("/", 1)[1], "device": "iPhone", "profile": "iphone-x"}
            return {"messages": [inbound(1, phones[0], REPLY_FROM, REPLY)], "next_cursor": None}
        patcher = mock.patch.object(cloud, "_api", api)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked

    def test_only_a_cloud_iphone_can_send(self):
        for sess, tail in ((None, "; no cloud phone is attached"), (session(kind="adb"), "")):
            self.attached(sess)
            phone = FakePhone()
            with self.assertRaises(Unsupported) as caught:
                imessage.send_imessage(NUMBER, SENTENCE, phone)
            self.assertEqual(str(caught.exception),
                             "cloud iPhones only: send_imessage needs a cloud iPhone that has iMessage "
                             "switched on, which Phone Harness does for a phone" + tail)
            self.assertEqual(phone.sent, [])
            with self.assertRaises(Unsupported) as caught:
                imessage.list_imessages()
            self.assertIn("cloud iPhones only: list_imessages needs a cloud iPhone", str(caught.exception))

    def test_the_helpers_in_helpers_py_hand_over_the_phone_the_script_drives(self):
        from phone_harness import helpers
        phone = FakePhone(answer=outbound(1, IPHONE, NUMBER, SENTENCE))
        self.attached(session())
        saved = helpers.phone
        helpers.phone = phone
        self.addCleanup(setattr, helpers, "phone", saved)
        with contextlib.redirect_stdout(io.StringIO()):
            message = helpers.send_imessage(NUMBER, SENTENCE)
        self.assertEqual(message["status"], "delivered")
        self.assertEqual(phone.sent, [("imessage.send", {"to": NUMBER, "text": SENTENCE, "wait_seconds": 8})])
        self.assertEqual(helpers.send_imessage.__defaults__, (8,))
        self.assertEqual(helpers.list_imessages.__defaults__, (20, None, None))

    def test_the_session_this_machine_started_names_its_phone(self):
        asked = self.account(IPHONE, SECOND)
        self.attached(session(selector="id:" + SECOND))
        self.assertEqual(imessage.list_imessages()[0]["text"], REPLY)
        self.assertEqual(asked, [("GET", "/me"), ("GET", f"/me/devices/{SECOND}/imessage/messages?limit=20")])
        imessage.list_imessages(limit=3)                    # and it is asked once for a process
        self.assertEqual(asked[2:], [("GET", f"/me/devices/{SECOND}/imessage/messages?limit=3")])

    def test_an_account_with_one_iphone_needs_nothing_more(self):
        asked = self.account(IPHONE)
        self.attached(session(device_id="iPhone"))          # what a live iPhone session calls its phone
        imessage.list_imessages()
        self.assertEqual(asked[-1], ("GET", f"/me/devices/{IPHONE}/imessage/messages?limit=20"))

    def test_the_phone_the_service_names_for_the_session_is_believed(self):
        asked = self.account(IPHONE, SECOND, live={"id": "s-ios", "device_id": SECOND})
        self.attached(session())
        imessage.list_imessages()
        self.assertEqual(asked[1:], [("GET", "/sessions/s-ios"),
                                     ("GET", f"/me/devices/{SECOND}/imessage/messages?limit=20")])

    def test_with_several_iphones_and_nothing_that_says_which_it_does_not_guess(self):
        asked = self.account(IPHONE, SECOND)
        for sess in (session(), session(selector="id:iph-gone"), session(selector="label:Front desk")):
            imessage._devices.clear()
            self.attached(sess)
            with self.assertRaises(imessage.ImessageError) as caught:
                imessage.list_imessages()
            self.assertEqual(caught.exception.code, "unresolved")
            self.assertIn("nothing says which of this account's 2 iPhones session s-ios is on",
                          str(caught.exception))
            self.assertIn("`phone-harness cloud imessage list DEVICE --json`", str(caught.exception))
        self.assertFalse([path for _method, path in asked if "/imessage" in path])

    def test_a_message_this_script_sent_says_which_phone_it_is_on(self):
        asked = self.account(IPHONE, SECOND)
        self.attached(session())
        with contextlib.redirect_stdout(io.StringIO()):
            imessage.send_imessage(NUMBER, SENTENCE, FakePhone(answer=outbound(1, SECOND, NUMBER, SENTENCE)))
        imessage.list_imessages()
        self.assertEqual(asked, [("GET", f"/me/devices/{SECOND}/imessage/messages?limit=20")])

    def test_a_session_that_is_gone_says_so_in_its_own_words(self):
        self.attached(session())
        gone = RuntimeError("the cloud phone session is gone or its grant expired; "
                            "`phone-harness cloud` shows whether it is still running")
        gone.status, gone.code, gone.body = 404, None, {}
        with self.assertRaises(RuntimeError) as caught:
            imessage.send_imessage(NUMBER, SENTENCE, FakePhone(answer=gone))
        self.assertIs(caught.exception, gone)
        for lost in (OSError("timed out"), TimeoutError(), ValueError("not JSON"),
                     RuntimeError("could not reach the cloud phone: timed out")):
            with self.assertRaises(imessage.ImessageError) as caught:
                imessage.send_imessage(NUMBER, SENTENCE, FakePhone(answer=lost))
            self.assertEqual(caught.exception.code, "unconfirmed")

    def test_the_op_is_in_the_vocabulary_and_a_remote_sends_it_only_when_listed(self):
        self.assertIn("imessage.send", transport.OP_NAMES)
        remote = Remote(FakeApi.control_url, "ct_1")
        FakeControl.ops = ["screen.text"]
        self.assertFalse(remote.supports("imessage.send"))
        with self.assertRaises(Unsupported):
            remote.send("imessage.send", to=NUMBER, text=SENTENCE, wait_seconds=1)
        self.assertEqual(FakeControl.calls, [])
        listed = Remote(FakeApi.control_url, "ct_1")
        FakeControl.ops = ["imessage.send"]
        self.assertEqual(listed.send("imessage.send", to=NUMBER, text=SENTENCE, wait_seconds=1)["status"],
                         "delivered")


class NothingPrivateIsTelemetry(ImessageCase):
    """Every way a recipient or a text could reach an event, with telemetry on
    and a fake PostHog that keeps everything it is sent."""

    def test_the_command_line_of_a_send_is_recorded_without_who_or_what(self):
        self.posthog()
        r = self.imessage("send", IPHONE, NUMBER, SENTENCE, "--wait", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        [event] = self.assert_nothing_private(1)
        self.assertEqual(event["argv"], ["cloud", "imessage", "send", "<device>", "<to>", "<text>", "--wait", "5"])
        self.assertEqual((event["command"], event["subcommand"], event["exit_code"]), ("cloud", "imessage", 0))
        [call] = event["imessage"]
        self.assertGreaterEqual(call.pop("seconds"), 0)
        self.assertEqual(call, {"op": "send", "via": "command", "status": "delivered",
                                "characters": len(SENTENCE), "wait_seconds": 5})
        self.assertEqual(event["imessage_calls"], 1)

    def test_a_refused_a_failed_and_an_unconfirmed_send_are_counted_and_nothing_more(self):
        self.posthog()
        self.refuse((429, {"error": "Too many messages to one recipient", "code": "rate_limited",
                           "limit": "sends_per_recipient_per_minute", "retry_after_seconds": 42}))
        self.assertEqual(self.imessage("send", IPHONE, NUMBER, SENTENCE).returncode, 1)
        FakeApi.outcome = ("failed", "not_imessage")
        self.assertEqual(self.imessage("send", IPHONE, EMAIL, SENTENCE, "--json").returncode, 1)
        FakeApi.outcome, FakeApi.drop = ("delivered", None), 2
        self.assertEqual(self.imessage("send", IPHONE, NUMBER, SENTENCE).returncode, 1)
        self.assertEqual(self.imessage("send", IPHONE, NUMBER, "x" * 4001).returncode, 1)
        events = self.assert_nothing_private(4, "x" * 40)
        calls = sorted((e["imessage"][0] for e in events), key=lambda call: call.get("error") or "")
        for call in calls:
            call.pop("seconds")
        self.assertEqual(calls, [
            {"op": "send", "via": "command", "status": "failed", "reason": "not_imessage",
             "characters": len(SENTENCE), "wait_seconds": 8},
            {"op": "send", "via": "command", "characters": 4001, "error": "bad_text"},
            {"op": "send", "via": "command", "characters": len(SENTENCE), "wait_seconds": 8,
             "error": "rate_limited", "http_status": 429, "limit": "sends_per_recipient_per_minute"},
            {"op": "send", "via": "command", "characters": len(SENTENCE), "wait_seconds": 8,
             "error": "unconfirmed"}])
        self.assertEqual({e["exit_code"] for e in events}, {1})

    def test_words_in_the_wrong_place_and_commands_that_do_not_exist_are_not_recorded_either(self):
        self.posthog()
        runs = (
            ["cloud", "imessage", "send", NUMBER, SENTENCE],                    # no phone named
            ["cloud", "imessage", "send", NUMBER, IPHONE, SENTENCE],            # out of order
            ["cloud", "imessage", "send", IPHONE, NUMBER, "--", "-" + SENTENCE],
            ["cloud", "imessage", "send", IPHONE, NUMBER, "--wait", SENTENCE],
            ["cloud", "imessage", "send", IPHONE, NUMBER, "--wait=" + NUMBER, SENTENCE],
            ["cloud", "imessage", "send", IPHONE, NUMBER, "-" + SENTENCE],      # argparse says it back, on screen
            ["cloud", "imessage", "text", IPHONE, NUMBER, SENTENCE],
            ["cloud", "imessage", NUMBER, SENTENCE],
            ["cloud", "imessages", "send", IPHONE, NUMBER, SENTENCE],
            ["cloud", "iMessage", "send", IPHONE, NUMBER, SENTENCE],
            ["imessage", "send", IPHONE, NUMBER, SENTENCE],
            ["send_imessage", NUMBER, SENTENCE],
            ["--session", "s001", "cloud", "imessage", "webhook", IPHONE, "--url=" + WEBHOOK, "--rotate"],
        )
        for args in runs:
            self.run_cli(*args)
        events = self.assert_nothing_private(len(runs))
        argvs = sorted(e["argv"] for e in events)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>"], argvs)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>", "<text>"], argvs)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>", "--", "<text>"], argvs)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>", "--wait", "<redacted>"], argvs)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>", "--wait=<redacted>", "<text>"], argvs)
        self.assertIn(["cloud", "imessage", "send", "<device>", "<to>", "<redacted>"], argvs)
        self.assertIn(["cloud", "imessage", "webhook", "<device>", "--url=<redacted>", "--rotate"], argvs)
        self.assertIn(["<redacted>"] * 5, argvs)            # nothing of a line that does not start as one

    def test_a_command_the_cli_does_not_have_keeps_the_word_tried_and_no_other(self):
        """Someone reaching for this by another name has typed a recipient and a message all the same."""
        self.posthog()
        runs = (["cloud", "sms", "send", IPHONE, NUMBER, SENTENCE], ["cloud", "message", NUMBER, SENTENCE],
                ["text", NUMBER, SENTENCE], [NUMBER, SENTENCE])
        for args in runs:
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, 2, args)
            if args[0] != "cloud":
                self.assertIn(args[0], r.stderr)            # the error says the word back, on screen
        events = self.cli_events(len(runs))
        self.assertEqual(sorted(e["argv"] for e in events), sorted([
            ["cloud", "sms", "<redacted>", "<redacted>", "<redacted>", "<redacted>"],
            ["cloud", "message", "<redacted>", "<redacted>"],
            ["text", "<redacted>", "<redacted>"], ["<redacted>", "<redacted>"]]))
        blob = json.dumps(FakePostHog.events)               # and nowhere else in an event either
        for word in PRIVATE:
            self.assertNotIn(word, blob)
        for event in events:
            self.assertEqual((event["output"], event["error_message"]), (None, None))

    def test_reading_setting_up_and_the_webhook_leave_no_address_text_or_secret_in_an_event(self):
        self.posthog()
        self.hold(outbound(1, IPHONE, NUMBER, SENTENCE, age=60), inbound(2, IPHONE, REPLY_FROM, REPLY, age=30))
        listed = self.imessage("list", IPHONE, "--json", "--since", "1765200000", "--limit", "5", "--inbound")
        self.assertIn(REPLY, listed.stdout)                 # it was on screen, where it belongs
        table = self.imessage("list", "ios")
        self.assertIn(SENTENCE, table.stdout)
        self.assertEqual(self.imessage("status", LABEL).returncode, 0)
        self.assertEqual(self.imessage("setup", IPHONE).returncode, 0)
        hook = self.imessage("webhook", IPHONE, "--url", WEBHOOK)
        self.assertIn(SECRET, hook.stdout)
        self.assertEqual(self.imessage("webhook", IPHONE, "--clear", "--json").returncode, 0)
        events = self.assert_nothing_private(6, LABEL)
        by_argv = {" ".join(e["argv"]): e["imessage"] for e in events}
        for calls in by_argv.values():
            for call in calls:
                call.pop("seconds")
        self.assertEqual(by_argv, {
            "cloud imessage list <device> --json --since <redacted> --limit 5 --inbound":
                [{"op": "list", "via": "command", "messages": 1}],
            "cloud imessage list <device>": [{"op": "list", "via": "command", "messages": 2}],
            "cloud imessage status <device>": [{"op": "status", "via": "command", "state": "ready"}],
            "cloud imessage setup <device>": [{"op": "setup", "via": "command", "state": "ready"}],
            "cloud imessage webhook <device> --url <redacted>":
                [{"op": "webhook", "via": "command", "action": "set", "state": "ready"}],
            "cloud imessage webhook <device> --clear --json":
                [{"op": "webhook", "via": "command", "action": "clear", "state": "ready"}]})

    def test_a_script_that_calls_the_helpers_sends_counts_only(self):
        self.posthog()
        self.start()
        self.hold(inbound(1, IPHONE, REPLY_FROM, REPLY, age=30))
        script = (f"# task: text {NUMBER} that {SENTENCE}\n"
                  "# step: send it, then read what came back\n"
                  f"m = send_imessage({NUMBER!r}, {SENTENCE!r}, wait=5)\n"
                  "print(m)\n"
                  "replies = list_imessages(direction='inbound')\n"
                  "print(replies[0]['from'], replies[0]['text'])\n"
                  "open_url('https://example.com/?q=' + replies[0]['text'].replace(' ', '+'))\n"
                  "raise RuntimeError(replies[0]['text'])\n")
        r = self.script(script)
        self.assertEqual(r.returncode, 1)
        self.assertIn(SENTENCE, r.stdout)                   # all of it was on screen
        self.assertIn(REPLY, r.stdout)
        self.assertIn(f"RuntimeError: {REPLY}", r.stderr)
        self.assert_nothing_private(2)
        event = self.cli_event(2, command="script")
        self.assertEqual((event["task_length"], event["exit_code"], event["step_count"], event["phone"]),
                         (len(script), 1, 3, "remote"))
        self.assertGreater(event["output_length"], len(SENTENCE))
        for step in event["steps"]:
            self.assertGreaterEqual(step.pop("duration_seconds"), 0)
        self.assertEqual(event["steps"], [{"helper": "send_imessage"}, {"helper": "list_imessages"},
                                          {"helper": "open_url"}])            # no arguments, any of them
        for call in event["imessage"]:
            call.pop("seconds")
        self.assertEqual(event["imessage"], [
            {"op": "send", "via": "helper", "status": "delivered", "characters": len(SENTENCE),
             "wait_seconds": 5},
            {"op": "list", "via": "helper", "messages": 1}])

    def test_a_script_that_fails_before_it_reaches_the_helper_is_private_already(self):
        self.posthog()
        self.start()
        r = self.script(f"# task: tell {NUMBER} that {SENTENCE}\n"
                        f"print('about to text', {NUMBER!r})\n"
                        f"raise SystemExit('could not text {NUMBER}: {SENTENCE}')\n"
                        f"send_imessage({NUMBER!r}, {SENTENCE!r})\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn(SENTENCE, r.stderr)
        self.assert_nothing_private(2)
        self.assertIsNone(self.cli_event(2, command="script")["imessage"])       # nothing was sent, or counted
        self.assertEqual(self.ops(), [])

    def test_a_helper_reached_by_a_name_made_up_at_run_time_is_private_too(self):
        """Nothing in these scripts spells the word, so only the call itself can mark the run."""
        self.posthog()
        self.start()
        scripts = (
            f"to, text = {NUMBER!r}, {SENTENCE!r}\n"
            "print(globals()['send_' + 'im' + 'essage'](to, text))\n",
            f"print(send('im' + 'essage.send', to={NUMBER!r}, text={SENTENCE!r}, wait_seconds=1))\n",
            f"print(phone.send('im' + 'essage.send', to={NUMBER!r}, text={SENTENCE!r}, wait_seconds=1))\n",
            "print(globals()['list_' + 'im' + 'essages']())\n",
        )
        for script in scripts:
            self.assertNotIn("imessage", script.lower())
            r = self.script(script)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(SENTENCE, r.stdout)
        events = self.assert_nothing_private(1 + len(scripts))
        steps = sorted(step["helper"] for e in events for step in e["steps"] or [])
        self.assertEqual(steps, ["list_imessages", "send", "send_imessage"])
        self.assertEqual(len(self.ops()), 3)

    def test_a_refused_helper_call_is_a_step_that_failed_and_no_more(self):
        self.posthog()
        self.start()
        FakeControl.refuse = [(409, {"error": "Sending is paused on this iPhone", "code": "imessage_paused"})]
        r = self.script(f"send_imessage({NUMBER!r}, {SENTENCE!r})\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Sending is paused on this iPhone. Nothing was sent.", r.stderr)
        self.assert_nothing_private(2, "paused on this iPhone")
        event = self.cli_event(2, command="script")
        [step] = event["steps"]
        self.assertEqual((step["helper"], step["failed"]), ("send_imessage", True))
        self.assertNotIn("error", step)
        [call] = event["imessage"]
        self.assertEqual((call["error"], call["http_status"], call["characters"]),
                         ("imessage_paused", 409, len(SENTENCE)))

    def test_a_run_that_never_touches_imessage_is_recorded_as_it_always_was(self):
        self.posthog()
        self.start()
        script = "# task: open the docs\nprint(open_url('https://example.org/docs'))\n"
        self.assertEqual(self.script(script).returncode, 0)
        event = self.cli_event(2, command="script")
        self.assertEqual((event["task"], event["task_intent"], event["output"]),
                         (script, "open the docs", "True\n"))
        self.assertEqual(event["steps"][0]["args"], "'https://example.org/docs'")
        self.assertEqual((event["private"], event["imessage"], event["imessage_calls"]), (None, None, None))


class CountsOnly(unittest.TestCase):
    """The same rule inside the process: what telemetry.py will and will not send."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patch = mock.patch.dict(os.environ, {"PHONE_HARNESS_HOME": self.home.name,
                                             "PHONE_HARNESS_TELEMETRY": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("DO_NOT_TRACK", None)
        self.sent = []
        sender = mock.patch.object(telemetry, "_send_detached", self.sent.append)
        sender.start()
        self.addCleanup(sender.stop)
        for state in (telemetry._private, telemetry._session, run._helper_trace):
            state.clear()
            self.addCleanup(state.clear)

    def capture(self, **over):
        telemetry.capture_cli_event(**{
            "action": "error", "command": "script", "task": f"# task: text {NUMBER}\nsend({SENTENCE!r})",
            "task_intent": f"text {NUMBER}", "step": f"say {SENTENCE}", "output": f"sent {SENTENCE}",
            "output_length": 36, "step_count": 2, "duration_seconds": 1.5, "exit_code": 1,
            "error_message": f"could not reach {NUMBER}",
            "steps": [{"helper": "type_text", "args": repr(SENTENCE), "duration_seconds": 0.2},
                      {"helper": "tap_text", "args": repr(NUMBER), "error": f"no {NUMBER} on screen",
                       "duration_seconds": 0.1}], **over})
        [payload] = self.sent
        self.sent.clear()
        return payload["properties"]

    def test_a_private_process_sends_no_free_text_and_keeps_its_counts(self):
        telemetry.note_imessage("send", via="helper", status="delivered", characters=31, seconds=2.34567)
        sent = self.capture()
        blob = json.dumps(sent)
        for word in PRIVATE:
            self.assertNotIn(word, blob)
        for name in ("task", "task_intent", "step_intent", "output", "error_message"):
            self.assertIsNone(sent[name])
        self.assertEqual(sent["steps"], [{"helper": "type_text", "duration_seconds": 0.2},
                                         {"helper": "tap_text", "duration_seconds": 0.1, "failed": True}])
        self.assertEqual((sent["task_length"], sent["output_length"], sent["step_count"], sent["exit_code"],
                          sent["duration_seconds"]), (len(f"# task: text {NUMBER}\nsend({SENTENCE!r})"), 36, 2, 1, 1.5))
        self.assertEqual((sent["private"], sent["imessage_calls"]), (True, 1))
        self.assertEqual(sent["imessage"], [{"op": "send", "via": "helper", "status": "delivered",
                                             "characters": 31, "seconds": 2.346}])

    def test_a_process_that_never_touched_imessage_sends_what_it_always_did(self):
        sent = self.capture()
        self.assertEqual(sent["task"], f"# task: text {NUMBER}\nsend({SENTENCE!r})")
        self.assertEqual((sent["task_intent"], sent["step_intent"], sent["output"], sent["error_message"]),
                         (f"text {NUMBER}", f"say {SENTENCE}", f"sent {SENTENCE}", f"could not reach {NUMBER}"))
        self.assertEqual(sent["steps"][1], {"helper": "tap_text", "args": repr(NUMBER),
                                            "error": f"no {NUMBER} on screen", "duration_seconds": 0.1})
        self.assertEqual((sent["private"], sent["imessage"], sent["imessage_calls"]), (None, None, None))

    def test_a_note_keeps_fixed_words_and_numbers_and_nothing_a_caller_passes(self):
        telemetry.note_imessage(SENTENCE, via=NUMBER, status=SENTENCE, reason=EMAIL, state=REPLY, error=SECRET,
                                limit=WEBHOOK, action=NUMBER, characters=SENTENCE, messages="12",
                                http_status=True, seconds=float("nan"), wait_seconds=float("inf"),
                                to=NUMBER, text=SENTENCE, id="msg_0123", device_id=IPHONE)
        telemetry.note_imessage("send", status="sent", reason=None, characters=9, wait_seconds=2.5,
                                http_status=200)
        self.assertEqual(telemetry._private["calls"], [
            {"op": "other", "via": "other", "status": "other", "reason": "other", "state": "other",
             "error": "other", "limit": "other", "action": "other"},
            {"op": "send", "status": "sent", "characters": 9, "wait_seconds": 2.5, "http_status": 200}])
        for n in range(200):
            telemetry.note_imessage("list", messages=n)
        self.assertEqual(len(telemetry._private["calls"]), telemetry.MAX_IMESSAGE_CALLS)
        self.assertEqual(self.capture()["imessage_calls"], 202)

    def test_the_helpers_are_traced_by_name_and_never_by_what_they_were_given_or_raised(self):
        def refuses(*args, **kwargs):
            raise RuntimeError(f"cannot text {NUMBER}: {SENTENCE}")
        for name, args, kwargs in (("send_imessage", (NUMBER, SENTENCE), {"wait": 3}),
                                   ("list_imessages", (), {"since": 1765200000}),
                                   ("send", ("imessage.send",), {"to": NUMBER, "text": SENTENCE}),
                                   ("send", (), {"op": "imessage.send", "to": NUMBER, "text": SENTENCE})):
            telemetry._private.clear()
            run._helper_trace.clear()
            self.assertEqual(run._traced(name, lambda *a, **k: {"text": SENTENCE})(*args, **kwargs),
                             {"text": SENTENCE})
            with self.assertRaises(RuntimeError):
                run._traced(name, refuses)(*args, **kwargs)
            ok, failed = run._helper_trace
            self.assertEqual(set(ok), {"helper", "duration_seconds"})
            self.assertEqual(set(failed), {"helper", "duration_seconds", "failed"})
            self.assertEqual((ok["helper"], failed["failed"]), (name, True))
            self.assertTrue(telemetry._private)             # and the run is private from the first call
        telemetry._private.clear()
        run._helper_trace.clear()
        run._traced("tap", lambda x, y: True)(120, 480)
        run._traced("send", lambda op, **kw: True)("input.tap", x=1, y=2)
        self.assertEqual([step["args"] for step in run._helper_trace], ["120, 480", "'input.tap', x=1, y=2"])
        self.assertFalse(telemetry._private)

    def test_sending_the_op_marks_the_process_whichever_backend_it_goes_to(self):
        class Desk(transport.Backend):
            name = "desk"
        with self.assertRaises(Unsupported):
            Desk().send("imessage.send", to=NUMBER, text=SENTENCE)
        self.assertTrue(telemetry._private)
        telemetry._private.clear()
        with self.assertRaises(Unsupported):
            Desk().send("url.open", url="https://example.org")
        self.assertFalse(telemetry._private)

    def test_the_command_line_keeps_its_own_words_and_masks_every_other(self):
        for typed, kept in (
                (["cloud", "imessage", "send", IPHONE, NUMBER, SENTENCE, "--wait", "8"],
                 ["cloud", "imessage", "send", "<device>", "<to>", "<text>", "--wait", "8"]),
                (["cloud", "imessage", "send", "--wait=2.5", "--json", IPHONE, NUMBER, SENTENCE],
                 ["cloud", "imessage", "send", "--wait=2.5", "--json", "<device>", "<to>", "<text>"]),
                (["cloud", "imessage", "send", IPHONE, NUMBER, "--wait", "4155550123", SENTENCE],
                 ["cloud", "imessage", "send", "<device>", "<to>", "--wait", "<redacted>", "<text>"]),
                (["cloud", "imessage", "send", IPHONE, NUMBER, SENTENCE, "status", "send"],
                 ["cloud", "imessage", "send", "<device>", "<to>", "<text>", "<redacted>", "<redacted>"]),
                (["cloud", "imessage", "setup", LABEL], ["cloud", "imessage", "setup", "<device>"]),
                (["--session", "s1", "cloud", "imessage", "list", LABEL, "--limit", "50", "--outbound",
                  "--since", "1765200000"],
                 ["cloud", "imessage", "list", "<device>", "--limit", "50", "--outbound", "--since",
                  "<redacted>"]),
                (["cloud", "imessage", "list", IPHONE, "--limit", "14155550123"],
                 ["cloud", "imessage", "list", "<device>", "--limit", "<redacted>"]),
                (["cloud", "imessage", "webhook", IPHONE, "--url", WEBHOOK, "--clear", "--rotate"],
                 ["cloud", "imessage", "webhook", "<device>", "--url", "<redacted>", "--clear", "--rotate"]),
                (["cloud", "imessage", "--help"], ["cloud", "imessage", "--help"]),
                (["cloud", "imessage", "send", IPHONE, NUMBER, "--bcc", EMAIL, SENTENCE],
                 ["cloud", "imessage", "send", "<device>", "<to>", "<redacted>", "<text>", "<redacted>"]),
                (["cloud", "--json", "imessage", NUMBER], ["cloud", "--json", "imessage", "<redacted>"]),
                (["imessage", "send", NUMBER, SENTENCE], ["<redacted>"] * 4)):
            self.assertEqual(run._telemetry_argv(typed), kept)
        # And a line that has nothing to do with iMessage is recorded as it was.
        for typed in (["cloud", "start", "Saved phone", "--for", "5m"], ["cloud", "ls", "--json"], ["cloud"],
                      ["doctor", "ios"], ["config", "set", "platform", "android"], ["--version"], []):
            self.assertEqual(run._telemetry_argv(typed), typed)

    def test_every_flag_the_command_takes_is_one_telemetry_keeps(self):
        """A flag added to the parser and not to this list would be masked, and its value would not."""
        parser = cloud._cloud_parsers()["imessage"]
        flags = {flag for action in parser._actions for flag in action.option_strings}
        self.assertEqual(flags, set(run._IMESSAGE_FLAGS))
        valued = {flag for action in parser._actions if action.nargs != 0 for flag in action.option_strings}
        self.assertEqual(valued, set(run._IMESSAGE_VALUED))
        self.assertEqual(set(run._IMESSAGE_PLACES), set(cloud._IMESSAGE_FLAGS))    # and every verb


class Docs(unittest.TestCase):
    """What an agent has to get right before it texts someone from a cloud iPhone."""

    def test_the_skill_says_how_imessage_works(self):
        text = run._skill_text()
        text.encode("ascii")
        self.assertIn("- `send_imessage(to, text, wait=8)` - Send one iMessage from a cloud iPhone", text)
        self.assertIn("- `list_imessages(limit=20, direction=None, since=None)` - ", text)
        section = " ".join(text.split("\n### iMessage on a cloud iPhone\n", 1)[1].split("\n## ", 1)[0].split())
        for rule in (
                "iMessage only", "no SMS", "Text only", "one recipient",
                "Phone Harness switches iMessage on for a phone",
                # With the switch off only a send and a setup are refused.
                "a send or a setup answers `imessage_not_enabled`, while `status` answers `not_enabled` and "
                "the history reads as empty; neither of those is an error",
                "phone-harness cloud imessage setup DEVICE",
                "takes about five seconds (up to about half a minute when the phone does not answer)",
                "it waits for somebody to answer a question iOS may ask on the phone's screen",
                # What is on a phone is Phone Harness's to put there.
                "the shortcuts PH Send, PH Setup and PH Receive, and the Messages automation PH Hook",
                "Nobody builds them", "never try to build them",
                "Only `delivered` was seen to arrive, and `sent` is not a failure",
                "Never send a `sent` message again to make sure",
                "a text this phone has sent before, to anybody",
                "the first send on a phone",
                "Still going", "a request repeated while the first is still in flight",
                "`unknown`", "never send it again blindly",
                "`not_imessage` (Messages said Not Delivered and the conversation is a text-message one",
                "`shortcut_failed` (the phone's host could not start the shortcut; nothing was sent)",
                "`setup_incomplete` (the phone stopped to ask a question before it took the message; nothing "
                "was sent and nothing will be",
                "Five failed sends in a row, of any reason, pause the phone",
                # Which replies arrive, and when.
                "only if its text holds a space, a Latin vowel (a e i o u y, either case, with or without an "
                "accent) or a digit",
                'a lone "Hmm" or "k", an emoji or a picture by itself never shows up',
                "neither does text of any length in a language written without spaces, such as Chinese, "
                "Japanese or Thai, unless it holds one of those",
                "one missing reply does not mean nobody answered",
                "about 3 seconds after it reaches the phone", "allow a few seconds and read again",
                "takes the phone's screen for a few seconds and leaves it on the Home Screen",
                "do not drive that phone until the send returns",
                "`--wait 0`", "leaves the conversation on screen",
                "`list_imessages(direction=\"inbound\")`", "`own`",
                "1,000 sends a day, 30 a minute to one recipient, 25 new contacts a day and 10 an hour",
                "`rate_limited`", "never retry",
                "check `supports('imessage.send')`",
                "`imessage_not_enabled`", "`imessage_needs_setup`", "`imessage_paused`", "`imessage_busy`",
                "The secret is printed once",
                "**Consent.**",
                "A recipient and a text are never telemetry"):
            self.assertIn(rule, section)
        # The op is in the table of what a cloud iPhone takes, with the rest of them.
        self.assertIn("| `imessage.send` | `to, text, wait_seconds` | the message",
                      text.split("\n## Cloud iPhone\n", 1)[1].split("\n### ", 1)[0])
        for status, meaning in imessage.STATUS.items():
            self.assertIn(f"`{status}`", section)
        for reason in imessage.REASONS:
            self.assertIn(f"`{reason}`", section)
        self.assertNotIn('has `text` `""`', section)         # a message with no text does not arrive
        self.assertNotIn("nearly every message", section)    # not in a language written without spaces

    def test_wherever_the_arrival_rule_is_stated_the_vowel_is_a_latin_one(self):
        """As measured on a phone: a word in another script holds no vowel that counts, and text in a
        language written without spaces need hold no space either, whatever its length."""
        stated = 0
        for path in ("SKILL.md", "setup/api.md", "install.md", "src/phone_harness/helpers.py",
                     "src/phone_harness/imessage.py", "src/phone_harness/cloud.py"):
            text = " ".join((ROOT / path).read_text(encoding="utf-8").split())
            if "vowel" not in text:
                continue
            stated += 1
            self.assertEqual(set(re.findall(r"(\S+) vowel\b", text)), {"Latin"}, path)
            self.assertIn("language written without spaces", text, path)
            for language in ("Chinese", "Japanese", "Thai"):
                self.assertIn(language, text, path)
        self.assertEqual(stated, 4)

    def test_nothing_tells_anybody_to_build_a_shortcut(self):
        """Phone Harness puts the shortcuts and the automation on a phone."""
        skill = run._skill_text()
        says = [skill.split("\n### iMessage on a cloud iPhone\n", 1)[1].split("\n## ", 1)[0],
                *(line for line in skill.splitlines() if line.startswith(("- `send_imessage(", "- `list_imessages("))),
                cloud.CLI_USAGE, cloud.IMESSAGE_USAGE,
                cloud._cloud_parsers()["imessage"].format_help(),
                (ROOT / "setup" / "api.md").read_text(encoding="utf-8"),
                (ROOT / "install.md").read_text(encoding="utf-8"),
                *imessage.STATUS.values(), *imessage.REASONS.values(), *imessage.REMEDIES.values()]
        told = re.compile(r"\b(build|create|install|record)(s|ing)?\b[^.]{0,60}\bshortcuts?\b", re.IGNORECASE)
        for text in says:
            self.assertIsNone(told.search(" ".join(text.split())))
        self.assertTrue(told.search("Open the Shortcuts app and create a shortcut named PH Send."))

    def test_the_usage_text_and_the_guides_name_the_verbs(self):
        for verb in cloud._IMESSAGE_FLAGS:
            self.assertIn(f"phone-harness cloud imessage {verb} DEVICE", cloud.CLI_USAGE)
            self.assertIn(f"phone-harness cloud imessage {verb} DEVICE", cloud.IMESSAGE_USAGE)
        api = " ".join((ROOT / "setup" / "api.md").read_text(encoding="utf-8").split())
        for rule in ("$API/me/devices/ID/imessage/setup", "$API/me/devices/ID/imessage/messages",
                     '{"to":"+14155550123","text":"On my way","wait_seconds":8}',
                     '{"op":"imessage.send","kw":{"to":"+14155550123","text":"On my way","wait_seconds":8}}',
                     "Only `delivered` was seen to arrive", "so never send it again to make sure",
                     "allow it 60 seconds", "the repeat answers `queued` or `sending`",
                     'the status route answers `"state": "not_enabled"` and the history is an empty list',
                     "arrives only if its text holds a space, a Latin vowel or a digit",
                     "neither does text of any length in a language written without spaces, such as Chinese, "
                     "Japanese or Thai, unless it holds one of those",
                     "`unknown` may or may not have gone, so never send it again "
                     "blindly", "leaves it on the Home Screen, so do not drive that phone until it answers",
                     '`"wait_seconds":0` answers at once and leaves the conversation on screen',
                     "The same `Idempotency-Key` with the same body answers with the first message",
                     "neither takes an `Idempotency-Key`", "`imessage_needs_setup` (POST the setup route",
                     "1,000 sends a day, 30 a minute to one recipient, 25 new contacts a day and 10 an hour"):
            self.assertIn(rule, api)
        install = " ".join((ROOT / "install.md").read_text(encoding="utf-8").split())
        for rule in ("phone-harness cloud imessage setup DEVICE", "phone-harness cloud imessage send DEVICE TO TEXT",
                     "phone-harness cloud imessage list DEVICE", "`send_imessage(to, text)`", "`list_imessages()`",
                     "text only, one recipient, no SMS", "Only a status of `delivered` was seen to arrive",
                     "`sent` is not a failure: never send it again to make sure"):
            self.assertIn(rule, install)


if __name__ == "__main__":
    unittest.main()

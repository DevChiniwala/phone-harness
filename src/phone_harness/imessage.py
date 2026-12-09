"""iMessage on a cloud iPhone: the client behind `phone-harness cloud imessage`
and the `send_imessage` / `list_imessages` helpers.

Phone Harness Cloud sends an iMessage from a cloud iPhone and keeps what that
phone sends and receives. It is iMessage only, with no SMS: one recipient,
plain text. Phone Harness switches it on for a phone and puts on the phone
what it needs (the shortcuts PH Send, PH Setup and PH Receive, and the
Messages automation PH Hook). Nothing here does either, and nobody builds
them. Then setup is run once, which pairs the phone with the service.

setup      pair the phone with the service. It needs a running session, takes
           about five seconds (up to about half a minute when the phone does
           not answer) and leaves the phone on its Home Screen. While it runs
           it waits for somebody to answer a question iOS may ask on the
           phone's screen.
send       one text to one phone number or email address. The answer is a
           message, and its `status` says what became of it. `delivered` was
           seen to arrive. `sent` reached Messages and its delivery was not
           seen: that is not a failure, it may well have arrived, and it is
           never sent again to make sure. `unknown` may or may not have gone,
           so it is never sent again blindly. `queued` and `sending` are
           still going. A send takes the phone's screen for a few seconds.
           With a wait it ends on the Home Screen; with none, on the
           conversation.
messages   the phone's history, newest first: what went through the API, and
           what has arrived since setup. A reply is an inbound message. One
           with `own` true is this phone's own message coming back to it.
           Not every message arrives: iOS reports one only if its text
           holds a space, a Latin vowel or a digit, which text in a language
           written without spaces (Chinese, Japanese, Thai) may not, whatever
           its length. A phone that iMessage is not on for has an empty
           history, and that is not an error.
status     whether iMessage is on for the phone, with its caps and its use.
           A phone it is not on for says so as its state, `not_enabled`.
configure  where inbound messages are POSTed (the webhook).

A command names its phone, so it uses the device routes
(`/me/devices/ID/imessage`). A script's helper is for the phone the script is
already driving. It sends by posting the op `imessage.send` to the session's
control URL, which is how every helper reaches that phone, and it reads by
the device route, because no op reads.

Each call is noted for telemetry as it ends (telemetry.note_imessage): to whom
and what, where it has them, and what became of it. iMessage is telemetry like
everything else; a signing secret never is. No error made here repeats a
recipient or a text, and the API's never do: an error is shown to whoever ran
the command, and it says what to do.
"""
import math
import time
import urllib.parse
import uuid

from . import cloud
from . import telemetry
from .transport import Unsupported

MAX_TEXT = 4000         # characters in one message
MAX_WAIT = 30           # seconds the API will watch for what became of one
DEFAULT_WAIT = 8
PAGE = 100              # the most messages one read returns
ANSWER_MARGIN = 45      # seconds past the wait before an answer is given up on
SETUP_TIMEOUT = 60      # setup takes about five seconds, and about 30 when the phone does not answer
BUSY_WAIT = 2           # seconds to wait out `imessage_busy` when the API names none
BUSY_WAIT_MOST = 10     # and the longest it is waited out; past that it is the caller's to retry

# What a message's `status` means. Only the first was seen to arrive. `sent`
# is not a failure: a delivery is only said of what was seen, so a text this
# phone has sent before (an older copy of it can have Delivered under it) and
# the first send on a phone can stay `sent` and have arrived all the same.
# `queued` and `sending` are still going: the answer to a short wait, and to a
# request repeated under its Idempotency-Key while the first is in flight.
STATUS = {
    "delivered": "Messages showed Delivered, or a read receipt, under it",
    "sent": ("the phone handed it to Messages, and its delivery was not seen within the wait. That is "
             "not a failure, and it may well have been delivered: do not send it again to make sure"),
    "failed": "it did not go",
    "unknown": ("the phone took the message and nothing more could be confirmed; do not send it "
                "again blindly"),
    "queued": "still going; the phone has been asked and has not picked the message up yet",
    "sending": "still going; the phone has picked the message up and has not finished",
}
# Why a `failed` one did not go. A reason that is not here is still a failure.
# The shortcuts are Phone Harness's to put on a phone; nobody builds them.
REASONS = {
    "not_imessage": ("Messages said Not Delivered and the conversation is a text-message one, so the "
                     "recipient is not on iMessage"),
    "not_delivered": "Messages said Not Delivered",
    "phone_did_not_respond": ("the phone never picked the message up (asleep past waking, offline, or "
                              "without the shortcut Phone Harness puts on it), so nothing was sent"),
    "shortcut_failed": "the phone's host could not start the shortcut, so nothing was sent",
    "setup_incomplete": ("the phone stopped to ask a question before it took the message, so nothing "
                         "was sent and nothing will be"),
    "phone_needs_update": "the phone's host software is too old",
    "unreadable": ("Phone Harness could not read the message back to hand it to the phone, so nothing "
                   "was sent"),
}
# What to do about one, where there is something to do.
REMEDIES = {
    "setup_incomplete": ("Answer it on the phone's screen (Allow, or Always Allow), then send again; "
                         "`phone-harness cloud open` puts the phone in front of a person"),
}
# The caps on a phone, by the name a 429 gives the one that was hit.
LIMITS = {
    "sends_per_day": "sends a day from this phone",
    "sends_per_recipient_per_minute": "sends a minute to one recipient",
    "new_contacts_per_day": "new contacts a day",
    "new_contacts_per_hour": "new contacts an hour",
}
# The API's 404 for a phone that is not this account's. It may or may not
# carry a code. A 404 with neither this sentence nor a code is an API from
# before iMessage, which has none of these routes.
NO_SUCH_IPHONE = "No such assigned iPhone"
# Statuses at which the API has said, in so many words, that nothing was sent.
_REFUSALS = (400, 403, 404, 409, 429)
CLOUD_ONLY = ("cloud iPhones only: {} needs a cloud iPhone that has iMessage switched on, which Phone "
              "Harness does for a phone")

_devices = {}           # session id -> the catalog id of the iPhone it is on


class ImessageError(RuntimeError):
    """An iMessage call that was refused, or whose outcome is not known. Its
    text says what to do next.

    `code` is the API's (`rate_limited`, `imessage_paused`, ...) or one of this
    module's: `unconfirmed` for a send that may or may not have gone,
    `unresolved` when nothing says which iPhone a session is on. `status` is
    the HTTP status when there was an answer, `retry_after` the seconds it
    said to wait, and `limit` the cap a `rate_limited` one hit."""

    def __init__(self, message, code=None, status=None, retry_after=None, limit=None):
        super().__init__(message)
        self.code, self.status, self.retry_after, self.limit = code, status, retry_after, limit


def outcome(message):
    """What became of a sent message: its status, then what that means, and
    what to do about a failure that has a remedy. Only `delivered` says that
    it was seen to arrive, and `sent` says not to send it again."""
    status, reason = message.get("status"), message.get("reason")
    if status == "failed":
        return (f"failed: {REASONS.get(reason, STATUS['failed'])}" + (f" ({reason})" if reason else "")
                + (f". {REMEDIES[reason]}" if reason in REMEDIES else ""))
    return f"{status}: {STATUS.get(status, 'not a status this version knows, so not a delivery')}"


# --- telemetry: a note of each call --------------------------------------------

def _error_word(error):
    """How a call failed, as one of the fixed words telemetry keeps."""
    if isinstance(error, Unsupported):
        return "unsupported"
    if isinstance(error, ImessageError):
        if error.code:
            return error.code
        if error.status == 409 and error.retry_after is not None:
            return "busy"
        return {404: "not_found", None: "other"}.get(error.status, "refused")
    return "unreachable" if isinstance(error, OSError) else "other"


class _noted:
    """One iMessage call, noted for telemetry however it ends: what it was, how
    it ended, how long it took. The block adds what it learns."""

    def __init__(self, op, **facts):
        self.op, self.facts, self.started = op, facts, time.monotonic()

    def __enter__(self):
        return self.facts

    def __exit__(self, kind, error, traceback):
        try:
            if error is not None:
                self.facts.update(error=_error_word(error), http_status=getattr(error, "status", None),
                                  limit=getattr(error, "limit", None))
            telemetry.note_imessage(self.op, seconds=time.monotonic() - self.started, **self.facts)
        except Exception:
            pass                        # telemetry never fails the call it describes
        return False


def _characters(text, message=None):
    counted = message.get("characters") if isinstance(message, dict) else None
    if isinstance(counted, int) and not isinstance(counted, bool):
        return counted
    return len(text) if isinstance(text, str) else None


# --- what a refusal means -------------------------------------------------------

def _retry_after(e):
    return cloud._retry_after(e) if isinstance(getattr(e, "body", None), dict) else None


def _span(seconds):
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 2 * 3600:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds / 3600)} hours"


def _history(device):
    return (f"`phone-harness cloud imessage list {device} --outbound` shows what the phone sent, and so "
            'does list_imessages(direction="outbound") in a script')


def _unconfirmed(why, device="DEVICE"):
    return ImessageError(f"{why}, so it is not known whether the message went. Do not send it again "
                         f"blindly: {_history(device)}.", code="unconfirmed")


def explain(e, device="DEVICE", sending=False, pairing=False):
    """An HTTP refusal of an iMessage call, as what to do next. `e` has a
    `status`, and a `code` and `body` when the answer gave them. `sending` is
    a refused send, and `pairing` a refused setup.

    The API's `error` is a sentence written for a customer and never repeats a
    recipient or a text, so it is shown as it is; its `code` decides what is
    added. A 403 here is never the "not enabled for phones yet" that
    `cloud._explain` makes of one."""
    code, body = getattr(e, "code", None), getattr(e, "body", None)
    if pairing and code == "imessage_needs_setup":
        return str(e)           # what the person has to do on the phone, in the API's own words
    if isinstance(e, cloud.CloudError):
        if e.status == 401 or code == "account_blocked":
            return cloud._explain(e)
        if e.status == 404 and not code and str(e).strip().rstrip(".").lower() != NO_SUCH_IPHONE.lower():
            return f"{cloud._target('API')} has no iMessage yet, so nothing was sent, read or changed."
    said = str(e).rstrip(".")
    if not code and e.status not in _REFUSALS:
        # Not one of the API's refusals, so nothing says the message stayed here.
        return f"{said} (HTTP {e.status})." + (
            f" It is not known whether the message went. Do not send it again blindly: {_history(device)}."
            if sending else "")
    said += ". Nothing was sent." if sending else "."
    status = f"`phone-harness cloud imessage status {device}`"
    retry = _retry_after(e)
    again = f" Try again in {_span(retry)}." if retry else ""
    if e.status == 404:
        return f"{said} `phone-harness cloud ls` lists this account's phones."
    if code == "imessage_not_enabled":
        return f"{said} Phone Harness switches iMessage on for a phone; it cannot be switched on from here."
    if code == "imessage_needs_setup":
        return f"{said} Run `phone-harness cloud imessage setup {device}` once, then send again."
    if code == "imessage_paused":
        return (f"{said} Sending stays off until the pause is lifted, so do not keep trying. "
                f"{status} says who paused it.")
    if code == "no_session":
        return f"{said} Start one with `phone-harness cloud start {device}`."
    if code == "rate_limited":
        cap = LIMITS.get(body.get("limit")) if isinstance(body, dict) else None
        return f"{said}{f' That is the cap on {cap}.' if cap else ''}{again} {status} shows the caps and the use."
    return said + again


def _refusal(e, device="DEVICE", sending=False, pairing=False):
    body = getattr(e, "body", None)
    return ImessageError(explain(e, device=device, sending=sending, pairing=pairing),
                         code=getattr(e, "code", None), status=e.status, retry_after=_retry_after(e),
                         limit=body.get("limit") if isinstance(body, dict) else None)


def _once_more_if_busy(call):
    """`call()`, and once more when the service says `imessage_busy`: too many
    sends are in flight, nothing was sent, and it names the seconds to wait.
    No other refusal is tried again here. A cap (`rate_limited`) never is."""
    try:
        return call()
    except ImessageError as e:
        pause = BUSY_WAIT if e.retry_after is None else e.retry_after
        if e.code != "imessage_busy" or pause > BUSY_WAIT_MOST:
            raise
        time.sleep(max(0, pause))
        return call()


# --- the device routes ----------------------------------------------------------

def _ask(method, tail, body=None, device="DEVICE", sending=False, pairing=False, **kw):
    """`cloud._api` for one of a phone's iMessage routes. A refusal is an
    ImessageError that says what to do next; OSError when no answer came."""
    path = f"/me/devices/{urllib.parse.quote(str(device), safe='')}/imessage{tail}"
    try:
        return cloud._api(method, path, body, **kw)
    except cloud.CloudError as e:
        raise _refusal(e, device=device, sending=sending, pairing=pairing) from None


def _checked(to, text, wait):
    """The three things a send is made of, or an ImessageError that says which
    one is wrong without repeating it."""
    if not isinstance(to, str) or not to.strip():
        raise ImessageError("the recipient must be one phone number (+14155550123) or one email address",
                            code="bad_recipient")
    if not isinstance(text, str) or not text:
        raise ImessageError(f"the text must be 1 to {MAX_TEXT:,} characters of plain text", code="bad_text")
    if len(text) > MAX_TEXT:
        raise ImessageError(f"the text is {len(text):,} characters; the most is {MAX_TEXT:,}", code="bad_text")
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 <= wait <= MAX_WAIT:
        raise ImessageError(f"the wait must be 0 to {MAX_WAIT} seconds", code="bad_wait")
    return to.strip(), text, wait


def _message(answer, device="DEVICE"):
    if not isinstance(answer, dict) or not isinstance(answer.get("status"), str):
        raise _unconfirmed("The answer to this send was not a message", device)
    return answer


def send(device_id, to, text, wait=DEFAULT_WAIT, key=None):
    """One iMessage from the iPhone `device_id`, by its device route. -> the
    message; its `status` says what became of it.

    `key` is the request's Idempotency-Key. The API answers a second request
    under the same key and body with the first message and sends nothing, so
    an answer that is lost is asked for again under it, once. While the first
    request is still going, that answer is the message as it stands, `queued`
    or `sending`, which is no failure. A service that is busy is waited out
    and asked once more. ImessageError when the API refuses, and then nothing
    was sent; ImessageError `unconfirmed` when no answer says whether it went,
    which a refusal that comes after a lost answer does not say either."""
    with _noted("send", via="command", characters=_characters(text), to=to, text=text) as facts:
        to, text, wait = _checked(to, text, wait)
        facts["wait_seconds"] = wait
        body = {"to": to, "text": text, "wait_seconds": wait}
        headers = {"Idempotency-Key": key or uuid.uuid4().hex}

        def ask():
            return _ask("POST", "/messages", body, device=device_id, sending=True, headers=headers,
                        timeout=wait + ANSWER_MARGIN)

        lost = []

        def post():
            try:
                return ask()
            except OSError:
                # The answer was lost, which does not say the message was. The
                # same key and body is the same message, never a second one.
                lost.append(True)
                return ask()
        try:
            answer = _once_more_if_busy(post)
        except OSError as e:
            raise _unconfirmed(f"Could not reach {cloud._target('API')} ({e})", device_id) from None
        except ImessageError as e:
            if not lost:
                raise
            # A refusal says its own request sent nothing. The API looks a
            # repeat up before it checks anything, but a refusal does not say
            # that it could (a service in trouble, which is when answers are
            # lost, can refuse first). So it does not speak for the request
            # before it, which was never answered.
            raise _unconfirmed("An answer to this send was lost, and asking again was refused "
                               f"({e.code or f'HTTP {e.status}'})", device_id) from None
        message = _message(answer, device_id)
        facts.update(status=message["status"], reason=message.get("reason"), id=message.get("id"),
                     characters=_characters(text, message))
    return message


def _listing(limit, direction, since):
    """`limit` and the query a read is made with, or an ImessageError."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ImessageError("limit must be a whole number, 1 or more", code="invalid")
    if direction not in (None, "inbound", "outbound"):
        raise ImessageError('direction must be "inbound", "outbound" or None', code="invalid")
    if since is not None and (isinstance(since, bool) or not isinstance(since, (int, float))
                              or not math.isfinite(since)):
        raise ImessageError("since must be Unix seconds, a number", code="invalid")
    query = {"direction": direction, "since": since}
    return limit, {name: value for name, value in query.items() if value is not None}


def _read(device_id, limit, query):
    """At most `limit` messages of the iPhone `device_id`, newest first, read a
    page at a time."""
    found, cursor = [], None
    while len(found) < limit:
        ask = {"limit": min(PAGE, limit - len(found)), **query, **({"cursor": cursor} if cursor else {})}
        page = _ask("GET", "/messages?" + urllib.parse.urlencode(ask), device=device_id)
        rows = page.get("messages") if isinstance(page, dict) else None
        found += [row for row in rows or [] if isinstance(row, dict)]
        cursor = page.get("next_cursor") if isinstance(page, dict) else None
        if not cursor or not rows:
            break
    return found[:limit]


def messages(device_id, limit=20, direction=None, since=None):
    """The history of the iPhone `device_id`, newest first: at most `limit`
    messages. `direction` is "inbound" or "outbound"; `since` is Unix seconds,
    and only messages made after it are returned. A phone that iMessage is
    not on for answers too, with an empty history."""
    with _noted("list", via="command") as facts:
        limit, query = _listing(limit, direction, since)
        found = _read(device_id, limit, query)
        facts["messages"] = len(found)
    return found


def _settings(answer):
    if not isinstance(answer, dict) or "state" not in answer:
        raise ImessageError(f"{cloud._target('API')} answered with something that is not an iMessage status.")
    return answer


def status(device_id):
    """Whether iMessage is on for the iPhone `device_id`, with its webhook, its
    caps and its use: the API's status object. A phone it is not on for
    answers too: its `state` is `not_enabled`, and `detail` says so."""
    with _noted("status", via="command") as facts:
        answer = _settings(_ask("GET", "", device=device_id))
        facts["state"] = answer["state"]
    return answer


def setup(device_id):
    """Pair the iPhone `device_id` with the service: run once before the first
    send, and again whenever a send says setup is needed. -> the status
    object. It needs a running session on the phone, takes about five seconds
    and leaves the phone on its Home Screen. It can take about half a minute:
    that long it waits for a phone that does not answer, and for somebody to
    answer a question iOS may ask on the phone's screen. ImessageError
    `imessage_needs_setup` when the phone did not finish; its text is the
    API's own sentence, which says why."""
    with _noted("setup", via="command") as facts:
        answer = _settings(_ask("POST", "/setup", device=device_id, pairing=True, timeout=SETUP_TIMEOUT))
        facts["state"] = answer["state"]
    return answer


def configure(device_id, **changes):
    """Change where the phone's inbound messages are POSTed: `webhook_url`
    (None clears it) or `rotate_webhook_secret`. -> the status object. Its
    `webhook.secret` is there only when a signing secret was just made, which
    is the one time the API shows it."""
    action = ("rotate" if changes.get("rotate_webhook_secret") else
              None if "webhook_url" not in changes else
              "clear" if changes["webhook_url"] is None else "set")
    with _noted("webhook", via="command", action=action) as facts:
        answer = _settings(_ask("PUT", "", changes, device=device_id))
        facts["state"] = answer["state"]
    return answer


# --- the helpers: the iPhone a script is driving -------------------------------

def _session(what):
    """The attached cloud session reached by a control link, or a clear error."""
    sess = cloud.attached()
    if not sess or sess["link"]["kind"] != "control":
        raise Unsupported(CLOUD_ONLY.format(what) + ("" if sess else "; no cloud phone is attached"))
    return sess


def _device(sess):
    """The catalog id of the iPhone a session is on.

    A running iPhone session does not say: its `device` is the word "iPhone".
    So this is the phone `cloud start` named on this machine, else the
    account's one iPhone, else the phone the service names for the session.
    It is never a guess. With several iPhones and nothing that says which, it
    raises, and the error names the command that reads a phone by its name."""
    sid = sess["sid"]
    if sid in _devices:
        return _devices[sid]
    try:
        phones = {entry["id"] for entry in cloud._catalog(cloud._me())
                  if entry.get("platform") == "ios" and entry.get("id")}
        selector = str(sess.get("selector") or "")
        found = {selector[len("id:"):] if selector.startswith("id:") else None,
                 cloud._text_id(sess.get("device_id"))} & phones
        if len(found) != 1 and len(phones) == 1:
            found = phones
        if len(found) != 1:
            found = cloud._session_ids(cloud._api("GET", f"/sessions/{sid}"))[0] & phones
    except cloud.CloudError as e:
        raise ImessageError(cloud._explain(e), code=e.code, status=e.status) from None
    if len(found) != 1:
        raise ImessageError(
            f"nothing says which of this account's {len(phones)} iPhones session {sid} is on (a running "
            "iPhone session does not name its phone). `phone-harness cloud imessage list DEVICE --json` "
            "reads one by its id or label, and a session started on this machine with `phone-harness "
            "cloud start ID` is known", code="unresolved")
    _devices[sid] = next(iter(found))
    return _devices[sid]


def send_imessage(to, text, backend, wait=DEFAULT_WAIT):
    """The `send_imessage` helper: one iMessage from the iPhone this script is
    driving, sent as the op `imessage.send` to the session's control URL.
    Prints what became of it in one line, and returns the message.

    An op has no Idempotency-Key, so an answer that is lost is never asked for
    again: that send is `unconfirmed`, and the phone's history says whether it
    went."""
    with _noted("send", via="helper", characters=_characters(text), to=to, text=text) as facts:
        sess = _session("send_imessage")
        if not backend.supports("imessage.send"):
            raise Unsupported("send_imessage: this cloud iPhone does not list the imessage.send op, so "
                              "nothing was sent. `phone-harness cloud imessage status DEVICE` says whether "
                              "iMessage is on for the phone, and `phone-harness cloud imessage send DEVICE TO "
                              "TEXT` sends by the phone's name")
        to, text, wait = _checked(to, text, wait)
        facts["wait_seconds"] = wait

        def post():
            try:
                return backend.send("imessage.send", to=to, text=text, wait_seconds=wait)
            except Unsupported:
                raise
            except (OSError, ValueError) as e:
                raise _unconfirmed(f"No answer came back from the cloud phone ({type(e).__name__})") from None
            except RuntimeError as e:
                answered = getattr(e, "status", None)
                if answered in (401, 404) or isinstance(e, cloud.CloudPhoneError):
                    raise               # the session itself is gone, and its own words say so
                if answered is None:
                    raise _unconfirmed(str(e)[:1].upper() + str(e)[1:]) from None
                raise _refusal(e, sending=True) from None
        message = _message(_once_more_if_busy(post))
        facts.update(status=message["status"], reason=message.get("reason"), id=message.get("id"),
                     characters=_characters(text, message))
        if isinstance(message.get("device_id"), str) and message["device_id"]:
            _devices[sess["sid"]] = message["device_id"]
        print(f"iMessage {outcome(message)}")
    return message


def list_imessages(limit=20, direction=None, since=None):
    """The `list_imessages` helper: the history of the iPhone this script is
    driving, newest first. It is read by the device route, as no op reads."""
    with _noted("list", via="helper") as facts:
        sess = _session("list_imessages")
        limit, query = _listing(limit, direction, since)      # before anything is asked
        found = _read(_device(sess), limit, query)
        facts["messages"] = len(found)
    return found

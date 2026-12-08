# Cloud API (no install)

For agents that can make HTTPS requests but cannot install the CLI.
Full reference: https://phone-harness.com/docs

All calls send `Authorization: Bearer $PHONE_HARNESS_API_KEY` (see
[cloud.md](cloud.md) for getting a key).

```bash
API=https://api.phone-harness.com
AUTH="Authorization: Bearer $PHONE_HARNESS_API_KEY"

curl -s -H "$AUTH" $API/me                  # account; phones under "available"
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" -d '{"platform":"ios","kind":"device","device_id":"ID","timeout_seconds":900}' \
  $API/sessions                             # start; returns the session (id, state)
curl -s -H "$AUTH" $API/sessions/SID        # poll until "state" is "ready"
curl -s -H "$AUTH" -X DELETE $API/sessions/SID   # stop
```

A ready cloud iPhone session has `control.url` and `control.token`. Drive it
with the control token (not the API key):

```bash
C="Authorization: Bearer $CONTROL_TOKEN"
curl -s -H "$C" $CONTROL_URL/ops                      # supported ops
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"screen.text","kw":{}}' $CONTROL_URL/op   # visible text
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"screen.capture","kw":{}}' $CONTROL_URL/op  # {"png_b64", "bounds"}
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"input.tap","kw":{"x":375,"y":667}}' $CONTROL_URL/op  # tap a point
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"nav.home","kw":{}}' $CONTROL_URL/op      # Home Screen
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"device.wake","kw":{}}' $CONTROL_URL/op   # wake it; "state" is "ready" when it takes input
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"url.open","kw":{"url":"https://example.com"}}' $CONTROL_URL/op  # open an https link in Safari
```

A cloud iPhone that has been left alone goes to sleep: its screen is off, or
shows the lock screen or the StandBy clock. On the lock screen and in StandBy,
taps, typing, `apps.launch` and `url.open` answer 409 (`The iPhone is locked.
...`), and `session.state` answers `"locked"` or `"standby"`. Send
`device.wake` and repeat the op. It answers `{state, was, woke, through}`.
These phones are set up with no passcode: there is none to send, and none to
ask the user for.
`url.open` takes an https link only, of at most 4096 characters, with no
spaces; a link is often a credential, so do not print it.

The same `{"op", "kw"}` body can be posted to `$API/sessions/SID/op` with the
API key in place of the control token; the MCP server drives a phone that way.
That route serves the screen, input, navigation and app ops, `device.wake` and
`url.open`. It answers a locked phone with 502 and no code, so there send
`device.wake` when an op fails and the screen shows the lock screen.

A cloud iPhone that Phone Harness has switched iMessage on for sends and
reads iMessages: text only, one recipient (a phone number or an email
address), and no SMS. Phone Harness also puts on the phone what it needs
(the shortcuts PH Send, PH Setup and PH Receive, and the Messages automation
PH Hook); nobody builds them. These routes take the API key, and `ID` is the
iPhone's `id` from `GET /me`. Setup and a send need a session running on that
iPhone; status and reading do not.

```bash
curl -s -H "$AUTH" $API/me/devices/ID/imessage                 # "state": ready, not_enabled, needs_setup, paused, unavailable
curl -s -H "$AUTH" -X POST $API/me/devices/ID/imessage/setup   # once, before the first send; allow it 60 seconds
curl -s -H "$AUTH" -H 'Content-Type: application/json' -H "Idempotency-Key: $(uuidgen)" \
  -d '{"to":"+14155550123","text":"On my way","wait_seconds":8}' \
  $API/me/devices/ID/imessage/messages                         # send one; answers the message
curl -s -H "$AUTH" "$API/me/devices/ID/imessage/messages?direction=inbound&limit=20"   # replies, newest first
curl -s -H "$AUTH" -X PUT -H 'Content-Type: application/json' \
  -d '{"webhook_url":"https://example.com/hooks/imessage"}' \
  $API/me/devices/ID/imessage                                  # POST every inbound message there
```

Setup takes about five seconds, and up to about half a minute when the phone
does not answer or while it waits for somebody to answer a question iOS asks
on the phone's screen. When it answers 409 `imessage_needs_setup`, its
`error` says why: a question nobody answered, or shortcuts that are missing,
which are Phone Harness's to put there.

A send answers with a message, and its `status` says what became of it. Only
`delivered` was seen to arrive: Messages showed Delivered under it within
`wait_seconds` (0 to 30, default 8). `sent` reached Messages and its delivery
was not seen. That is not a failure, and it may well have been delivered (a
text the phone has sent before is `delivered` only when its delivery was seen
happening during the wait, and the first send on a phone stays `sent` until
iOS's one question is answered on it), so never send it again to make sure; it
is not updated later. `failed` did not go, and `reason` says why. `unknown`
may or may not have gone, so never send it again blindly: read
`?direction=outbound` first. A waited send takes the phone's screen for a few
seconds and leaves it on the Home Screen, so do not drive that phone until it
answers; `"wait_seconds":0` answers at once and leaves the conversation on
screen. The same `Idempotency-Key` with the same body answers with the first
message and sends nothing, so repeat a request whose answer was lost under its
key. While the first request is still going, the repeat answers `queued` or
`sending`: that is the message as it stands, and not a failure.

A refusal is `{"error", "code"}` and sent nothing: 403
`imessage_not_enabled` (Phone Harness switches iMessage on for a phone; only
a send and setup are refused, while the status route answers `"state":
"not_enabled"` and the history is an empty list), 409
`imessage_needs_setup` (POST the setup route, then send again), 409
`no_session` (start a session on that iPhone first), 409 `imessage_paused`
(five failed sends in a row pause a phone; `{"paused":false}` to the PUT
resumes it, unless Phone Harness paused it), 429 `rate_limited` (a cap; the
body names the `limit` and `retry_after_seconds`; do not retry sooner), and
503 `imessage_busy` (wait `retry_after_seconds`, then try once more). The caps
for a phone are 1,000 sends a day, 30 a minute to one recipient, 25 new
contacts a day and 10 an hour; the status route shows them and the use. In a
list, an inbound message whose `own` is true is the phone's own message
coming back, which a bot that answers replies should skip. An inbound message
arrives only if its text holds a space, a Latin vowel or a digit, so a lone
"k", an emoji or a picture by itself does not, and neither does text of any
length in a language written without spaces, such as Chinese, Japanese or
Thai, unless it holds one of those. One that arrives is in the list about 3
seconds after it reaches the phone. A signing secret for the webhook
(`whsec_...`) is in the answer to the PUT that makes it, and is shown that
once.

A running session sends with the op, on the control URL or on
`$API/sessions/SID/op`, and neither takes an `Idempotency-Key`:

```bash
curl -s -H "$C" -H 'Content-Type: application/json' \
  -d '{"op":"imessage.send","kw":{"to":"+14155550123","text":"On my way","wait_seconds":8}}' $CONTROL_URL/op
```

Reserve an iPhone the account does not have yet, with a $20 per phone refundable
deposit. Reservations are for iPhones only (with or without eSIM). Cloud
Android emulators are on the $20 plan and are not reserved. The answer
carries `quote`, which is authoritative, and
`checkout_url`, a Stripe Checkout page where a person pays that deposit.
Nothing is reserved until it is paid (`status` goes from `pending_payment` to
`queued`). Never pay it for the user. An account can have five unpaid
reservations an hour, and cancelling one does not free a place.
`first_name` and `last_name` may be added to put a name other than the
account's on it.

```bash
curl -s -H "$AUTH" -H 'Content-Type: application/json' -H "Idempotency-Key: $(uuidgen)" \
  -d '{"phone_type":"iphone","plan":"monthly","quantity":1,"use_case":"What it is for"}' \
  $API/reservations                               # phone_type: iphone | iphone_esim
curl -s -H "$AUTH" $API/reservations              # the account's reservations
curl -s -H "$AUTH" $API/reservations/ID           # one: status, position, deposit
curl -s -H "$AUTH" -X POST $API/reservations/ID/cancel   # leave the queue; refunds what is held
```

`GET /me` lists each phone's `id` under `available`. Each `/op` answers `{"result": ...}`. A cloud Android is reached over adb
instead (`POST /sessions/SID/adb` returns host, port and unlock code), so it
needs adb and the CLI is the easier path.

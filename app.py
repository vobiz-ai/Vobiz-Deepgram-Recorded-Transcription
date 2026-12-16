"""
Vobiz recorded-call transcription: record a call -> Vobiz says it is ready -> Deepgram transcribes it.

A call connects. /answer returns a <Record> element, so Vobiz records the call as MP3. When the
recording is complete, Vobiz posts RecordStop to /recording-ready. We answer at once, then look
the recording up through the Vobiz Recordings API, download it with the account's credentials,
and send it to Deepgram's pre-recorded speech-to-text API. The transcript, split into speaker
turns, prints to the console and is saved under transcripts/.

Two recording modes:
  * voicemail (default): prompt the caller, record their message, hang up;
  * two-party: set DIAL_NUMBER and the whole call is recorded while <Dial> connects the
    caller to that number, so the transcript has both people in it.

Single file on purpose (plus transcribe.py, which does the download and the Deepgram call and
also works from the command line for recordings you already have).

Routes
    GET|POST  /answer              answer URL: returns the <Record> document
    POST      /recording-action    Record action URL: the recording has stopped
    POST      /recording-ready     Record callbackUrl: the file is ready, transcribe it
    POST      /hangup              call-ended webhook
    GET       /health              resolved configuration
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import os
from html import escape
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from transcribe import describe_error, transcribe_recording

load_dotenv()

for name in ("DEEPGRAM_API_KEY", "PUBLIC_HOSTNAME", "VOBIZ_AUTH_ID", "VOBIZ_AUTH_TOKEN"):
    if not os.getenv(name):
        raise SystemExit(f"Set {name} in .env")

PUBLIC_HOSTNAME = os.environ["PUBLIC_HOSTNAME"]  # bare host Vobiz can reach, no scheme
VOBIZ_AUTH_TOKEN = os.environ["VOBIZ_AUTH_TOKEN"]
HTTP_PORT = int(os.getenv("HTTP_PORT", "5050"))
DIAL_NUMBER = os.getenv("DIAL_NUMBER", "").strip()
MAX_LENGTH = int(os.getenv("MAX_RECORDING_SECONDS", "120"))  # voicemail length cap

# Every webhook is checked against X-Vobiz-Signature-V3, which this app can always do because
# it needs the auth token anyway (recording files are downloaded with it). Set
# VERIFY_SIGNATURE=false only for local experiments.
VERIFY_SIGNATURE = os.getenv("VERIFY_SIGNATURE", "true").lower() != "false"
if not VERIFY_SIGNATURE:
    print("[security] VERIFY_SIGNATURE=false: webhooks are NOT verified.")

app = FastAPI()
background: set[asyncio.Task] = set()  # keep references so running transcriptions are not collected
handled: set[str] = set()  # recording IDs already queued, so a repeated callback is not transcribed twice


async def webhook_params(request: Request) -> dict:
    """Vobiz webhooks are form-encoded on POST and query-string on GET."""
    params = dict(request.query_params)
    if request.method == "POST":
        params.update(parse_qsl((await request.body()).decode(errors="replace")))
    return params


def signature_ok(request: Request) -> bool:
    """Check X-Vobiz-Signature-V3 = base64(HMAC-SHA256(auth_token, url + "." + nonce)).

    Vobiz signs the URL it called with the query string removed, plus a nonce. The body is not
    covered. Behind a tunnel request.url is the internal address, so rebuild the public URL.
    """
    url = f"https://{PUBLIC_HOSTNAME}{request.url.path}"
    signature = request.headers.get("x-vobiz-signature-v3", "")
    nonce = request.headers.get("x-vobiz-signature-v3-nonce", "")
    if not signature or not nonce:
        print(f"[security] no signature headers on {url}")
        return False
    expected = base64.b64encode(hmac.new(VOBIZ_AUTH_TOKEN.encode(), f"{url}.{nonce}".encode(), "sha256").digest())
    return hmac.compare_digest(signature.encode("utf-8", "replace"), expected)


def rejected(request: Request) -> Response | None:
    if VERIFY_SIGNATURE and not signature_ok(request):
        print(f"[security] rejected {request.url.path}: invalid Vobiz signature")
        return Response(status_code=403, content="Invalid Vobiz signature")
    return None


def url(path: str) -> str:
    return escape(f"https://{PUBLIC_HOSTNAME}{path}", quote=True)


@app.api_route("/answer", methods=["GET", "POST"])
async def answer(request: Request) -> Response:
    if (denied := rejected(request)) is not None:
        return denied
    params = await webhook_params(request)
    print(f"[call] answer: call {params.get('CallUUID')} from {params.get('From')} to {params.get('To')}")

    if DIAL_NUMBER:
        # Two-party: recordSession="true" records the whole call, bridged audio included, until
        # it hangs up. Place it before <Dial> so the recording starts before the bridge.
        # Caller ID must be a number on your Vobiz account.
        caller_id = params.get("To") if params.get("Direction", "inbound") == "inbound" else params.get("From")
        body = f"""<Record recordSession="true" redirect="false" playBeep="false" fileFormat="mp3"
          callbackUrl="{url('/recording-ready')}" callbackMethod="POST"/>
  <Speak>This call is recorded and transcribed.</Speak>
  <Dial callerId="{escape(caller_id or '', quote=True)}"><Number>{escape(DIAL_NUMBER)}</Number></Dial>"""
    else:
        # Voicemail: record one message. It ends on silence (timeout), on the # key, or at
        # maxLength. Vobiz calls the action URL as the recording stops; redirect="false" means
        # that request cannot change the call flow, so the <Speak> after it still plays. The
        # finished file arrives later, on callbackUrl.
        body = f"""<Speak>Please leave a message after the beep. Press the hash key when you are done.</Speak>
  <Record maxLength="{MAX_LENGTH}" timeout="10" finishOnKey="#" playBeep="true" fileFormat="mp3" redirect="false"
          action="{url('/recording-action')}" method="POST"
          callbackUrl="{url('/recording-ready')}" callbackMethod="POST"/>
  <Speak>Thank you. Goodbye.</Speak>
  <Hangup/>"""
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n  {body}\n</Response>'
    return Response(content=xml, media_type="application/xml")


@app.post("/recording-action")
async def recording_action(request: Request) -> Response:
    if (denied := rejected(request)) is not None:
        return denied
    params = await webhook_params(request)
    print(f"[recording] stopped: {params.get('RecordingID')} on call {params.get('CallUUID')}, "
          f"file not ready yet")
    # With redirect="false" Vobiz ignores this response, but it must still be a valid,
    # empty document.
    return Response(content="<Response></Response>", media_type="application/xml")


@app.post("/recording-ready")
async def recording_ready(request: Request) -> Response:
    if (denied := rejected(request)) is not None:
        return denied
    params = await webhook_params(request)
    recording_id = params.get("RecordingID", "")
    duration_ms = params.get("RecordingDurationMs") or ""
    print(f"[recording] ready: {recording_id} ({params.get('RecordingDuration')} s) on call {params.get('CallUUID')}")
    if params.get("Event", "RecordStop") != "RecordStop" or not recording_id or recording_id in handled:
        return Response(status_code=200)
    if duration_ms == "0":
        print(f"[recording] {recording_id} is empty: no audio was captured, nothing to transcribe")
        return Response(status_code=200)
    handled.add(recording_id)
    # Answer straight away and do the slow part afterwards, so the webhook never times out.
    # The URL in the webhook is not used; transcribe.py looks the recording up by ID.
    task = asyncio.create_task(transcribe_safely(recording_id))
    background.add(task)
    task.add_done_callback(background.discard)
    return Response(status_code=200)


async def transcribe_safely(recording_id: str) -> None:
    try:
        await transcribe_recording(recording_id)
    except Exception as exc:
        print(f"[error] could not transcribe {recording_id}: {describe_error(exc)}")


@app.post("/hangup")
async def hangup(request: Request) -> Response:
    if (denied := rejected(request)) is not None:
        return denied
    params = await webhook_params(request)
    print(f"[hangup] call {params.get('CallUUID')} ended: {params.get('HangupCause')}, {params.get('Duration')}s")
    return Response(status_code=200)


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        {
            "answer_url": f"https://{PUBLIC_HOSTNAME}/answer",
            "mode": "two-party" if DIAL_NUMBER else "voicemail",
            "model": os.getenv("DG_STT_MODEL", "nova-3"),
            "webhook_signature_checked": VERIFY_SIGNATURE,
        }
    )


if __name__ == "__main__":
    # Equivalent to: uvicorn app:app --port 5050
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=HTTP_PORT)

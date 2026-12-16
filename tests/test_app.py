"""Offline checks: answer documents, signature guard, and the credential-safe download path."""

import base64
import hashlib
import hmac
import os
import sys

from fastapi.testclient import TestClient

os.environ.update(
    DEEPGRAM_API_KEY="test-key",
    PUBLIC_HOSTNAME="rec.example.com",
    VOBIZ_AUTH_ID="MA_TEST",
    VOBIZ_AUTH_TOKEN="token-for-tests",
    VERIFY_SIGNATURE="true",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app as app_module  # noqa: E402
import transcribe  # noqa: E402

client = TestClient(app_module.app)


def signed(path: str, nonce: str = "12345678901234567890") -> dict:
    digest = hmac.new(b"token-for-tests", f"https://rec.example.com{path}.{nonce}".encode(), hashlib.sha256).digest()
    return {"X-Vobiz-Signature-V3": base64.b64encode(digest).decode(), "X-Vobiz-Signature-V3-Nonce": nonce}


def test_voicemail_document_records_one_message():
    r = client.post("/answer", data={"CallUUID": "c1"}, headers=signed("/answer"))
    assert r.status_code == 200
    assert "<Record " in r.text and 'finishOnKey="#"' in r.text and 'redirect="false"' in r.text
    assert 'callbackUrl="https://rec.example.com/recording-ready"' in r.text
    assert 'action="https://rec.example.com/recording-action"' in r.text
    assert "<Hangup/>" in r.text


def test_two_party_document_records_the_session_before_dialing(monkeypatch):
    monkeypatch.setattr(app_module, "DIAL_NUMBER", "+919999999999")
    r = client.post("/answer", data={"From": "+918000000001", "Direction": "outbound"}, headers=signed("/answer"))
    assert 'recordSession="true"' in r.text
    assert r.text.index("<Record") < r.text.index("<Dial")
    assert '<Dial callerId="+918000000001"><Number>+919999999999</Number></Dial>' in r.text


def test_unsigned_webhooks_are_rejected():
    assert client.post("/answer").status_code == 403
    assert client.post("/recording-ready", data={"RecordingID": "r1"}).status_code == 403


def test_recording_action_returns_an_empty_document():
    r = client.post("/recording-action", data={"RecordingID": "r1"}, headers=signed("/recording-action"))
    assert r.status_code == 200 and r.text == "<Response></Response>"


def test_recording_ready_transcribes_by_id(monkeypatch):
    seen = []

    async def fake(recording_id):
        seen.append(recording_id)

    monkeypatch.setattr(app_module, "transcribe_recording", fake)
    r = client.post(
        "/recording-ready",
        data={"Event": "RecordStop", "RecordingID": "rec-42", "RecordUrl": "https://evil.example/x.mp3"},
        headers=signed("/recording-ready"),
    )
    assert r.status_code == 200
    assert seen == ["rec-42"]  # the ID is used; the URL in the webhook is ignored


def test_only_vobiz_https_hosts_get_credentials():
    assert transcribe.vobiz_host("https://media.vobiz.ai/r/1.mp3")
    assert transcribe.vobiz_host("https://vobiz.ai/x")
    assert not transcribe.vobiz_host("http://media.vobiz.ai/r/1.mp3")
    assert not transcribe.vobiz_host("https://vobiz.ai.evil.example/x")
    assert not transcribe.vobiz_host("https://evilvobiz.ai/x")


def test_download_drops_credentials_on_a_redirect_off_vobiz(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, status, location=None, content=b""):
            self.status_code, self.content = status, content
            self.headers = {"Location": location} if location else {}
            self.is_redirect = location is not None

        def raise_for_status(self):
            pass

    def fake_get(url, headers=None, allow_redirects=True, timeout=None):
        calls.append((url, dict(headers or {})))
        if url.startswith("https://media.vobiz.ai"):
            return Resp(302, location="https://storage.example.com/signed.mp3")
        return Resp(200, content=b"ID3audio")

    monkeypatch.setattr(transcribe.requests, "get", fake_get)
    assert transcribe.download("https://media.vobiz.ai/rec.mp3") == b"ID3audio"
    assert "X-Auth-Token" in calls[0][1]
    assert calls[1][0] == "https://storage.example.com/signed.mp3" and calls[1][1] == {}


def test_container_is_read_from_the_bytes():
    assert transcribe.container(b"RIFF\x00\x00\x00\x00WAVEfmt ") == "wav"
    assert transcribe.container(b"ID3\x04\x00") == "mp3"
    assert transcribe.container(b"\xff\xfb\x90\x00") == "mp3"
    assert transcribe.container(b"hello") == "unknown"


def test_format_transcript_prefers_utterances():
    result = {"results": {"utterances": [{"start": 1.2, "speaker": 1, "transcript": "Hi there."}]}}
    assert transcribe.format_transcript(result) == "[   1.2s] speaker 1: Hi there."


def test_empty_recordings_and_repeated_callbacks_are_not_transcribed(monkeypatch):
    seen = []

    async def fake(recording_id):
        seen.append(recording_id)

    monkeypatch.setattr(app_module, "transcribe_recording", fake)
    empty = {"Event": "RecordStop", "RecordingID": "rec-empty", "RecordingDurationMs": "0"}
    client.post("/recording-ready", data=empty, headers=signed("/recording-ready"))
    ok = {"Event": "RecordStop", "RecordingID": "rec-once", "RecordingDurationMs": "4100"}
    client.post("/recording-ready", data=ok, headers=signed("/recording-ready"))
    client.post("/recording-ready", data=ok, headers=signed("/recording-ready"))
    assert seen == ["rec-once"]


def test_stereo_recordings_are_labelled_by_channel():
    result = {"results": {"channels": [{}, {}], "utterances": [
        {"start": 4.2, "channel": 1, "transcript": "Connecting you now."},
        {"start": 0.5, "channel": 0, "transcript": "Hi, I need help."},
    ]}}
    assert transcribe.format_transcript(result) == (
        "[   0.5s] caller: Hi, I need help.\n[   4.2s] callee: Connecting you now."
    )

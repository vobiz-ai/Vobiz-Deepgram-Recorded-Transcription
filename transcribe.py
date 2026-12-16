"""
Transcribe Vobiz call recordings with Deepgram's pre-recorded speech-to-text API.

Used two ways:
  * by app.py, the moment Vobiz reports that a recording is ready;
  * from the command line, for recordings already in your account:

        python transcribe.py 0b4f0c1e-...              # one or more recording IDs
        python transcribe.py --latest 3                # the newest three recordings
        python transcribe.py --file voicemail.mp3      # a file on disk

Each transcript prints to the console and is saved to transcripts/<recording_id>.txt, with
the full Deepgram response beside it as .json.

Recording files are not public links. They need your Auth ID and Auth Token, so this module
looks each recording up by ID through the Vobiz API and downloads the exact recording_url it
returns. Credentials are only ever sent to vobiz.ai hosts, never to a URL taken from a webhook.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from deepgram import AsyncDeepgramClient
from dotenv import load_dotenv

load_dotenv()

API_BASE = "https://api.vobiz.ai/api/v1"
VOBIZ_AUTH_ID = os.getenv("VOBIZ_AUTH_ID", "").strip()
VOBIZ_AUTH_TOKEN = os.getenv("VOBIZ_AUTH_TOKEN", "").strip()
DG_STT_MODEL = os.getenv("DG_STT_MODEL", "nova-3")
DG_LANGUAGE = os.getenv("DG_LANGUAGE", "en")  # "multi" handles Hindi-English code-switching
# Words Nova-3 should listen out for: brand names, product names, jargon. Comma-separated.
DG_KEYTERMS = [term.strip() for term in os.getenv("DG_KEYTERMS", "").split(",") if term.strip()]
TRANSCRIPTS = Path(os.getenv("TRANSCRIPTS_DIR", "transcripts"))


def vobiz_host(url: str) -> bool:
    """True only for https URLs on vobiz.ai or one of its subdomains."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "vobiz.ai" or host.endswith(".vobiz.ai"))


def auth_headers() -> dict:
    if not VOBIZ_AUTH_ID or not VOBIZ_AUTH_TOKEN:
        raise SystemExit("Set VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN in .env")
    return {"X-Auth-ID": VOBIZ_AUTH_ID, "X-Auth-Token": VOBIZ_AUTH_TOKEN}


def get_recording(recording_id: str, attempts: int = 3) -> dict:
    """Fetch a recording's metadata. Retries briefly in case the record trails the callback."""
    url = f"{API_BASE}/Account/{VOBIZ_AUTH_ID}/Recording/{recording_id}/"
    for attempt in range(attempts):
        response = requests.get(url, headers=auth_headers(), timeout=30)
        if response.status_code == 200:
            return response.json()
        if response.status_code != 404 or attempt == attempts - 1:
            raise RuntimeError(f"recording {recording_id}: HTTP {response.status_code} {response.text[:200]}")
        time.sleep(1 + attempt)
    raise RuntimeError(f"recording {recording_id} not found")


def latest_recordings(count: int) -> list[str]:
    url = f"{API_BASE}/Account/{VOBIZ_AUTH_ID}/Recording/"
    response = requests.get(url, headers=auth_headers(), params={"limit": count}, timeout=30)
    response.raise_for_status()
    return [r["recording_id"] for r in response.json().get("objects", [])]


def download(url: str) -> bytes:
    """Download a recording file, following redirects by hand.

    requests keeps custom headers such as X-Auth-Token across redirects, even to another host.
    Following them ourselves means the token goes to vobiz.ai and nowhere else; a redirect to
    storage is fetched without it.
    """
    for _ in range(5):
        headers = auth_headers() if vobiz_host(url) else {}
        response = requests.get(url, headers=headers, allow_redirects=False, timeout=120)
        if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
            url = urljoin(url, response.headers["Location"])
            continue
        response.raise_for_status()
        return response.content
    raise RuntimeError("too many redirects downloading the recording")


def container(audio: bytes) -> str:
    """Name the real container from its first bytes. The extension and recording_format can
    disagree with what is actually inside, so do not trust either."""
    if audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return "wav"
    if audio[:3] == b"ID3" or (len(audio) > 1 and audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0):
        return "mp3"
    return "unknown"


async def transcribe_audio(audio: bytes) -> dict:
    """Send the file to Deepgram's pre-recorded API. Deepgram reads the container itself."""
    if not audio:
        raise RuntimeError("the recording is empty: no audio was captured")
    client = AsyncDeepgramClient(api_key=os.environ["DEEPGRAM_API_KEY"])
    response = await client.listen.v1.media.transcribe_file(
        request=audio,
        model=DG_STT_MODEL,
        language=DG_LANGUAGE,
        smart_format=True,  # punctuation, capitalisation, formatted numbers and dates
        multichannel=True,  # Vobiz call recordings are stereo: one side of the call per channel
        diarize=True,       # label speakers within a channel, such as a conference
        utterances=True,    # split into turns with start and end times
        **({"keyterm": DG_KEYTERMS} if DG_KEYTERMS else {}),
    )
    return response.model_dump(mode="json")


# In a Vobiz call recording, channel 0 is the person on the recorded leg (the caller, for a call
# to your number) and channel 1 is everything played to them: prompts and the person they were
# connected to. The same labels as the live STT app.
CHANNEL_LABELS = {0: "caller", 1: "callee"}


def format_transcript(result: dict) -> str:
    """One line per turn, in time order, labelled by channel (or speaker, for a mono file)."""
    results = result.get("results") or {}
    channels = results.get("channels") or [{}]
    utterances = sorted(results.get("utterances") or [], key=lambda u: u["start"])
    if utterances:
        lines = []
        for u in utterances:
            if len(channels) > 1:
                who = CHANNEL_LABELS.get(u.get("channel", 0), f"channel {u.get('channel')}")
            else:
                who = f"speaker {u.get('speaker', 0)}"
            lines.append(f"[{u['start']:6.1f}s] {who}: {u['transcript']}")
        return "\n".join(lines)
    return "\n".join(c.get("alternatives", [{}])[0].get("transcript", "") for c in channels)


def describe_error(exc: Exception) -> str:
    """A short, safe description: the SDK's own str() includes every Deepgram response header."""
    status, body = getattr(exc, "status_code", None), getattr(exc, "body", None)
    if status is not None:
        return f"Deepgram HTTP {status}: {body}"
    return f"{type(exc).__name__}: {exc}"


def save(name: str, result: dict, text: str) -> Path:
    TRANSCRIPTS.mkdir(exist_ok=True)
    (TRANSCRIPTS / f"{name}.json").write_text(json.dumps(result, indent=2))
    path = TRANSCRIPTS / f"{name}.txt"
    path.write_text(text + "\n")
    return path


async def transcribe_recording(recording_id: str) -> str:
    """Look up a Vobiz recording, download it, transcribe it, and save the transcript."""
    meta = await asyncio.to_thread(get_recording, recording_id)
    url = meta.get("recording_url", "")
    if not vobiz_host(url):
        raise RuntimeError(f"recording {recording_id} has an unexpected URL host: {urlparse(url).hostname!r}")
    audio = await asyncio.to_thread(download, url)
    print(f"[recording] {recording_id}: {len(audio) / 1024:.0f} KB {container(audio)}, "
          f"{float(meta.get('recording_duration_ms') or 0) / 1000:.1f} s, call {meta.get('call_uuid')}")
    result = await transcribe_audio(audio)
    text = format_transcript(result)
    path = save(recording_id, result, text)
    print(f"[transcript] {recording_id} (saved to {path}):\n{text}\n")
    return text


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("recording_ids", nargs="*", help="Vobiz recording IDs")
    parser.add_argument("--latest", type=int, metavar="N", help="transcribe the newest N recordings")
    parser.add_argument("--file", type=Path, help="transcribe a local audio file instead")
    args = parser.parse_args()

    if args.file:
        audio = args.file.read_bytes()
        result = await transcribe_audio(audio)
        text = format_transcript(result)
        path = save(args.file.stem, result, text)
        print(f"[transcript] {args.file} (saved to {path}):\n{text}")
        return

    ids = list(args.recording_ids)
    if args.latest:
        ids += latest_recordings(args.latest)
    if not ids:
        parser.print_help()
        sys.exit(1)
    failed = 0
    for recording_id in ids:
        try:
            await transcribe_recording(recording_id)
        except Exception as exc:
            failed += 1
            print(f"[error] {recording_id}: {describe_error(exc)}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

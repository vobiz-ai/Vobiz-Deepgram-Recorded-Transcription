# Vobiz and Deepgram recorded call transcription

Record a Vobiz phone call and transcribe the recording with Deepgram when the call ends.

This guide walks through post-call transcription: a call is recorded by Vobiz, Vobiz tells your server when the recording is ready, and your server fetches the file through the Vobiz Recordings API and sends it to Deepgram's pre-recorded speech-to-text API. The transcript comes back split into turns, labelled by side of the call and timestamped, and is saved next to the full Deepgram response.

It ships with two recording modes, a voicemail box and a recorded call between two people, plus a command-line tool that transcribes recordings already in your account.

## How it works

```mermaid
flowchart LR
    Caller(["Caller"])
    Vobiz["Vobiz"]
    Server["FastAPI server"]
    API["Vobiz Recordings API"]
    STT["Deepgram pre-recorded STT (Nova-3)"]
    Out["Transcript (console + transcripts/)"]

    Caller -->|PSTN| Vobiz
    Vobiz -->|"Record element, then RecordStop webhook"| Server
    Server -->|"GET /Recording/{id}/ + download (Auth ID, Auth Token)"| API
    Server -->|"audio file"| STT
    STT -->|"words, channels, utterances"| Server
    Server --> Out
```

1. `/answer` returns a `<Record>` element, so Vobiz records the call.
2. When the recording is complete, Vobiz posts `RecordStop` with the `RecordingID` to `/recording-ready`.
3. The app answers at once, then looks the recording up by ID through the Vobiz API and downloads the exact `recording_url` it returns.
4. The file goes to Deepgram with `multichannel` and `utterances` on, and the transcript prints and is saved.

## Which Vobiz and Deepgram integration do you need?

| You want to… | Use | VobizXML |
| --- | --- | --- |
| Transcribe a call after it ends, from the recording | **This guide** | `<Record>` |
| Transcribe a call in real time while it happens | [Vobiz and Deepgram STT](https://github.com/vobiz-ai/Vobiz-Deepgram-STT) | `<Stream bidirectional="false">` |
| Play generated speech into a call | [Vobiz and Deepgram TTS](https://github.com/vobiz-ai/Vobiz-Deepgram-TTS) | `<Stream bidirectional="true">` |
| Hold a two-way conversation (STT + LLM + TTS in one socket) | [Vobiz and Deepgram Voice Agent](https://github.com/vobiz-ai/Vobiz-Deepgram-Voice-Agent) | `<Stream bidirectional="true">` |

Choose post-call transcription when you need the most accurate full transcript for QA, compliance, CRM notes or analytics, and do not need the words while the call is still live.

## Before you begin

- A **Vobiz** account with a voice number, and its **Auth ID** and **Auth Token** (console.vobiz.ai). The token is required: recording files are not public links.
- A **Deepgram** API key. [Sign up free](https://console.deepgram.com/signup) and you start with credits.
- **Python 3.10 or later.**
- A tunnel so Vobiz can reach your laptop, such as [ngrok](https://ngrok.com/download) or `cloudflared`.

## Step 1: set up the project

```bash
git clone https://github.com/vobiz-ai/Vobiz-Deepgram-Recorded-Transcription.git
cd Vobiz-Deepgram-Recorded-Transcription
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt        # fastapi, uvicorn, deepgram-sdk, python-dotenv, requests
cp .env.example .env
```

```bash
DEEPGRAM_API_KEY=...
VOBIZ_AUTH_ID=MA_XXXXXXXX
VOBIZ_AUTH_TOKEN=...
PUBLIC_HOSTNAME=your-host.ngrok-free.app   # the public host Vobiz reaches, no scheme
```

## Step 2: record the call with `<Record>`

**Voicemail (default).** Prompt the caller, record one message, hang up. The recording ends on 10 seconds of silence, on the `#` key, or at `MAX_RECORDING_SECONDS`.

```xml
<Response>
  <Speak>Please leave a message after the beep. Press the hash key when you are done.</Speak>
  <Record maxLength="120" timeout="10" finishOnKey="#" playBeep="true" fileFormat="mp3" redirect="false"
          action="https://YOUR_HOST/recording-action" method="POST"
          callbackUrl="https://YOUR_HOST/recording-ready" callbackMethod="POST"/>
  <Speak>Thank you. Goodbye.</Speak>
  <Hangup/>
</Response>
```

**A call between two people.** Set `DIAL_NUMBER` and the whole call is recorded while `<Dial>` connects the caller to that number:

```xml
<Response>
  <Record recordSession="true" redirect="false" playBeep="false" fileFormat="mp3"
          callbackUrl="https://YOUR_HOST/recording-ready" callbackMethod="POST"/>
  <Speak>This call is recorded and transcribed.</Speak>
  <Dial callerId="+91XXXXXXXXXX"><Number>+91YYYYYYYYYY</Number></Dial>
</Response>
```

- **`action` and `callbackUrl` are different stages.** Vobiz requests `action` as the recording stops; `callbackUrl` receives `RecordStop` once the file is ready. Only `callbackUrl` has the finished recording.
- **`redirect="false"`** means the `action` URL cannot change the call flow, so the `<Speak>` after `<Record>` still plays. Its handler must still return an empty `<Response></Response>`.
- **`recordSession="true"`** goes before `<Dial>` so the recording starts before the bridge, and runs until the call hangs up.
- **Announce recording** where the law requires it (two-party-consent regions, TRAI rules in India). The prompts above do that.

## Step 3: react to `RecordStop`

```python
@app.post("/recording-ready")
async def recording_ready(request: Request) -> Response:
    params = await webhook_params(request)
    recording_id = params.get("RecordingID", "")
    if params.get("RecordingDurationMs") == "0":
        return Response(status_code=200)                       # nothing was captured
    if params.get("Event", "RecordStop") == "RecordStop" and recording_id not in handled:
        handled.add(recording_id)
        asyncio.create_task(transcribe_safely(recording_id))   # slow work after we answer
    return Response(status_code=200)
```

- **Answer straight away** and do the slow part afterwards, so the webhook never times out.
- **Skip empty recordings.** A recording that captured nothing reports `RecordingDurationMs=0`, and its file is 0 bytes.
- **Transcribe each recording once,** even if the callback is delivered again.
- **A callback your server misses is not resent.** If the app was down when a recording finished, pick it up afterwards with `python transcribe.py --latest 5`.

## Step 4: fetch the recording through the Vobiz API

Recording files need your `X-Auth-ID` and `X-Auth-Token` headers. `transcribe.py` never trusts a URL taken from a webhook: it looks the recording up by ID and downloads the `recording_url` the API returns, after checking that it is an https URL on `vobiz.ai`.

```python
meta = requests.get(f"{API_BASE}/Account/{AUTH_ID}/Recording/{recording_id}/",
                    headers={"X-Auth-ID": AUTH_ID, "X-Auth-Token": AUTH_TOKEN}).json()
audio = download(meta["recording_url"])   # follows redirects by hand
```

Two details save a debugging session:

- **Follow redirects yourself.** `requests` keeps custom headers such as `X-Auth-Token` across a redirect, even to another host. `download()` follows each hop by hand and sends the credentials only to `vobiz.ai` hosts.
- **Check the real container.** `recording_format`, the file extension and the content type can disagree with the bytes inside. `container()` reads the first bytes (`RIFF....WAVE` or an MP3 frame header). Deepgram detects the container itself, so either works.

## Step 5: transcribe with Deepgram

```python
response = await dg_client.listen.v1.media.transcribe_file(
    request=audio,
    model="nova-3",
    language="en",
    smart_format=True,   # punctuation, capitalisation, formatted numbers and dates
    multichannel=True,   # Vobiz call recordings are stereo: one side of the call per channel
    diarize=True,        # label speakers within a channel, such as a conference
    utterances=True,     # split into turns with start and end times
    keyterm=["Vobiz"],   # optional: words Nova-3 should listen out for (DG_KEYTERMS)
)
```

A Vobiz call recording is stereo. Channel 0 is the person on the recorded leg (the caller, for a call to your number) and channel 1 is everything played to them: your prompts and the person they were connected to. With `multichannel=True` Deepgram transcribes each channel on its own, so people talking over each other are both kept. Mixed down to one channel, the louder voice wins and the other is lost. A mono file (some voicemails) is labelled by speaker instead.

`format_transcript()` prints the turns in time order, and the full response is saved as JSON for anything else you want from it. A recorded two-party call:

```text
[hangup] call 914af325-... ended: NORMAL_CLEARING, 11s
[recording] ready: f209aa81-... (10 s) on call 914af325-...
[recording] f209aa81-...: 42 KB mp3, 10.1 s, call 914af325-...
[transcript] f209aa81-... (saved to transcripts/f209aa81-....txt):
[   0.0s] callee: This call is recorded and transcribed.
[   2.2s] caller: Hello. This message is being synthesized in real time by Deepgram and streamed into your call through Vobiz.
[   4.2s] callee: Start speaking and watch the transcript appear in your server console.
[   8.2s] caller: Thanks for listening. Goodbye.
```

The transcript was saved about a second and a half after Vobiz reported the recording ready. Run the app and `transcribe.py` with the same `.env`, so settings such as `DG_KEYTERMS` match and the two give the same text.

## Step 6: run and test

```bash
python app.py                    # serves on 127.0.0.1:5050
ngrok http 127.0.0.1:5050        # in another terminal; put the forwarding host in .env PUBLIC_HOSTNAME
```

In the Vobiz console, go to **Voice Applications → Create application**, set the answer URL to `https://YOUR_HOST/answer` and the hangup URL to `https://YOUR_HOST/hangup` (both `POST`), and attach your number under **Attached Numbers → Attach number**. Call the number and leave a message; the transcript appears a few seconds after you hang up.

For an outbound call instead, set `FROM_NUMBER` and run `python call.py --to +91XXXXXXXXXX`.

## Transcribe recordings you already have

`transcribe.py` works on its own, for any recording in your account:

```bash
python transcribe.py 0b4f0c1e-...           # one or more recording IDs
python transcribe.py --latest 5             # the newest five recordings
python transcribe.py --file voicemail.mp3   # a local file
```

Offline unit tests: `pip install pytest httpx && python -m pytest -q`.

## Secure the endpoints

Every webhook is checked against the `X-Vobiz-Signature-V3` header, `base64(HMAC-SHA256(auth_token, url + "." + nonce))` over the URL Vobiz called. The app always has the token, because it downloads recordings with it, so the check is on by default. Set `VERIFY_SIGNATURE=false` only for local experiments.

Even a forged `RecordStop` cannot point the app at another server: the recording is looked up by ID through the Vobiz API, and credentials are only ever sent to `vobiz.ai`.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DEEPGRAM_API_KEY` | required | Deepgram key |
| `VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN` | required | Recordings API, downloads and webhook signatures |
| `PUBLIC_HOSTNAME` | required (server) | Public host Vobiz reaches, no scheme |
| `HTTP_PORT` | `5050` | Local port |
| `DG_STT_MODEL` | `nova-3` | Deepgram model |
| `DG_LANGUAGE` | `en` | Language; `multi` for Hindi-English code-switching |
| `DG_KEYTERMS` | empty | Comma-separated words to boost, such as brand names |
| `DIAL_NUMBER` | empty | Set to record a call between two people instead of a voicemail |
| `MAX_RECORDING_SECONDS` | `120` | Voicemail length cap |
| `TRANSCRIPTS_DIR` | `transcripts` | Where transcripts are written |
| `VERIFY_SIGNATURE` | `true` | Webhook signature checks |
| `FROM_NUMBER`, `TO_NUMBER` | empty | Used by `call.py` only |

## Go further

- **Summaries, topics and sentiment.** Add `summarize="v2"`, `topics=True` or `sentiment=True` to `transcribe_file` for [audio intelligence](https://developers.deepgram.com/docs/audio-intelligence) on the same request.
- **Redact sensitive data.** `redact=["pci", "ssn"]` removes card numbers and similar from the transcript.
- **Push it where it is needed.** Post the transcript to your CRM or helpdesk against the `CallUUID`, or store it with the recording ID.
- **Live and post-call together.** Run the [real-time STT](https://github.com/vobiz-ai/Vobiz-Deepgram-STT) app during the call for live captions, and this one afterwards for the record of truth.

## Resources

- [Vobiz `<Record>` element](https://www.vobiz.ai/docs/xml/record)
- [Download a Vobiz recording](https://www.vobiz.ai/docs/recording/download-recording) and [the Recording object](https://www.vobiz.ai/docs/recording/recording-object)
- [Deepgram pre-recorded audio](https://developers.deepgram.com/docs/pre-recorded-audio), [multichannel](https://developers.deepgram.com/docs/multichannel), [diarization](https://developers.deepgram.com/docs/diarization) and [utterances](https://developers.deepgram.com/docs/utterances)

## License

MIT. See [LICENSE](LICENSE).

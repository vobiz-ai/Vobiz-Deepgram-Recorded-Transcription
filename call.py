"""
Place an outbound Vobiz call that app.py records and then transcribes.

    python call.py --to +919XXXXXXXXX
    python call.py --to +919XXXXXXXXX --dry-run      # print the request, place no call

Start `python app.py` and your tunnel first: Vobiz fetches the answer URL the moment the
callee picks up. Without DIAL_NUMBER, the person you call hears the voicemail prompt and their
message is recorded. With DIAL_NUMBER set in app.py's environment, they are connected to
DIAL_NUMBER and the whole call is recorded. Either way the transcript appears once Vobiz
reports the recording is ready.
Inbound calls need none of this: attach your number to a Vobiz application whose answer URL
is https://PUBLIC_HOSTNAME/answer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = "https://api.vobiz.ai/api/v1"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--to", default=os.getenv("TO_NUMBER", ""), help="number to call, E.164")
    parser.add_argument("--from", dest="from_", default=os.getenv("FROM_NUMBER", ""), help="a number on your Vobiz account")
    parser.add_argument("--dry-run", action="store_true", help="print the request without placing the call")
    args = parser.parse_args()

    auth_id, auth_token = os.getenv("VOBIZ_AUTH_ID", ""), os.getenv("VOBIZ_AUTH_TOKEN", "")
    host = os.getenv("PUBLIC_HOSTNAME", "").removeprefix("https://").rstrip("/")
    missing = [name for name, value in (("VOBIZ_AUTH_ID", auth_id), ("VOBIZ_AUTH_TOKEN", auth_token),
                                        ("PUBLIC_HOSTNAME", host), ("--to or TO_NUMBER", args.to),
                                        ("--from or FROM_NUMBER", args.from_)) if not value]
    if missing:
        sys.exit("Set " + ", ".join(missing))

    payload = {
        "from": args.from_,
        "to": args.to,
        "answer_url": f"https://{host}/answer",
        "answer_method": "POST",
        "hangup_url": f"https://{host}/hangup",
        "hangup_method": "POST",
    }
    print(json.dumps(payload, indent=2))
    if args.dry_run:
        return

    response = requests.post(
        f"{API_BASE}/Account/{auth_id}/Call/",
        json=payload,
        headers={"X-Auth-ID": auth_id, "X-Auth-Token": auth_token},
        timeout=30,
    )
    print(f"HTTP {response.status_code}: {response.text[:500]}")
    # 401: wrong credentials. 402: no balance. "from number not owned": use a number on this account.
    if response.status_code >= 400:
        sys.exit(1)


if __name__ == "__main__":
    main()

import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv


def notify_discord(message: str, project_root: Path | None = None) -> bool:
    if project_root is not None:
        load_dotenv(project_root / ".env", override=False)

    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return False

    try:
        response = requests.post(
            webhook_url,
            params={"wait": "true"},
            json={"content": message, "allowed_mentions": {"parse": []}},
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException:
        print("Discord notification failed.", file=sys.stderr)
        return False
    return True

"""Discord webhook notifications. The webhook URL is a secret: it lives only in .env
(DISCORD_WEBHOOK_URL) and is never printed or logged, including in error messages
(requests exceptions embed the URL, so only the exception TYPE or the HTTP status is reported).
"""
import os

from dotenv import load_dotenv

from .config import ROOT

DISCORD_LIMIT = 2000  # Discord message content limit (characters)


def webhook_url() -> str | None:
    load_dotenv(ROOT / ".env")
    url = (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
    return url or None


def build_payload(text: str) -> dict:
    if len(text) > DISCORD_LIMIT:
        text = text[: DISCORD_LIMIT - 20].rstrip() + "\n... (see report)"
    return {"content": text, "allowed_mentions": {"parse": []}}  # never ping @everyone


def send(text: str, url: str | None = None, post=None, attach=None) -> tuple[bool, str]:
    """Post to Discord. Returns (sent, status message). Missing URL = quiet skip, not an error.

    `attach`: optional file path (e.g. the full daily report) uploaded with the message.
    """
    url = url if url is not None else webhook_url()
    if not url:
        return False, "Discord: no DISCORD_WEBHOOK_URL in .env, skipped."
    if post is None:
        import requests
        post = requests.post
    try:
        if attach:
            import json
            from pathlib import Path
            f = Path(attach)
            r = post(url, data={"payload_json": json.dumps(build_payload(text))},
                     files={"files[0]": (f.name, f.read_bytes(), "text/markdown")}, timeout=20)
        else:
            r = post(url, json=build_payload(text), timeout=10)
    except Exception as e:  # noqa: BLE001 - report the type only; messages can contain the URL
        return False, f"Discord: send failed ({type(e).__name__})."
    code = getattr(r, "status_code", 0)
    if 200 <= code < 300:
        return True, "Discord: sent."
    return False, f"Discord: send failed (HTTP {code})."

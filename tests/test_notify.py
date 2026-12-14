import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import notify  # noqa: E402

FAKE_URL = "https://discord.example/api/webhooks/123/SECRET-TOKEN"


def test_missing_url_skips_quietly():
    called = []
    ok, msg = notify.send("hi", url="", post=lambda *a, **k: called.append(1))
    assert not ok and "skipped" in msg and not called


def test_payload_truncates_and_blocks_mentions():
    p = notify.build_payload("x" * 5000)
    assert len(p["content"]) <= notify.DISCORD_LIMIT
    assert p["allowed_mentions"] == {"parse": []}


def test_success_and_http_error():
    sent = {}

    def ok_post(url, json, timeout):
        sent.update(url=url, json=json)
        return SimpleNamespace(status_code=204)

    assert notify.send("hello", url=FAKE_URL, post=ok_post) == (True, "Discord: sent.")
    assert sent["json"]["content"] == "hello"
    ok, msg = notify.send("hello", url=FAKE_URL, post=lambda *a, **k: SimpleNamespace(status_code=404))
    assert not ok and "404" in msg and "SECRET" not in msg


def test_exception_message_never_leaks_url():
    def boom(url, **k):
        raise ConnectionError(f"Max retries exceeded with url: {url}")

    ok, msg = notify.send("hello", url=FAKE_URL, post=boom)
    assert not ok and "SECRET" not in msg and "discord.example" not in msg and "ConnectionError" in msg


def test_attachment_is_uploaded_with_summary(tmp_path):
    f = tmp_path / "2026-12-08.md"
    f.write_text("# report", encoding="utf-8")
    sent = {}

    def ok_post(url, data, files, timeout):
        sent.update(data=data, files=files)
        return SimpleNamespace(status_code=200)

    assert notify.send("summary", url=FAKE_URL, post=ok_post, attach=f) == (True, "Discord: sent.")
    name, body, _ = sent["files"]["files[0]"]
    assert name == "2026-12-08.md" and body == b"# report"
    assert '"summary"' in sent["data"]["payload_json"]

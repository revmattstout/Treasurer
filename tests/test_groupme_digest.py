import time
from types import SimpleNamespace

import pytest

from groupme_digest import digest


def msg(i, ts, name="Ann", text="hi", **kw):
    return {"id": str(i), "created_at": ts, "name": name, "text": text, **kw}


def test_messages_since_stops_at_cutoff_and_returns_oldest_first(monkeypatch):
    now = 1_000_000
    pages = [
        {"messages": [msg(5, now), msg(4, now - 10)]},
        {"messages": [msg(3, now - 20), msg(2, now - 5000)]},
    ]
    calls = []

    def fake_request(method, path, token=None, params=None, body=None):
        calls.append(params)
        return pages[len(calls) - 1]

    monkeypatch.setattr(digest, "_request", fake_request)
    out = digest.messages_since("t", "g1", now - 100)
    assert [m["id"] for m in out] == ["3", "4", "5"]
    assert calls[1]["before_id"] == "4"


def test_messages_since_handles_empty_group(monkeypatch):
    monkeypatch.setattr(digest, "_request", lambda *a, **k: None)
    assert digest.messages_since("t", "g", 0) == []


def test_format_message_variants():
    assert digest.format_message(msg(1, 0, text="  ")) is None
    assert "Ann: hi" in digest.format_message(msg(1, 0))
    m = msg(1, 0, text="", attachments=[{"type": "image"}])
    assert digest.format_message(m).endswith("Ann: [image]")
    assert "(GroupMe) Bob joined" in digest.format_message(msg(1, 0, text="Bob joined", system=True))


def test_split_text_respects_limit():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(60))
    chunks = digest.split_text(text, 1000)
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


def test_main_skips_quiet_groups_and_summarizes(monkeypatch, capsys):
    now = time.time()
    groups = [
        {"id": "1", "name": "Busy", "messages": {"last_message_created_at": now}},
        {"id": "2", "name": "Quiet", "messages": {"last_message_created_at": now - 10 * 86400}},
    ]
    fetched = []

    def fake_request(method, path, token=None, params=None, body=None):
        if path == "/groups":
            return groups if params["page"] == 1 else []
        if path == "/users/me":
            return {"name": "Matt"}
        fetched.append(path)
        if params.get("before_id"):
            return None
        return {"messages": [msg(9, now - 60, text="Can someone bring chairs Sunday?")]}

    seen = {}

    def fake_summarize(transcript, hours, my_name=None):
        seen.update(transcript=transcript, hours=hours, me=my_name)
        return "SUMMARY"

    monkeypatch.setenv("GROUPME_TOKEN", "t")
    monkeypatch.delenv("GROUPME_GROUPS", raising=False)
    monkeypatch.setattr(digest, "load_env_file", lambda: None)
    monkeypatch.setattr(digest, "_request", fake_request)
    monkeypatch.setattr(digest, "summarize", fake_summarize)

    assert digest.main([]) == 0
    assert fetched == ["/groups/1/messages", "/groups/1/messages"]
    assert '<group name="Busy">' in seen["transcript"] and "chairs" in seen["transcript"]
    assert seen["me"] == "Matt"
    assert "SUMMARY" in capsys.readouterr().out


def test_main_requires_token(monkeypatch, capsys):
    monkeypatch.setattr(digest, "load_env_file", lambda: None)
    monkeypatch.delenv("GROUPME_TOKEN", raising=False)
    assert digest.main([]) == 2


def test_summarize_uses_claude_and_handles_refusal(monkeypatch):
    import anthropic

    captured = {}

    class FakeMessages:
        def create(self, **kw):
            captured.update(kw)
            return SimpleNamespace(stop_reason=captured.get("_stop", "end_turn"),
                                   content=[SimpleNamespace(type="text", text=" Done ")])

    class FakeClient:
        def __init__(self, **kw):
            self.beta = SimpleNamespace(messages=FakeMessages())

    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    assert digest.summarize("<group>...</group>", "24", "Matt") == "Done"
    assert captured["model"] == digest.MODEL
    assert "Matt" in captured["messages"][0]["content"]

    FakeMessages.create = lambda self, **kw: SimpleNamespace(stop_reason="refusal", content=[])
    with pytest.raises(digest.DigestError):
        digest.summarize("x", "24")

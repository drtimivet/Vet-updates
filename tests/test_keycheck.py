from datetime import datetime, timezone

from vetpod import keycheck


def test_hint_matches():
    key = "sk-ant-api03-R2Dxxxxxxxxxxxxxxxxx-igAA"
    assert keycheck._hint_matches("sk-ant-api03-R2D...igAA", key)
    assert not keycheck._hint_matches("sk-ant-api03-ZZZ...igAA", key)
    assert not keycheck._hint_matches("", key)


def test_days_left():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert round(keycheck.days_left("2026-12-11T00:00:00Z", now)) == 10


def test_missing_key_is_refused():
    assert keycheck.check_key("")[0] == "refused"


def test_status_mapping(monkeypatch):
    for code, state in [(200, "ok"), (401, "refused"), (403, "refused"), (529, "unknown")]:
        monkeypatch.setattr(keycheck, "_request", lambda *a, c=code, **k: (c, {"error": {"message": "x"}}))
        assert keycheck.check_key("sk-test")[0] == state


def test_alert_comments_existing_issue(monkeypatch):
    calls = []

    def fake(url, headers, method="GET", data=None):
        calls.append((method, url))
        if method == "GET":
            return 200, [{"number": 7, "body": keycheck.MARKER}]
        return 201, {"number": 7}

    monkeypatch.setattr(keycheck, "_request", fake)
    keycheck.GitHub("o/r", "t").alert("boom", "drtimivet")
    assert calls[-1] == ("POST", "https://api.github.com/repos/o/r/issues/7/comments")

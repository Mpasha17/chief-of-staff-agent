from fastapi.testclient import TestClient

from cos_agent.api import create_app
from cos_agent.telegram_bot import format_card, keyboard_spec, parse_callback


def test_run_once_is_idempotent(cos):
    r1 = cos.run_once()
    assert r1["events"] == 12 and r1["tasks"] >= 8
    r2 = cos.run_once()  # cursor advanced: nothing new, nothing duplicated
    assert r2["events"] == 0
    assert len(cos.store.list()) == r1["tasks"]


def test_notify_callback_respects_should_notify(cos):
    pushed = []
    cos.run_once(notify=pushed.append)
    assert pushed and all(t["decision"]["should_notify"] for t in pushed)
    assert all(t["category"] not in {"phishing", "spam"} for t in pushed)


def test_api_approval_flow(cos):
    c = TestClient(create_app(cos))
    assert c.get("/health").json()["status"] == "ok"
    c.post("/run")
    q = c.get("/tasks", params={"state": "awaiting_approval"}).json()
    tid = q[0]["id"]
    assert c.post(f"/tasks/{tid}/edit", json={"draft": "New text"}).json()["draft"] == "New text"
    r = c.post(f"/tasks/{tid}/approve").json()
    assert r["status"] == "sent"
    assert c.post(f"/tasks/{tid}/approve").status_code == 409  # sent -> approved is illegal
    t2 = q[1]["id"]
    assert c.post(f"/tasks/{t2}/reject", json={"reason": "no"}).json()["state"] == "rejected"
    assert c.get("/tasks/nope").status_code == 404
    assert "Needs you today" in c.get("/briefing").json()["markdown"]
    assert c.get("/metrics").json()["telemetry"]["llm_calls"] > 0
    audit = c.get(f"/tasks/{tid}").json()["audit"]
    assert [a["to_state"] for a in audit][-1] == "sent"


def test_api_token(cos):
    cos.settings.api_token = "s3cret"
    c = TestClient(create_app(cos))
    assert c.get("/tasks").status_code == 401
    assert c.get("/tasks", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert c.get("/health").status_code == 200


def test_telegram_card_escapes_html(cos):
    cos.run_once()
    t = cos.store.list("awaiting_approval")[0]
    t["event"]["actor"]["name"] = "<script>x</script>"
    card = format_card(t)
    assert "<script>" not in card and "&lt;script&gt;" in card
    assert t["id"] in card
    ((a, b, c),) = keyboard_spec("abc")
    assert [x[1] for x in (a, b, c)] == ["approve:abc", "edit:abc", "reject:abc"]


def test_parse_callback_validates():
    assert parse_callback("approve:123") == ("approve", "123")
    for bad in ("delete:1", "approve:", "x"):
        try:
            parse_callback(bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_cli_demo_runs(capsys):
    from cos_agent.cli import main

    assert main(["demo", "--llm", "fake"]) == 0
    out = capsys.readouterr().out
    assert "already_sent" in out and "Daily briefing" in out


def test_bot_wires_handlers(monkeypatch, tmp_path):
    import pytest

    te = pytest.importorskip("telegram.ext")
    seen = {}

    def fake_poll(self, *a, **k):
        seen["handlers"] = sum(len(v) for v in self.handlers.values())
        seen["jq"] = self.job_queue is not None

    monkeypatch.setattr(te.Application, "run_polling", fake_poll)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGhIJKlmNoPQRstuVWxyz")
    monkeypatch.setenv("COS_DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.setenv("COS_LLM", "fake")
    from cos_agent.telegram_bot import run_bot

    run_bot()
    assert seen["handlers"] == 7

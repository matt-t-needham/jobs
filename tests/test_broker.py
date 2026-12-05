import json
import socket
import stat
import threading

import pytest

from broker import broker as B
from broker import todos_db as DB

TOKEN = "good"


@pytest.fixture
def broker(tmp_path):
    db = tmp_path / "todos.db"
    conn = DB.connect(db)
    DB.add(conn, "jobs", "Rotate the SECRET-PHRASE-4711 key", DB.MATT)
    conn.close()
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "broker.sock", state_dir=state, aud="aud", team="team", todos_db=db)
    return B.Broker(cfg, verify=lambda tok: tok == TOKEN)


def test_refused_without_a_valid_access_token(broker):
    r = broker.dispatch({"action": "todos", "token": "nope"})
    assert r["status"] == 403
    assert "refused" in (broker.cfg.state_dir / "audit.log").read_text()


@pytest.mark.parametrize("action", ["start", "send", "events", "history", "approve", "stop",
                                    "release", "take_over", "approval_request", "dispatch", "__init__"])
def test_only_listed_actions_run(broker, action):
    """The Open view's actions are gone, and no other method is reachable by name."""
    r = broker.dispatch({"action": action, "token": TOKEN})
    assert r == {"ok": False, "status": 400, "error": "unknown action"}


def test_audit_records_actions_but_never_the_todo_text(broker):
    items = broker.dispatch({"action": "todos", "token": TOKEN})["projects"][0]["items"]
    r = broker.dispatch({"action": "todo_set", "token": TOKEN, "project": "jobs",
                         "todoId": items[0]["id"], "expected": 0, "to": 1})
    assert r["ok"]
    log = (broker.cfg.state_dir / "audit.log").read_text()
    assert "todo_set" in log and "ok=yes" in log
    assert "SECRET-PHRASE" not in log


def test_the_socket_is_owner_only_and_answers_one_request_per_line(broker):
    srv = B._listen(broker.cfg.socket_path, broker)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert stat.S_IMODE(broker.cfg.socket_path.stat().st_mode) & 0o077 == 0
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(str(broker.cfg.socket_path))
            s.sendall(b'{"action": "todos", "token": "good"}\n')
            resp = json.loads(s.makefile("rb").readline())
        assert resp["ok"] and resp["projects"][0]["name"] == "jobs"
    finally:
        srv.shutdown()
        srv.server_close()

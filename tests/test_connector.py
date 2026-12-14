"""The MCP connector speaks JSON-RPC over stdio and explains results to the AI in plain words."""
import io
import json

import pytest

from reach import connector, setupcode


class FakeHub:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def call(self, method, path, payload=None, timeout=150):
        self.calls.append((method, path, payload))
        return self.answer


def converse(messages, hub):
    out = io.StringIO()
    server = connector.Server(hub, out=out)
    server.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in messages)))
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_handshake_and_tool_list():
    replies = converse([
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nope"},
    ], FakeHub({}))
    by_id = {r["id"]: r for r in replies}
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert by_id[1]["result"]["serverInfo"]["name"] == "reach"
    names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert {"reach_machines", "reach_run", "reach_undo", "reach_check", "reach_delete"} <= names
    assert by_id[3]["error"]["code"] == -32601
    assert len(replies) == 3  # the notification gets no reply


def test_unknown_protocol_version_gets_ours():
    replies = converse([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999"}}],
                       FakeHub({}))
    assert replies[0]["result"]["protocolVersion"] == connector.PROTOCOLS[0]


def test_tool_call_sends_the_request_and_explains_the_result():
    hub = FakeHub({"id": 7, "status": "done", "machine_name": "studio", "tool": "run_command",
                   "result": {"exit_code": 0, "stdout": "hi\n", "stderr": "", "seconds": 0.1},
                   "undoable": True, "undo_note": "undo restores the files in /w"})
    replies = converse([{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
        "name": "reach_run", "arguments": {"machine": "studio", "command": "echo hi", "cwd": "/w",
                                           "reason": "say hi"}}}], hub)
    method, path, payload = hub.calls[0]
    assert (method, payload["tool"], payload["machine"]) == ("POST", "run_command", "studio")
    assert payload["reason"] == "say hi"
    assert payload["args"] == {"command": "echo hi", "cwd": "/w"}
    text = replies[0]["result"]["content"][0]["text"]
    assert "hi" in text and "reach_undo(action_id=7)" in text and not replies[0]["result"]["isError"]


@pytest.mark.parametrize("action,expect,is_error", [
    ({"status": "pending"}, "waiting for the owner", False),
    ({"status": "denied", "decided_by": "owner"}, "the owner said no", True),
    ({"status": "denied", "decided_by": "policy", "error": "run actions are switched off"}, "not allowed", True),
    ({"status": "expired"}, "nobody approved", True),
    ({"status": "failed", "error": "that PC is offline"}, "offline", True),
])
def test_every_outcome_is_explained(action, expect, is_error):
    text, err = connector.render({"id": 3, "machine_name": "laptop", "tool": "write_file", **action})
    assert expect in text and err is is_error


def test_hub_errors_become_tool_errors_not_crashes():
    class Down:
        def call(self, *a, **k):
            raise connector.HubError("cannot reach the Reach hub")
    replies = converse([{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "reach_machines", "arguments": {}}}], Down())
    assert replies[0]["result"]["isError"] and "cannot reach" in replies[0]["result"]["content"][0]["text"]


def test_setup_code_round_trip_and_damage():
    code = setupcode.make("https://hub.example:7420/", "tok123")
    assert setupcode.parse(code) == ("https://hub.example:7420", "tok123")
    for bad in ("", "hello", "reach1-!!!", setupcode.PREFIX + "eyJ1IjoiZmlsZTovL3giLCJ0IjoieCJ9"):
        with pytest.raises(ValueError):
            setupcode.parse(bad)

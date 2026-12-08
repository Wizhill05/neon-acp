"""Protocol tests for neon_acp.py with a fake ask-gemini (no browser, no network).

Run: python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "neon_acp.py"

FAKE_ASK = textwrap.dedent("""\
    #!/bin/bash
    # Fake ask-gemini: logs its args, writes activity for its own folder plus one path-less call.
    me=$(basename "$PWD")
    echo "[ask-gemini] args: $*" >&2
    n=$(( $(cat "$NEON_ACP_STATE/n" 2>/dev/null || echo 0) + 1 )); mkdir -p "$NEON_ACP_STATE"; echo $n > "$NEON_ACP_STATE/n"
    echo "[ask-gemini 00:00:00] q$n: opening a new Gemini chat for $PWD" >&2
    echo "[ask-gemini] chat: https://gemini.google.com/app/fake-$me" >&2
    q=$(cat)
    echo "$q" > "$NEON_ACP_STATE/last-question"
    q=$(echo "$q" | tail -n 1)
    sleep 0.3
    L="$NEON_ACP_ACTIVITY"
    echo "{\\"id\\":\\"$me-read\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"start\\",\\"args\\":{\\"path\\":\\"$PWD/x.py\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-read\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"end\\",\\"ok\\":true,\\"preview\\":\\"ok\\"}" >> "$L"
    echo "{\\"id\\":\\"$me-cmd\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"cat $PWD/y\\",\\"cwd\\":\\".\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-bare\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"date\\",\\"cwd\\":\\".\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-inbox\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"gemini-inbox wait $PWD\\"}}" >> "$L"
    echo "{\\"id\\":\\"stray\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"end\\",\\"ok\\":true,\\"preview\\":\\"x\\"}" >> "$L"
    sleep 1.5
    [ "$q" = "fail" ] && { echo "[ask-gemini] error: boom" >&2; exit 3; }
    [ "$q" = "slow" ] && sleep 30
    echo "answer to: $q"
""")


class Agent:
    def __init__(self, env):
        self.p = subprocess.Popen([str(AGENT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env)
        self.updates = []
        self.n = 0

    def rpc(self, method, params):
        self.n += 1
        mid = self.n
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            msg = json.loads(self.p.stdout.readline())
            if msg.get("method") == "session/update":
                self.updates.append(msg["params"]["update"])
            if msg.get("id") == mid:
                return msg

    def notify(self, method, params):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.p.stdin.flush()

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)
        self.p.stdout.close()

    def kinds(self, kind):
        return [u for u in self.updates if u["sessionUpdate"] == kind]

    def text(self, kind):
        return "".join(u["content"]["text"] for u in self.kinds(kind))


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "ask-gemini"
        fake.write_text(FAKE_ASK)
        fake.chmod(0o755)
        browser = self.tmp / "fake-browser"
        browser.write_text('#!/bin/bash\necho "$*" >> "%s"\n' % (self.tmp / "browser.log"))
        browser.chmod(0o755)
        (self.tmp / "a").mkdir()
        (self.tmp / "b").mkdir()
        self.env = dict(os.environ, NEON_ACP_ASK=str(fake),
                        NEON_ACP_ACTIVITY=str(self.tmp / "activity.jsonl"),
                        NEON_ACP_STATE=str(self.tmp / "state"),
                        NEON_ACP_ACTIVE=str(self.tmp / "active"),
                        NEON_ACP_BROWSER=str(browser), NEON_ACP_CDP_PORT="1")

    def start(self, **env):
        a = Agent(dict(self.env, **env))
        init = a.rpc("initialize", {"protocolVersion": 1})["result"]
        self.assertTrue(init["agentCapabilities"]["loadSession"])
        return a

    def test_prompt_streams_progress_tools_and_answer(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a"), "mcpServers": []})["result"]["sessionId"]
        res = a.rpc("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": "<t3_code_instructions>noise</t3_code_instructions>hello"}]})
        a.close()
        self.assertEqual(res["result"]["stopReason"], "end_turn")
        self.assertIn("--new", a.text("agent_thought_chunk"))
        self.assertIn("answer to: hello", a.text("agent_message_chunk"))
        self.assertIn("fake-a", a.text("agent_message_chunk"))
        ids = [u["toolCallId"] for u in a.kinds("tool_call")]
        # own read + command, path-less call (only run), no inbox plumbing
        self.assertEqual(ids, ["neon-a-read", "neon-a-cmd", "neon-a-bare"])
        done = [u["toolCallId"] for u in a.kinds("tool_call_update")]
        self.assertEqual(done, ["neon-a-read"])  # the stray end without a start is dropped

    def test_follow_up_resumes_in_new_process(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/set_model", {"sessionId": sid, "modelId": "hydrogen"})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.close()
        b = self.start()
        loaded = b.rpc("session/load", {"sessionId": sid, "cwd": str(self.tmp / "a"), "mcpServers": []})
        self.assertEqual(loaded["result"]["models"]["currentModelId"], "hydrogen")
        b.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "two"}]})
        b.close()
        thoughts = b.text("agent_thought_chunk")
        self.assertIn("--model hydrogen", thoughts)
        self.assertIn("--window 0", thoughts)
        self.assertIn("--new", thoughts)  # one-shot: every turn is a fresh chat...
        sent = (self.tmp / "state" / "last-question").read_text()
        self.assertIn("/.gemini/answers/q1.md", sent)  # ...pointed at the earlier Q&A
        self.assertNotIn("q2.md", sent)

    def test_window_mode_reuses_the_chat(self):
        a = self.start(NEON_ACP_WINDOW="10")
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "two"}]})
        a.close()
        self.assertEqual(a.text("agent_thought_chunk").count("--new"), 1)
        self.assertNotIn("answers/", (self.tmp / "state" / "last-question").read_text())
        self.assertFalse((self.tmp / "browser.log").exists())  # tab stays open for follow-ups

    def test_tab_is_closed_after_each_turn(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "fail"}]})
        a.close()
        closes = (self.tmp / "browser.log").read_text().splitlines()
        self.assertEqual(len(closes), 2)
        self.assertTrue(all(c.endswith("--pin-tab tab close") for c in closes))

    def test_concurrent_sessions_only_see_their_own_tool_calls(self):
        seen = {}

        def run(name):
            a = self.start()
            sid = a.rpc("session/new", {"cwd": str(self.tmp / name)})["result"]["sessionId"]
            a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
            a.close()
            seen[name] = [u["toolCallId"] for u in a.kinds("tool_call")]

        threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(seen["a"], ["neon-a-read", "neon-a-cmd"])
        self.assertEqual(seen["b"], ["neon-b-read", "neon-b-cmd"])

    def test_failure_reports_exit_code(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "fail"}]})
        a.close()
        self.assertIn("exit 3", a.text("agent_message_chunk"))

    def test_cancel_stops_the_run(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        threading.Timer(1.0, a.notify, args=("session/cancel", {"sessionId": sid})).start()
        res = a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "slow"}]})
        a.close()
        self.assertEqual(res["result"]["stopReason"], "cancelled")

    def test_unknown_model_and_method(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        self.assertIn("error", a.rpc("session/set_model", {"sessionId": sid, "modelId": "nope"}))
        self.assertEqual(a.rpc("does/not/exist", {})["error"]["code"], -32601)
        a.close()


if __name__ == "__main__":
    unittest.main()

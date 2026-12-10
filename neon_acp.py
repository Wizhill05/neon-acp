#!/usr/bin/python3 -I
"""neon-acp: an ACP (Agent Client Protocol) agent that fronts the Gemini web app (Neon model).

An ACP client (T3 Code, Zed, ...) starts this over stdio. Each prompt runs fatypc's `ask-gemini`
against the session's cwd; progress lines become thought chunks, Gemini's MCP tool calls
(tailed from fatypc's activity log) become tool-call rows, and the answer becomes the reply.
See https://github.com/Wizhill05/fatypc.

Each prompt opens a fresh one-shot Gemini chat and closes its Chrome tab when the turn ends.
Follow-ups get pointers to the session's earlier question/answer files for context. With
NEON_ACP_WINDOW > 0 the old behaviour returns: the chat stays open and takes follow-ups for that
many minutes. session/cancel kills the running ask-gemini.
"""
import asyncio
import json
import os
import re
import shutil
import signal
import sys
import subprocess
import urllib.request
import uuid
import hashlib
from pathlib import Path

ASK = os.environ.get("NEON_ACP_ASK") or shutil.which("ask-gemini") or "/usr/local/bin/ask-gemini"


# fatypc writes STATE_DIR/activity.jsonl; STATE_DIR defaults to <fatypc checkout>/state.
ACTIVITY = Path(os.environ.get("NEON_ACP_ACTIVITY") or Path.home() / "fatypc/state/activity.jsonl")
TIMEOUT = os.environ.get("NEON_ACP_TIMEOUT", "3600")
WINDOW = os.environ.get("NEON_ACP_WINDOW", "0")
BROWSER = os.environ.get("NEON_ACP_BROWSER", "agent-browser")
CDP_PORT = os.environ.get("NEON_ACP_CDP_PORT") or os.environ.get("GEMINI_CDP_PORT") or "9226"
STATE_DIR = Path(os.environ.get("NEON_ACP_STATE", str(Path.home() / ".cache/neon-acp")))
SESS_DIR = STATE_DIR / "sessions"
ACTIVE_DIR = Path(os.environ.get("NEON_ACP_ACTIVE", str(Path.home() / ".cache/neon-acp/active")))
MODELS = [
    {"modelId": "neon", "name": "Gemini Neon (Deeper analysis)"},
    {"modelId": "hydrogen", "name": "Gemini Hydrogen (Fast)"},
    {"modelId": "auto", "name": "Gemini (current UI selection)"},
]
EXIT_HINTS = {
    1: "timeout, browser or account error",
    3: "Gemini had no tools after a retry (tool quota is probably used up)",
    4: "no live session (--inbox-only)",
}
KIND = {"read_file": "read", "list_files": "search", "search": "search", "write_file": "edit",
        "edit_file": "edit", "run_command": "execute", "start_background": "execute",
        "stop_background": "other"}

out_lock = asyncio.Lock()
sessions: dict[str, dict] = {}
SAVED = ("cwd", "model", "started", "chat", "qids")
HISTORY_KEEP = 6


def debug(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "proxy.log", "a") as f:
            f.write(f"{__import__('time').strftime('%F %T')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


def valid_sid(sid) -> bool:
    """Session ids become file names under SESS_DIR; refuse anything that could leave it."""
    return isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid) is not None


def save_session(sid: str) -> None:
    SESS_DIR.mkdir(parents=True, exist_ok=True)
    (SESS_DIR / f"{sid}.json").write_text(json.dumps({k: sessions[sid].get(k) for k in SAVED}))


def restore_session(sid: str, cwd: str | None) -> dict:
    """T3 spawns a fresh proxy per turn, so session state lives on disk."""
    try:
        data = json.loads((SESS_DIR / f"{sid}.json").read_text())
    except (OSError, ValueError):
        data = {"cwd": cwd, "model": "neon", "started": True}  # loaded => it ran before
    data.update(proc=None, cancelled=False)
    if cwd:
        data["cwd"] = cwd
    data["cwd"] = data.get("cwd") or os.getcwd()
    sessions[sid] = data
    return data


async def send(msg: dict) -> None:
    async with out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


async def notify(sid: str, update: dict) -> None:
    await send({"jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": sid, "update": update}})


async def text_update(sid: str, kind: str, text: str) -> None:
    await notify(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def prompt_text(blocks: list) -> str:
    parts = []
    for b in blocks or []:
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "resource":
            r = b.get("resource", {})
            if "text" in r:
                parts.append(f"<file uri=\"{r.get('uri', '')}\">\n{r['text']}\n</file>")
            else:
                parts.append(f"(attached: {r.get('uri', '')})")
        elif t == "resource_link":
            parts.append(f"(see {b.get('uri', '')})")
    text = "\n\n".join(p for p in parts if p)
    # T3 prepends its own harness rules (interaction mode, browser/preview tools) that mean
    # nothing to Gemini; keep only the user's request.
    return re.sub(r"<t3_code_instructions>.*?</t3_code_instructions>\s*", "", text, flags=re.S).strip()


SCOPE_NOTE = ("(Follow this question's own instructions about changing files; they replace any "
              "earlier question's limits in this session.)\n\n")


def history_note(s: dict) -> str:
    qids = (s.get("qids") or [])[-HISTORY_KEEP:]
    if not qids:
        return ""
    d = Path(s["cwd"]) / ".gemini"
    files = ", ".join(f"{d}/questions/{q}.md + {d}/answers/{q}.md" for q in qids)
    return ("(This is a follow-up in an ongoing conversation. Earlier questions and your answers, "
            f"oldest first: {files}. Read the ones you need for context with read_file before answering.)\n\n")


def close_tab(s: dict) -> None:
    """Close the Gemini tab this turn opened (one-shot mode), so tabs don't pile up in Chrome."""
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    m = re.search(r"/app/([0-9a-f]+)", s.get("chat") or "")
    if m:
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{CDP_PORT}/json"
            tabs = json.load(opener.open(f"{base}/list", timeout=3))
            hits = [t for t in tabs if t.get("type") == "page" and f"/app/{m.group(1)}" in t.get("url", "")]
            for t in hits:
                opener.open(f"{base}/close/{t['id']}", timeout=3).read()
            if hits:
                debug(f"closed {len(hits)} tab(s) for {m.group(0)}")
                return
        except (OSError, ValueError) as e:
            debug(f"close tab via CDP: {e}")
    # No chat id yet (failed or cancelled early): close ask-gemini's pinned tab for this folder.
    session = "gb-" + hashlib.sha1(str(Path(s["cwd"]).resolve()).encode()).hexdigest()[:8]
    try:
        subprocess.run([BROWSER, "--session", session, "--cdp", CDP_PORT, "--pin-tab", "tab", "close"],
                       capture_output=True, timeout=30, cwd="/tmp", env=env)
        debug(f"closed pinned tab of {session}")
    except (OSError, subprocess.SubprocessError) as e:
        debug(f"close tab via agent-browser: {e}")


def tool_title(rec: dict) -> tuple[str, list]:
    tool, a = rec.get("tool", "?"), rec.get("args") or {}
    path = a.get("path") or a.get("cwd")
    if tool == "run_command":
        return f"$ {a.get('command', '')[:200]}", []
    if tool == "start_background":
        return f"start {a.get('name', '')}: {a.get('command', '')[:160]}", []
    if tool == "stop_background":
        return f"stop {a.get('name', '')}", []
    if tool == "search":
        return f"search {a.get('pattern', '')!r} in {a.get('path', '.')}", []
    locs = [{"path": path}] if path and str(path).startswith("/") else []
    return f"{tool} {path or ''}".strip(), locs


def tool_content(rec: dict) -> list:
    a = rec.get("args") or {}
    if rec.get("tool") == "edit_file" and a.get("path"):
        return [{"type": "diff", "path": a["path"], "oldText": a.get("old_string", ""),
                 "newText": a.get("new_string", "")}]
    if rec.get("tool") == "write_file" and a.get("path"):
        return [{"type": "diff", "path": a["path"], "oldText": None, "newText": a.get("content", "")}]
    return []


ABS_PATH = re.compile(r"(?<![\w.~-])(/[\w.@+-]+(?:/[\w.@+-]+)*)")


def evidence_paths(rec: dict) -> list[str]:
    """Absolute paths a tool call touches: path/cwd args plus absolute paths in a command."""
    a = rec.get("args") or {}
    out = [v for k in ("path", "cwd") if isinstance(v := a.get(k), str) and v.startswith("/")]
    if isinstance(a.get("command"), str):
        out += ABS_PATH.findall(a["command"])
    return [os.path.normpath(x) for x in out]


def under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def active_runs() -> dict[str, str]:
    """run key -> cwd for every live neon-acp prompt on this machine (stale entries dropped)."""
    runs = {}
    for f in ACTIVE_DIR.glob("*"):
        try:
            pid = int(f.name.split("-", 1)[0])
            os.kill(pid, 0)
            runs[f.name] = os.path.normpath(f.read_text())
        except (ValueError, ProcessLookupError, PermissionError, OSError):
            f.unlink(missing_ok=True)
    return runs


def belongs_to(rec: dict, me: str, my_cwd: str) -> bool:
    """Attribute a fatypc tool call to one of the concurrently running Neon sessions."""
    runs = active_runs()
    runs.setdefault(me, os.path.normpath(my_cwd))
    paths = evidence_paths(rec)
    best, best_len = None, -1
    for path in paths:
        for key, cwd in runs.items():
            if under(path, cwd) and len(cwd) > best_len:
                best, best_len = key, len(cwd)
    if best is not None:
        return best == me
    return len(runs) == 1  # no usable path evidence: show only if we're the only run


def is_plumbing(rec: dict) -> bool:
    # Gemini's own inbox polling/answering; not interesting to show.
    return "gemini-inbox" in str((rec.get("args") or {}).get("command", ""))


async def tail_activity(sid: str, start: int, stop: asyncio.Event) -> None:
    pos, shown = start, set()
    me, cwd = sessions[sid]["run_key"], sessions[sid]["cwd"]
    while True:
        try:
            size = ACTIVITY.stat().st_size
            if size < pos:  # rotated
                pos = 0
            if size > pos:
                with open(ACTIVITY, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
                cut = chunk.rfind(b"\n") + 1
                pos += cut
                for line in chunk[:cut].splitlines():
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("phase") == "start" and not belongs_to(rec, me, cwd):
                        continue
                    await relay_tool(sid, rec, shown)
        except FileNotFoundError:
            pass
        if stop.is_set():
            return
        try:
            await asyncio.wait_for(stop.wait(), 0.7)
        except asyncio.TimeoutError:
            pass


async def relay_tool(sid: str, rec: dict, shown: set) -> None:
    """Relay one activity record; an end is shown only if its start was (ours, not plumbing)."""
    cid = f"neon-{rec.get('id')}"
    if rec.get("phase") == "start":
        if is_plumbing(rec):
            return
        shown.add(cid)
        title, locs = tool_title(rec)
        await notify(sid, {"sessionUpdate": "tool_call", "toolCallId": cid, "title": title,
                           "kind": KIND.get(rec.get("tool"), "other"), "status": "in_progress",
                           "locations": locs, "content": tool_content(rec),
                           "rawInput": rec.get("args")})
    elif rec.get("phase") == "end" and cid in shown:
        preview = rec.get("preview") or ""
        content = [{"type": "content", "content": {"type": "text", "text": preview}}] if preview else []
        await notify(sid, {"sessionUpdate": "tool_call_update", "toolCallId": cid,
                           "status": "completed" if rec.get("ok") else "failed",
                           **({"content": content} if rec.get("tool") not in ("edit_file", "write_file") else {}),
                           "rawOutput": {"preview": preview}})


async def run_prompt(sid: str, text: str) -> str:
    s = sessions[sid]
    argv = [ASK, "-C", s["cwd"], "--model", s["model"], "--task", "--window", WINDOW,
            "--timeout", TIMEOUT]
    if not s["started"] or WINDOW == "0":
        argv.append("--new")
    try:
        start = ACTIVITY.stat().st_size
    except FileNotFoundError:
        start = 0
    s["run_key"] = f"{os.getpid()}-{sid}"
    ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
    marker = ACTIVE_DIR / s["run_key"]
    marker.write_text(s["cwd"])
    try:
        return await _run(sid, s, argv, start, text)
    finally:
        marker.unlink(missing_ok=True)


async def _run(sid: str, s: dict, argv: list, start: int, text: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, cwd=s["cwd"])
    s["proc"], s["cancelled"] = proc, False
    stop = asyncio.Event()
    tailer = asyncio.create_task(tail_activity(sid, start, stop))
    s["chat"] = None if WINDOW == "0" else s.get("chat")
    lead = (SCOPE_NOTE + (history_note(s) if WINDOW == "0" else "")) if s["started"] else ""
    proc.stdin.write((lead + text).encode())
    await proc.stdin.drain()
    proc.stdin.close()

    err_tail: list[str] = []
    run_qids: list[str] = []

    async def pump_err():
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            err_tail.append(line)
            del err_tail[:-15]
            m = re.search(r"chat: (\S+)|open Gemini session \((\S+)\)", line)
            if m and "/app/" in (m.group(1) or m.group(2)):
                s["chat"] = m.group(1) or m.group(2)
            q = re.search(r"\] (q\d+): ", line)
            if q and q.group(1) not in run_qids:
                run_qids.append(q.group(1))
            await text_update(sid, "agent_thought_chunk", line + "\n")

    err_task = asyncio.create_task(pump_err())
    answer = (await proc.stdout.read()).decode(errors="replace")
    await err_task
    code = await proc.wait()
    await asyncio.sleep(1.0)  # let the last tool-call lines land
    stop.set()
    await tailer
    s["proc"] = None
    if WINDOW == "0":
        await asyncio.to_thread(close_tab, s)

    if s["cancelled"]:
        return "cancelled"
    if code == 0:
        s["started"] = True
        s["qids"] = ((s.get("qids") or []) + run_qids[-1:])[-HISTORY_KEEP:]
        save_session(sid)
        body = answer.strip() or "(Gemini returned an empty answer.)"
        if s.get("chat"):
            body += f"\n\n---\nGemini chat: {s['chat']}"
        await text_update(sid, "agent_message_chunk", body)
    else:
        hint = EXIT_HINTS.get(code, "error")
        await text_update(sid, "agent_message_chunk",
                          f"ask-gemini failed (exit {code}: {hint}).\n\n```\n" + "\n".join(err_tail) + "\n```"
                          + (f"\n\n{answer.strip()}" if answer.strip() else ""))
    return "end_turn"


async def handle(msg: dict) -> None:
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    debug(f"<- {method} {json.dumps({k: v for k, v in p.items() if k != 'prompt'})[:300]}")

    async def reply(result=None, error=None):
        if mid is None:
            return
        await send({"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})})

    try:
        if "sessionId" in p and not valid_sid(p["sessionId"]):
            return await reply(error={"code": -32602, "message": "invalid sessionId"})
        if method == "initialize":
            await reply({"protocolVersion": 1,
                         "agentCapabilities": {"loadSession": True,
                                               "promptCapabilities": {"image": False, "audio": False,
                                                                      "embeddedContext": True}},
                         "authMethods": [],
                         "agentInfo": {"name": "gemini-neon", "title": "Gemini Neon", "version": "0.1.0"}})
        elif method == "authenticate":
            await reply({})
        elif method == "session/new":
            sid = "neon-" + uuid.uuid4().hex[:12]
            sessions[sid] = {"cwd": p.get("cwd") or os.getcwd(), "model": "neon", "started": False,
                             "proc": None, "cancelled": False}
            save_session(sid)
            await reply({"sessionId": sid,
                         "models": {"currentModelId": "neon", "availableModels": MODELS}})
        elif method in ("session/load", "session/resume", "unstable_resumeSession"):
            s = restore_session(p.get("sessionId"), p.get("cwd"))
            await reply({"models": {"currentModelId": s["model"], "availableModels": MODELS}})
        elif method == "session/set_model":
            s = sessions.get(p.get("sessionId"))
            if not s:
                return await reply(error={"code": -32602, "message": "unknown session"})
            if p.get("modelId") not in {m["modelId"] for m in MODELS}:
                return await reply(error={"code": -32602, "message": f"unknown model {p.get('modelId')}"})
            s["model"] = p["modelId"]
            save_session(p["sessionId"])
            await reply({})
        elif method == "session/prompt":
            sid = p.get("sessionId")
            s = sessions.get(sid) or (restore_session(sid, None) if (SESS_DIR / f"{sid}.json").exists() else None)
            if not s:
                return await reply(error={"code": -32602, "message": "unknown session"})
            if s.get("proc"):
                return await reply(error={"code": -32000, "message": "a Gemini task is already running in this session"})
            text = prompt_text(p.get("prompt"))
            if not text.strip():
                return await reply({"stopReason": "end_turn"})
            await reply({"stopReason": await run_prompt(sid, text)})
        elif method == "session/cancel":
            s = sessions.get(p.get("sessionId"))
            if s and s.get("proc") and s["proc"].returncode is None:
                s["cancelled"] = True
                try:
                    os.killpg(s["proc"].pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        elif mid is not None:
            await reply(error={"code": -32601, "message": f"method not found: {method}"})
    except Exception as e:  # keep the agent alive
        await reply(error={"code": -32603, "message": f"{type(e).__name__}: {e}"})


async def main() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks = set()
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "method" not in msg:
            continue  # responses to requests we never send
        t = asyncio.create_task(handle(msg))
        tasks.add(t)
        t.add_done_callback(tasks.discard)
    for s in sessions.values():
        if s.get("proc") and s["proc"].returncode is None:
            os.killpg(s["proc"].pid, signal.SIGTERM)


if __name__ == "__main__":
    asyncio.run(main())

# neon-acp

**Run the Gemini web app as an agent in your coding tool.** neon-acp is a small [Agent Client Protocol](https://agentclientprotocol.com) (ACP) agent that sits in front of [fatypc](https://github.com/Wizhill05/fatypc)'s Gemini bridge. Your ACP client, such as [T3 Code](https://github.com/pingdotgg/t3code), sees "Gemini Neon" as one more provider. You can open a thread with it or hand it a subagent task, and you watch its progress, its tool calls and its answer live in that thread, the same as any other agent.

Without it, `ask-gemini` runs in a terminal and its work is invisible to your coding tool until it prints an answer.

## How it works

```
ACP client (T3 Code)  ──stdio/JSON-RPC──▶  neon_acp.py  ──runs──▶  ask-gemini -C <thread folder>
        ▲                                     │                       │ opens Gemini in Chrome,
        │ progress, tool rows, answer          │ tails                 │ attaches the fatypc connector
        └──────────────────────────────────────┘                       ▼
                                   fatypc state/activity.jsonl  ◀──  Gemini's tool calls (fatypc MCP server)
```

- Each prompt runs `ask-gemini` once in the session's folder. It opens a new Gemini chat in Chrome, and neon-acp closes that tab when the turn ends (answered, failed or cancelled), so tabs don't pile up.
- Follow-ups open a new chat too, and the prompt lists the session's earlier question and answer files (`.gemini/questions/qN.md`, `.gemini/answers/qN.md`, up to the last 6). Gemini reads them for context. To keep one chat open for follow-ups instead, set `NEON_ACP_WINDOW` (see [Configuration](#configuration)).
- `ask-gemini`'s progress lines appear as reasoning. The answer appears as the reply, with the Gemini chat link at the end.
- With the small [fatypc patch](fatypc-activity-log.patch), the fatypc server logs every tool call, and neon-acp shows them as tool rows: commands, file reads, searches, and edits as diffs. Each call is matched to a session by the paths it touches, so two threads in different folders don't see each other's calls.
- Session state is saved to disk, so follow-ups still work when the client restarts the agent process between turns (T3 Code does this). The agent supports `session/load`.
- Cancelling a turn kills `ask-gemini` and closes its tab.
- Models: `neon` (Deeper analysis, the default), `hydrogen` (Fast) and `auto` (whatever the Gemini UI has selected).

## Requirements

- A working fatypc setup: the [fatypc](https://github.com/Wizhill05/fatypc) MCP server running and added as a connector in the Gemini web app, plus its [bridge](https://github.com/Wizhill05/fatypc#the-gemini-bridge) (`ask-gemini` and `gemini-inbox` on `PATH`, agent-browser, and a Chrome signed in to Google). Check that `echo "say hi" | ask-gemini -C /tmp --new --window 0` prints an answer before you start.
- Python 3.10 or newer. neon-acp uses only the standard library.
- An ACP client that can launch a local agent command. Tested with T3 Code.

## Install

```bash
git clone https://github.com/Wizhill05/neon-acp.git
sudo install -m 755 -o root -g root neon-acp/neon_acp.py /usr/local/bin/neon-acp
```

Install it root-owned, like fatypc's bridge. Your ACP client runs this file outside fatypc's sandbox on every turn, and with fatypc in full mode Gemini can write to most of your home folder. A copy in `~/.local/bin` is a place where Gemini could replace the agent with its own code (fatypc makes `~/.local/bin` read-only since its security fixes, but older versions don't). Without sudo, `install -m 755 neon-acp/neon_acp.py ~/.local/bin/neon-acp` works too; only do that on a machine where you accept the risk.

### Tool rows (recommended)

Apply the activity-log patch to your fatypc checkout and restart the server:

```bash
cd ~/fatypc
git apply ~/neon-acp/fatypc-activity-log.patch
./run.sh restart        # or: systemctl --user restart fatypc
```

The log is `state/activity.jsonl` in the fatypc folder. The model can't see that folder, the log is created mode 600 (it holds the content of every file Gemini writes and every command it runs), and it rotates at 5 MB. Without the patch, everything except the tool rows still works.

If your fatypc checkout isn't at `~/fatypc`, set `NEON_ACP_ACTIVITY` to the log's full path in the agent's environment.

### Register it in T3 Code

Add a provider instance to `~/.t3/userdata/settings.json`, under `providerInstances`, then restart T3 Code if the provider doesn't appear:

```json
"gemini-neon": {
  "driver": "acpRegistry",
  "displayName": "Gemini Neon",
  "enabled": true,
  "config": {
    "source": "local",
    "commandPath": "/usr/local/bin/neon-acp",
    "commandArgs": []
  }
}
```

T3 Code probes the agent and lists the three models. Other ACP clients need the same three things: the command path, no arguments, and stdio transport.

## Use

- **New thread:** pick Gemini Neon as the model and type.
- **From another agent (T3 Code):**
  ```
  delegate_task(task: "<brief>", role: "review",
                target: { providerInstanceId: "gemini-neon", model: "neon" })
  ```
- **Follow-up:** send another message to the same thread.
- **Stop:** interrupt the thread, or `task_cancel` a delegated task.

## Setup prompt for your agent

Paste this into Claude Code, Codex or another coding agent on the machine. It assumes the agent can run shell commands there.

```text
Set up neon-acp so I can use the Gemini web app (Neon model) as an agent inside my ACP client.

Repos:
- fatypc (MCP server + Gemini bridge): https://github.com/Wizhill05/fatypc
- neon-acp (ACP agent):                 https://github.com/Wizhill05/neon-acp

Do this in order, and stop and tell me if a step fails or needs something only I can do
(signing in to Google, adding the connector in the Gemini web app, choosing a public URL):

1. fatypc server. If it isn't installed, follow its README: clone it to ~/fatypc, run
   ./install.sh with my public https URL (ask me for it), and print the passphrase. If it's
   already installed, find the checkout and the systemd unit, and confirm /health answers.
2. Gemini connector. Tell me to add the server's /mcp URL as a custom connector in the Gemini
   web app and approve it with the passphrase. Wait for me to confirm.
3. Bridge. Install ask-gemini and gemini-inbox from fatypc's bridge/ (bridge/install.sh) and
   agent-browser (npm install -g agent-browser). Then test it:
   echo "Reply with the word ok." | ask-gemini -C /tmp --new --window 0 --timeout 600
   If Chrome needs a Google sign-in, ask me to do it, then rerun the test.
4. Activity log. Clone neon-acp, then in the fatypc checkout run
   git apply <neon-acp>/fatypc-activity-log.patch, restart the fatypc service, and confirm
   state/activity.jsonl gets a line when a tool runs. If the checkout isn't ~/fatypc, note the
   log path for step 6.
5. Agent. Install it root-owned with sudo install -m 755 -o root -g root <neon-acp>/neon_acp.py /usr/local/bin/neon-acp and run
   the tests: python3 -m unittest discover -s tests (in the neon-acp folder).
6. Register it with my ACP client. For T3 Code, back up ~/.t3/userdata/settings.json, then add
   providerInstances."gemini-neon" with driver "acpRegistry", displayName "Gemini Neon",
   enabled true, and config {source: "local", commandPath: "/usr/local/bin/neon-acp",
   commandArgs: []}. If the log isn't at ~/fatypc/state/activity.jsonl, wrap the command in a
   small script that exports NEON_ACP_ACTIVITY and point commandPath at the script. For any
   other client, find its local ACP agent setting and use the same command.
7. Smoke test. Open a thread (or delegate a task) on Gemini Neon, model "hydrogen", in a
   scratch git folder that is NOT inside the fatypc checkout. Ask it to read one file and run
   one command. Confirm the thread shows progress, tool rows and an answer with a Gemini chat
   link. Then send a follow-up that refers to the first question and confirm the answer knows
   it, and that no Gemini tabs are left open in Chrome afterwards.

Report what you installed, every file you changed (with backups), and the smoke-test result.
```

## Configuration

All settings are optional environment variables:

| Variable | Default | What it sets |
|---|---|---|
| `NEON_ACP_ASK` | `ask-gemini` on `PATH` | The `ask-gemini` command |
| `NEON_ACP_ACTIVITY` | `~/fatypc/state/activity.jsonl` | fatypc's activity log |
| `NEON_ACP_STATE` | `~/.cache/neon-acp` | Saved sessions and `proxy.log` (every method the client calls) |
| `NEON_ACP_ACTIVE` | `~/.cache/neon-acp/active` | Markers for runs in progress, used to match tool calls to sessions |
| `NEON_ACP_TIMEOUT` | `3600` | Seconds `ask-gemini` waits for an answer |
| `NEON_ACP_WINDOW` | `0` | `0`: one chat per prompt, tab closed after each turn. Above `0`: minutes one chat stays open and takes follow-ups (the tab stays open that long) |
| `NEON_ACP_CDP_PORT` | `$GEMINI_CDP_PORT` or `9226` | Chrome's debugging port, used to close tabs |
| `NEON_ACP_BROWSER` | `agent-browser` | Fallback for closing a tab when the chat URL isn't known yet |

## Limits

- **One task per folder.** A new Gemini task in a folder closes the previous chat for that folder, so don't run two Neon threads in the same folder at once.
- **Edits requested by agents.** T3 Code labels messages sent by another agent as not coming from the user. Gemini then often refuses to change files. Messages you type yourself work normally. For agent-driven edits, run `ask-gemini` directly.
- **Cancel may not stop Gemini.** Closing the tab usually ends the turn, but a tool call Gemini already started can still finish, so check the folder for late changes.
- **The fatypc folder is hidden from Gemini.** Threads inside the fatypc checkout won't work.
- **Tool calls with no path** (for example `date` run in the default folder) can only be matched when a single Neon run is active. While two runs are active, they are hidden.
- **The activity log records tool arguments,** including up to 4,000 characters of file contents that Gemini writes. It's stored with the fatypc state, which Gemini can't read, but anyone with your user account can.

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests drive the agent over stdio with a fake `ask-gemini`, so they need no browser or network. They cover streaming, tool rows, session resume in a new process, follow-up context, tab closing, follow-up-window mode, matching tool calls in concurrent sessions, error reporting and cancel.

## License

MIT, see [LICENSE](LICENSE).

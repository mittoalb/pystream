# Röntgen — AI Agent

LLM chat assistant that mounts into PyStream and can read live beamline
state through a tool catalog and, with an explicit Yes/No confirmation,
run allowlisted IOC-restart scripts.

## Where it lives

The AI agent is shipped as a separate package,
[`beamline-agent`](https://github.com/mittoalb/beamline-agent). Install
it with `pip install pystream[ai]` (or `pip install beamline-agent`
directly; the standard install includes pyepics and pvapy, which the
beamline tools need, and `beamline-agent[full]` adds the optional local
model) and pystream will mount its chat panel at the bottom of the
central splitter on next launch — regardless of which beamline (or no
beamline) is active. Drag the splitter handle above it to change its
height. Hide/show from the View menu; state persists across restarts.

Without `beamline-agent` installed, pystream runs normally minus the
🎥 Task Rec / 👥 Agents / 📜 Console toolbar buttons and the AI
Agent dock — a strict optional dependency.

Earlier versions had the agent baked into pystream as a bl32ID-only
toolbar button, then briefly as a core `src/pystream/agent.py`. It now
lives entirely in `beamline_agent/` (chat, sub-agent dispatch, image
viewer, task recorder, agents panel, console). pystream provides only
the mount point: a small `HostContext` describing what the host offers
(live frame, plugin dispatcher, HDF5 viewer, active beamline name) —
beamlines still contribute tools and prompt-body content the same way,
through `provide_agent_context()`.

## Configuration

Click **⚙ Settings** on the panel to open the config dialog:

- **Protocol** — Anthropic Messages API or OpenAI Chat Completions.
- **Base URL** + **API key** — your Gateway credentials. Stored locally
  only, never committed to the repo.
- **Model** — click *Connect / refresh models* after entering URL + key
  to populate the dropdown.
- **Agent name** — free-form; default `Röntgen`. Substituted into the
  system prompt as `{name}` so the agent introduces itself with your
  chosen alias.
- **System prompt** — full editable prompt. Uses placeholders:
  - `{name}` — the configured agent name
  - `{beamline}` — value of `ACTIVE_BEAMLINE` from
    [beamline_config.py](../../src/pystream/beamline_config.py); falls
    back to `"this beamline"` when `None`
  - `{beamline_addendum}` — the active beamline's contribution (see
    below); empty when no beamline is active or the beamline doesn't
    provide one
- **Show tool calls** — verbose transcript vs. compact.

## Beamline-specific tools and prompt

The agent's tools and beamline-specific prompt body are contributed by
the active beamline through the `provide_agent_context()` hook in that
beamline's `__init__.py`. The hook returns a dict of:

| Key | What it does |
|---|---|
| `tool_specs_anthropic` | Anthropic-format tool schemas |
| `tool_specs_openai` | OpenAI-format tool schemas |
| `get_tool` | Callable `name → implementation function` |
| `write_tools` | Set of tool names that need Yes/No confirmation |
| `is_destructive` | Function that classifies a bash command as risky |
| `system_prompt_addendum` | Text spliced into the prompt at `{beamline_addendum}` |

Beamline with no hook (or hook returning `{}`) → pure chat, no tools, no
addendum. That's the bl19BM state today.

## What bl32ID contributes

When `ACTIVE_BEAMLINE = 'bl32ID'`, the agent gets:

- Read EPICS PVs, motors, and detector image stats.
- Diagnose stuck PVs, motors, or frozen detector streams.
- Read markdown notes, PV aliases, and per-plugin settings from
  `~/.pystream/`.
- Fetch registered web docs and live status pages (including the 32-ID
  IOC control panel at `http://164.54.102.6:5100/`).
- List recent XANES2D HDF5 master files and read their metadata.
- Restart an IOC by running a user-registered script — **gated by a
  Yes/No dialog** that the model cannot bypass.
- **APS Data Management (dmagic)** — `dm_query` (read: current proposal,
  beamtimes, ESAFs, DM experiments with users/emails, running DAQs, who has
  already been emailed, TomoScan user-info PVs) and `dm_manage` (write,
  Yes/No dialog: create experiments, add/remove users, start/stop DAQ,
  upload, tag the TomoScan PVs, send the data-access email, delete,
  edit `~/dmagic.conf`). dmagic lives in its own conda env; the tools call
  it through `dm_bridge.py` run by that env's python. **Optional**: offered
  only when a python with dmagic is found (`PYSTREAM_DM_PYTHON`, a sibling
  conda env named `dm`, or `dmagic` on PATH).

Optional tools from beamline-agent itself (not bl32ID) are added on top —
e.g. `ask_local_model`, the local-model helper, when beamline-agent is
installed with `[full]` and a model is reachable (see
[Local model helper](#local-model-helper)), and `machine_status` (computer
status from lamn) when the `lamn` package is installed and its server answers.
At 32-ID the lamn server runs on txmthree (port 8000) under the usertxm
account, kept up by `~/.pystream/lamn_watchdog.sh` (cron on txmthree);
hosts in `~/.agents.json`, settings in `~/.lamn_config.json`.
The **task-recording tools** (`list_task_recordings` and
`read_task_recording`) that let the agent read demonstrations are
NOT contributed here — they're core, always in Röntgen's catalog on
every beamline. See [Task Recorder](../plugins/task_recorder.md).
bl32ID's contribution is just the 32-ID-specific workflow addendum
(task order + slugs) so the agent knows which slugs to look up for
this beamline.

Every tool call shows up in the transcript so you can audit what
produced any number the agent quotes. Contributions live in
[src/pystream/beamlines/bl32ID/agent_tools.py](../../src/pystream/beamlines/bl32ID/agent_tools.py).

## User-editable files

All under `~/.pystream/` (auto-created on first launch, never
overwritten):

| File | Purpose |
|---|---|
| `agent_settings.json` | Protocol, Gateway URL, API key, model, agent name, system prompt |
| `agent_history_dock.json` | Full conversation history — restored on next launch |
| `docs/*.md` | Reference notes the agent can read/search |
| `pv_aliases.json` | Friendly PV names + `$(P)$(M)` macros |
| `doc_urls.json` | Static reference URLs |
| `status_pages.json` | Live status page URLs |
| `ioc_scripts.json` | IOC restart allowlist — empty by default |
| `local_model.json` | Local-model helper: GPU host, model, readable folders (optional) |
| `commands.json` | Extra named command recipes for `run_command` / `run_info_command` |

Settings were previously stored under an `AgentDialog` key inside
`~/.pystream/bl32ID_settings.json`. On first run after the refactor,
`load_settings()` transparently migrates that block to
`agent_settings.json`; no user action needed.

The **security boundary for write actions** is `ioc_scripts.json`. Only
IOCs listed there can be restarted, and each restart still pops a
confirmation dialog.

**Credentials**: API keys live only in `~/.pystream/agent_settings.json`
(outside the git repo). `.gitignore` blocks `*_settings.json`,
`api_key*`, `credentials*`, `*.pem`, `*.key`, `ai_backends.json`, and
`secrets/`.

## Adding a new tool

Two axes: **per-beamline** (new tools for an existing beamline) or
**enable tools on a beamline that has none**.

### Add a tool to bl32ID

Edit [src/pystream/beamlines/bl32ID/agent_tools.py](../../src/pystream/beamlines/bl32ID/agent_tools.py):

1. Write a function `tool_my_thing(...) -> dict` that returns a dict
   (and catches its own exceptions, returning `{"error": ...}`).
2. Append an entry to the `TOOLS` list at the bottom with `name`,
   `description`, JSON `schema`, and `func`.
3. If the tool mutates state, also add its name to `WRITE_TOOLS` so it
   goes through the confirmation gate.
4. If the tool needs something that may not be installed (another conda
   env, a service, a package), give it `"available": callable` returning
   True/False. Unavailable tools are left out of the catalog for that
   turn, so the agent works the same without them. An optional
   `"prompt"` string is appended to the prompt only while the tool is
   available.

The core agent picks up new entries automatically on the next Send —
`provide_agent_context()` is queried per turn.

### Enable tools on another beamline

In that beamline's `__init__.py`, add a `provide_agent_context()`
function returning the six-key dict shown above. Any missing key
defaults to a safe value (no tools / no addendum). See bl32ID's
`__init__.py` for the reference implementation.

## Local model helper

A local model (e.g. gemma3 via Ollama on a GPU machine) can do the simple
reading jobs for the agent — summarise a log, pull errors or numbers out
of a file — so those files never go to the cloud model. The agent keeps
all decisions; small local models cannot call tools and can be wrong on
vague questions, so the agent is told to spot-check what it returns.

- Install: `pip install beamline-agent[full]` (adds the `ollama` client).
  With a plain `pip install` the feature does not exist.
- An Ollama server on the same machine is used automatically. A model on
  another machine is configured in `~/.pystream/local_model.json`:

  ```json
  {"host": "txmthree", "port": 11434, "model": "gemma3:27b",
   "dir": "/local/data/usertxm/ollama",
   "read_roots": ["/data2/32ID", "~/logs", "~/.pystream/recon_jobs"]}
  ```

  Other machines reach it through an ssh tunnel opened on demand; if the
  server is down it is started with `<dir>/ollama_ctl.sh start`.
  `"enabled": false` turns it off.
- The tool reads only files under `read_roots`, text only, and refuses
  anything that looks like a credential.
- If the model stops answering, the tool is hidden for 5 minutes and the
  agent does the work itself.
- `gemma` (or `local-chat`) opens a console chat with the same model.

## Slack bot (32-ID)

The Slack bridge (`beamline-agent-slack`) runs on **txm4**: EPICS is
reachable from txm4 only, Slack from txmthree only, so it connects to
Slack through a Slack-only proxy on txmthree and a tunnel
(txm4:3128 → txmthree:3128). The proxy is passed as `SLACK_PROXY` — not
`https_proxy`, which would also send the model API through the Slack-only
proxy and fail with "API connection error".

Scripts in `~/.pystream/` (home is shared, so they work from any host):

| Script | What it does |
|---|---|
| `slack_bridge_ctl.sh status\|start\|stop\|restart\|log` | Manual control; on other hosts it runs itself on txm4. `stop` keeps the bot down until `start`. |
| `slack_watchdog.sh` | Run by cron on txm4 every 5 min and at boot: restarts proxy, tunnel or bridge if anything is down. Log: `slack_watchdog.log`. |
| `start_slack_via_txmthree.sh` | Brings up proxy, tunnel and bridge (idempotent); used by both. |

The same control is available to the pystream agent as the command
recipes `slack_bridge_status` and `slack_bridge_control`
(`~/.pystream/commands.json`).

After changing agent tools, reinstall (`pip install .` in the pystream /
beamline-agent checkout, into the `pystream` env) and run
`slack_bridge_ctl.sh restart`: the bot loads its tools at start-up.
Over Slack only tools allowlisted in `beamline_agent/slack_bridge.py` are
offered (`READ_ONLY_TOOLS` for everyone, `MANAGER_WRITE_TOOLS` for the bot
manager, each call confirmed in the thread).


# flywhl-harness

[![tests](https://github.com/flywhlway/flywhl-harness/actions/workflows/tests.yml/badge.svg)](https://github.com/flywhlway/flywhl-harness/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/flywhl-harness)](https://pypi.org/project/flywhl-harness/)

English | [简体中文](https://github.com/flywhlway/flywhl-harness/blob/main/README.md)

> **Agent = Model + Harness.** The model does the thinking; the harness does everything else.

flywhl-harness is an Agent Harness written by hand in Python, with no agent framework underneath: about 33,000 lines of Python that implement the
mechanisms a production harness needs as code you can run, test and replace. It comes with a web console that includes a workbench, and a 32-chapter tutorial.

It is meant for two kinds of reader: engineers who want to see how a harness works all the way down, and developers who want a local
coding agent that can open an untrusted repository without being handed the keys to the machine.

**The console, CLI messages, scripted demo and code comments are in Chinese.** The model replies in the language you write in. The
[English docs](https://flywhlway.github.io/flywhl-harness/en/) summarize the first 30 chapters (31 and 32 are Chinese only) and link to the Chinese full text.

## Demo video

<a href="https://flywhlway.github.io/flywhl-harness/media/promo.mp4"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/media/promo-poster-play.webp" alt="Demo video cover: the approval card and diff preview shown before a file is written. Click to play, 1 min 55 s" width="100%"></a>

Click the cover to play (1 min 55 s, Chinese narration and captions): a one-line task → the approval card and diff preview before a write →
the workbench → the default-on sandbox and workspace trust → pause, compaction, loop detection, and another process taking over after a
`kill -9` → long-term memory, skills and the config page. The footage is real console screenshots with camera moves, not a live screen
recording. It uses the built-in demo model and demo data, and the narration is synthesized speech.

## What the console looks like

<table>
<tr>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/write-approval-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/write-approval-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/write-approval-light.webp" alt="A session stopped at an approval card: a diff preview of hello.py, with Reject, Always allow in this session and Approve buttons; the inspector on the right shows the state transitions"></picture></a>
<br><b>Stops before it writes</b><br>
The approval card shows the diff and the actual arguments. Edit them and approve, reject, or allow for the rest of the session. The inspector on the right records every state transition of the run.
</td>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/ide-agent-run-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/ide-agent-run-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/ide-agent-run-light.webp" alt="The workbench: file tree on the left, editor with a Markdown preview in the middle, integrated terminal below, and a session panel on the right showing a completed run and its tool calls"></picture></a>
<br><b>Workbench</b><br>
File tree, editor, integrated terminal and the session panel on one page. Files the agent changes are marked in the tree and tabs as it works. The terminal is your own shell, outside the sandbox.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/settings-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/settings-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/settings-light.webp" alt="The Environment and security page: a checklist covering the access token, Host check, command sandbox and secret stripping, followed by model, permission, command execution and access control settings"></picture></a>
<br><b>Environment and security</b><br>
A checklist of the defences and their current state: access token, Host check, command sandbox, secret stripping, pre-write snapshots. Below it, the effective model, permission and sandbox network settings.
</td>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/s-compact-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/s-compact-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/s-compact-light.webp" alt="The inspector's context tab: a usage bar with the clear-stale-results and compaction thresholds, a breakdown by content type, and the list of messages the model currently sees"></picture></a>
<br><b>Context usage</b><br>
Real token usage, the two thresholds for clearing stale results and for compaction, the share of each kind of content, and every message the model sees right now.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/memory-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/memory-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/memory-light.webp" alt="The Memory page: user instructions and storage locations at the top, four user-scope and project-scope memories listed below"></picture></a>
<br><b>Long-term memory</b><br>
User-scope and project-scope memories, each one viewable, editable and deletable, with a 30-day trash. Only you can edit the user instructions; the model's tools cannot read or write that file.
</td>
<td width="50%" valign="top">
<a href="https://github.com/flywhlway/flywhl-harness/blob/main/docs/public/screenshots/config-saved-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/config-saved-dark.webp"><img src="https://raw.githubusercontent.com/flywhlway/flywhl-harness/main/docs/public/screenshots/config-saved-light.webp" alt="The Config page: grouped settings such as budgets and loop detection, each with its effective value and source, and a notice that the change was saved and applied"></picture></a>
<br><b>Config page</b><br>
All 93 settings in groups, each with its effective value and where it comes from. Saving reloads them live: open projects are rebuilt with the new configuration.
</td>
</tr>
</table>

These are real screens from the main branch, and they follow GitHub's light or dark theme; click one for the full-size image. They use the
built-in demo model; the `shop-api` project is demo data. The git status markers in the workbench file tree were merged after 0.4.0, so the 0.4.0 package does not have them (see the
[changelog](https://github.com/flywhlway/flywhl-harness/blob/main/CHANGELOG.md)).

## What it implements

| Area | What you get |
|---|---|
| Loop | Async-generator main loop with explicit phases; steering and queued follow-ups while a run is active; output cut off by the length limit is continued or redone in smaller steps, with the run's output limit raised as needed |
| Models | Unified messages and stream events; provider profiles for DeepSeek, Alibaba Bailian, Kimi, Zhipu, MiniMax, OpenRouter, Ollama, OpenAI or any compatible service, and Anthropic; error classification, jittered retries, circuit breaking, cross-provider fallback |
| Tools | Three side-effect levels (read / write / external); concurrent reads, serialized writes, results returned in call order; oversized results moved behind handles; MCP client |
| Web | `web_search` / `web_fetch`, off by default; each session picks its level before it starts and can only tighten it; DeepSeek, Bocha and SearXNG with failover; fetch scope matched on full URLs (sequential paging is the one relaxation) plus an exfiltration check; a single outbound HTTP path that allows public addresses only and pins the vetted IP; counts and cost go into the budget; optional vendor-side search for Anthropic models |
| Context | Context usage estimates, clearing of stale tool results, summary compaction that never splits a tool call from its result and always keeps the original task |
| Memory | Long-term memory across sessions: user-scope preferences and corrections shared by all projects, and project-scope facts, one Markdown file each under `~/.flywhl/memory/`; a snapshot on a session's first run, with later additions appended so the prompt cache stays intact; user-scope writes, deletes and overwrites of entries the session did not write need on-the-spot approval in every mode; the memory directory is protected like a credential location |
| State | Session / Entry / Run / Step / Event model on SQLite WAL, synced for power-loss durability by default (`durability = "full"`); branching session tree; append-only history |
| Lifecycle | 14-state run machine with compare-and-swap transitions; cooperative cancellation; pause and resume; heartbeat leases and crash takeover, so a `kill -9` still gives exactly-once external side effects |
| Policy | Four permission modes; deny > ask > allow rules; bash risk analysis; credential locations denied in every mode; workspace trust and taint tracking; a separate human gate for running outside the sandbox; hooks compatible with the Claude Code protocol; durable human approval with diff previews |
| Isolation | Default-on OS sandbox with an egress allowlist; path confinement; shadow-git snapshots and rollback; secrets stripped from child processes |
| Multi-agent | Subagents with isolated context and a structured return contract; DAG scheduling with concurrency quotas |
| Skills and plugins | Skills, plugins and marketplaces in the Claude Code formats; the model loads a skill on demand with the `skill` tool, or you call `/name args`; skills from a repository follow workspace trust and are never pre-authorized; plugins install disabled and are enabled only after you review a confirmation page, and their hooks and MCP servers run in the sandbox with no network by default. Plugins and marketplaces are **experimental** |
| Console and workbench | REST + SSE with resumable streams; multiple projects (up to 8 open at once), file tree, editor with ETag checks, three-way merge on conflict and snapshot diff, integrated terminal; a config page that lists all 93 settings (the workspace and data directory are read-only, the rest are editable) and reloads them live; access token, Host allowlist and CSP |
| Measurement | Trajectory export with OTel GenAI-style spans; deterministic replay and counterfactual forks; evaluation with Wilson intervals and McNemar tests |

## Quick start

Requires Python 3.11+ on macOS or Linux. Windows is not supported. On Linux, install
[bubblewrap](https://github.com/containers/bubblewrap) first (`sudo apt install bubblewrap`): bash runs in an OS sandbox by default and
refuses to run if there isn't one.

```bash
pipx install flywhl-harness      # or: uv tool install flywhl-harness

mkdir agent-demo
flywhl serve -w agent-demo       # open the tokenized link it prints
```

With no API key set, the console uses the built-in `flywhl-demo` model, a scripted model that needs no network. The demo cards on the start
page walk through approvals, cancellation, compaction, subagents and loop detection.

To use a real model (the default is `deepseek:deepseek-flash`):

```bash
cd agent-demo
export DEEPSEEK_API_KEY=sk-...
flywhl doctor                        # streaming and tool round trip for each configured provider
flywhl serve -w .
flywhl chat --model kimi:kimi-k2.6   # also dashscope:qwen3.8-flash, minimax:MiniMax-M2.7, ollama:qwen3.5:9b-mlx
```

For Anthropic's official SDK, install the extra with `pipx install 'flywhl-harness[anthropic]'`, then use
`--model anthropic:claude-opus-5-5`.

The console also has a workbench: project switcher, file tree, editor and integrated terminal next to the session panel. The terminal and recursive file watching need `pipx install 'flywhl-harness[ide]'`. The terminal is your own shell, outside the sandbox; it is on by default only on loopback, and `--expose` needs an explicit `--terminal`. See the [quickstart](https://flywhlway.github.io/flywhl-harness/en/guide/quickstart).

The access token is on by default, even on loopback. It is stored in `~/.flywhl/server_token` and survives restarts.
The first run in a directory asks once whether you trust the workspace. Saying no still works; writes and external actions after the
agent has read files then need a person. `--trust` skips the question.

## Default security posture

The goal is that opening an untrusted repository is safe with no configuration. bash, command hooks, stdio MCP servers and
`verify_command` all run in an OS sandbox: `sandbox-exec` on macOS, bubblewrap on Linux.

**What it stops**

- Reading credential locations such as `~/.ssh` and cloud config, enforced by the kernel on real paths.
- Writing outside the workspace and temp directories.
- Reaching the network, unless the host is on the allowlist. The list starts empty, so this is effectively offline until you add a host, and a
  blocked call names the host and how to allow it.
- Local IPC that would bypass the sandbox: keychain, clipboard, `open`, launchd, Unix sockets.
- A repository's own config turning any of this off. Only your user config, a file passed with `-c`, or `--sandbox off` can do that.
- A repository's `AGENTS.md` gaining the authority of the system prompt. Project files run in a separate labelled message, and until you trust the workspace, what the agent reads there taints the session, so later writes need a person. The terminal asks once, `--trust` records it, and non-interactive runs stay untrusted.

If no sandbox is available, the harness refuses to run commands. It does not quietly fall back.

**What it does not stop**

- Things written into the workspace that you later run outside the sandbox: a `Makefile`, `.envrc` or `package.json` script.
- Data leaving through a host you allowed. The workspace is readable, so allowing a host anyone can upload to allows exfiltration.
- Kernel exploits. The sandbox shares the host kernel. It contains mistakes and injection-driven overreach, and it is not a boundary for
  multi-tenant use.

**Everyday consequences**

```bash
flywhl chat --net-allow pypi.org --net-allow files.pythonhosted.org   # let the model install packages
```

Commands that need your credentials (`git push` over SSH, `gh`, `kubectl`) fail in the sandbox. Run them in your own terminal, or let the
model request `outside_sandbox: true`, a separate human gate: `--yes`, `auto_approve`, rules and session grants cannot pass it. Unattended
runs refuse it unless you name the command up front with `flywhl run --approve-outside '<pattern>'`. A command a person approved, on the
spot or by pattern, keeps `SSH_AUTH_SOCK` so `git push` can reach your ssh-agent; tokens such as `GH_TOKEN` are still stripped.
`.git/hooks` and `.git/config` are read-only in the sandbox, so `git add` and `git commit` work while `git config`, `git remote add` and
`git push -u` do not.

Details: [workspace and sandbox](https://flywhlway.github.io/flywhl-harness/en/governance/workspace-sandbox) ·
[behavior changes by version](https://github.com/flywhlway/flywhl-harness/blob/main/CHANGELOG.md)

## Use as a library

```python
import asyncio
from typing import Annotated
from flywhl_harness import Harness, HarnessConfig, HookEvent, HookOutput, Effect, tool

@tool(effect=Effect.READ)
async def weather(city: Annotated[str, "City name"]) -> str:
    """Look up the weather for a city."""
    return f"{city}: sunny, 23°C"

async def main():
    async with Harness(HarnessConfig.load(workspace=".")) as h:
        h.tools.register(weather)

        @h.hooks.on(HookEvent.PRE_TOOL_USE, matcher="bash")
        async def no_rm(inp):
            if "rm " in inp.tool_input["command"]:
                return HookOutput(decision="deny", reason="Deleting files is not allowed")

        result = await h.run("What's the weather in Shanghai?", on_event=print)
        print(result.status, result.text)

asyncio.run(main())
```

## Project status

Beta. The supported use is a local, single-user developer tool. It is not built for multi-user or multi-tenant service, and the console
should not be exposed beyond loopback.

- CI runs the offline suite on Linux (Python 3.11–3.13) and macOS, runs the sandbox tests for real on both, and installs the wheel into a
  clean environment to verify the sandbox boundaries end to end.
- 46 live scenarios against real models live in `tests/live`, including the web tools, skills and plugins. They cost money and need keys, so they run outside CI, in a disposable container. The [0.4.0 release gate](https://github.com/flywhlway/flywhl-harness/blob/main/docs/quality-audit/evidence/release-gate-0.4.0.md) ran them through a single local OpenAI-compatible gateway: 25 passed, 7 failed because of gateway behavior or the model not following instructions, and 14 were skipped for lack of other providers' keys.
- Plugins and marketplaces are experimental: the manifest compatibility range, the `flywhl plugin` commands and the related settings may change in later versions.
- Open security gaps are listed rather than hidden. In a workspace you have trusted, outside content it holds (an exported issue, say) does
  not count as tainted; trust is bound to the path, not the content; and the OS sandbox shares the host kernel. See the
  [security chapter](https://flywhlway.github.io/flywhl-harness/en/governance/security) and the
  [readiness review](https://github.com/flywhlway/flywhl-harness/blob/main/docs/quality-audit/release-readiness.md).
- The [first benchmark](https://flywhlway.github.io/flywhl-harness/en/benchmark/) runs 24 mechanism scenarios on each of 5 models, plus 30 small tasks paired with the sandbox on and off, all at one commit. It is evidence for the harness mechanisms, not a claim about task success rates in real work.

## Documentation

- [English docs](https://flywhlway.github.io/flywhl-harness/en/): quick start and architecture in full, and a summary of each of the first 30 chapters
- [Chinese tutorial](https://flywhlway.github.io/flywhl-harness/): the full text, 32 chapters (long-term memory and skills are chapters 31 and 32)
- [Changelog](https://github.com/flywhlway/flywhl-harness/blob/main/CHANGELOG.md)

To read the code or run the examples and tests, clone the repository. The examples are not in the wheel.

```bash
git clone https://github.com/flywhlway/flywhl-harness && cd flywhl-harness
uv sync --all-extras
.venv/bin/python examples/11_kill9_cli_recover.py    # kill -9 a run, take over from another process, verify 7 invariants
.venv/bin/python -m pytest -q                        # runs inside an OS sandbox, in two stages
```

MIT License

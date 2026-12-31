<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gked/loci/main/docs/images/monogram-dark.svg">
  <img src="https://raw.githubusercontent.com/gked/loci/main/docs/images/monogram-light.svg" alt="Loci" width="96" height="96">
</picture>

<br/>
<br/>
<br/>

[![Tests](https://github.com/gked/loci/actions/workflows/test.yml/badge.svg)](https://github.com/gked/loci/actions/workflows/test.yml)
![python 3.13+](https://img.shields.io/badge/python-3.13+-1f3a68?style=flat)
![interface: MCP + web UI](https://img.shields.io/badge/interface-MCP_%2B_web_UI-7a5a2e?style=flat)
![tests: unit + browser e2e](https://img.shields.io/badge/tests-unit_%2B_browser_e2e-2d6a4f?style=flat)
![vault: plain Markdown](https://img.shields.io/badge/vault-plain_Markdown-4a4a4a?style=flat)
![licence: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm_NC_1.0.0-a4421f?style=flat)

![language: English](https://img.shields.io/badge/lang-en-1f3a68?style=flat) [![language: ru-RU](https://img.shields.io/badge/lang-ru--RU-a4421f?style=flat)](https://github.com/gked/loci/blob/main/README.ru.md)

<br/>

</div>

# Loci

**A personal knowledge graph that you own.** Loci keeps your notes, articles,
books, tasks, people, and conversations as plain Markdown files in a folder
that you choose. Your AI agent reads and writes these files through an MCP
server. A local web app shows them as a graph, and while it runs, the agent can
link you straight to a note you save.

**The problem.** Your knowledge is in many apps. The apps do not link to each
other. Your AI assistant keeps its memory on the vendor's servers, in the
vendor's format. When you search, you find only the note that you already
remember.

**What Loci does.**

- **Keeps everything in one place, as files.** Each item is one Markdown file
  with YAML frontmatter. You can open, `grep`, and commit the files with no
  other software. If you delete Loci, the files stay.
- **Links items with typed relations.** Each item has a stable 8-character ID,
  a type (`article`, `task`, `entity`, …), and typed links to other items
  (`is-based-on`, `contradicts`, `supersedes`, …). Links use IDs, so a rename
  does not break them.
- **Holds your agent to your vocabulary.** The types, fields, and relations
  are in versioned registries. Loci rejects an unknown type or relation on
  write. Your agent reads the registries before it writes.
- **Points at files. It does not move them.** An item can record where a file
  is: on your disk, in Google Drive, at a URL, in Gmail, and more.
- **Records each change.** Loci keeps a history of every write, also of edits
  that you make by hand.
- **Saves automatically.** Saves are automatic by default: the note is written
  without a confirmation prompt, except ask-first types (`project` by default)
  and anything your app's own permission settings still stop. In an app that
  can show cards, an experimental card (off by default; `review_card: auto` in
  `config.yml` turns it on, then restart the agent) shows an ask-first note as
  it will be stored. You edit it if you want, and nothing is written until you
  click Save.

**Who it is for.** You use an AI agent every day (see
[Agent support](#agent-support)). You want one place for what you read, write, and decide, in a
format that no platform owns.

Ask questions that a folder cannot answer: *what do I know about stoicism?*
returns the books, the reading logs, the notes, the people, and the links
between them.

![Loci topology view: force-directed graph coloured by node type](https://raw.githubusercontent.com/gked/loci/main/docs/images/graph-view.png)

**Status.** Work in progress, and a personal project. The author uses the
core every day. Some parts are not finished.
[Status and roadmap](https://github.com/gked/loci/blob/main/docs/roadmap.md)
tells you which parts.

---

## Quick start

**Requirements:** Python 3.13+ and [uv](https://docs.astral.sh/uv/), on one of the
supported systems below.

| Platform | Status | Notes |
|---|---|---|
| **macOS** (Apple Silicon) | **Supported** | The author's daily platform: macOS 26. Intel Macs and older macOS versions are untested. |
| **Windows 11 Pro 24H2** (build 26100), ARM64, with **x64 Python** | **Supported** | Install with `uv tool install --python cpython-3.13-windows-x86_64 loci-vault`. Checked in a VM: the full unit suite passed (1,877 tests, 49 skipped on purpose), the browser suite passed 82 of 83 (the one failure was a timing flake under load that passed 8 of 8 reruns), and Claude Code, Claude Desktop and Hermes each saved a note and found it again. Python for native ARM64 Windows does not install yet, because `cryptography` ships no ARM64 Windows wheel. There is no Windows CI, so this is a tested configuration, not a guarantee for every Windows machine. |
| Other Windows (Windows 11 on x64 hardware, Windows 10, Home or Server editions) | Not tested | No claim either way. |
| Linux | Not supported | CI runs the unit and browser suites on it. A manual install of the published package on Ubuntu (arm64) also worked. |

Tested platforms and agents are described in
[the setup guide](https://github.com/gked/loci/blob/main/docs/setup.md).

<!-- agent-install -->
### Install with an AI agent

Paste this to your agent:

```
Install loci-vault from PyPI and set it up. Follow https://pypi.org/project/loci-vault/
```

**Steps for the agent:**

1. Run `uv tool install loci-vault` (on Windows, use the command in the table
   above). The package is `loci-vault`. Do not install `loci`: that is an
   unrelated project.
2. If the shell cannot find `loci`, run `uv tool update-shell` and open a new
   shell.
3. Ask the user before you go on. `loci setup` changes the agent's settings:
   it installs the Loci skills and registers the `loci` MCP server. For Claude
   Code it also adds a `SessionEnd` hook to `~/.claude/settings.json`, which
   records the path of each finished session's transcript for the daily summary,
   and it registers the server in Claude Desktop if that is installed.
4. Run `loci setup --target claude` (Claude Code) or
   `loci setup --target hermes` (Hermes). For other agents, see
   [Agent support](#agent-support).
5. Check for a vault: if `~/.config/loci/config.yml` has a `vault_root`, keep
   it and skip the vault question. If not, ask the user where the vault must be
   (for example `~/loci/vault`).
6. Ask the user to restart the agent, because the Loci tools load only after a
   restart. A new session does not remember these steps, so for a new vault give
   the user this sentence to send after the restart: `Point Loci at <path>`.

Do not run `loci` with no arguments to test the install: with a vault set, it
starts the web server and does not return. Use `loci --help`.
<!-- /agent-install -->

The steps below are the same flow by hand.

**Updates.** At most once a day, while your agent or the web app is using it,
Loci asks PyPI whether a newer version exists. It sends nothing about you or your
vault. A new version stays listed in your review list until you have it, and your
agent also mentions it once after a save. Automatic installation is off by
default. When on (macOS and Linux, installed with `uv tool`), it installs after
every Loci process has closed. Loci started during those few seconds waits for
the install; if a command fails to launch, run it again. Change either setting under Settings in the web app, or ask
your agent. With the daily check off, Loci asks PyPI only when you ask it to;
`LOCI_UPDATE_CHECK=off` stops every request.

**1. Install from PyPI**

```bash
uv tool install loci-vault
```

> **The PyPI package is `loci-vault`, not `loci`.** The name `loci` on PyPI is an
> unrelated project. Do not run `uv tool install loci` or `pip install loci`.
> What you install is `loci-vault`; the commands it gives you are `loci` and
> `loci-mcp`.

**2. Connect it to your agent**

```bash
loci setup
```

This installs the skills and registers the MCP server in one step. If Loci
finds one supported agent, it uses it. If it finds several, it
asks you which. To skip the question, add `--target claude`,
`--target hermes`, or `--target all`. It is safe to run again.

Prefer the two halves? `loci skills` installs the skills and `loci register`
registers the server; `loci setup` is those two with one question.
For other agents, see [Agent support](#agent-support).

Saving feels slow? `loci telemetry on` records timings locally, and
`loci telemetry report` shows where the time went
([details](https://github.com/gked/loci/blob/main/docs/development.md#timing-telemetry)).

**3. Choose a vault folder**

Restart your agent. Then tell it where the vault must be:

```
Point Loci at ~/loci/vault
```

Use a folder that is one level inside a folder of its own, as in this example.
Loci puts two more folders next to the vault: `assets/` (files that you add)
and `loci-inbox/` (an inbox for batch import). With `~/loci/vault`, all three
are in `~/loci/`. With `~/vault`, they go directly into your home folder.

**4. Use it**

```
Save this article to my loci vault: https://example.com/post
What does my loci vault know about stoicism?
```

To browse the vault, start the web app:

```bash
loci        # opens on http://127.0.0.1:8765
```

| Command | What it is |
|---|---|
| `loci` | The web UI and its HTTP backend. Change the address with `--host` / `--port` (or `LOCI_UI_HOST` / `LOCI_UI_PORT`). It stops with an error if you did not do step 3. |
| `loci-mcp` | The stdio MCP server. Your agent starts it. Do not start it yourself. |

For upgrades, a checkout install, and sync, see
[docs/setup.md](https://github.com/gked/loci/blob/main/docs/setup.md).

---

## Agent support

Loci is a standard MCP server. Any agent that supports MCP can use it.

| Agent | Status |
|---|---|
| Claude Code | Fully supported and tested. The steps above install everything. |
| Claude Desktop (macOS, Windows) | Supported. `loci register` (or the checkout setup, `uv run setup.py`) registers it. |
| Hermes | Supported. `loci register --target hermes` and `loci skills --target hermes`. |
| DeepSeek Harness and other agents | Untested. Manual setup, or ask the agent to set itself up. [Steps](https://github.com/gked/loci/blob/main/docs/setup.md#other-agents-deepseek-harness-and-others). |
| Codex and other MCP clients | Expected to work. Not tested. Do the steps below. |

For an agent that `loci setup` does not cover:

1. Register the MCP server with your agent. For Codex:
   `codex mcp add loci -- loci-mcp`. For other agents, see their MCP
   documentation. The command to start is `loci-mcp`.
2. If your agent supports skills (`SKILL.md` folders), install the skills into
   its skills folder: `loci skills --dir <folder>`. For Codex, the folder is
   usually `~/.codex/skills`.
3. If your agent does not support skills, add this line to its instructions:
   "Before you save to or read from Loci, call the `read_skill` tool of the
   `loci` MCP server and follow the result."

**Your data and the model.** The vault stays on your machine. When your agent
reads a note to answer you, the agent sends that note to its model provider,
as with any other file that the agent reads.

---

## Documentation

**Use Loci**

| | |
|---|---|
| [The problem](https://github.com/gked/loci/blob/main/docs/problem.md) | Why Loci exists, and why a Markdown folder or a PKM app alone is not sufficient |
| [Setup](https://github.com/gked/loci/blob/main/docs/setup.md) | Install from PyPI, a release wheel, or a checkout. Upgrade. Sync and backup |
| [Examples](https://github.com/gked/loci/blob/main/docs/examples.md) | One prompt for each task: save, find, update, extend the ontology |
| [Using Loci](https://github.com/gked/loci/blob/main/docs/usage.md) | The mental model, saving, querying, the web UI, and the vault layout |
| [The ontology](https://github.com/gked/loci/blob/main/docs/ontology.md) | Types, relations, schemes, and how the registries are versioned |
| [Status and roadmap](https://github.com/gked/loci/blob/main/docs/roadmap.md) | What is stable, what is partial, what is next |

**Work on Loci**

| | |
|---|---|
| [CONTRIBUTING](https://github.com/gked/loci/blob/main/CONTRIBUTING.md) | Licence, CLA, and the rules for a pull request |
| [Development](https://github.com/gked/loci/blob/main/docs/development.md) | Repo layout, daily commands, releases |
| [Testing](https://github.com/gked/loci/blob/main/docs/testing.md) | The unit suite and the browser e2e suite |

**Reference**

| | |
|---|---|
| [File saving](https://github.com/gked/loci/blob/main/docs/file-saving.md) | How a file on disk becomes a vault node |
| [Execution flows](https://github.com/gked/loci/blob/main/docs/execution-flows.md) | What each install and upgrade path does, step by step |
| [Diagrams](https://github.com/gked/loci/blob/main/docs/diagrams.md) | Components and data flow |

---

## Licence

[PolyForm Noncommercial 1.0.0](https://github.com/gked/loci/blob/main/LICENSE).
Noncommercial use is free: personal use, research, teaching, and charities,
including changes and redistribution. **Commercial use needs a separate
licence.** To get one, open an issue.

Loci is source-available, not open source. The licence covers this software,
not the notes that you write with it. Your vault is yours.

## Contributing

Read [CONTRIBUTING.md](https://github.com/gked/loci/blob/main/CONTRIBUTING.md).
Each pull request needs a signed
[Contributor Licence Agreement](https://github.com/gked/loci/blob/main/CLA.md).
You sign one time, and you keep your copyright.

---

## About the name

***Loci*** /ˈloʊsaɪ/ (LOH-sy, or LOH-kee as a Roman said it) is Latin for
"places," the plural of *locus*. The name comes from the method of loci: a
classical memory technique. You put each thing that you want to remember in a
place that you know well, such as a room or a road. To remember it, you walk
back through that place. Loci gives your digital life the same kind of space:
each item has a fixed place, and you find it by its links and its path.

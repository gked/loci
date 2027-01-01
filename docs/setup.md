# Setup

**Platform: macOS, and Windows 11 Pro 24H2 (build 26100) on ARM64 with x64 Python.** See the [support table in the README](../README.md#quick-start) for what was checked and what is untested. Linux runs in CI but is not supported. On Windows, install with `uv tool install --python cpython-3.13-windows-x86_64 loci-vault`; the agent locations are in step 2 below.

Three ways to run Loci. **From PyPI** is the path for using it. A **release wheel** is the same package, downloaded from GitHub instead. **From a checkout** is what developing it needs.

---

## From PyPI

The path if you want to *use* Loci rather than work on it. The package is
[`loci-vault`](https://pypi.org/project/loci-vault/), with the web UI already
compiled inside it — so there is no checkout, no Node, and no build step.

**Requires:** Python 3.13+ and [uv](https://docs.astral.sh/uv/).

### 1. Install

```bash
uv tool install loci-vault
```

To pin a version: `uv tool install loci-vault==<version>`.

> **The PyPI package is `loci-vault`, not `loci`.** The bare name `loci` on PyPI
> belongs to an unrelated project, so do not run `uv tool install loci` or
> `pip install loci`. The commands and the import name are still `loci`.

That puts both console scripts on your PATH — `loci-mcp` (the stdio MCP server)
and `loci` (the HTTP API *and* the UI, from one process on
http://127.0.0.1:8765). If the shell still cannot find them, uv's tool
directory is not on your PATH yet: run `uv tool update-shell` and open a new
shell.

### 2. Install the skills and register the server

```bash
loci setup                                     # both of the commands below, one question
```

`loci setup` runs the two commands below for the agent(s) you pick (it asks
once when it finds several; `--target claude|hermes|all` skips the question)
and is safe to repeat. To do the halves yourself:

```bash
loci skills                                    # skill stubs → ~/.claude/skills/ or ~/.hermes/skills/
loci register                                  # register the MCP server
```

With one agent installed, both commands use it. With several (Claude Code and
Hermes), they ask which. Skip the question with `--target claude`,
`--target hermes`, or `--target all`. By hand, the registration is
`claude mcp add --scope user loci loci-mcp` or `hermes mcp add loci --command loci-mcp`.

**Upgrading from a Claude-only Loci:** `loci skills` used to write to
`~/.claude/skills/` unconditionally. It now looks for an agent first, and stops
with "No supported agent found" when neither `~/.claude` nor `~/.hermes`
exists and neither `claude` nor `hermes` is on PATH. `--target claude` installs
anyway. `loci register` also adds Loci to Claude Desktop's config on macOS and Windows when
Claude Desktop is installed, and leaves an existing `loci` entry alone.

On Windows (the configuration in the support table) the same two commands look in Hermes's native home,
`%LOCALAPPDATA%\hermes` (or `$HERMES_HOME`), and in `%APPDATA%\Claude` for Claude Desktop.

What lands in `~/.claude/skills/` is a stub per skill — its name and trigger
description, over "call `read_skill` and follow it". The skill itself is
served by the MCP server, assembled from the packaged procedure and
[your own additions](usage.md#customising-the-skills) kept in the vault, so
the installed copy never goes stale.

### 3. Point it at a vault

Restart your agent, then tell it where the vault should live — "point Loci at
~/loci/vault" — which is what the `set_vault_root` tool is for. The vault is
seeded on first use; nothing is written until you name a path.

Choose a vault folder that sits inside a folder of its own. Loci creates
`assets/` and `loci-inbox/` as **siblings** of the vault, in its parent folder
(see [vault structure](usage.md#vault-structure)). With `~/loci/vault` the three
sit together in `~/loci/`; with `~/vault` they land directly in your home
folder.

Do this before running `loci`: with no vault configured the server refuses to
start. The error it prints names `set_vault_root` first and `setup.py` second —
the latter only exists in a checkout, so `set_vault_root` is the wheel's way in.

### Upgrading

The inbox folder `loci-stage/` is now `loci-inbox/`, and Loci renames it for you. If
several computers share the folder, update Loci on all of them, and restart every
agent so that no older server is still running.

```bash
uv tool upgrade loci-vault      # the package name, not `loci`
```

The next time your agent starts `loci-mcp`, it refreshes the skill stubs of every
agent that already has Loci installed. It never adds Loci to an agent that does
not have it. To turn this off, set `LOCI_SKIP_SKILL_REFRESH=1`. You can still run
`loci skills` by hand.

A release's notes may open with a short preface — a couple of sentences on
what the release is about — written in the bump PR and printed above the
upgrade section. Below it comes whatever the upgrade asks of you, which
`scripts/release_notes.py` works out by diffing against the previous tag:

- **`META_VERSION` moved** — the files under `vault/meta/` are reseeded on the
  next start. Nothing to do, but your vault changes underneath you. Your own
  `*-user.*` files, the skill additions among them, are never touched.
- **A skill was added or its description reworded** — the stub in
  `~/.claude/skills/` (or `~/.hermes/skills/`) is stale until the next start of
  `loci-mcp`, or until `loci skills` runs. A change to the
  procedure itself needs nothing: the server serves it live.

Running `loci skills` regardless is the safe habit: it compares each installed
stub against the one it would write and does nothing if nothing moved.

How releases are built and published is [Releasing](development.md#releasing).

---

## Other agents (DeepSeek Harness and others)

`loci register` and `loci skills` set up Claude Code, Claude Desktop and Hermes.
For any other agent, including [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)
(`dsh`), Loci does not write the agent's config files: they differ per agent, and
some are developer previews that change. These steps are **untested**. If the
agent's own docs disagree, the agent's docs win.

**Ask the agent to set itself up.** Paste this into a session with the agent:

> Set up Loci for yourself. Loci is an MCP server plus four skills.
>
> 1. Register an MCP server named `loci` that runs the command `loci-mcp` over
>    stdio. Use this agent's current documentation for how, and check it first,
>    since the format may have changed. If the config file is a list that
>    currently holds only `[]`, replace the `[]` instead of appending below it.
> 2. Find the folder where this agent reads skills (`<name>/SKILL.md`
>    folders). Run `loci skills --dir <that folder>`.
> 3. If this agent has no skills support, add this to its instructions:
>    "Before you save to or read from Loci, call the `read_skill` tool of the
>    `loci` MCP server and follow the result."
> 4. Restart or reload, then confirm the `loci` tools are listed, and tell me
>    what you did.

**By hand, for DeepSeek Harness** (from its documentation; not run on a real
install). Skills go in `$DSH_HOME/skills` (default `~/.dsh/skills`):

```bash
loci skills --dir ~/.dsh/skills
```

There is no `dsh mcp add`. Put this in `~/.dsh/cordis.patch.yml` (every profile)
or `~/.dsh/profiles/<profile>/cordis.patch.yml`, replacing the `[]` a fresh file
contains:

```yaml
- insert:
    - id: mcp-loci
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: loci
        transport: stdio
        command: loci-mcp
```

Then restart `dsh`. `dsh --profile web --dump-config` shows whether the entry
loaded. Its tools appear as `mcp__loci__<tool>`.

---

## From a release wheel

The same package, downloaded from the [GitHub Release](https://github.com/gked/loci/releases)
instead of PyPI. Use it to pin a build PyPI does not serve, or when PyPI is not
reachable. It needs [`gh`](https://cli.github.com/) as well as uv.

The asset is called `loci_vault-<version>-py3-none-any.whl` — the version is the only
part that moves, so download into an empty directory and let a glob install it:

```bash
rm -rf /tmp/loci-wheel
gh release download --repo gked/loci --pattern '*.whl' --dir /tmp/loci-wheel
uv tool install /tmp/loci-wheel/loci_vault-*.whl
```

With no tag, `gh release download` takes the newest release. Name a tag
(`v0.2.0`) to pin one. The directory is emptied first because the glob has to
match exactly one file. Then continue from [step 2](#2-install-the-skills-and-register-the-server).

To upgrade, repeat the commands with `uv tool install --force`, then run
`loci skills`.

---

## From a checkout

Runs the MCP server directly from a clone of the repo. Take this path if you
will be changing Loci as well as using it; the UI is served separately by vite
here, and `setup.py` stands in for the wheel's `loci skills` + `claude mcp add`.

**Requires:** Python 3.13+, [uv](https://docs.astral.sh/uv/), [rclone](https://rclone.org/) (optional, for backup), Node 20+ (optional, for the web UI)

> **Just want to use Loci?** [Install from PyPI](#from-pypi)
> instead — no checkout, no Node, and the UI comes compiled inside it. The steps
> below are for developing Loci itself (`make dev`, `make run`).

### 1. Clone the repo

```bash
git clone https://github.com/gked/loci.git
cd loci
```

### 2. Initialize

```bash
uv run setup.py
```

This will:
- Install dependencies via uv
- Ask where the vault should live — an absolute path, required, no default
  (keep it outside the checkout; `~` is expanded for you)
- Ask which rclone remote to use, if you want one
- Create the vault folder structure and seed meta dictionaries
- Register the MCP server with Claude Code and Claude Desktop

Answers are written to `~/.config/loci/config.yml` (or
`$XDG_CONFIG_HOME/loci/config.yml`), outside the checkout so that an install
without one keeps its settings. If you have an older `config.yml` at the project
root, the first run copies it across and renames it `config.yml.migrated`.
Set `LOCI_CONFIG` to use a different file.

### 3. Configure a remote (optional)

```bash
cp sync/rclone.conf.sample ~/.config/rclone/rclone.conf
# edit with your credentials
```

Pull the vault from the remote on first setup:

```bash
./sync/sync.sh pull
```

Read [sync and backup](#sync-and-backup) before relying on this. It is a manual
script, not background sync.

### 4. Install the Loci skills

For Hermes the folder is `~/.hermes/skills/`; the example below shows Claude Code.
`uv run setup.py` already did this — step 2 installs a stub for each of the
four skills. To reinstall them, or to see which are out of date:

```bash
uv run loci skills
```

It compares every packaged skill's stub against what is in `~/.claude/skills/`,
says which need installing or updating, and asks before writing:

```
Loci skills → /Users/you/.claude/skills

  loci-inbox             install
  loci-ingest-directory  install
  loci-query             up to date
  loci-save              update

2 to install, 1 to update
Proceed? [y/N]
```

A stub is the skill's name and trigger description over one instruction: call
`loci__read_skill` and follow what it returns. The procedure is served by the
MCP server, with [your additions](usage.md#customising-the-skills) appended,
so editing `src/loci/skills/<name>/SKILL.md` is live without reinstalling
anything. The stub only changes when a skill is added, removed, or its
description reworded — and the git hooks run this command for you when a pull
brings that in. `--yes` skips the prompt, `--dir` installs somewhere other
than `~/.claude/skills`.

### 5. Restart the MCP server

If a desktop app manages the server, quit and reopen it. In a terminal agent, restart the session or toggle the MCP connection. To run the server by hand:

```bash
./run_server.sh
# or directly:
uv run loci-mcp
```

### 6. Test it

Open your agent and say:

```
Save this to my loci vault as a note: Loci is now set up and working.
```

### Building a wheel from the checkout

To install your own build as a real tool, with the UI compiled in:

```bash
make wheel                              # dist/*.whl; compiles app/ first
uv tool install --force dist/loci_vault-*.whl
```

Use `make wheel`, never a bare `uv build`: a bare build ships a wheel with no UI.
Needs Node 20+.

---

## Sync and backup

**There is no automatic sync.** What exists is a thin rclone wrapper you run
yourself. Treat
multi-device use as unfinished.

`sync/sync.sh` takes a direction and shells out to rclone:

```bash
./sync/sync.sh push     # local vault  ->  remote  (rclone sync)
./sync/sync.sh pull     # remote       ->  local   (rclone sync)
./sync/sync.sh bisync   # two-way      (rclone bisync)
```

Things to know before trusting it:

- **`push` and `pull` are mirrors, not merges.** Both call `rclone sync`, which
  makes the destination match the source. A `pull` overwrites local changes the
  remote hasn't seen; a `push` does the reverse. There is no conflict handling.
- **`bisync` needs seeding.** The first run has to be
  `rclone bisync <local> <remote> --resync` by hand, and it is the least
  exercised path here.
- **Nothing runs on a schedule locally.** No watcher, no daemon, no hook. If you
  don't run the script, nothing moves.
- **The sync itself is not covered by tests.** The suite checks that `sync.sh`
  finds your config (`LOCI_CONFIG`, then `$XDG_CONFIG_HOME/loci/config.yml` or
  `~/.config/loci/config.yml`, then a project-root `config.yml`), but it never
  runs rclone.

If you need the vault on more than one machine today, the more reliable option
is to put it inside a folder your existing sync client already manages
(Nextcloud, Dropbox, iCloud Drive) and leave `sync.sh` alone.

---

## Language

An optional `language` key in `config.yml` (or the environment variable
`LOCI_LANGUAGE`) takes `en` (the default) or `ru-RU`, for example
`language: ru-RU`. It makes the MCP server serve the Russian skill procedures to
the agent (`read_skill`) and sets the web UI's default language. The UI also has
a language switch in its header, and the browser remembers your choice.

---

## Review before save

Saving is automatic by default: a note whose type is automatic (the packaged
default, see `vault/skills/behavior.yaml`) is written straight through
`write_vault` with no preview, while a type marked ask-first is previewed first.
An optional `review_before_save` key in `config.yml` (or the environment variable
`LOCI_REVIEW_BEFORE_SAVE`) forces review for *every* note type, automatic ones
included, when set to `true`; it defaults to unset, i.e. off. With it on, the
agent must show you a note before it is saved, and the server enforces this: a
`write_vault` call that did not come through `propose_save` is refused with an
error that says what to do. With the [review card](#review-card-experimental) on, in Claude Desktop the card holds the save token and the
agent is not given one, outside a batch window. In an agent that cannot show the card (including Dispatch, which declares
the card but does not show it), the agent previews the note in chat and saves
it with the token `propose_save` returned; the note it saves must be the note it
showed. The server cannot see whether you said yes in chat, so the card is the stronger
confirmation. A batch you approve as one plan (the inbox, a directory
import) is not reviewed note by note. The check covers `write_vault`, and `save_asset` when it
would write a document from text (plain or base64; text sent with another `node_type`, such as
an `asset`, is not checked); files and media, `patch_vault` and the inbox's file batch
are not reviewed. A batch window stays open for two hours and covers any save from any
client of the same server. The agent opens it with `begin_batch`, and the server cannot tell
whether you approved a batch, so the check stops an agent that forgets the preview, not one
that sets out to skip it. Leave it unset (or set it to `false`) to keep saving automatic.

### When an agent says a card is shown and you see none

With [`review_card: auto`](#review-card-experimental), the server shows the card to any client that says it can render one. Some say so and
don't: Dispatch is known and handled already, but another client can do the same. Set
`LOCI_REVIEW_CARD=off` in the `env` of that client's Loci MCP entry and restart it;
that changes only that client. (`review_card: off` in `config.yml` moves every client,
Claude Desktop included, to the chat review at once; restart the agent to stop the card
being drawn at all. Until then a card may still appear and say to confirm in the chat.) The agent shows
the draft in chat, and the save still needs the token from `propose_save`.
The same setting turns off the View card; the agent then gives a link or the file path.

## Review card (experimental)

The same key also turns on the [View card](usage.md#links-to-a-note) for saved notes.

An optional `review_card` key in `config.yml` (or the environment variable
`LOCI_REVIEW_CARD`, which wins) takes `off` (the default) or `auto`. With `auto`,
a client that renders MCP Apps, such as Claude Desktop, shows a card with the note
before it is saved; with `off`, every agent confirms a save in chat (and with
review before save on, still saves with the token from `propose_save`). `on`,
`true`, `yes` and `1` also mean `auto`; any other value means `off`, and a blank
environment variable is ignored. Restart the agent after turning it on: the server
decides at start-up whether to offer the card at all. Turning it off in `config.yml` works at once (every
client moves to the chat review), but a card can still be drawn, saying to confirm in
the chat, until the agent restarts. See
[Reviewing a save before it is written](usage.md#reviewing-a-save-before-it-is-written).

---

## Server environment variables

Read by `src/loci/mcp_server.py`:

| Var | Meaning |
|---|---|
| `LOCI_TRANSPORT` | `stdio` (default) or `sse` |
| `LOCI_VAULT_ROOT` | Path to the knowledge vault, overriding the config file |
| `LOCI_CONFIG` | Path to the config file, overriding `~/.config/loci/config.yml` |
| `LOCI_LANGUAGE` | `en` (default) or `ru-RU`, overriding `language` in the config file |
| `LOCI_REVIEW_BEFORE_SAVE` | `true` or `false` (default unset, i.e. off), overriding `review_before_save` in the config file |
| `LOCI_REVIEW_CARD` | `off` (default) or `auto`, overriding `review_card` in the config file. Read when the server starts, so restart the agent after turning it on |
| `LOCI_UI_PORT` | Port where the web app is looked for when giving note links, default `8765` |
| `LOCI_PORT` | SSE only, default `8000` |
| `LOCI_TOKEN` | SSE only, optional bearer auth |

> **Warning:** SSE listens on all interfaces over plain HTTP. Set `LOCI_TOKEN`
> and put a TLS-terminating proxy in front before you expose it beyond your
> own machine. Without a token, anyone who can reach the port can read and
> write the vault.

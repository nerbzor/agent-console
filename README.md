# agent-console

> **Moved.** This repo is archived; the bench now lives in the company repo at
> [`CEF-AI/agent-catalog` → `agents/agent-console`](https://github.com/CEF-AI/agent-catalog/tree/feat/design-agents/agents/agent-console)
> (on branch `feat/design-agents` until that merges to `main`). Changes go there.

A local web bench for running and comparing [Cere](https://pypi.org/project/cere/) Dragon 1 agents in Cere sandboxes.
Pick an agent, change its setup for one run (model, tools, MCP servers, skills, secrets, limits or the raw
definition), run it, watch its events stream in, and compare it with an earlier run.

## Prerequisites

- Docker (Docker Desktop, OrbStack or Colima).
- A Cere account. You sign in from the browser on first run; no `cere` CLI needed on your machine.

## Run it

```sh
git clone <this repo> && cd agent-console
./run.sh            # builds the image and serves http://localhost:8080
```

Open http://localhost:8080. With no login yet, a short getting-started guide opens: sign in (wallet or access token),
pick a model (it sends the model a tiny test message), and pick an agent: the bundled `hello` starter (`gemma4_31b`,
no tools), a JSON file, or the agents in your bucket. Skip it any time; reopen it from Settings › Getting started.

Options:

| Variable | Effect |
|---|---|
| `CERE_CONFIG_DIR=~/.config/cere` | Use your terminal's `cere login` as the "default" profile |
| `AGENTS_DIR=~/my-agents` | Also list the `cere.agent/v1` JSON files in that folder (mounted read-only) |
| `PORT=8081` | Serve on another local port |

`./run.sh` replaces the running container. Runs in progress keep going in their sandbox, but the bench forgets
which page was following them, so check `curl -s localhost:8080/api/runs?limit=10` for `"running"` first.

## What it does and where things live

- `app.py`: standard-library HTTP server over the `cere` SDK (agents, runs, sign-in, profiles, secrets).
- `static/index.html`: the whole UI.
- `cerekit.py`: shared logic (per-run overrides, tools, MCP and egress rules, secret targets, model list),
  used by both the bench and `cli/cere-iter.py`.
- `cli/cere-iter.py`: a one-file CLI for the same iterate-and-compare loop in a terminal (`--help`).
- `agents/`: bundled starter agents.
- All state is in `~/.agent-console` on your machine: logins (`cere/` and `profiles/`), agents you opened
  (`agents/`) and UI state. Nothing is written into this folder. The server listens on 127.0.0.1 only.

Every run passes your current login as a run-only model key, so a stale stored `ddc-inference` secret
doesn't break runs.

## Provenance

`requirements.txt` pins `cere` by SHA-256, the base image is pinned by digest, and CI's checkout action by commit.
`scripts/verify-cere.sh` re-checks the pinned hashes against what PyPI serves (CI runs it on every push).
This proves the bytes match the upstream release, not that the upstream release is safe.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.txt
.venv/bin/python -m unittest discover -s tests
.venv/bin/python cli/cere-iter.py --selftest
```

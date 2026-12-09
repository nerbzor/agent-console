#!/usr/bin/env python3
"""cere-iter — rapid iteration for Dragon 1 sandbox agents.

One file, no install. Requires only the `cere` CLI (pip install cere; cere login).

  python cere-iter.py ls                      list agents (bucket + local .json)
  python cere-iter.py run <name-or-file.json> run an agent once
        --tools bash,webfetch                 override tools (default: definition's)
        --model glm-5.3-flash                 override model
        --skills ./skills-dir                 inject files under /workspace/skills/
        --config run.json                     attach as /workspace/run-config.json
        --prompt prompt.md                    append file content to the task text
        --payload p.json                      {"prompt": ...} or raw JSON -> task text
        --label exp-a --keep
  python cere-iter.py diff                    last two runs, side by side + plain diff
  python cere-iter.py diff 2 5                any two runs (1-based, oldest = 1)
  python cere-iter.py show 4                  print one run's output
  python cere-iter.py --selftest              check the pure logic

Run records are plain files in ~/.cere-iter/runs/<ts>-<label>/ — payload,
effective definition, injected files, output.md, output.json, meta.json.
You judge the outputs yourself; diff is textual.
"""
import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parent.parent))  # repo root: cerekit.py
import cerekit  # noqa: E402  shared with agent-console
import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home() / ".cere-iter"
RUNS = HOME / "runs"
AGENT_CACHE = HOME / "agents"
TOOLS = {"bash", "read", "write", "edit", "notebookedit", "grep", "glob",
         "webfetch", "websearch"}


def cere_bin() -> str:
    for cand in (os.environ.get("CERE_BIN"), ".venv/bin/cere", "cere"):
        if cand and shutil.which(cand) or (cand and Path(cand).exists()):
            return cand
    sys.exit("error: cere CLI not found — pip install cere, then cere login")


def cere(*args, timeout=1800) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([cere_bin(), *args], capture_output=True,
                          text=True, timeout=timeout)


# ---------- pure logic (self-tested) ----------

def apply_overrides(defn: dict, tools=None, model=None) -> dict:
    """Return a copy of the definition with tools/model replaced (logic in cerekit)."""
    try:
        d, _ = cerekit.apply_overrides(defn, tools=tools or None, model=model)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    return d


def payload_to_task(payload_text: str, prompt_text: str = "",
                    has_config: bool = False) -> str:
    """Payload JSON -> task text; prompt.md appended; config pointer added."""
    try:
        obj = json.loads(payload_text)
        task = obj.get("prompt") if isinstance(obj, dict) and "prompt" in obj \
            else json.dumps(obj, indent=2)
    except json.JSONDecodeError:
        task = payload_text.strip()
    parts = [task]
    if prompt_text.strip():
        parts.append(prompt_text.strip())
    if has_config:
        parts.append("A run configuration file is at /workspace/run-config.json "
                     "— read it first and follow it.")
    return "\n\n".join(p for p in parts if p)


def parse_usage(stdout: str) -> dict:
    """Pull the run summary line cere prints at the end of a run."""
    m = re.search(
        r"run (\S+), sandbox (\S+): (\d+) turns?, .*? tokens in (\d+) out (\d+)",
        stdout)
    if not m:
        return {}
    d = {"run_id": m.group(1), "sandbox_id": m.group(2),
         "turns": int(m.group(3)), "tokens_in": int(m.group(4)),
         "tokens_out": int(m.group(5))}
    s = re.search(r"wall ([\d.]+) ?s", stdout)
    if s:
        d["duration_s"] = float(s.group(1))
    return d


def meta_verdict(a: dict, b: dict) -> str:
    """One line: what changed between two metas."""
    bits = []
    for k in ("tools", "model", "label"):
        if a.get(k) != b.get(k):
            bits.append(f"{k}: {a.get(k)} -> {b.get(k)}")
    for k in ("turns", "tokens_in", "tokens_out"):
        if a.get(k) is not None and b.get(k) is not None and a[k] != b[k]:
            sign = "+" if b[k] > a[k] else ""
            bits.append(f"{k} {sign}{b[k] - a[k]}")
    return "; ".join(bits) if bits else "same configuration"


def selftest() -> None:
    d = apply_overrides({"tools": ["Bash"], "model": {"model": "x"}},
                        tools="bash,webfetch", model="glm-5.3-flash")
    assert d["tools"] == ["Bash", "WebFetch"] and d["model"]["model"] == "glm-5.3-flash"
    assert payload_to_task('{"prompt":"hi"}') == "hi"
    assert '"a": 1' in payload_to_task('{"a": 1}')
    t = payload_to_task("{}", prompt_text="Be brief.", has_config=True)
    assert "Be brief." in t and "/workspace/run-config.json" in t
    u = parse_usage("run 01abc, sandbox sb-01x: 13 turns, 12 tool calls, 142.8 s, "
                    "model tokens in 10854 out 8651\nwall 119.1s")
    assert u["sandbox_id"] == "sb-01x" and u["turns"] == 13 and u["tokens_in"] == 10854
    assert u["duration_s"] == 119.1
    u1 = parse_usage("run 01d, sandbox sb-01y: 1 turn, 0 tool calls, 7.0 s, "
                     "model tokens in 1098 out 135")
    assert u1["turns"] == 1 and u1["tokens_out"] == 135
    assert "tokens_in +214" in meta_verdict({"tokens_in": 100},
                                            {"tokens_in": 314, "tools": "a"})
    print("selftest ok")


# ---------- commands ----------

def cmd_ls(_args) -> None:
    out = cere("agent", "list")
    print("bucket:")
    print(out.stdout.strip() or "  (none)")
    local = sorted(Path.cwd().glob("*.json"))
    if local:
        print("local:")
        for p in local:
            print(f"  {p.name}")


def resolve_definition(name_or_file: str) -> Path:
    p = Path(name_or_file)
    if p.suffix == ".json" and p.exists():
        return p
    AGENT_CACHE.mkdir(parents=True, exist_ok=True)
    r = cere("agent", "pull", name_or_file, timeout=120)
    files = sorted(AGENT_CACHE.glob("*.json"), key=lambda x: x.stat().st_mtime)
    if files and (r.returncode == 0 or f"'{name_or_file}'" in r.stdout):
        return files[-1]
    sys.exit(f"error: cannot load '{name_or_file}' — not a local file and "
             f"bucket pull failed:\n{r.stderr.strip() or r.stdout.strip()}")


def next_run_dir(label: str) -> Path:
    RUNS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", label or "run").strip("-") or "run"
    return RUNS / f"{ts}-{safe}"


def cmd_run(args) -> None:
    src = resolve_definition(args.agent)
    defn = json.loads(src.read_text())
    effective = apply_overrides(defn, args.tools, args.model)

    payload_text = args.payload.read_text() if args.payload else \
        '{"prompt": "' + (args.prompt_text or input("task> ")) + '"}'
    prompt_text = args.prompt.read_text() if args.prompt else ""

    run_dir = next_run_dir(args.label)
    files_dir = run_dir / "files"
    files_dir.mkdir(parents=True)

    (run_dir / "payload.json").write_text(payload_text)
    (run_dir / "definition-used.json").write_text(
        json.dumps(effective, indent=2) + "\n")
    for f in (args.skills and Path(args.skills).rglob("*") or []):
        if f.is_file():
            shutil.copy2(f, files_dir / f.name)
    if args.config:
        shutil.copy2(args.config, files_dir / "run-config.json")

    task = payload_to_task(payload_text, prompt_text, has_config=bool(args.config))
    if args.payload is None and args.prompt_text is None:
        pass  # interactive prompt already consumed

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump(effective, tf)
        tmp_def = tf.name

    file_args = []
    for f in files_dir.iterdir():
        remote = "/workspace/run-config.json" if f.name == "run-config.json" \
            else f"/workspace/skills/{f.name}"
        file_args += ["--file", f"{f}={remote}"]

    label = args.label or "run"
    for attempt in (1, 2):  # 503 no_capacity -> retry once
        r = cere("agent", "run", "-f", tmp_def, *file_args, task,
                 *(["--keep"] if args.keep else []),
                 *(["--label", f"iter={label}"] if label else []))
        if r.returncode == 0 and "503" not in r.stderr:
            break
        if attempt == 1:
            print("retrying (create returned 503?)…", file=sys.stderr)
    Path(tmp_def).unlink(missing_ok=True)

    (run_dir / "stdout.log").write_text(r.stdout + r.stderr)
    usage = parse_usage(r.stdout + "\n" + r.stderr)
    output_md = ""
    if usage.get("sandbox_id") and not args.keep:
        g = cere("sandbox", "get-file", usage["sandbox_id"],
                 "/workspace/output.md", timeout=120)
        if g.returncode == 0:
            output_md = g.stdout
    if not output_md:  # fall back: last prose block of stdout
        blocks = [b for b in r.stdout.split("\n\n") if len(b) > 80]
        output_md = blocks[-1] if blocks else r.stdout[-2000:]

    meta = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "label": label, "agent": src.stem, "file": str(src),
            "tools": effective.get("tools", []),
            "model": effective.get("model", {}).get("model"),
            "payload_sha256": hashlib.sha256(payload_text.encode()).hexdigest()[:16],
            "definition_sha256": hashlib.sha256(
                json.dumps(effective, sort_keys=True).encode()).hexdigest()[:16],
            "skills": sorted(f.name for f in files_dir.iterdir()),
            "config": bool(args.config), "prompt_md": bool(args.prompt),
            "keep": args.keep, **usage}
    (run_dir / "output.md").write_text(output_md)
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    print(output_md)
    print("─" * 60)
    print(f"run {len(list(RUNS.iterdir()))} · saved {run_dir} · "
          f"{meta.get('turns', '?')} turns, {meta.get('tokens_in', '?')} tok in / "
          f"{meta.get('tokens_out', '?')} out"
          + (f", {meta['duration_s']}s" if "duration_s" in meta else ""))


def list_runs() -> list:
    if not RUNS.exists():
        return []
    return sorted(p for p in RUNS.iterdir() if p.is_dir())


def pick_runs(specs) -> list:
    runs = list_runs()
    if not specs:
        if len(runs) < 2:
            sys.exit("error: need two runs to diff — run something first")
        return runs[-2:]
    out = []
    for s in specs:
        try:
            out.append(runs[int(s) - 1])
        except (IndexError, ValueError):
            sys.exit(f"error: no run #{s} — have {len(runs)}")
    return out


def load_meta(run: Path) -> dict:
    f = run / "meta.json"
    return json.loads(f.read_text()) if f.exists() else {}


def cmd_diff(args) -> None:
    a, b = pick_runs(args.runs)
    ma, mb = load_meta(a), load_meta(b)
    ta = (a / "output.md").read_text() if (a / "output.md").exists() else ""
    tb = (b / "output.md").read_text() if (b / "output.md").exists() else ""

    print(f"A = {a.name}")
    print(f"B = {b.name}")
    print(f"Δ {meta_verdict(ma, mb)}")
    print("═" * 60)
    width = max(20, (os.get_terminal_size().columns - 8) // 2) \
        if sys.stdout.isatty() else 60
    la, lb = ta.splitlines(), tb.splitlines()
    for side in ("A", "B"):
        lines = la if side == "A" else lb
        print(f"── {side} " + "─" * max(1, width - 5))
        for line in lines[:80]:
            print(f"{side} {line[:width]}")
        if len(lines) > 80:
            print(f"{side} … ({len(lines) - 80} more lines)")
    print("═" * 60 + "\nplain diff (A -> B):")
    dl = list(difflib.unified_diff(la, lb, fromfile="A", tofile="B", lineterm=""))
    print("\n".join(dl if dl else ["(outputs identical)"]))


def cmd_show(args) -> None:
    (run,) = pick_runs([args.run])
    out = run / "output.md"
    print(out.read_text() if out.exists() else "(no output.md in this run)")
    m = load_meta(run)
    print("─" * 60)
    print(f"{run.name} · {m.get('agent')} · tools {m.get('tools')} · "
          f"model {m.get('model')} · {m.get('turns')} turns")


def main() -> None:
    if "--selftest" in sys.argv:
        selftest()
        return
    ap = argparse.ArgumentParser(prog="cere-iter",
                                 description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ls", help="list agents")
    r = sub.add_parser("run", help="run an agent once")
    r.add_argument("agent", help="bucket name or local .json file")
    r.add_argument("--tools", help="comma list, e.g. bash,webfetch")
    r.add_argument("--model")
    r.add_argument("--skills", help="dir or file(s) to inject as /workspace/skills/")
    r.add_argument("--config", help="file attached as /workspace/run-config.json")
    r.add_argument("--prompt", help="file whose text is appended to the task")
    r.add_argument("--payload", help="JSON file with the run's task")
    r.add_argument("--prompt-text", help=argparse.SUPPRESS)  # for tests
    r.add_argument("--label")
    r.add_argument("--keep", action="store_true", help="leave sandbox running")
    d = sub.add_parser("diff", help="compare two runs (default: last two)")
    d.add_argument("runs", nargs="*", help="run numbers, 1-based")
    s = sub.add_parser("show", help="show one run's output")
    s.add_argument("run")
    args = ap.parse_args()
    {"ls": cmd_ls, "run": cmd_run, "diff": cmd_diff, "show": cmd_show}[args.cmd](args)


if __name__ == "__main__":
    main()

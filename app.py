"""agent-console: a local web bench over the cere SDK.

Pick an agent (bucket, local folder or an imported file), change its setup for one run
(model, tools, MCP servers, skills, secrets, limits or the raw definition), run it in a
Cere sandbox, stream its events, and compare it with an earlier run. Also manages
logins: several accounts ("profiles"), browser sign-in, access tokens, S3 credential.
Standard library + cere + cerekit (shared with cere-iter.py).
"""
import json
import os
import re
import subprocess
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cere
import cerekit
from cere import _s3  # the SDK's S3 helper (pinned cere version; tests/test_cerekit.py guards the calls used)

STATIC = Path(__file__).parent / "static"
STARTERS = Path(__file__).parent / "agents"                          # bundled starter agents
AGENTS_DIR = Path(os.environ.get("AGENTS_DIR", "/agents"))          # optional, read-only: your agents folder
DATA = Path(os.environ.get("DATA_DIR", "/data"))                     # writable: imports, profiles, state
IMPORTED = DATA / "agents"
PROFILES = DATA / "profiles"
DEFAULT_CONFIG = Path.home() / ".config/cere/config.json"           # "default" profile (run.sh mounts it)
STATE = DATA / "state.json"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

JOBS = {}
LOGINS = {}  # pending browser sign-ins: id -> (Popen, profile)
LOCK = threading.Lock()


# ---------- profiles (accounts) ----------

def _state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def profile_path(name):
    return DEFAULT_CONFIG if name == "default" else PROFILES / name / "config.json"


def active_profile():
    name = _state().get("active", "default")
    return name if name == "default" or profile_path(name).parent.is_dir() else "default"


def use_profile(name):
    os.environ["CERE_CONFIG"] = str(profile_path(name))
    cere.set_default_client(None)  # the next call builds a client from that file


def set_active(name):
    DATA.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({**_state(), "active": name}))
    use_profile(name)


def cli(*args, stdin=None, profile=None, timeout=60):
    env = {**os.environ, "CERE_CONFIG": str(profile_path(profile or active_profile()))}
    r = subprocess.run(["cere", *args], input=stdin, capture_output=True, text=True, env=env, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def whoami(profile):
    if not profile_path(profile).exists():
        return {"signed_in": False, "detail": "no login saved"}
    code, out = cli("whoami", profile=profile)
    info = {}
    for line in out.splitlines():
        m = re.match(r"^(\w[\w ]*?)\s{2,}(.+)$", line)
        if m:
            info[m.group(1).strip()] = m.group(2).strip()
    exp = re.search(r"(\d{4}-\d\d-\d\dT[\d:]+Z)", info.get("expires", ""))
    s3 = next((v for k, v in info.items() if k.lower().startswith("s3")), None)
    return {"signed_in": code == 0 and "bucket" in info, "detail": out if code else "",
            "api": info.get("api"), "bucket": info.get("bucket"), "owner": info.get("owner"),
            "expires_at": exp.group(1) if exp else None, "s3": s3, "raw": out}


def account():
    names = ["default"] + sorted(p.name for p in PROFILES.glob("*") if p.is_dir())
    act = active_profile()
    return {"active": act, "me": whoami(act), "profiles": names}


def login_start(profile, days):
    path = profile_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CERE_CONFIG": str(path)}
    p = subprocess.Popen(["cere", "login", "--no-browser", "--days", str(days)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
    url = code = None
    deadline = time.time() + 20
    while time.time() < deadline:
        line = p.stdout.readline()
        if not line:
            break
        if m := re.search(r"shows the code ([A-Z0-9-]+)", line):
            code = m.group(1)
        if m := re.search(r"(https://\S+/cli/authorize\S+)", line):
            url = m.group(1)
        if "Reading the code" in line:
            break
    if not url:
        p.kill()
        raise RuntimeError("cere login did not print a sign-in link")
    lid = uuid.uuid4().hex[:10]
    LOGINS[lid] = (p, profile)
    return {"login": lid, "url": url, "code": code}


def login_finish(lid, code):
    if lid not in LOGINS:
        raise RuntimeError("this sign-in expired; start again")
    p, profile = LOGINS.pop(lid)
    try:
        out, _ = p.communicate(code.strip() + "\n", timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        raise RuntimeError("cere login did not finish within 60 s")
    lines = [l for l in out.strip().splitlines() if l.strip()]
    if p.returncode:
        raise RuntimeError(lines[-1] if lines else "sign-in failed")
    set_active(profile)
    return {"ok": True, "message": lines[0] if lines else "Signed in"}


def _ok(code_out):
    code, out = code_out
    lines = [l for l in out.splitlines() if l.strip()]
    if code:
        raise RuntimeError(lines[-1] if lines else "cere failed")
    use_profile(active_profile())
    return {"ok": True, "message": lines[0] if lines else "Done"}


_BALANCE = {}  # owner -> (fetched_at, result): the chain read is cached briefly


def balance():
    owner = whoami(active_profile()).get("owner")
    if not owner:
        raise ValueError("Sign in to see the balance")
    hit = _BALANCE.get(owner)
    if not hit or time.time() - hit[0] > 30:
        hit = _BALANCE[owner] = (time.time(), cerekit.deposit_balance(owner))
    return hit[1]


# ---------- agents ----------

def local_agents():
    """name -> path for each cere.agent/v1 file: starters, then your agents folder, then imports (later wins)."""
    found = {}
    for folder in (STARTERS, AGENTS_DIR, IMPORTED):
        for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                d = json.loads(f.read_text())
            except Exception:
                continue
            if isinstance(d, dict) and d.get("schema") == "cere.agent/v1" and d.get("name"):
                found[d["name"]] = f
    return found


def list_agents():
    agents, bucket_error = {}, None
    try:
        for name in cere.Agent.list_bucket():
            agents[name] = "bucket"
    except Exception as e:
        bucket_error = f"{type(e).__name__}: {e}"
    for name, path in local_agents().items():
        src = {IMPORTED: "imported", STARTERS: "starter"}.get(path.parent, "local")
        agents[name] = src if name not in agents else f"bucket+{src}"
    return {"agents": [{"name": n, "source": s} for n, s in sorted(agents.items())],
            "bucket_error": bucket_error}


def load_agent(name):
    path = local_agents().get(name)
    return cere.Agent.from_file(path) if path else cere.Agent.from_bucket(name)


def import_agent(defn):
    agent = cere.Agent.from_dict(defn)  # validates; ValueError lists every problem
    IMPORTED.mkdir(parents=True, exist_ok=True)
    (IMPORTED / f"{agent.name}.json").write_text(json.dumps(defn, indent=2))
    return {"name": agent.name}


def agent_secrets(defn, agent_name):
    targets = cerekit.secret_targets(defn)
    stored = {}
    for sec in cere.Secret.list():
        if sec["name"] in targets and sec.get("agent") in (None, "", agent_name):
            if stored.get(sec["name"]) != "agent":
                stored[sec["name"]] = "agent" if sec.get("agent") else "bucket"
    return {"secrets": [{"name": n, **t, "stored": stored.get(n)} for n, t in targets.items()]}


def _bucket():
    return _s3.Bucket(cere.default_client().s3)


def versions(agent):
    return {"versions": [{"n": n, "label": f"v{n}"} for n in cerekit.list_versions(_bucket(), agent)]}


def save_version(agent, defn, n=None):
    a = cere.Agent.from_dict(defn)  # validates; ValueError lists every problem
    if a.name != agent:
        raise ValueError(f"keep the name {agent!r}: a version belongs to its agent")
    return {"n": cerekit.save_version(_bucket(), agent, defn, n)}


# ---------- runs ----------

def _jsonable(obj):
    return json.loads(json.dumps(obj, default=str))


def _push(job, name, fields):
    with LOCK:
        job["events"].append({"t": time.time(), "name": name, "fields": _jsonable(fields)})


def _label(v):
    v = re.sub(r"[^A-Za-z0-9._-]", "-", str(v))[:63].strip("-.")
    return v or "none"


def _run_job(job, agent_name, text, cfg):
    try:
        base = cfg.get("definition") or load_agent(agent_name).definition
        defn, files = cerekit.apply_overrides(base, skills=cfg.get("skills"))
        agent = cere.Agent.from_dict(defn)
        targets = cerekit.secret_targets(defn)
        run_secrets = [cerekit.run_secret(cere, n, v, targets[n])
                       for n, v in (cfg.get("secrets") or {}).items() if v and v.strip() and n in targets]
        given = {x.name for x in run_secrets}
        if (defn.get("model") or {}).get("credential") not in given:
            fresh = cerekit.login_model_secret(cere, defn, cere.default_client().token)
            if fresh:
                run_secrets.append(fresh)
        job["config"] = {"model": defn["model"]["model"], "tools": defn.get("tools") or [],
                         "mcp": [s["name"] for s in defn.get("mcp_servers") or []],
                         "skills": [k.split("/")[-2] for k in files], "max_turns": defn.get("max_turns")}
        _push(job, "config", {**job["config"], "run_secrets": [s.name for s in run_secrets]})

        def on_sandbox(sb):
            job["sandbox_id"] = sb.object_id

        res = agent.run(text, files=files or None, secrets=run_secrets,
                        labels={"model": _label(defn["model"]["model"]), "via": "agent-console",
                                "version": _label(cfg.get("version") or "original")},
                        on_event=lambda n, f: _push(job, n, f), on_sandbox=on_sandbox)
        job["sandbox_id"] = res.sandbox_id
        job["result"] = {"output": res.output, "error": res.error, "turns": res.turns,
                         "tool_calls": res.tool_calls, "duration_ms": res.duration_ms,
                         "model_usage": _jsonable(res.model_usage), "sandbox_id": res.sandbox_id}
        job["state"] = "failed" if res.error else "succeeded"
    except Exception as e:
        _push(job, "error", {"msg": str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}",
                             "trace": traceback.format_exc()})
        job["state"] = "failed"
    _push(job, "end", {"state": job["state"]})


def list_runs(agent=None, limit=20):
    labels = ["cere.kind=agent-run"] + ([f"cere.agent={agent}"] if agent else [])
    out = []
    for sb in cere.Sandbox.list(label=labels, limit=limit):
        oc = cere.run_outcome(sb)
        out.append({"sandbox_id": sb.object_id, "agent": sb.labels.get("cere.agent"),
                    "model": sb.labels.get("model"), "version": sb.labels.get("version"), "state": oc.state, "detail": oc.detail,
                    "created_at": sb.created_at, "ended_at": sb.ended_at})
    return out


RETAIN = ["/workspace/output.json", "/workspace/output.md", "/workspace/transcript.jsonl",
          "/workspace/agent.json", "/workspace/input.txt"]


def stop_run(sandbox_id):
    """Terminate an agent run's sandbox, keeping whatever output it has written."""
    sb = cere.Sandbox.from_id(sandbox_id)
    if sb.labels.get("cere.kind") != "agent-run":
        raise ValueError("that sandbox is not an agent run")
    try:
        sb.terminate(retain=RETAIN)
    except TypeError:
        sb.terminate()
    return {"ok": True}


_PRICES = {}   # the cluster's on-chain prices, re-read every 10 minutes
_COSTS = {}    # sandbox id -> cost of a finished run (its usage records are final)


def _prices():
    if not _PRICES or time.time() - _PRICES["at"] > 600:
        _PRICES.update(at=time.time(), p=cerekit.cluster_prices())
    return _PRICES["p"]


def run_cost(sandbox_id):
    """Cere's cost of one run: sandbox (exact, usage records) + model calls (estimate, GPU-unit meter), priced
    by the cluster; plus what the same tokens cost at Claude list prices."""
    if sandbox_id in _COSTS:
        return _COSTS[sandbox_id]
    sb = cere.Sandbox.from_id(sandbox_id)
    if sb.labels.get("cere.kind") != "agent-run":
        raise ValueError("that sandbox is not an agent run")
    prices = _prices()
    records = cere.usage_records(sandbox_id, limit=1000)
    end = sb.ended_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        gpu, gpu_note = cerekit.gpu_units(cere.default_client().token, str(sb.created_at), str(end)), None
    except Exception as e:
        gpu, gpu_note = {}, f"model calls not priced: {type(e).__name__}: {e}"
    out = cerekit.run_cost(records, prices, gpu)
    try:
        usage = json.loads(sb.read_file("/workspace/output.json")).get("model_usage") or {}
    except Exception:
        usage = {}
    out.update(claude_usd=cerekit.claude_equivalent(usage) if usage else None,
               claude_model=cerekit.CLAUDE_REFERENCE["model"], prices=prices, gpu_note=gpu_note,
               final=bool(sb.ended_at) and any(r.get("final") for r in records))
    if out["final"]:
        _COSTS[sandbox_id] = out
    return out


def run_detail(sandbox_id):
    sb = cere.Sandbox.from_id(sandbox_id)
    oc = cere.run_outcome(sb)
    res = {"sandbox_id": sandbox_id, "state": oc.state, "detail": oc.detail, "created_at": sb.created_at,
           "agent": sb.labels.get("cere.agent")}
    for key, path in (("input", "/workspace/input.txt"), ("output", "/workspace/output.md"),
                      ("result", "/workspace/output.json"), ("definition", "/workspace/agent.json")):
        try:
            res[key] = sb.read_file(path).decode("utf-8", "replace")
        except Exception as e:
            res[key + "_error"] = f"{type(e).__name__}: {e}"
    for key in ("result", "definition"):
        try:
            res[key] = json.loads(res[key])
        except Exception:
            pass
    return res


# ---------- http ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _safe(self, fn):
        try:
            self._send(200, fn())
        except cere.NotConfigured as e:
            self._send(400, {"error": str(e), "kind": "not_configured"})
        except _s3.S3Error as e:
            if e.status == 404:
                self._send(404, {"error": "not found in the bucket"})
            else:
                kind = "s3_denied" if e.status == 403 else "s3"
                self._send(502, {"error": f"bucket: {e}", "kind": kind})
        except (ValueError, RuntimeError) as e:
            self._send(400, {"error": str(e)})
        except KeyError as e:
            self._send(404, {"error": f"not found: {e}"})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p == "/":
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/account":
            return self._safe(account)
        if p == "/api/balance":
            return self._safe(balance)
        if p == "/api/models":
            return self._safe(lambda: {"models": cerekit.list_models(cere.default_client().token)})
        if p == "/api/tools":
            return self._send(200, {"tools": cerekit.CLAUDE_CODE_TOOLS})
        if p == "/api/secrets":
            return self._safe(lambda: {"secrets": cere.Secret.list()})
        if p == "/api/agents":
            return self._safe(list_agents)
        if m := re.match(r"^/api/agents/([a-z0-9-]+)/versions$", p):
            return self._safe(lambda: versions(m.group(1)))
        if m := re.match(r"^/api/agents/([a-z0-9-]+)/versions/(\d+)$", p):
            return self._safe(lambda: {"definition": cerekit.get_version(_bucket(), m.group(1), int(m.group(2)))})
        if p.startswith("/api/agents/"):
            name = p.split("/")[3]
            return self._safe(lambda: {"definition": load_agent(name).definition})
        if p == "/api/runs":
            return self._safe(lambda: {"runs": list_runs(q.get("agent") or None, int(q.get("limit", 20)))})
        if m := re.match(r"^/api/runs/([A-Za-z0-9_-]+)/cost$", p):
            return self._safe(lambda: run_cost(m.group(1)))
        if p.startswith("/api/runs/"):
            return self._safe(lambda: run_detail(p.rsplit("/", 1)[1]))
        if p.startswith("/api/jobs/"):
            job = JOBS.get(p.rsplit("/", 1)[1])
            if not job:
                return self._send(404, {"error": "no such job"})
            since = int(q.get("since", 0))
            with LOCK:
                events = job["events"][since:]
            return self._send(200, {"state": job["state"], "sandbox_id": job["sandbox_id"], "events": events,
                                    "next": since + len(events), "result": job["result"],
                                    "config": job.get("config")})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
        try:
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            return self._send(400, {"error": "body is not JSON"})
        routes = {
            "/api/run": lambda: self._start_run(b),
            "/api/runs/stop": lambda: stop_run(b["sandbox_id"]),
            "/api/agent-secrets": lambda: agent_secrets(b["definition"], b.get("agent")),
            "/api/agents/import": lambda: import_agent(b["definition"]),
            "/api/models/test": lambda: cerekit.test_model(cere.default_client().token, b["model"]),
            "/api/mcp/add": lambda: {"definition": cerekit.add_mcp_server(
                b["definition"], b["name"], b["url"], b.get("header") or None, b.get("secret") or None,
                b.get("tools") or None)},
            "/api/account/switch": lambda: (set_active(b["name"]), account())[1],
            "/api/account/create": lambda: self._create_profile(b.get("name")),
            "/api/account/login/start": lambda: login_start(b.get("profile") or active_profile(),
                                                            int(b.get("days", 7))),
            "/api/account/login/finish": lambda: login_finish(b["login"], b["code"]),
            "/api/account/token": lambda: _ok(cli("login", "--token-stdin", stdin=b["token"].strip() + "\n")),
            "/api/account/s3": lambda: _ok(cli("login", "--s3-access-key-id", b["access_key_id"].strip(),
                                               "--s3-bucket", b["bucket"].strip(), "--s3-secret-stdin",
                                               stdin=b["secret"].strip() + "\n")),
            "/api/account/logout": lambda: _ok(cli("logout")),
            "/api/account/model-key": lambda: _ok(cli("secret", "set", b.get("name") or "ddc-inference",
                                                      "--from-login")),
        }
        if m := re.match(r"^/api/agents/([a-z0-9-]+)/versions(?:/(\d+))?(/delete)?$", p):
            agent, n, dele = m.group(1), m.group(2), m.group(3)
            if dele and n:
                return self._safe(lambda: (cerekit.delete_version(_bucket(), agent, int(n)), {"ok": True})[1])
            if not dele:
                return self._safe(lambda: save_version(agent, b["definition"], int(n) if n else None))
        if p not in routes:
            return self._send(404, {"error": "not found"})
        self._safe(routes[p])

    def _create_profile(self, name):
        if not NAME_RE.match(name or "") or name == "default":
            raise ValueError("Profile names use lower-case letters, digits and -")
        (PROFILES / name).mkdir(parents=True, exist_ok=True)
        set_active(name)
        return account()

    def _start_run(self, b):
        agent, text = b.get("agent"), (b.get("input") or "").strip()
        if not agent or not text:
            raise ValueError("Pick an agent and write a task first")
        cfg = {k: b.get(k) for k in ("definition", "skills", "secrets", "version")}
        if cfg["definition"]:
            cere.Agent.from_dict(cfg["definition"])  # validate before starting
        if cfg["secrets"] is not None and not isinstance(cfg["secrets"], dict):
            raise ValueError("secrets must be {name: value}")
        jid = uuid.uuid4().hex[:12]
        job = {"agent": agent, "state": "running", "events": [], "sandbox_id": None, "result": None}
        JOBS[jid] = job
        threading.Thread(target=_run_job, args=(job, agent, text, cfg), daemon=True).start()
        return {"job": jid}


if __name__ == "__main__":
    use_profile(active_profile())
    print("agent-console on :8080 (cere", cere.__version__ + ", profile", active_profile() + ")")
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()

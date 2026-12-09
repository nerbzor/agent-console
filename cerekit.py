"""cerekit — shared helpers for driving cere agents (used by cere-iter.py and agent-console).

One place for: per-run definition overrides (model, tools, skills) and model discovery.
"""
import json
import re
import urllib.request

# Tools the claude-code harness accepts (docs: experimental/agents, "tools").
CLAUDE_CODE_TOOLS = ["Bash", "Read", "Write", "Edit", "NotebookEdit", "Grep", "Glob",
                     "WebFetch", "WebSearch"]
_BY_LOWER = {t.lower(): t for t in CLAUDE_CODE_TOOLS}

SKILLS_DIR = ".claude/skills"  # relative paths in Agent.run(files=) land under /workspace
SKILLS_HINT = ("Skills for this run are in /workspace/{dir}/<name>/SKILL.md ({names}). "
               "Before acting, read the SKILL.md whose description fits the task and follow it.")


def normalize_tools(tools):
    """'bash,webfetch' or ['Bash', 'webfetch'] -> ['Bash', 'WebFetch']; ValueError on unknown."""
    if isinstance(tools, str):
        tools = tools.split(",")
    names = [t.strip() for t in tools if t and t.strip()]
    bad = [t for t in names if t.lower() not in _BY_LOWER]
    if bad:
        raise ValueError(f"unknown tool(s): {', '.join(bad)}; valid: {', '.join(CLAUDE_CODE_TOOLS)}")
    return [_BY_LOWER[t.lower()] for t in names]


def skill_slug(name):
    s = re.sub(r"[^a-z0-9-]+", "-", name.lower().removesuffix(".md")).strip("-")
    return s or "skill"


def apply_overrides(defn, tools=None, model=None, skills=None):
    """Copy of the definition with overrides, plus the extra run files.

    tools: None = keep the definition's; a list/str (even empty) = replace.
    model: model id/alias for model.model.
    skills: [{"name", "content"}] -> files at .claude/skills/<slug>/SKILL.md and a
            system-prompt pointer (the runner does not auto-load skills).
    Returns (definition, files).
    """
    d = json.loads(json.dumps(defn))
    files = {}
    if tools is not None:
        d["tools"] = normalize_tools(tools)
    if model:
        d.setdefault("model", {})["model"] = model
    if skills:
        slugs = []
        for sk in skills:
            slug = skill_slug(sk.get("name") or "skill")
            while slug in slugs:
                slug += "-2"
            slugs.append(slug)
            files[f"{SKILLS_DIR}/{slug}/SKILL.md"] = sk["content"]
        hint = SKILLS_HINT.format(dir=SKILLS_DIR, names=", ".join(slugs))
        d["system_prompt"] = ((d.get("system_prompt") or "") + "\n\n" + hint).strip()
    return d, files


GATEWAY = "https://inference-gateway.compute.dev.ddcdragon.com/anthropic"  # DDC inference gateway (Anthropic API)


def _gateway_headers(token):
    return {"Authorization": f"Bearer {token}", "x-api-key": token, "anthropic-version": "2023-06-01",
            "content-type": "application/json"}


def list_models(token, base_url=GATEWAY):
    """Models the gateway lists: [{"id", "alias"}]. alias is what a definition's model.model takes.
    Listed is not served: use test_model to check one answers."""
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/models", headers=_gateway_headers(token))
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r).get("data", [])
    out = []
    for m in data:
        mid = m.get("id", "")
        parts = mid.split("/")
        out.append({"id": mid, "alias": parts[1] if len(parts) == 3 else mid})
    return out


def test_model(token, model, base_url=GATEWAY, timeout=60):
    """One tiny call (max 8 output tokens) to check the gateway serves the model for this login.
    Returns {"ok", "ms", "reply"} or {"ok": False, "ms", "error"}; never raises for HTTP/network errors."""
    import time
    import urllib.error
    body = json.dumps({"model": model, "max_tokens": 8,
                       "messages": [{"role": "user", "content": "Reply with the word ok."}]}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/messages", data=body, headers=_gateway_headers(token))
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
        reply = "".join(c.get("text", "") for c in d.get("content") or [] if c.get("type") == "text").strip()
        return {"ok": True, "ms": int((time.time() - t) * 1000), "reply": reply}
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", {}).get("message") or detail
        except Exception:
            pass
        return {"ok": False, "ms": int((time.time() - t) * 1000), "error": f"HTTP {e.code}: {detail}"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t) * 1000), "error": f"{type(e).__name__}: {e}"}


# Devnet chain and the customer-deposit ink! contract that holds each account's deposit.
# Source: docs.compute.dev.ddcdragon.com/reference/clusters (RPC) and ddc-node
# cluster/payment-service/funding (contract, selector, layouts); checked 2026-12-09 by reading a
# ledger whose owner field matched the queried account.
CHAIN_RPC = "https://rpc.devnet.cere.network/ws"
DEPOSIT_CONTRACT = "b2fcd34d1a77e3d94ac35d287bb77b8696fa09d1a717152c202a19cfab171742"
GET_BALANCE = bytes.fromhex("a40735c6")  # DdcBalancesFetcher::get_balance(AccountId)
CERE_DECIMALS = 10


def _compact(n):
    if n < 1 << 6:
        return bytes([n << 2])
    if n < 1 << 14:
        return (n << 2 | 1).to_bytes(2, "little")
    return (n << 2 | 2).to_bytes(4, "little")


def _read_compact(b, i):
    mode = b[i] & 3
    if mode == 0:
        return b[i] >> 2, i + 1
    if mode == 1:
        return int.from_bytes(b[i:i + 2], "little") >> 2, i + 2
    if mode == 2:
        return int.from_bytes(b[i:i + 4], "little") >> 2, i + 4
    n = (b[i] >> 2) + 4
    return int.from_bytes(b[i + 1:i + 1 + n], "little"), i + 1 + n


def get_balance_request(owner):
    """SCALE input for state_call ContractsApi_call: origin, dest, value 0, no gas/storage limits, data."""
    data = GET_BALANCE + owner
    return owner + bytes.fromhex(DEPOSIT_CONTRACT) + bytes(16) + b"\x00\x00" + _compact(len(data)) + data


def parse_balance_result(raw, owner):
    """ContractExecResult of get_balance -> {"active", "total"} in planck; ValueError on anything unexpected."""
    i = 0
    for _ in range(4):                      # gas_consumed, gas_required: two weights of two compacts
        _, i = _read_compact(raw, i)
    i += 1 + 16                             # storage_deposit: tag + u128
    n, i = _read_compact(raw, i)
    debug = raw[i:i + n].decode("utf-8", "replace")
    i += n
    if raw[i] != 0:
        raise ValueError(f"deposit contract call failed {debug}".strip())
    flags = int.from_bytes(raw[i + 1:i + 5], "little")
    n, i = _read_compact(raw, i + 5)
    d = raw[i:i + n]
    if flags & 1 or len(d) < 2 or d[0] != 0:
        raise ValueError("deposit contract reverted")
    if d[1] == 0:                           # Ok(None): no deposit yet
        return {"active": 0, "total": 0}
    if d[1] != 1 or len(d) < 66 or d[2:34] != owner:
        raise ValueError("deposit contract returned an unexpected ledger")
    return {"total": int.from_bytes(d[34:50], "little"), "active": int.from_bytes(d[50:66], "little")}


def deposit_balance(owner_hex, rpc_url=CHAIN_RPC, timeout=20):
    """The account's deposit (what pays for sandboxes and model calls), read-only from the chain.
    Returns {"active_cere", "total_cere", "active_planck"}; active is what charges draw from."""
    owner = bytes.fromhex(owner_hex.removeprefix("0x"))
    if len(owner) != 32:
        raise ValueError("owner must be a 32-byte public key")
    body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": "state_call",
                       "params": ["ContractsApi_call", "0x" + get_balance_request(owner).hex()]}).encode()
    req = urllib.request.Request(rpc_url, data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.load(r)
    if "error" in resp:
        raise RuntimeError(f"chain RPC: {resp['error'].get('message', resp['error'])}")
    led = parse_balance_result(bytes.fromhex(resp["result"].removeprefix("0x")), owner)
    unit = 10 ** CERE_DECIMALS
    return {"active_cere": led["active"] / unit, "total_cere": led["total"] / unit, "active_planck": str(led["active"])}


def secret_targets(defn):
    """{secret name: {"hosts", "use", "header"}} for every credential a definition names.

    use: "model" (model.credential), "egress" (a rule's credential: the proxy sets the header),
    "placeholder" (cere:<name> in an MCP header: the proxy swaps the placeholder for the value).
    """
    from urllib.parse import urlparse
    out = {}
    m = defn.get("model") or {}
    if m.get("credential"):
        out[m["credential"]] = {"hosts": [urlparse(m.get("base_url", "")).hostname],
                                "use": "model", "header": "Authorization"}
    for rule in (defn.get("egress") or {}).get("allow", []):
        named = [(rule.get("credential"), "egress")] + [(n, "placeholder") for n in rule.get("placeholders") or []]
        for name, use in named:
            if not name:
                continue
            t = out.setdefault(name, {"hosts": [], "use": use, "header": "Authorization"})
            if rule.get("host") and rule["host"] not in t["hosts"]:
                t["hosts"].append(rule["host"])
    for srv in defn.get("mcp_servers") or []:
        for hdr, val in (srv.get("headers") or {}).items():
            for name, t in out.items():
                if t["use"] == "placeholder" and f"cere:{name}" in str(val):
                    t["header"] = hdr
    return out


def run_secret(cere, name, value, target):
    """A run-only secret. Placeholders get the raw value; for a header the proxy sets,
    a bare token is sent as 'Bearer <token>' and a value with a space as-is."""
    value = value.strip()
    if target["use"] == "placeholder" or " " in value:
        return cere.Secret.from_value(name, value, hosts=target["hosts"], header=target["header"])
    return cere.Secret.bearer(name, value, hosts=target["hosts"])


def add_mcp_server(defn, name, url, header=None, secret=None, tools=None):
    """Copy of the definition with a remote MCP server and the egress rule it needs.
    header+secret: the server's key goes in as placeholder cere:<secret> (never enters the sandbox);
    header 'Authorization' gets 'Bearer cere:<secret>'."""
    from urllib.parse import urlparse
    d = json.loads(json.dumps(defn))
    host = urlparse(url).hostname
    if not host or not url.startswith("https://"):
        raise ValueError("MCP server url must be https://")
    srv = {"name": name, "type": "http", "url": url}
    if header and secret:
        srv["headers"] = {header: f"Bearer cere:{secret}" if header.lower() == "authorization" else f"cere:{secret}"}
    if tools:
        srv["tools"] = list(tools)
    d["mcp_servers"] = [s for s in d.get("mcp_servers") or [] if s.get("name") != name] + [srv]
    allow = (d.setdefault("egress", {})).setdefault("allow", [])
    rule = next((r for r in allow if r.get("host") == host), None)
    if rule is None:
        rule = {"host": host, "methods": ["GET", "POST", "DELETE"]}
        allow.append(rule)
    if header and secret and secret not in (rule.get("placeholders") or []):
        rule.setdefault("placeholders", []).append(secret)
    return d


DDC_GATEWAY_HINT = "inference-gateway."  # the DDC inference gateway takes the cere login token as the model key


def login_model_secret(cere, defn, token):
    """Run-only model key from the current login, when the model is on the DDC inference gateway.
    Keeps runs working after the stored copy (e.g. ddc-inference) goes stale. None if not applicable."""
    from urllib.parse import urlparse
    m = defn.get("model") or {}
    host = urlparse(m.get("base_url", "")).hostname or ""
    if not (m.get("credential") and token and DDC_GATEWAY_HINT in host):
        return None
    return cere.Secret.bearer(m["credential"], token, hosts=[host])


# ---------- versions: copies of an agent's definition, shared through the bucket ----------
# cere/agents/versions/<agent>/<agent>_v<N>.json. cere.Agent.list_bucket() skips keys with a "/" after
# cere/agents/, so versions never show up as agents. `bucket` is the SDK's cere._s3.Bucket (or a fake in tests).
VERSIONS_PREFIX = "cere/agents/versions/"
_AGENT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _version_dir(agent):
    if not _AGENT_NAME.match(agent or ""):
        raise ValueError("agent names use lower-case letters, digits and -")
    return f"{VERSIONS_PREFIX}{agent}/"


def version_key(agent, n):
    return f"{_version_dir(agent)}{agent}_v{int(n)}.json"


def list_versions(bucket, agent):
    """Version numbers saved for the agent, ascending."""
    d = _version_dir(agent)
    pat = re.compile(re.escape(d + agent) + r"_v([1-9][0-9]{0,5})\.json$")
    return sorted(int(m.group(1)) for k in bucket.list(d) if (m := pat.match(k)))


def get_version(bucket, agent, n):
    return json.loads(bucket.get(version_key(agent, n)))


def save_version(bucket, agent, defn, n=None):
    """Write a version; n=None makes a new one (highest + 1). The definition keeps the agent's name.
    Returns the version number. Validation of the definition itself is the caller's (cere.Agent.from_dict)."""
    if defn.get("name") != agent:
        raise ValueError(f"a version of {agent} must keep name {agent!r} (found {defn.get('name')!r})")
    if n is None:
        n = max(list_versions(bucket, agent), default=0) + 1
    bucket.put(version_key(agent, n), json.dumps(defn, indent=2).encode(), "application/json")
    return int(n)


def delete_version(bucket, agent, n):
    bucket.delete(version_key(agent, n))


# ---------- what a run cost on Cere, priced by the cluster ----------
# The cluster publishes its unit prices on chain: DdcClusters.ClustersGovParams[cluster] (Twox64Concat key).
# Prices are USD with 18 decimals. Field order checked on 2026-12-09 against payment-service GET /v1/prices
# (same values) and ddc-node's billing; the record ends with the deposit contract's address.
CLUSTER_ID = "7f82864e4f097e63d04cc279e4d8d2eb45a42ffa"  # devnet (docs: reference/clusters)
INFERENCE_METRICS = "https://inference-gateway.compute.dev.ddcdragon.com/api/v1/metrics"
_M64 = 2**64 - 1
_P = (11400714785074694791, 14029467366897019727, 1609587929392839161, 9650029242287828579, 2870177450012600261)


def _rotl(x, r):
    return ((x << r) | (x >> (64 - r))) & _M64


def _xxround(acc, v):
    return (_rotl((acc + v * _P[1]) & _M64, 31) * _P[0]) & _M64


def xxh64(b, seed=0):
    """xxHash64 (what Substrate's twox hashers use). Pure Python; storage keys are short."""
    n, i = len(b), 0
    if n >= 32:
        v = [(seed + _P[0] + _P[1]) & _M64, (seed + _P[1]) & _M64, seed, (seed - _P[0]) & _M64]
        while i + 32 <= n:
            for k in range(4):
                v[k] = _xxround(v[k], int.from_bytes(b[i + 8 * k:i + 8 * k + 8], "little"))
            i += 32
        h = (_rotl(v[0], 1) + _rotl(v[1], 7) + _rotl(v[2], 12) + _rotl(v[3], 18)) & _M64
        for k in range(4):
            h = ((h ^ _xxround(0, v[k])) * _P[0] + _P[3]) & _M64
    else:
        h = (seed + _P[4]) & _M64
    h = (h + n) & _M64
    while i + 8 <= n:
        h = (_rotl(h ^ _xxround(0, int.from_bytes(b[i:i + 8], "little")), 27) * _P[0] + _P[3]) & _M64
        i += 8
    if i + 4 <= n:
        h = (_rotl(h ^ (int.from_bytes(b[i:i + 4], "little") * _P[0] & _M64), 23) * _P[1] + _P[2]) & _M64
        i += 4
    while i < n:
        h = (_rotl(h ^ (b[i] * _P[4] & _M64), 11) * _P[0]) & _M64
        i += 1
    h ^= h >> 33
    h = h * _P[1] & _M64
    h ^= h >> 29
    h = h * _P[2] & _M64
    return h ^ (h >> 32)


def twox128(s):
    b = s.encode()
    return xxh64(b, 0).to_bytes(8, "little") + xxh64(b, 1).to_bytes(8, "little")


def gov_params_key(cluster_id=CLUSTER_ID):
    cl = bytes.fromhex(cluster_id.removeprefix("0x"))
    return twox128("DdcClusters") + twox128("ClustersGovParams") + xxh64(cl).to_bytes(8, "little") + cl


def parse_gov_params(raw):
    """ClustersGovParams -> USD per unit. Layout: 3 Perquintill shares (u64), bond (u128), 2 delays (u32),
    then u128 prices: storage per MiB-month, transfer per MiB, PUT, GET, GPU unit, CPU-second, GiB-second of RAM."""
    o = 3 * 8 + 16 + 2 * 4
    names = ["storage_mib_month", "transfer_mib", "put", "get", "gpu", "cpu", "ram"]
    if len(raw) < o + 16 * len(names):
        raise ValueError("cluster parameters are shorter than expected")
    return {k: int.from_bytes(raw[o + 16 * i:o + 16 * (i + 1)], "little") / 1e18 for i, k in enumerate(names)}


def cluster_prices(rpc_url=CHAIN_RPC, cluster_id=CLUSTER_ID, timeout=20):
    body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": "state_getStorage",
                       "params": ["0x" + gov_params_key(cluster_id).hex()]}).encode()
    req = urllib.request.Request(rpc_url, data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        v = json.load(r).get("result")
    if not v:
        raise RuntimeError("the chain has no parameters for this cluster")
    return parse_gov_params(bytes.fromhex(v.removeprefix("0x")))


def gpu_units(token, start_iso, end_iso, metrics_url=INFERENCE_METRICS, timeout=20):
    """GPU units (H100-seconds) the bucket's model calls used in [start, end], by model. The gateway meters the
    whole bucket, so another caller's calls in the same window count too."""
    from datetime import datetime
    from urllib.parse import urlencode
    t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    t1 = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    secs = max(60, int((t1 - t0).total_seconds()) + 30)  # the meter is scraped; pad the window a little
    q = urlencode({"metric": "inference_gateway_gpu_units_total", "stat": "increase", "window": f"{secs}s",
                   "groupBy": "model", "to": t1.strftime("%Y-%m-%dT%H:%M:%SZ")})
    req = urllib.request.Request(f"{metrics_url}?{q}", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.load(r).get("data", {}).get("result", [])
    return {x.get("metric", {}).get("model", "?"): float(x.get("value", [0, 0])[1]) for x in res}


def run_cost(records, prices, gpu_by_model):
    """What Cere charges for a run, in USD: billed CPU-s x cpu + billed GiB-s x ram (the sandbox's usage records,
    exact) + GPU units x gpu (the model calls, an estimate: see gpu_units)."""
    cpu_s = sum(r.get("billed_cpu_s") or 0 for r in records)
    ram = sum(r.get("billed_ram_gib_s") or 0 for r in records)
    gpu = sum(gpu_by_model.values())
    sandbox = cpu_s * prices["cpu"] + ram * prices["ram"]
    models = gpu * prices["gpu"]
    return {"usd": sandbox + models, "sandbox_usd": sandbox, "models_usd": models, "cpu_s": cpu_s,
            "ram_gib_s": ram, "gpu_units": gpu, "gpu_by_model": gpu_by_model, "records": len(records)}


# Claude Opus 5.5 list prices, USD per token (Anthropic API, 2026-11): for "what this would cost on Claude".
CLAUDE_REFERENCE = {"model": "Claude Opus 5.5", "input": 4 / 1e6, "output": 20 / 1e6, "cache_read": 0.2 / 1e6}


def claude_equivalent(model_usage, ref=CLAUDE_REFERENCE):
    u = model_usage or {}
    return ((u.get("input_tokens") or 0) * ref["input"] + (u.get("output_tokens") or 0) * ref["output"]
            + (u.get("cache_read_tokens") or 0) * ref["cache_read"])

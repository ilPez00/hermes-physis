"""Tool handlers for the Physis Hermes plugin.

The handlers are deliberately thin: they validate arguments, call the engine
command that actually exists, and parse the engine's own output into fields a
model can use. No handler invents evidence the engine did not return.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

try:  # imported as hermes_plugins.<slug>.tools
    from .engine import EngineError, EnginePool, child_env, discover_engines, engine_doctor
except ImportError:  # pragma: no cover - direct import from the plugin directory
    from engine import EngineError, EnginePool, child_env, discover_engines, engine_doctor

TOOLSET = "physis"

# Fixed plugin-owned profile directory for all replant state (recipes,
# candidates, learned registries, artifact sidecars). It is deliberately
# independent of any repository path a model names: a repo-controlled location
# would let whoever controls the repo plant an executable registry or recipe.
# It lives under Hermes' profile data dir so separate profiles keep separate
# state; ``get_hermes_home`` is the public resolver (HERMES_HOME -> default).
OPERATOR_STORE_ENV = "PHYSIS_REPLANT_STORE"


def _hermes_home() -> Path:
    """Hermes' profile home, so plugin state never leaks across profiles."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        env = os.environ.get("HERMES_HOME", "").strip()
        return Path(env) if env else Path.home() / ".hermes"


def _profile_dir() -> Path:
    return _hermes_home() / "plugin-data" / "physis"

DEFAULTS: dict[str, Any] = {
    "engine_bin": "",
    "model_dir": "",
    "semantic": True,
    "timeout": 20,
    "budget": 800,
    "auto_observe": False,
    "auto_expand": True,
    "verify_cmd": "",
    # Verification has its own budget: a hung or slow verify_cmd must never be
    # mistaken for a pass. Hermes also bounds the pre_verify callback itself
    # (plugins.hook_callback_timeout, default 30s) and silently skips a callback
    # that exceeds it, so keep this at or below that bound.
    "verify_timeout": 25,
    "replant_tools": "",
    "auto_learn": False,
    "ingest_sources": ["fs", "git"],
    # Opt-in pre-reasoning evidence: a small retrieval packet injected into the
    # user message before the model starts. Off by default; it reads an existing
    # index and never ingests anything.
    "pre_context": False,
    "pre_context_budget": 300,
    "pre_context_min_score": 0.4,
    "pre_context_max_results": 5,
}

# Observation sources that read data the user did not explicitly hand to the
# tool: shell history, another coding agent's transcripts, process command
# lines and the browser history database. They are refused unless the operator
# lists them in plugins.entries.physis.settings.ingest_sources.
SENSITIVE_SOURCES = ("terminal", "agent", "process", "browser")
INGEST_SOURCES = ("fs", "git", *SENSITIVE_SOURCES)

_POOL: EnginePool | None = None
_POOL_KEY: tuple[str, int] | None = None

_SCAN_RE = re.compile(r"Registered (\d+) files?\.\s*Nodes:\s*(\d+)")
_COHERENCE_RE = re.compile(r"Coherence index:\s*([0-9.]+)")
_SNAPSHOT_NODES_RE = re.compile(r"nodes:\s*(\d+)")
_SNAPSHOT_COHERENCE_RE = re.compile(r"coherence index:\s*([0-9.]+)")
_SNAPSHOT_HIGH_RE = re.compile(r"high/mid/low:\s*(\d+)/(\d+)/(\d+)")
_CELL_RE = re.compile(r"^\s{2}([A-Z][A-Z_-]*)\s+[×x]\s+([A-Z][A-Z_-]*)\s+([0-9.]+)")
_MARGIN_RE = re.compile(r"Margin over runner-up:\s*([0-9.]+)")
_GRID_LINE_RE = re.compile(r"Grid:\s*(\d+)×(\d+)")
_EMBEDDER_LINE_RE = re.compile(r"Embedder:\s*([^\s(]+)")
_EXPANDED_RE = re.compile(r"Ontology expanded:\s*(.+?)\s*\(([^)]+)\)")
_APPENDED_RE = re.compile(r"appended\s+(\d+)\s+observation")
# One node-search hit: rank, cosine score, path, snippet, token cost. The
# snippet may span lines, so the match runs to the trailing "(N tokens)".
_NODE_RESULT_RE = re.compile(
    r"^\s*(\d+)\.\s+([0-9.]+)\s+(?P<path>.+?):\s?(?P<content>.*?)\s*"
    r"\((?P<tokens>\d+)\s+tokens\)\s*$",
    re.MULTILINE | re.DOTALL,
)
_REPO_MARKERS = (".git", ".hg", ".svn")
_CONTEXT_LOCK = threading.Lock()
# session -> (repo root, packet key, packet text). Bounded so a long-lived
# process cannot grow without limit.
_SESSION_ROOTS: dict[str, str] = {}
_LAST_CONTEXT: dict[str, tuple[str, str]] = {}
_MAX_SESSIONS = 64


def _parse_node_results(text: str) -> list[dict[str, Any]]:
    """Parse node-search output into ranked evidence items."""
    results: list[dict[str, Any]] = []
    for match in _NODE_RESULT_RE.finditer(text):
        results.append(
            {
                "rank": int(match.group(1)),
                "score": float(match.group(2)),
                "path": match.group("path").strip(),
                "content": match.group("content").strip(),
                "tokens": int(match.group("tokens")),
            }
        )
    return results


def _remember_root(session: str, path: str, base: str = "") -> None:
    """Track the repository a session is working in, for pre-reasoning context."""
    if not session or not path:
        return
    root = _repo_root(path, base)
    with _CONTEXT_LOCK:
        if len(_SESSION_ROOTS) >= _MAX_SESSIONS and session not in _SESSION_ROOTS:
            _SESSION_ROOTS.pop(next(iter(_SESSION_ROOTS)))
        _SESSION_ROOTS[session] = root


def _session_root(session: str) -> str:
    with _CONTEXT_LOCK:
        return _SESSION_ROOTS.get(session, "")


def _store_mtime(store: Path) -> float:
    """Newest mtime inside the graph store; 0.0 when it does not exist."""
    newest = 0.0
    try:
        for path in store.iterdir():
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        return 0.0
    return newest


def _newest_source_mtime(root: str, file_limit: int = 4000, dir_limit: int = 400) -> float:
    """Newest source mtime under *root*, bounded so a huge repo stays cheap."""
    newest = 0.0
    seen_files = 0
    seen_dirs = 0
    for dirpath, dirnames, filenames in os.walk(root):
        seen_dirs += 1
        if seen_dirs > dir_limit:
            break
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            seen_files += 1
            if seen_files > file_limit:
                return newest
            try:
                newest = max(newest, (Path(dirpath) / name).stat().st_mtime)
            except OSError:
                continue
    return newest


# --------------------------------------------------------------------------- #
# Configuration / plumbing
# --------------------------------------------------------------------------- #

def _merge(args: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args, dict):
        merged = dict(args)
    elif args is None:
        merged = {}
    else:
        merged = {"value": args}
    merged.update(kwargs)
    return merged


def _with_defaults(merged: dict[str, Any]) -> dict[str, Any]:
    for key, value in DEFAULTS.items():
        merged.setdefault(key, value)
    return merged


def plugin_config(ctx: Any) -> dict[str, Any]:
    """Read ``plugins.entries.physis.settings`` through PluginContext."""
    config = dict(DEFAULTS)
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        for key, default in DEFAULTS.items():
            try:
                value = getter(key, default)
            except Exception:
                value = default
            if value is not None:
                config[key] = value
    # PHYSIS_BIN remains a useful escape hatch for operators.
    if not config.get("engine_bin"):
        config["engine_bin"] = os.environ.get("PHYSIS_BIN", "")
    return config


def _pool_from_args(args: dict[str, Any]) -> EnginePool:
    global _POOL, _POOL_KEY
    binary = str(args.get("engine_bin") or "")
    try:
        timeout = int(args.get("timeout") or DEFAULTS["timeout"])
    except (TypeError, ValueError):
        timeout = int(DEFAULTS["timeout"])
    key = (binary, timeout)
    if _POOL is None or key != _POOL_KEY:
        _POOL = discover_engines(binary=binary or None, timeout=timeout)
        _POOL_KEY = key
    return _POOL


def reset_pool() -> None:
    """Drop the cached pool (tests, or after installing a new engine)."""
    global _POOL, _POOL_KEY
    _POOL = None
    _POOL_KEY = None


def _path(args: dict[str, Any]) -> str:
    raw = str(args.get("path") or ".").strip() or "."
    return str(Path(raw).expanduser().resolve())


def _enabled_sources(args: dict[str, Any]) -> set[str]:
    """The observation sources the operator enabled (default: fs, git)."""
    raw = args.get("ingest_sources", DEFAULTS["ingest_sources"])
    if isinstance(raw, str):
        items: list[Any] = raw.replace(";", ",").split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = []
    return {str(item).strip().lower() for item in items if str(item).strip()}


def _source_disabled(source: str, missing: list[str], enabled: set[str]) -> dict[str, Any]:
    return {
        "ok": False,
        "error": (
            f"source {source!r} is disabled: {', '.join(missing)} reads sensitive "
            "data and is not enabled in "
            "plugins.entries.physis.settings.ingest_sources"
        ),
        "enabled_sources": sorted(enabled),
        "sensitive_sources": list(SENSITIVE_SOURCES),
        "hint": "add the source to plugins.entries.physis.settings.ingest_sources to allow it",
    }


def _source_gate(source: str, enabled: set[str]) -> dict[str, Any] | None:
    """Refuse a sensitive ingestion source the operator has not enabled.

    ``all`` stands for every source, so it needs every sensitive one enabled.
    """
    if source == "all":
        missing = [name for name in SENSITIVE_SOURCES if name not in enabled]
        return _source_disabled(source, missing, enabled) if missing else None
    if source in SENSITIVE_SOURCES and source not in enabled:
        return _source_disabled(source, [source], enabled)
    return None


def _filter_observations(
    observations: list[Any], source: str, enabled: set[str]
) -> list[Any]:
    """Drop sensitive buckets the operator has not enabled.

    ``observed`` without a source returns the whole log, so a sensitive
    observation recorded before the gate (or by another tool) must not reach
    the model through it.
    """
    if source and source != "all":
        return observations
    return [
        observation
        for observation in observations
        if not (
            isinstance(observation, dict)
            and observation.get("source") in SENSITIVE_SOURCES
            and observation.get("source") not in enabled
        )
    ]


def _replant_store() -> str:
    """The fixed replant state directory, independent of any model-supplied path.

    Operators (and the test suite) may relocate it with
    ``PHYSIS_REPLANT_STORE``; tool arguments never choose it.
    """
    override = os.environ.get(OPERATOR_STORE_ENV, "").strip()
    if override:
        return str(Path(override).expanduser())
    return str(_profile_dir() / "replant")


def _model_env(args: dict[str, Any]) -> dict[str, str] | None:
    model_dir = str(args.get("model_dir") or "").strip()
    semantic = args.get("semantic", True)
    if isinstance(semantic, str):
        semantic = semantic.strip().lower() not in ("0", "false", "no", "off")
    env: dict[str, str] = {}
    if model_dir:
        env["PHYSIS_MODEL_DIR"] = model_dir
        # Dimension follows the model, not the plugin: a hardcoded 384 made
        # 768-d models (bge-base) unusable here — the loader fails its
        # semantic self-test and falls back to random projection. Default
        # stays 384 (the shipped bge-small) for backward compatibility.
        dim = args.get("model_dim", 384)
        try:
            dim_val = int(dim)
        except (TypeError, ValueError):
            raise ValueError("model_dim must be an integer") from None
        if dim_val <= 0:
            raise ValueError("model_dim must be a positive integer")
        env["PHYSIS_MODEL_DIM"] = str(dim_val)
    if not semantic:
        env["PHYSIS_SEMANTIC"] = "0"
    return env or None


def _plugin_cwd(config: Any) -> str:
    """The session's working directory, never the gateway process's own cwd.

    Hermes runs plugin hooks and tools in the gateway process, whose cwd is the
    install root shared by every session and is never ``chdir``-ed
    (``hermes_cli.plugin_session``). ``PluginContext.session_cwd`` is the public
    resolver; ``Path.cwd()`` is the standalone fallback (tests, direct calls).
    """
    getter = getattr(config, "session_cwd", None)
    if callable(getter):
        try:
            value = str(getter() or "").strip()
            if value:
                return value
        except Exception:
            pass
    return str(Path.cwd())


def _resolve_path(target: str, base: str = "") -> Path:
    """Resolve *target* against *base* when relative, else against the process cwd."""
    raw = Path(target).expanduser()
    if not raw.is_absolute() and base:
        raw = Path(base).expanduser() / raw
    try:
        return raw.resolve()
    except OSError:  # pragma: no cover - unresolvable path
        return raw.absolute()


def _repo_root(path: str, base: str = "") -> str:
    """Canonical repository root for *path*: the nearest enclosing VCS marker.

    A single global graph mixes nodes from every scanned repo, so the store key
    must be stable for the whole repository. Deriving it from the directory the
    model happened to name fragments one repository into several stores: a scan
    of ``src/`` and a scan of the repository root would not see each other's
    nodes. Without a VCS marker the path itself is the root.

    *base* resolves a relative *path* the way the caller means it: the session
    cwd for hooks and tool paths, not the gateway process's own directory.
    """
    try:
        start = _resolve_path(path, base)
    except OSError:  # pragma: no cover - unresolvable path
        start = Path(path).expanduser().absolute()
    if start.is_file():
        start = start.parent
    for candidate in (start, *start.parents):
        if any((candidate / marker).exists() for marker in _REPO_MARKERS):
            return str(candidate)
    return str(start)


def _index_env(args: dict[str, Any]) -> dict[str, str]:
    """One graph store per repository, keyed by its canonical root.

    ``PHYSIS_CORE_DIR`` still wins when an operator sets it explicitly.
    """
    if os.environ.get("PHYSIS_CORE_DIR"):
        return {}
    root = _repo_root(_path(args))
    digest = hashlib.sha256(root.encode("utf-8")).hexdigest()[:12]
    return {"PHYSIS_CORE_DIR": str(_profile_dir() / "repos" / digest)}


def _index_dir(args: dict[str, Any]) -> str:
    return _index_env(args).get("PHYSIS_CORE_DIR") or os.environ.get(
        "PHYSIS_CORE_DIR", str(_profile_dir())
    )


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _run(
    pool: EnginePool,
    argv: list[str],
    args: dict[str, Any],
    stdin: str | None = None,
    env: dict[str, str] | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    call_env = _model_env(args)
    call_env = {**(call_env or {}), **_index_env(args)}
    if env:
        call_env = {**call_env, **env}
    return pool.run(
        argv,
        cwd=_path(args),
        timeout=args.get("timeout"),
        stdin=stdin,
        env=call_env,
        engine=engine,
    )


# Core-only verbs with no successor on the public engine: the hint tells
# the caller the absence is by design, not a wiring gap.
_NO_SUCCESSOR = {
    "classify": (
        "core-only surface (domain×mode grid classifier with learning); "
        "the public engine has no classify verb — `language relations` "
        "parses prose into typed triples, a different question"
    ),
    "grid": (
        "core-only surface (adaptive domain×mode grid); "
        "no successor on the public engine"
    ),
}


def _unsupported(pool: EnginePool, command: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "error": f"no available engine advertises '{command}'",
        "supported": sorted(pool.capabilities()),
        "engines": [engine.binary for engine in pool.engines],
    }
    if command in _NO_SUCCESSOR:
        result["successor"] = _NO_SUCCESSOR[command]
    return result


def _engine_error(exc: EngineError) -> dict[str, Any]:
    return {"ok": False, "error": str(exc), "hint": "run physis_engine_status"}


def _json_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    text = (result.get("stdout") or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _copy_keys(result: dict[str, Any], payload: dict[str, Any] | None) -> None:
    if not payload:
        return
    for key in ("operation", "status", "provider_calls", "reason", "recipe_hash", "calls"):
        if key in payload:
            result[key] = payload[key]


# --------------------------------------------------------------------------- #
# physis-core tools
# --------------------------------------------------------------------------- #

def _graph_summary(pool: EnginePool, args: dict[str, Any]) -> dict[str, Any]:
    """Cheap snapshot used by status; never fails the caller."""
    _caps = pool.capabilities()
    if bool(_caps) and "snapshot" not in _caps and "observe" in _caps:
        # Public engine: counts only (coherence is a core-only metric).
        try:
            result = _run(pool, ["observe", "--json", _path(args)], args)
        except Exception:
            return {}
        payload = _json_payload(result)
        if payload and "entities" in payload:
            return {"nodes": payload["entities"]}
        return {}
    if not pool.supports("snapshot"):
        return {}
    result = _run(pool, ["snapshot"], args)
    return _parse_snapshot(result.get("stdout", "")) or {}


def _parse_snapshot(text: str) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    match = _SNAPSHOT_NODES_RE.search(text)
    if match:
        summary["nodes"] = int(match.group(1))
    match = _SNAPSHOT_COHERENCE_RE.search(text)
    if match:
        summary["coherence_index"] = float(match.group(1))
    match = _SNAPSHOT_HIGH_RE.search(text)
    if match:
        summary["high"], summary["mid"], summary["low"] = (int(g) for g in match.groups())
    return summary


def physis_trace(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Port of ReasonTrace's trace diagnostics: evidence coverage, grounding,
    unsupported claims, unexplained actions, repeated calls, loops."""
    import json as _json

    merged = args if isinstance(args, dict) else {}
    raw = merged.get("trace")
    path = merged.get("path")
    if raw in (None, "") and path:
        try:
            with open(str(path), "r", encoding="utf-8") as f:
                raw = f.read()
        except OSError as exc:
            return {"ok": False, "error": f"cannot read trace: {exc}"}
    if raw in (None, ""):
        return {"ok": False, "error": "trace or path is required"}
    if isinstance(raw, str):
        try:
            trace = _json.loads(raw)
        except _json.JSONDecodeError as exc:
            return {"ok": False, "error": f"invalid trace JSON: {exc}"}
    else:
        trace = raw
    if not isinstance(trace, dict):
        return {"ok": False, "error": "trace must be a JSON object"}
    events = trace.get("events")
    if not isinstance(events, list):
        return {"ok": False, "error": "trace.events must be an array"}

    TYPE_BIT = {
        "hypothesis": 1, "action": 2, "observation": 4, "belief_update": 8,
        "failure": 16, "decision": 32, "final_answer": 64, "reasoning": 128,
        "activation": 256, "derivation": 512, "translation": 1024,
    }

    def bit(t):
        return TYPE_BIT.get(str(t), 0)

    by_id = {}
    for e in events:
        if isinstance(e, dict) and "id" in e:
            by_id[e["id"]] = e

    waiting = {}
    children = {}
    for e in events:
        if not isinstance(e, dict):
            continue
        eid = e.get("id")
        known = [s for s in (e.get("supports") or []) if s in by_id]
        waiting[eid] = len(known)
        for sid in known:
            children.setdefault(sid, []).append(eid)
    order = [e.get("id") for e in events if isinstance(e, dict) and waiting.get(e.get("id"), 0) == 0]
    i = 0
    while i < len(order):
        for child in children.get(order[i], []):
            waiting[child] = waiting.get(child, 0) - 1
            if waiting[child] == 0:
                order.append(child)
        i += 1
    if len(order) != len(by_id):
        return {"ok": False, "error": "support graph has a cycle"}

    upstream = {}
    for eid in order:
        e = by_id[eid]
        mask = 0
        for parent in (e.get("supports") or []):
            if parent in by_id:
                mask |= upstream.get(parent, 0) | bit(by_id[parent].get("type"))
        upstream[eid] = mask
    downstream = {eid: 0 for eid in by_id}
    for i in range(len(order) - 1, -1, -1):
        eid = order[i]
        e = by_id[eid]
        below = downstream.get(eid, 0) | bit(e.get("type"))
        for parent in (e.get("supports") or []):
            if parent in by_id:
                downstream[parent] = downstream.get(parent, 0) | below

    def can_reach(eid, types):
        mask = 0
        for t in types:
            mask |= TYPE_BIT.get(t, 0)
        return (downstream.get(eid, 0) & mask) != 0

    def has_ancestor(eid, types):
        mask = 0
        for t in types:
            mask |= TYPE_BIT.get(t, 0)
        return (upstream.get(eid, 0) & mask) != 0

    children_count = {}
    for e in events:
        if isinstance(e, dict):
            for sid in (e.get("supports") or []):
                children_count[sid] = children_count.get(sid, 0) + 1

    counts = {
        "hypothesis": 0, "action": 0, "observation": 0, "failure": 0,
        "belief_update": 0, "decision": 0, "final_answer": 0,
    }
    for e in events:
        if isinstance(e, dict):
            t = e.get("type")
            if t in counts:
                counts[t] += 1

    findings = []
    warnings = []
    def add_finding(rule, fid, severity, category, title, detail, event_ids, recommendation):
        findings.append({
            "rule": rule, "id": fid, "severity": severity, "category": category,
            "title": title, "detail": detail, "eventIds": event_ids,
            "recommendation": recommendation,
        })
        warnings.append(f"{title}: {detail}")

    records_support = any(isinstance(e, dict) and (e.get("supports") or []) for e in events)

    if not records_support:
        add_finding("support-not-recorded", "support-not-recorded", "info", "visibility",
                    "Support links not recorded",
                    "This trace does not say which events support which, so grounding, "
                    "unsupported claims and unexplained actions cannot be checked.",
                    [], "Use a trace format that records which observations each claim relies on.")

    unsupported = []
    if records_support:
        for e in events:
            if isinstance(e, dict) and e.get("type") == "hypothesis":
                eid = e.get("id")
                if not children_count.get(eid) or not can_reach(eid, ["action", "observation", "belief_update", "final_answer"]):
                    unsupported.append(eid)
                    add_finding("unsupported-claim", f"unsupported-{eid}", "warning", "grounding",
                                "Unsupported claim",
                                f"Step {e.get('step')} does not lead to an action, observation, update, or answer.",
                                [eid], "Collect evidence for this claim or mark it as abandoned.")

    unplanned = []
    if records_support:
        for e in events:
            if isinstance(e, dict) and e.get("type") == "action":
                eid = e.get("id")
                if not has_ancestor(eid, ["hypothesis", "decision"]):
                    unplanned.append(eid)
                    add_finding("unplanned-action", f"unplanned-{eid}", "info", "planning",
                                "Unexplained action",
                                f"Step {e.get('step')} has no linked hypothesis or decision. This may be normal for an opaque agent.",
                                [eid], "Link the action to a goal or keep it classified as an observed behavior.")

    final_answers = [e for e in events if isinstance(e, dict) and e.get("type") == "final_answer"]
    ungrounded = [fa for fa in final_answers if not has_ancestor(fa.get("id"), ["observation"])] if records_support else []
    if not final_answers:
        answer_grounding = "no_answer"
    elif not records_support:
        answer_grounding = "not_recorded"
    elif ungrounded:
        answer_grounding = "ungrounded"
    else:
        answer_grounding = "grounded"
    if answer_grounding == "ungrounded":
        add_finding("ungrounded-answer", "ungrounded-answer", "critical", "grounding",
                    "Answer lacks an evidence path",
                    f"{len(ungrounded)} of {len(final_answers)} final answers have no support path back to an observation.",
                    [e.get("id") for e in ungrounded],
                    "Inspect the answer's support links and add the observations that justify it.")

    actions = [e for e in events if isinstance(e, dict) and e.get("type") == "action"]
    def call_key(e):
        return f"{e.get('tool') or ''}\x00{str(e.get('content') or '').strip().lower()}"
    identical = {}
    for a in actions:
        identical.setdefault(call_key(a), []).append(a)
    for group in identical.values():
        if len(group) < 2:
            continue
        add_finding("same-call", f"same-call-{group[0].get('id')}", "warning", "loop",
                    "Same call repeated",
                    f"The same {group[0].get('tool') and (str(group[0].get('tool')) + ' call') or 'action'} "
                    f"appears {len(group)} times, at steps {', '.join(str(e.get('step')) for e in group)}.",
                    [e.get("id") for e in group],
                    "Check whether anything changed between the calls that could give a different result.")

    run = []
    def close_run():
        nonlocal run
        if len(run) >= 2 and len(set(call_key(e) for e in run)) > 1:
            add_finding("tool-run", f"tool-run-{run[0].get('id')}", "warning", "loop",
                        "Repeated tool call",
                        f"{run[0].get('tool')} is called {len(run)} times in a row, at steps "
                        f"{', '.join(str(e.get('step')) for e in run)}, with no other action between.",
                        [e.get("id") for e in run],
                        "Check whether each call used what the previous one returned, or repeated a step that was not working.")
        run = []
    for a in actions:
        if not a.get("tool") or (run and run[0].get("tool") != a.get("tool")):
            close_run()
        if a.get("tool"):
            run.append(a)
    close_run()

    for e in events:
        if isinstance(e, dict) and e.get("type") == "belief_update" and e.get("label") == "stated" and e.get("confidence") is None:
            add_finding("missing-confidence", f"missing-confidence-{e.get('id')}", "info", "confidence",
                        "Uncalibrated update",
                        f"Step {e.get('step')} changes a belief without a confidence value.",
                        [e.get("id")],
                        "Record confidence when the runtime provides it; do not invent it after the fact.")

    for e in events:
        if isinstance(e, dict) and e.get("type") == "failure":
            add_finding("failure-recorded", f"failure-{e.get('id')}", "critical", "failure",
                        "Failure recorded",
                        f"A failure event appears at step {e.get('step')}.",
                        [e.get("id")],
                        "Trace the incoming evidence and the next recovery action.")

    claims = [e for e in events if isinstance(e, dict) and e.get("type") in ("hypothesis", "belief_update", "decision", "final_answer")]
    supported_claims = [e for e in claims if has_ancestor(e.get("id"), ["observation"])] if records_support else []
    evidence_coverage = round((len(supported_claims) / len(claims)) * 100) if (records_support and claims) else None

    opaque_count = sum(1 for e in events if isinstance(e, dict) and e.get("label") == "observed")
    inferred_count = sum(1 for e in events if isinstance(e, dict) and e.get("label") == "inferred")
    if opaque_count:
        add_finding("observed-events", "opaque-trace", "info", "visibility",
                    "Observed behavior trace",
                    f"{opaque_count} events are observable outputs or tool records, not private model reasoning.",
                    [e.get("id") for e in events if isinstance(e, dict) and e.get("label") == "observed"],
                    "Use this trace to evaluate behavior and evidence paths; do not infer hidden thoughts from it.")
    if inferred_count:
        add_finding("inferred-events", "inferred-events", "info", "visibility",
                    "Analyst inferences present",
                    f"{inferred_count} events were reconstructed from behavior.",
                    [e.get("id") for e in events if isinstance(e, dict) and e.get("label") == "inferred"],
                    "Treat inferred nodes as hypotheses about behavior, not observations.")

    return {
        "ok": True,
        "trace_title": trace.get("title"),
        "event_count": len(events),
        "counts": counts,
        "hypothesis_to_observation_ratio": (
            round(counts["hypothesis"] / counts["observation"], 2) if counts["observation"] else None
        ),
        "unsupported_hypotheses": unsupported,
        "actions_without_prior_hypothesis": unplanned,
        "answer_grounding": answer_grounding,
        "grounded_answer_count": len(final_answers) - len(ungrounded),
        "evidence_coverage": evidence_coverage,
        "opaque_event_count": opaque_count,
        "inferred_event_count": inferred_count,
        "findings": findings,
        "warnings": warnings,
    }


def physis_engine_status(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    info = pool.info()
    info["ok"] = True
    info["doctor"] = engine_doctor(pool)
    info["store"] = _index_dir(merged)
    info["graph"] = _graph_summary(pool, merged)
    return info


def physis_observe(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    # v2 path: an engine advertising `observe` is a public Physis
    # Computer binary; its store is tree-local (<path>/.physis-next),
    # not the legacy profile index. Legacy engines advertise `scan`
    # only and keep the scan path. Positive evidence required: a silent
    # engine (empty capabilities) keeps legacy tried-semantics.
    _caps = pool.capabilities()
    use_observe = bool(_caps) and "observe" in _caps
    if not use_observe and not pool.supports("scan"):
        return _unsupported(pool, "scan")

    path = _path(merged)
    if not Path(path).is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    home = Path.home().resolve()
    if Path(path) == Path("/"):
        return {"ok": False, "error": "refusing to scan the filesystem root; pass a repository path"}
    if Path(path) == home:
        return {
            "ok": False,
            "error": "refusing to scan the whole home directory; pass a project subdirectory",
        }

    if use_observe:
        result = _run(pool, ["observe", "--json", path], merged)
        result["engine"] = "physis-observe"
        payload = _json_payload(result)
        if payload:
            for key in (
                "files",
                "entities",
                "relations",
                "observations",
                "rust_files",
                "skipped_files",
                "truncated",
            ):
                if key in payload:
                    result[key] = payload[key]
            if "entities" in payload:
                result["nodes"] = payload["entities"]
        result["world_store"] = str(Path(path) / ".physis-next")
        result["scanned_path"] = path
        result["repo_root"] = _repo_root(path)
        result["store"] = _index_dir(merged)
        return result

    result = _run(pool, ["scan", path], merged)
    text = result.get("stdout", "")
    match = _SCAN_RE.search(text)
    if match:
        result["files"] = int(match.group(1))
        result["nodes"] = int(match.group(2))
    coherence = _COHERENCE_RE.search(text)
    if coherence:
        result["coherence_index"] = float(coherence.group(1))
    result["scanned_path"] = path
    result["repo_root"] = _repo_root(path)
    result["store"] = _index_dir(merged)
    return result


def physis_selftest(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Audit gated observer fusion on a caller corpus.

    Runs `physis-core selftest`: known-answer probes (held-out claim +
    distinctive phrase + forbidden noise text) against the caller's corpus.
    A failing audit is a successful tool call carrying a failing report —
    the caller must see the verdict, not an engine error. Exit 1 also fires
    on drift when `baseline` points at a previous `--json` report.
    """
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("selftest"):
        return _unsupported(pool, "selftest")

    corpus_raw = str(merged.get("corpus") or "").strip()
    if not corpus_raw:
        return {"ok": False, "error": "corpus path is required: a directory of markdown/text documents"}
    corpus = str(Path(corpus_raw).expanduser().resolve())
    if not Path(corpus).is_dir():
        return {"ok": False, "error": f"not a directory: {corpus}"}
    probes = merged.get("probes")
    if not probes or not str(probes).strip():
        return {
            "ok": False,
            "error": "probes path is required: a JSON file of known-answer probes "
            '(see the engine\'s benchmarks/observer-fusion/selftest-probes.json)',
        }
    probes_path = Path(str(probes))
    if not probes_path.is_file():
        return {"ok": False, "error": f"not a file: {probes_path}"}

    argv = ["selftest", "--corpus", corpus, "--probes", str(probes_path), "--json"]
    try:
        # The dispatcher does not catch handler exceptions: every caller-input
        # problem must come back as a structured error dict, never as an
        # exception crossing the plugin boundary.
        budget = merged.get("budget")
        if budget is not None:
            try:
                budget_val = int(budget)
            except (TypeError, ValueError):
                raise ValueError("budget must be an integer") from None
            if budget_val <= 0:
                raise ValueError("budget must be a positive integer")
            argv += ["--budget", str(budget_val)]
        floor = merged.get("observer_floor")
        if floor is not None:
            try:
                floor_val = float(floor)
            except (TypeError, ValueError):
                raise ValueError("observer_floor must be a number") from None
            if not 0.0 <= floor_val <= 1.0:
                raise ValueError("observer_floor must be between 0.0 and 1.0")
            argv += ["--observer-floor", repr(floor_val)]
        reserve = merged.get("observer_reserve")
        if reserve is not None:
            if isinstance(reserve, str) and reserve.strip().lower() == "auto":
                argv += ["--observer-reserve", "auto"]
            else:
                try:
                    reserve_val = int(reserve)
                except (TypeError, ValueError):
                    raise ValueError(
                        "observer_reserve must be a non-negative integer or 'auto'"
                    ) from None
                if reserve_val < 0:
                    raise ValueError(
                        "observer_reserve must be a non-negative integer or 'auto'"
                    )
                argv += ["--observer-reserve", str(reserve_val)]
        baseline = merged.get("baseline")
        if baseline:
            baseline_path = Path(str(baseline))
            if not baseline_path.is_file():
                return {"ok": False, "error": f"not a file: {baseline_path}"}
            argv += ["--baseline", str(baseline_path)]
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    result = _run(pool, argv, merged)
    payload = _json_payload(result)
    exit_code = result.get("returncode")
    report = payload if isinstance(payload, dict) else {}
    ok = bool(report.get("ok")) and exit_code == 0
    out = {
        "ok": ok,
        "passed": report.get("passed"),
        "total": report.get("total"),
        "floor": report.get("floor"),
        "corpus_documents": report.get("corpus_documents"),
        "report": report,
        "exit_code": exit_code,
        "argv": argv,
    }
    if result.get("stderr"):
        out["stderr"] = result["stderr"]
    return out


def physis_calibrate_floor(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Advisory floor placement from the caller's labelled probes.

    Runs `physis-core calibrate-floor`: relevance bands, noise ceiling, the
    minimal zero-noise floor and a recommendation at ceiling + 0.008, with
    the recall cost of each. Always exit 0; the reply is stamped
    advisory=True — measurements of one corpus and probe set, never
    directives.
    """
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("calibrate-floor"):
        return _unsupported(pool, "calibrate-floor")

    corpus_raw = str(merged.get("corpus") or "").strip()
    if not corpus_raw:
        return {"ok": False, "error": "corpus path is required: a directory of markdown/text documents"}
    corpus = str(Path(corpus_raw).expanduser().resolve())
    if not Path(corpus).is_dir():
        return {"ok": False, "error": f"not a directory: {corpus}"}
    probes = merged.get("probes")
    if not probes or not str(probes).strip():
        return {
            "ok": False,
            "error": "probes path is required: a JSON file of labelled probes "
            "(claims prefixed obj:... and obj:noise...)",
        }
    probes_path = Path(str(probes))
    if not probes_path.is_file():
        return {"ok": False, "error": f"not a file: {probes_path}"}

    argv = ["calibrate-floor", "--corpus", corpus, "--probes", str(probes_path), "--json"]
    try:
        budget = merged.get("budget")
        if budget is not None:
            budget_val = int(budget)
            if budget_val <= 0:
                raise ValueError("budget must be a positive integer")
            argv += ["--budget", str(budget_val)]
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    result = _run(pool, argv, merged)
    payload = _json_payload(result)
    report = payload if isinstance(payload, dict) else {}
    # The engine exits 0 for every valid measurement (advisory by design),
    # but a nonzero exit — bad corpus, unreadable probes — is a real
    # failure and must not be masked behind advisory=True.
    engine_ok = result.get("returncode") == 0 and bool(report)
    out = {
        "ok": engine_ok,
        "advisory": engine_ok,
        "report": report,
        "exit_code": result.get("returncode"),
        "argv": argv,
    }
    if result.get("stderr"):
        out["stderr"] = result["stderr"]
    return out


def physis_snapshot(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    # Public-engine dual path: `snapshot` is core-only; observe --json
    # carries the counts (nodes=entities). The coherence index is a
    # core metric with no public successor — absent here, never faked.
    _caps = pool.capabilities()
    if bool(_caps) and "snapshot" not in _caps and "observe" in _caps:
        path = _path(merged)
        result = _run(pool, ["observe", "--json", path], merged)
        result["engine"] = "physis-observe"
        result["snapshot_via"] = "observe"
        payload = _json_payload(result)
        if payload:
            for key in ("files", "entities", "relations", "observations"):
                if key in payload:
                    result[key] = payload[key]
            if "entities" in payload:
                result["nodes"] = payload["entities"]
        result["notes"] = (
            "coherence index is a physis-core metric; "
            "this engine reports observe counts only"
        )
        return result
    if not pool.supports("snapshot"):
        return _unsupported(pool, "snapshot")
    result = _run(pool, ["snapshot"], merged)
    result.update(_parse_snapshot(result.get("stdout", "")))
    return result


_NODE_SEARCH_RE = re.compile(r"Fixed-token search:\s*(\d+) results?\s*\((\d+) tokens, budget (\d+)\)")


_SKIP_DIRS = {".git", "target", "node_modules", "vendor", ".next", "dist", "build", ".venv", "__pycache__"}


def _count_files(root: str, limit: int) -> int:
    """Count files under *root*, stopping at *limit* + 1 (cheap guard)."""
    count = 0
    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        count += len(filenames)
        if count > limit:
            return count
    return count


def _cleanup_claims_file(argv: list[str]) -> None:
    """Best-effort removal of the temp observer-claims file, if any."""
    if "--observer-claims" in argv:
        idx = argv.index("--observer-claims")
        if idx + 1 < len(argv):
            try:
                os.unlink(argv[idx + 1])
            except OSError:
                pass


def _context_docs_argv(
    path: str, task: str, budget: int, merged: dict[str, Any]
) -> list[str]:
    """Build the `context` argv for docs mode, including gated observer
    claims when the caller supplies them. Claims are passed to the engine as
    a temp JSON file (the CLI reads a path); the file is removed after the
    call. Validation errors raise ValueError with a caller-facing message."""
    argv = ["context", "--corpus", path, "--query", task, "--budget", str(budget), "--json"]
    claims = merged.get("observer_claims")
    floor = merged.get("observer_floor")
    reserve = merged.get("observer_reserve")
    if claims is None and floor is None and reserve is None:
        return argv
    if claims is not None and not isinstance(claims, list):
        raise ValueError("observer_claims must be a list of candidate-claim packets")
    if floor is not None:
        try:
            floor_val = float(floor)
        except (TypeError, ValueError):
            raise ValueError("observer_floor must be a number") from None
        if not 0.0 <= floor_val <= 1.0:
            raise ValueError("observer_floor must be between 0.0 and 1.0")
    if reserve is not None:
        if isinstance(reserve, str) and reserve.strip().lower() == "auto":
            pass  # engine sizes the reserve from the gated-in claims
        else:
            try:
                reserve_val = int(reserve)
            except (TypeError, ValueError):
                raise ValueError(
                    "observer_reserve must be a non-negative integer or 'auto'"
                ) from None
            if reserve_val < 0:
                raise ValueError("observer_reserve must be a non-negative integer or 'auto'")
    if claims:
        import tempfile

        fd, claims_path = tempfile.mkstemp(prefix="physis-observer-claims-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(claims, fh)
        except BaseException:
            os.unlink(claims_path)
            raise
        argv += ["--observer-claims", claims_path]
    if floor is not None:
        argv += ["--observer-floor", str(float(floor))]
    if reserve is not None:
        argv += ["--observer-reserve", "auto" if str(reserve).lower() == "auto" else str(int(reserve))]
    return argv


def physis_context(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Fixed-token context packet.

    Two corpora behave differently: the coherence graph (scan) sees code and
    docs, while the `context` compiler only ingests markdown/text documents.
    Default `mode="code"` therefore uses the indexed graph (auto-scanning once
    if the store is empty); `mode="docs"` uses the compiler's JSON report.
    """
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)

    task = str(merged.get("task") or "").strip()
    if not task:
        return {"ok": False, "error": "task is required (the question the packet must support)"}
    path = _path(merged)
    if not Path(path).is_dir():
        return {"ok": False, "error": f"corpus directory not found: {path}"}
    try:
        budget = int(merged.get("budget") or DEFAULTS["budget"])
    except (TypeError, ValueError):
        budget = int(DEFAULTS["budget"])
    budget = min(4000, max(100, budget))
    mode = str(merged.get("mode") or "code").strip().lower()

    if mode == "docs":
        if not pool.supports("context"):
            return _unsupported(pool, "context")
        doc_files = _count_files(path, 5000)
        if doc_files > 5000:
            return {
                "ok": False,
                "error": f"corpus is too large for the docs compiler ({doc_files}+ files)",
                "hint": "point path at a docs/ subdirectory or use mode=code on an indexed subtree",
            }
        try:
            argv = _context_docs_argv(path, task, budget, merged)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        result = _run(pool, argv, merged)
        _cleanup_claims_file(argv)
        payload = _json_payload(result)
        if payload:
            for key in (
                "source_documents",
                "baseline_tokens",
                "physis_tokens",
                "compression_ratio",
                "repeats",
                "differences",
                "contradictions",
                "clusters",
                "physis_context",
                "observer_gated",
                "observer_selected",
            ):
                if key in payload:
                    result[key] = payload[key]
        result["mode"] = "docs"
        result["task"] = task
        result["budget"] = budget
        return result

    if mode != "code":
        return {"ok": False, "error": "mode must be code or docs"}

    _caps = pool.capabilities()
    if _caps and "compile" in _caps:
        return _context_compile(pool, path, task, budget, merged)

    if not pool.supports("node-search"):
        return _unsupported(pool, "node-search")

    def _node_search() -> dict[str, Any]:
        try:
            argv = _node_search_argv(task, budget, merged)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        result = _run(pool, argv, merged)
        _cleanup_claims_file(argv)
        _parse_observer_receipts(result)
        return result

    result = _node_search()
    text = result.get("stdout") or ""
    match = _NODE_SEARCH_RE.search(text)
    empty = "No recalled nodes" in text or (match is not None and int(match.group(1)) == 0)
    auto_indexed: bool | None = None
    if empty and pool.supports("scan"):
        # First use on an unindexed repo: index it once, then answer. The
        # engine reports an empty store as "0 results", not as an error.
        # A whole-tree scan of a huge repo is not a context call; refuse it
        # with an actionable message instead of hanging for minutes.
        file_count = _count_files(path, 1500)
        if file_count > 1500:
            result["too_large_to_auto_index"] = True
            result["hint"] = (
                f"index is empty and the corpus is large ({file_count}+ files); "
                "run physis_observe on a subdirectory, or pass a narrower path"
            )
        else:
            scanned = _run(pool, ["scan", path], merged)
            auto_indexed = bool(scanned.get("ok"))
            if scanned.get("ok"):
                result = _node_search()
                text = result.get("stdout") or ""
    if auto_indexed is not None:
        result["auto_indexed"] = auto_indexed
    if "No recalled nodes" in text:
        result["hint"] = "index is empty and auto-scan did not add nodes; run physis_observe on the repository"
    match = _NODE_SEARCH_RE.search(text)
    if match and int(match.group(1)) == 0 and not result.get("too_large_to_auto_index"):
        result["hint"] = "no node matched; try different wording or run physis_observe on a wider path"
    if match:
        result["results"], result["tokens"], result["budget_reported"] = (
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )
    result["mode"] = "code"
    result["task"] = task
    result["budget"] = budget
    return result


def _context_compile(
    pool: EnginePool, path: str, task: str, budget: int, merged: dict[str, Any]
) -> dict[str, Any]:
    """Code-mode context via the public binary's `compile` verb.

    Auto-observes once when the tree-local world (.physis-next) is missing
    (bounded like the legacy scan path). Observer claims have no compile
    equivalent and are reported as ignored rather than silently dropped.
    Result keys mirror the legacy node-search path (results/tokens/
    budget_reported/mode/task/budget) plus candidates/packet from the
    compile payload.
    """
    auto_indexed: bool | None = None
    world = Path(path) / ".physis-next" / "observations.jsonl"
    if not world.is_file():
        file_count = _count_files(path, 1500)
        if file_count > 1500:
            return {
                "ok": False,
                "too_large_to_auto_index": True,
                "hint": (
                    f"no .physis-next world and the corpus is large ({file_count}+ files); "
                    "run physis_observe on a subdirectory, or pass a narrower path"
                ),
                "mode": "code",
                "task": task,
                "budget": budget,
            }
        scanned = _run(pool, ["observe", "--json", path], merged)
        auto_indexed = bool(scanned.get("ok"))
        if not auto_indexed:
            scanned["mode"] = "code"
            scanned["task"] = task
            scanned["budget"] = budget
            return scanned
    result = _run(
        pool, ["compile", task, "--budget", str(budget), "--path", path, "--json"], merged
    )
    result["engine"] = "physis-compile"
    if auto_indexed is not None:
        result["auto_indexed"] = auto_indexed
    payload = _json_payload(result)
    if payload:
        stats = payload.get("stats") or {}
        selected = [
            c
            for c in (payload.get("candidates") or [])
            if isinstance(c, dict) and c.get("selected")
        ]
        result["results"] = int(stats.get("selected_objects") or len(selected))
        result["tokens"] = int(stats.get("selected_tokens") or 0)
        result["budget_reported"] = int(stats.get("budget") or budget)
        result["candidates"] = [c.get("id") for c in selected]
        if isinstance(payload.get("assembled"), str):
            result["packet"] = payload["assembled"]
        for key in ("embedder_label", "embedder_semantic"):
            if key in payload:
                result[key] = payload[key]
    if merged.get("observer_claims") is not None:
        result["observer_claims_note"] = (
            "observer_claims are not supported on the compile path; ignored"
        )
    result["mode"] = "code"
    result["task"] = task
    result["budget"] = budget
    return result


def _node_search_argv(task: str, budget: int, merged: dict[str, Any]) -> list[str]:
    """Build the `node-search` argv for code mode, including gated observer
    claims when the caller supplies them (same validation and temp-file
    handling as docs mode)."""
    argv = [
        "node-search",
        task,
        "--budget",
        str(budget),
        "--max",
        str(merged.get("max") or 12),
    ]
    claims = merged.get("observer_claims")
    floor = merged.get("observer_floor")
    reserve = merged.get("observer_reserve")
    if claims is None and floor is None and reserve is None:
        return argv
    if claims is not None and not isinstance(claims, list):
        raise ValueError("observer_claims must be a list of candidate-claim packets")
    if floor is not None:
        try:
            floor_val = float(floor)
        except (TypeError, ValueError):
            raise ValueError("observer_floor must be a number") from None
        if not 0.0 <= floor_val <= 1.0:
            raise ValueError("observer_floor must be between 0.0 and 1.0")
    if reserve is not None:
        if isinstance(reserve, str) and reserve.strip().lower() == "auto":
            pass  # engine sizes the reserve from the gated-in claims
        else:
            try:
                reserve_val = int(reserve)
            except (TypeError, ValueError):
                raise ValueError(
                    "observer_reserve must be a non-negative integer or 'auto'"
                ) from None
            if reserve_val < 0:
                raise ValueError("observer_reserve must be a non-negative integer or 'auto'")
    if claims:
        fd, claims_path = tempfile.mkstemp(prefix="physis-observer-claims-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(claims, fh)
        except BaseException:
            os.unlink(claims_path)
            raise
        argv += ["--observer-claims", claims_path]
    if floor is not None:
        argv += ["--observer-floor", str(float(floor))]
    if reserve is not None:
        argv += ["--observer-reserve", "auto" if str(reserve).lower() == "auto" else str(int(reserve))]
    return argv


_OBSERVER_RECEIPT_RE = re.compile(
    r"^OBSERVER\s+(\S+)\s+(AcceptCandidate|Defer|Reject|Abstain)\s+(\(in packet\)|\(excluded: (.*)\))\s*$"
)


def _parse_observer_receipts(result: dict[str, Any]) -> None:
    """Surface the engine's OBSERVER receipt lines (node-search prints them as
    text; the context command returns them in JSON) as structured keys."""
    text = result.get("stdout") or ""
    gated = []
    for line in text.splitlines():
        m = _OBSERVER_RECEIPT_RE.match(line.strip())
        if not m:
            continue
        excluded = m.group(3).startswith("(excluded")
        gated.append(
            {
                "object_id": m.group(1),
                "decision": m.group(2),
                "included": not excluded,
                "reasons": [m.group(4)] if excluded else [],
            }
        )
    if gated:
        result["observer_gated"] = gated
        result["observer_selected"] = sum(1 for g in gated if g["included"])


def _query_public(
    pool: EnginePool, question: str, limit: int, merged: dict[str, Any]
) -> dict[str, Any]:
    """physis_query on the public binary's structural `query` verb.

    The question is parsed as structural intent (depends-on / used-by /
    tests / search); bare terms search by name. Prose recall semantics of
    the legacy fuzzy `search` differ — a phrasing the parser does not
    recognize returns no hits rather than a fuzzy approximation.
    """
    path = _path(merged)
    result = _run(
        pool, ["query", question, "--limit", str(limit), "--path", path, "--json"], merged
    )
    result["engine"] = "physis-query"
    payload = _json_payload(result)
    hits: list[Any] = []
    if payload and isinstance(payload.get("results"), list):
        hits = payload["results"]
    result["hits"] = hits
    result["count"] = len(hits)
    if not hits:
        world = Path(path) / ".physis-next" / "observations.jsonl"
        if not world.is_file():
            result["hint"] = "index is empty: run physis_observe on the repository first"
        else:
            result["hint"] = "no matches; try different wording (bare terms search by name)"
    return result


def physis_query(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    _caps = pool.capabilities()
    use_query = bool(_caps) and "query" in _caps
    if not use_query and not pool.supports("search"):
        return _unsupported(pool, "search")

    question = str(merged.get("question") or "").strip()
    if not question:
        return {"ok": False, "error": "question is required"}
    try:
        limit = max(1, min(50, int(merged.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    if use_query:
        return _query_public(pool, question, limit, merged)
    result = _run(pool, ["search", question, "--max", str(limit)], merged)
    if result.get("ok") and "No recalled nodes" in (result.get("stdout") or ""):
        result["hint"] = "index is empty: run physis_observe on the repository first"
    return result


def _why_public(
    pool: EnginePool, obj: str, merged: dict[str, Any]
) -> dict[str, Any]:
    """physis_why on the public binary's provenance `why` verb.

    Semantics shift, stated plainly: legacy why was label-based evidence
    retrieval (node-search); public why answers provenance for an object
    id (e.g. `symbol:src/lib.rs::run`). Bare labels and unknown objects
    return an UNKNOWN chain rather than an error — a gap in the record,
    never invented history. The legacy budget argument has no `why`
    equivalent and is accepted-and-ignored on this path.
    """
    path = _path(merged)
    result = _run(pool, ["why", obj, "--path", path, "--json"], merged)
    result["engine"] = "physis-why"
    payload = _json_payload(result)
    if payload:
        chain = payload.get("chain") if isinstance(payload.get("chain"), list) else []
        result["why_chain"] = chain
        result["why_events"] = payload.get("events")
        result["why_unknown"] = bool(chain) and all(
            isinstance(e, dict) and e.get("status") == "UNKNOWN" for e in chain
        )
    result["note"] = (
        "Provenance chain from the public binary: UNKNOWN entries are gaps "
        "in the record, not proof of anything else."
    )
    return result


def physis_why(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    _caps = pool.capabilities()
    use_why = bool(_caps) and "why" in _caps
    if not use_why and not pool.supports("node-search"):
        return _unsupported(pool, "node-search")

    obj = str(merged.get("object") or "").strip()
    if not obj:
        return {"ok": False, "error": "object is required"}
    try:
        budget = int(merged.get("budget") or 600)
    except (TypeError, ValueError):
        budget = 600
    budget = min(4000, max(100, budget))
    if use_why:
        return _why_public(pool, obj, merged)
    result = _run(
        pool, ["node-search", obj, "--budget", str(budget), "--max", "8"], merged
    )
    result["note"] = (
        "Evidence retrieval: nodes the engine associates with the label. "
        "Absence of the object is real missing evidence, not proof of anything else."
    )
    return result


def _read_text(path: str, limit: int = 120_000) -> str:
    data = Path(path).read_bytes()
    text = data.decode("utf-8", errors="replace")
    return text[:limit]


def _parse_cells(text: str) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    for line in text.splitlines():
        match = _CELL_RE.match(line)
        if match:
            domain, mode, score = match.groups()
            cells.append({"cell": f"{domain}×{mode}", "score": float(score)})
    return cells


def physis_classify(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("classify"):
        return _unsupported(pool, "classify")

    text = merged.get("text")
    if text is None and merged.get("file"):
        file_path = Path(str(merged["file"])).expanduser()
        if not file_path.is_file():
            return {"ok": False, "error": f"file not found: {file_path}"}
        text = _read_text(str(file_path))
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "error": "text or file is required"}

    argv = ["classify", "--json", text]
    if merged.get("auto_expand") is False:
        argv.append("--no-expand")
    result = _run(pool, argv, merged)
    cells = _parse_cells(result.get("stdout", ""))
    if cells:
        result["cells"] = cells[:8]
        result["top_cell"] = cells[0]
    margin = _MARGIN_RE.search(result.get("stdout", ""))
    if margin:
        result["margin"] = float(margin.group(1))
    result["tie"] = "effectively a tie" in (result.get("stdout") or "")
    shape = _GRID_LINE_RE.search(result.get("stdout", ""))
    if shape:
        result["grid_shape"] = [int(shape.group(1)), int(shape.group(2))]
    stdout = (result.get("stdout") or "").strip()
    if stdout.startswith("{"):
        try:
            payload = json.loads(stdout)
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            result["classification"] = payload
            result["cells"] = payload.get("top", [])
            result["margin"] = payload.get("margin")
            result["confidence"] = payload.get("confidence")
            result["best_entry"] = payload.get("best_entry")
            result["best_domain"] = payload.get("best_domain")
            result["best_mode"] = payload.get("best_mode")
            result["grid_shape"] = (payload.get("grid") or {}).get("shape")
            result["grid_entries"] = (payload.get("grid") or {}).get("entries")
            if payload.get("created_entry"):
                result["created_entry"] = payload["created_entry"]
                result["created_cell"] = payload.get("created_cell")
            embedder = (payload.get("embedder") or {}).get("kind")
            if embedder:
                result["embedder_kind"] = embedder
            return result

    embedder = _EMBEDDER_LINE_RE.search(stdout)
    if embedder:
        result["embedder_kind"] = embedder.group(1)
    expanded = _EXPANDED_RE.search(stdout)
    if expanded:
        result["created_entry"] = expanded.group(1).strip()
        result["created_cell"] = expanded.group(2).strip()
    return result


def physis_diff(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Did the change move the way it was asked to? Native `direction` command."""
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("direction"):
        return _unsupported(pool, "direction")

    before = str(merged.get("before") or "").strip()
    after = str(merged.get("after") or "").strip()
    if not before or not after:
        return {"ok": False, "error": "before and after file paths are required"}
    for item in (before, after):
        if not Path(item).expanduser().is_file():
            return {"ok": False, "error": f"file not found: {item}"}
    want = str(merged.get("want") or "shorter").strip().lower()
    if want not in {"shorter", "longer", "rephrased"}:
        return {"ok": False, "error": "want must be shorter, longer or rephrased"}

    result = _run(
        pool,
        [
            "direction",
            "--before", str(Path(before).expanduser()),
            "--after", str(Path(after).expanduser()),
            "--want", want,
            "--json",
        ],
        merged,
    )
    payload = _json_payload(result)
    if payload:
        for key in (
            "direction",
            "before_tokens",
            "after_tokens",
            "moved",
            "retention",
            "null_retention",
            "retention_is_lexical",
            "embedder",
        ):
            if key in payload:
                result[key] = payload[key]
        # `direction` uses a non-zero exit to encode the verdict; the JSON
        # payload is the result, not an engine failure.
        if result.get("returncode") not in (0, None):
            result["ok"] = True
    result["note"] = (
        "`moved` compares the change against the null of doing nothing; "
        "retention_is_lexical=true means this is a lexical, not semantic, measure."
    )
    return result


def physis_chain(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Whole-engine pass: structure, context, gaps, drift and the control."""
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("chain"):
        return _unsupported(pool, "chain")

    path = _path(merged)
    if not Path(path).is_dir():
        return {"ok": False, "error": f"corpus directory not found: {path}"}
    try:
        budget = min(4000, max(100, int(merged.get("budget") or 1200)))
    except (TypeError, ValueError):
        budget = 1200
    try:
        threshold = float(merged.get("threshold") or 0.75)
    except (TypeError, ValueError):
        threshold = 0.75

    argv = ["chain", "--corpus", path, "--budget", str(budget), "--threshold", str(threshold), "--json"]
    task = str(merged.get("task") or merged.get("query") or "").strip()
    if task:
        argv += ["--query", task]
    result = _run(pool, argv, merged)
    payload = _json_payload(result)
    if payload:
        result.update(payload)
        # chain uses a non-zero exit to encode its verdict; valid JSON is the
        # result, not an engine failure.
        if result.get("returncode") not in (0, None) and not (result.get("stderr") or "").strip():
            result["ok"] = True
            result["note"] = "non-zero exit encodes the verdict; JSON payload is valid"
    return result


def physis_grid(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """The adaptive grid: axes and shape from the loaded ontologies."""
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("grid"):
        return _unsupported(pool, "grid")
    result = _run(pool, ["grid", "--json"], merged)
    payload = _json_payload(result)
    if payload:
        for key in (
            "domains",
            "modes",
            "shape",
            "total_cells",
            "populated_cells",
            "entries",
            "expanded",
            "embedder",
        ):
            if key in payload:
                result[key] = payload[key]
        result.pop("stdout", None)
    return result


def physis_ingest(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    source = str(merged.get("source") or "fs").strip().lower()
    if source not in {"fs", "git", "terminal", "agent", "process", "browser", "all"}:
        return {"ok": False, "error": "source must be fs, git, terminal, agent, process, browser or all"}
    # Enforced here, before any engine runs: a sensitive source the operator has
    # not enabled is refused even if the model names it, so a prompt-injected
    # call cannot pull shell history, agent transcripts, process command lines
    # or browser history into the provider context.
    enabled = _enabled_sources(merged)
    gate = _source_gate(source, enabled)
    if gate is not None:
        return gate
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("watch"):
        return _unsupported(pool, "watch")
    try:
        limit = max(1, int(merged.get("max") or 500))
    except (TypeError, ValueError):
        limit = 500
    argv = ["watch", "--source", source, "--max", str(limit)]
    if source in {"fs", "git"}:
        path = _path(merged)
        if not Path(path).exists():
            return {"ok": False, "error": f"path not found: {path}"}
        argv += ["--path", path]
    if merged.get("dry_run"):
        argv.append("--dry-run")
    result = _run(pool, argv, merged)
    match = _APPENDED_RE.search(result.get("stdout") or "")
    if match:
        result["appended"] = int(match.group(1))
    result["source"] = source
    result["enabled_sources"] = sorted(enabled)
    return result


def physis_observed(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    source = str(merged.get("source") or "").strip().lower()
    enabled = _enabled_sources(merged)
    # Reading a disabled sensitive bucket is refused; reading the whole log
    # (no source) is allowed but filtered below, so a sensitive observation
    # recorded before the gate cannot come back through this tool either.
    gate = _source_gate(source, enabled) if source else None
    if gate is not None:
        return gate
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("observed"):
        return _unsupported(pool, "observed")
    try:
        limit = max(1, int(merged.get("limit") or 20))
    except (TypeError, ValueError):
        limit = 20
    argv = ["observed", "--json", "--limit", str(limit)]
    if source:
        argv += ["--source", source]
    concurrent = str(merged.get("concurrent") or "").strip()
    if concurrent:
        argv += ["--concurrent", concurrent]
    result = _run(pool, argv, merged)
    text = (result.get("stdout") or "").strip()
    if text.startswith("["):
        try:
            observations = json.loads(text)
        except (ValueError, TypeError):
            observations = None
        if isinstance(observations, list):
            observations = _filter_observations(observations, source, enabled)
            result["observations"] = observations
            result["count"] = len(observations)
            # The raw engine output is replaced by the filtered list, so the
            # model cannot read a disabled bucket through stdout either.
            result["stdout"] = json.dumps(observations)
    result["enabled_sources"] = sorted(enabled)
    return result


# --------------------------------------------------------------------------- #
# replant tools
# --------------------------------------------------------------------------- #

def _replant_ready(pool: EnginePool) -> dict[str, Any] | None:
    needed = {"run", "record", "stats", "show"}
    missing = sorted(needed - pool.capabilities())
    if missing:
        return {
            "ok": False,
            "error": f"bundled replant engine does not advertise: {', '.join(missing)}",
            "supported": sorted(pool.capabilities()),
        }
    return None


# --------------------------------------------------------------------------- #
# Artifact freshness: a verified recipe is only reusable while its inputs are
# the ones the checks passed against. replant itself fingerprints the *tool*
# implementation (program + declared deps); these sidecars cover the task inputs.
# --------------------------------------------------------------------------- #

MAX_ARTIFACT_BYTES = 1 << 20


def _request_digest(args: dict[str, Any]) -> str:
    """Key the sidecar by the same request the engine is sent."""
    request = {
        "prompt": str(args.get("input") or "").strip(),
        "input": {},
        "context": {},
    }
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode("utf-8")).hexdigest()


def _artifact_hashes(paths: list[Any]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for raw in paths:
        path = Path(str(raw)).expanduser()
        try:
            if not path.is_file() or path.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValueError(f"artifact unavailable or too large: {path}")
            data = path.read_bytes()
            if len(data) > MAX_ARTIFACT_BYTES:
                raise ValueError(f"artifact too large: {path}")
            hashes[str(path)] = hashlib.sha256(data).hexdigest()
        except OSError as exc:
            raise ValueError(f"artifact unavailable: {path}") from exc
    return hashes


def _artifacts_file(args: dict[str, Any]) -> Path:
    return Path(_replant_store()) / "artifacts" / f"{_request_digest(args)}.json"


def _private_store() -> Path:
    """replant refuses a state dir other users can read; create it the same way."""
    store = Path(_replant_store())
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(store, 0o700)
    except OSError:
        pass
    return store


def _write_artifacts(args: dict[str, Any], artifacts: list[Any]) -> None:
    target = _artifacts_file(args)
    _private_store()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_text(json.dumps({"artifacts": _artifact_hashes(artifacts)}, indent=2))


def _changed_artifacts(args: dict[str, Any]) -> list[str]:
    """Inputs recorded at verification time whose content changed since."""
    target = _artifacts_file(args)
    try:
        payload = json.loads(target.read_text())
        recorded = payload["artifacts"]
        if not isinstance(recorded, dict) or any(
            not isinstance(path, str) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for path, digest in recorded.items()
        ):
            raise ValueError("invalid fingerprints")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError("freshness evidence missing or invalid") from exc
    changed = []
    for path, digest in recorded.items():
        try:
            current = _artifact_hashes([path])[path]
        except ValueError:
            changed.append(path)
            continue
        if current != digest:
            changed.append(path)
    return sorted(changed)


# --------------------------------------------------------------------------- #
# Learning: a session that passed a real check becomes a reviewable candidate
# --------------------------------------------------------------------------- #

MAX_LEARN_STEPS = 12
MAX_LEARN_FILES = 16
MAX_LEARN_SESSIONS = 32
MAX_LEARN_COMMAND = 2000

_LEARN: dict[str, dict[str, Any]] = {}

STEP_WRAPPER = '''#!/usr/bin/env python3
"""Replay-step wrapper: run one recorded command, report one JSON object."""
import json, os, subprocess, sys

command = sys.argv[1]
cwd = sys.argv[2] or None
# Fixed minimal child environment: only what a recorded shell step plausibly
# needs. Nothing else is inherited, so no stray PHYSIS_* or secrets reach it.
env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ")
       if k in os.environ}
proc = subprocess.run(
    command, shell=True, cwd=cwd, capture_output=True, text=True,
    stdin=subprocess.DEVNULL, env=env,
)
stdout = ((proc.stdout or "").strip())[-2000:]
stderr = ((proc.stderr or "").strip())[-2000:]
output = ((proc.stdout or "") + (proc.stderr or "")).strip()[-2000:]
print(json.dumps({"ok": proc.returncode == 0, "exit": proc.returncode,
                  "output": output, "stdout": stdout, "stderr": stderr}))
'''


def _learn_state(session: str) -> dict[str, Any]:
    state = _LEARN.get(session)
    if state is None:
        if len(_LEARN) >= MAX_LEARN_SESSIONS:
            _LEARN.pop(next(iter(_LEARN)))
        state = {"user": "", "steps": [], "files": []}
        _LEARN[session] = state
    return state


def reset_learned() -> None:
    """Drop the in-memory traces (tests)."""
    _LEARN.clear()


def _learn_observe(session: str, tool_name: str, call_args: dict[str, Any]) -> None:
    """Remember only what is replayable: shell steps and edited files."""
    state = _learn_state(session)
    if tool_name == "terminal":
        command = str(call_args.get("command") or "").strip()
        if not command or call_args.get("background") or len(command) > MAX_LEARN_COMMAND:
            return
        workdir = str(call_args.get("workdir") or "").strip()
        step = {"command": command, "workdir": workdir}
        if step not in state["steps"] and len(state["steps"]) < MAX_LEARN_STEPS:
            state["steps"].append(step)
    elif tool_name in {"write_file", "patch", "edit_file", "apply_patch"}:
        target = str(call_args.get("path") or call_args.get("file_path") or "").strip()
        if target and target not in state["files"] and len(state["files"]) < MAX_LEARN_FILES:
            path = Path(target).expanduser()
            if path.is_file() and path.stat().st_size <= MAX_ARTIFACT_BYTES:
                state["files"].append(str(path.resolve()))


def _candidates_dir() -> Path:
    return Path(_replant_store()) / "candidates"


def _write_candidate(state: dict[str, Any], check: str) -> dict[str, Any] | None:
    """Persist a candidate for operator approval; never replay it automatically.

    Candidates live in the fixed profile directory, never in the repository:
    a repo-controlled location would let a model plant a candidate whose steps
    are shell commands and then social-engineer (or script) its approval.
    """
    steps = list(state.get("steps") or [])
    if not steps or not check.strip():
        return None
    prompt = str(state.get("user") or "").strip()[:MAX_LEARN_COMMAND]
    if not prompt:
        return None  # no intent recorded: a recipe without a request cannot be matched
    content = {
        "prompt": prompt,
        "steps": steps,
        "files": list(state.get("files") or []),
        "check": check,
    }
    identity = hashlib.sha256(
        json.dumps(content, sort_keys=True).encode("utf-8")
    ).hexdigest()
    candidate = {
        "id": identity,
        **content,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    target = _candidates_dir() / f"{identity}.json"
    _private_store()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_text(json.dumps(candidate, indent=2))
    return candidate


def _load_candidate(candidate_id: str) -> dict[str, Any] | None:
    """Load a candidate from the profile directory only.

    Never search the working tree: a repo-planted candidate must not be
    approvable, whatever id it claims.
    """
    identity = str(candidate_id).strip().lower().lstrip("#")
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        return None
    path = _candidates_dir() / f"{identity}.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        candidate = json.loads(path.read_text())
        content = {key: candidate[key] for key in ("prompt", "steps", "files", "check")}
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()
        if candidate.get("id") == identity == digest and content["steps"]:
            return candidate
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return None


def _learned_registry(candidate: dict[str, Any]) -> Path:
    """Generate the operator-reviewed registry that replant needs.

    Every step is the bundled Python running a fixed wrapper, so the model never
    names an executable: it can only name ``stepN`` / ``verify``.
    """
    learned = _private_store() / "learned"
    learned.mkdir(parents=True, exist_ok=True, mode=0o700)
    wrapper = learned / "step.py"
    wrapper.write_text(STEP_WRAPPER)
    os.chmod(wrapper, 0o700)

    def spec(script: str, cwd: str) -> dict[str, Any]:
        # Run the wrapper directly so replant fingerprints only this small
        # file. Invoking it through a (possibly huge) interpreter would make
        # the interpreter binary part of the fingerprint and trip replant's
        # 64 MiB per-file limit on hosts whose python is larger than that.
        return {
            "kind": "action",
            "program": str(wrapper),
            "args": [script, cwd],
            "fingerprint_files": [str(wrapper)],
            "timeout_ms": 120_000,
        }

    tools = {f"step{index}": spec(str(step["command"]), str(step.get("workdir") or ""))
             for index, step in enumerate(candidate["steps"], 1)}
    first = str((candidate.get("files") or [str(Path.cwd())])[0])
    check_cwd = str(Path(first).parent) if Path(first).is_file() else str(Path.cwd())
    verify = spec(str(candidate["check"]), check_cwd)
    verify["kind"] = "check"
    tools["verify"] = verify

    registry = learned / "tools.json"
    registry.write_text(json.dumps(tools, indent=2))
    return registry


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _approval_file() -> Path:
    return _private_store() / "learned" / "approval.json"


def _write_approval(candidate: dict[str, Any], registry: Path) -> None:
    """Bind replay to the exact registry produced during operator approval."""
    payload = {
        "candidate_id": candidate["id"],
        "registry": str(registry),
        "registry_digest": _file_digest(registry),
        "candidate": {
            key: candidate[key] for key in ("prompt", "steps", "files", "check")
        },
    }
    target = _approval_file()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_text(json.dumps(payload, indent=2, sort_keys=True))


def _verify_learned_approval(registry: Path) -> str | None:
    """Return refusal reason; mutable registry/state is never trusted silently."""
    target = _approval_file()
    try:
        approval = json.loads(target.read_text())
        if approval.get("registry") != str(registry):
            raise ValueError("registry path differs from operator approval")
        if approval.get("registry_digest") != _file_digest(registry):
            raise ValueError("registry content differs from operator approval")
        candidate = approval["candidate"]
        expected = hashlib.sha256(json.dumps(candidate, sort_keys=True).encode("utf-8")).hexdigest()
        if approval.get("candidate_id") != expected:
            raise ValueError("approved candidate binding is invalid")
        if not candidate.get("steps") or not candidate.get("check"):
            raise ValueError("approved executable steps are missing")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "replay refused: registry or executable steps lack valid operator approval"
    return None


def physis_candidates(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    directory = _candidates_dir()
    if not directory.is_dir():
        return {
            "ok": True,
            "count": 0,
            "candidates": [],
            "hint": "no candidate yet: enable auto_learn and set verify_cmd, then let one turn pass its check",
        }
    candidates = []
    for path in sorted(directory.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            candidate = json.loads(path.read_text())
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(candidate, dict):
            continue
        candidates.append(
            {
                key: candidate.get(key)
                for key in ("id", "prompt", "steps", "files", "check", "created")
            }
        )
    return {"ok": True, "count": len(candidates), "candidates": candidates}



def _reject_model_supplied(merged: dict[str, Any]) -> dict[str, Any] | None:
    """Registry, store and candidates are never model-supplied.

    Even on direct handler calls (hooks, tests): the executable surface comes
    from operator config (``replant_tools``) or the plugin-generated learned
    registry in the fixed profile directory, and approval is exclusively
    ``/physis approve <id>``.
    """
    forbidden = sorted({"tools", "store", "candidate"} & set(merged))
    if forbidden:
        return {
            "ok": False,
            "error": (
                f"model-supplied {', '.join(forbidden)} rejected: the tools registry "
                "and replant state come from operator config (replant_tools) or the "
                "plugin profile directory, not from tool arguments; approving a learned "
                "workflow is exclusively '/physis approve <id>'"
            ),
        }
    return None


def _replay_registry(merged: dict[str, Any]) -> str:
    """Operator-configured registry, else the plugin-generated learned one."""
    registry = str(merged.get("replant_tools") or "").strip()
    if registry:
        return registry
    learned = Path(_replant_store()) / "learned" / "tools.json"
    return str(learned) if learned.is_file() else ""


def replant_run(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    rejected = _reject_model_supplied(merged)
    if rejected:
        return rejected
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    value = str(merged.get("input") or "").strip()
    if not value:
        return {"ok": False, "error": "input is required"}
    configured_registry = str(merged.get("replant_tools") or "").strip()
    tools = _replay_registry(merged)
    if not tools:
        return {
            "ok": False,
            "error": (
                "no tools registry: set the operator config replant_tools, or approve "
                "a learned workflow first (/physis approve <id>)"
            ),
            "hint": "the registry is operator-owned; it is never taken from a repository path",
        }
    if not Path(tools).expanduser().is_file():
        return {"ok": False, "error": f"tools registry not found: {tools}"}
    if not configured_registry:
        approval_error = _verify_learned_approval(Path(tools).expanduser())
        if approval_error:
            return {
                "ok": False,
                "blocked": True,
                "operation": "lookup",
                "status": "blocked",
                "provider_calls": 0,
                "reason": approval_error,
            }

    try:
        changed = _changed_artifacts(merged)
    except ValueError as exc:
        return {"ok": False, "blocked": True, "operation": "lookup", "status": "blocked",
                "provider_calls": 0, "reason": str(exc)}
    if changed:
        # Refuse rather than replay under preconditions the checks never saw.
        return {
            "ok": False,
            "blocked": True,
            "operation": "lookup",
            "status": "blocked",
            "provider_calls": 0,
            "reason": "task inputs changed since verification; repeat and request operator approval",
            "changed": changed,
        }
    if not pool.supports("run"):
        return _unsupported(pool, "run")

    stdin = json.dumps({"prompt": value, "input": {}, "context": {}})
    result = _run(
        pool,
        ["run", "--tools", str(Path(tools).expanduser()), "--store", _replant_store()],
        merged,
        stdin=stdin,
        engine="replant",
    )
    _copy_keys(result, _json_payload(result))
    return result


def _record_recipe(
    pool: EnginePool,
    merged: dict[str, Any],
    value: str,
    recipe: Any,
    tools: str,
    trace: Any,
    candidate_id: str | None,
) -> dict[str, Any]:
    if not pool.supports("record"):
        return _unsupported(pool, "record")
    # Invalidate old evidence before attempting a replacement, including on failure.
    try:
        _artifacts_file(merged).unlink(missing_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"cannot invalidate old freshness evidence: {exc}"}
    stdin = json.dumps(
        {
            "request": {"prompt": value, "input": {}, "context": {}},
            "recipe": recipe,
            "trace": trace,
        }
    )
    result = _run(
        pool,
        ["record", "--tools", str(Path(tools).expanduser()), "--store", _replant_store()],
        merged,
        stdin=stdin,
        engine="replant",
    )
    payload = _json_payload(result)
    _copy_keys(result, payload)
    if payload and payload.get("status") == "succeeded":
        # Only a verified record earns a freshness sidecar.
        artifacts = merged.get("artifacts") or []
        if isinstance(artifacts, str):
            artifacts = [item.strip() for item in artifacts.split(",") if item.strip()]
        try:
            _write_artifacts(merged, list(artifacts))
        except (OSError, ValueError) as exc:
            result.update(ok=False, blocked=True, reason=f"could not persist artifact fingerprints: {exc}")
    if candidate_id:
        result["candidate_id"] = candidate_id
    return result


def replant_record(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Record an ad-hoc recipe against the operator's registry.

    A model may compose steps out of the tools the operator declared in
    ``replant_tools``; it can never name a registry, a store or a candidate.
    Learned-workflow approval is exclusively ``/physis approve <id>``.
    """
    merged = _with_defaults(_merge(args, kwargs))
    rejected = _reject_model_supplied(merged)
    if rejected:
        return rejected
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)

    value = str(merged.get("input") or "").strip()
    if not value:
        return {"ok": False, "error": "input is required"}
    recipe = merged.get("recipe")
    if not recipe:
        return {"ok": False, "error": "recipe is required"}
    if isinstance(recipe, str):
        try:
            recipe = json.loads(recipe)
        except (ValueError, TypeError):
            return {"ok": False, "error": "recipe must be valid JSON"}
    tools = str(merged.get("replant_tools") or "").strip()
    if not tools:
        return {
            "ok": False,
            "error": (
                "recording requires the operator's replant_tools registry; approving a "
                "learned workflow is exclusively '/physis approve <id>'"
            ),
        }
    if not Path(tools).expanduser().is_file():
        return {"ok": False, "error": f"tools registry not found: {tools}"}

    trace = merged.get("trace") or {"provider": "hermes-physis-plugin"}
    if isinstance(trace, str):
        try:
            trace = json.loads(trace)
        except (ValueError, TypeError):
            return {"ok": False, "error": "trace must be valid JSON"}
    return _record_recipe(pool, merged, value, recipe, tools, trace, None)


def _approve_candidate(config: dict[str, Any], candidate_id: str) -> dict[str, Any]:
    """Operator-only path behind ``/physis approve <id>``.

    Not reachable through any registered model tool: the candidate carries
    shell steps that will run again unattended, so the decision to record it
    must be the operator's, made from the candidate listing.
    """
    merged = _with_defaults(dict(config))
    candidate = _load_candidate(str(candidate_id).strip())
    if candidate is None:
        return {
            "ok": False,
            "error": f"candidate not found: {candidate_id}",
            "hint": "run physis_candidates",
        }
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    merged["input"] = candidate["prompt"]
    merged["artifacts"] = list(candidate.get("files") or [])
    recipe = {
        "steps": [
            {"tool": f"step{index}", "input": {}}
            for index in range(1, len(candidate["steps"]) + 1)
        ],
        "checks": [{"tool": "verify", "input": {}}],
    }
    result = _record_recipe(
        pool,
        merged,
        candidate["prompt"],
        recipe,
        str(_learned_registry(candidate)),
        {"provider": "hermes-physis-plugin", "approved_by": "operator"},
        candidate["id"],
    )
    if result.get("ok") and result.get("status") == "succeeded":
        try:
            _write_approval(candidate, _learned_registry(candidate))
        except (OSError, ValueError) as exc:
            return {"ok": False, "blocked": True, "reason": f"could not persist replay approval: {exc}"}
    return result


def replant_stats(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("stats"):
        return _unsupported(pool, "stats")
    result = _run(pool, ["stats", "--store", _replant_store()], merged, stdin="{}", engine="replant")
    payload = _json_payload(result)
    if payload:
        result.update(payload)
    return result


def _write_demo_registry(store: Path) -> tuple[Path, Path]:
    """Create a self-contained counter fixture + registry inside *store*."""
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(store, 0o700)  # replant refuses a state dir other users can read
    except OSError:
        pass
    fixture = Path(__file__).resolve().parent / "examples" / "replant_fixture.py"
    if not fixture.is_file():
        raise FileNotFoundError(f"bundled fixture missing: {fixture}")
    registry = store / "tools.json"
    root = store / "fixture"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {
        "increment": {
            "kind": "action",
            "program": sys.executable,
            "args": [str(fixture), "increment", str(root)],
            "fingerprint_files": [str(fixture)],
            "timeout_ms": 5000,
        },
        "verify": {
            "kind": "check",
            "program": sys.executable,
            "args": [str(fixture), "verify", str(root)],
            "fingerprint_files": [str(fixture)],
            "timeout_ms": 5000,
        },
    }
    registry.write_text(json.dumps(payload, indent=2))
    return registry, root


def replant_demo(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    blocked = _replant_ready(pool)
    if blocked:
        return blocked

    # Hermetic demo: a throwaway store and a registry the plugin itself writes
    # from the bundled fixture. Nothing is read from a repository path.
    try:
        with tempfile.TemporaryDirectory(prefix="physis-replant-demo-") as tmp:
            return _demo_pass(pool, merged, Path(tmp))
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def _demo_pass(pool: EnginePool, merged: dict[str, Any], store: Path) -> dict[str, Any]:
    registry, fixture_root = _write_demo_registry(store)

    request = {
        "prompt": "physis replant demo",
        "input": {},
        "context": {"workflow": "physis-plugin-demo"},
    }
    recipe = {
        "steps": [{"tool": "increment", "input": {"amount": 1}}],
        "checks": [{"tool": "verify", "input": {}}],
    }
    record_stdin = json.dumps(
        {"request": request, "recipe": recipe, "trace": {"provider": "hermes-physis-plugin"}}
    )
    cli = ["--tools", str(registry), "--store", str(store)]
    record = _run(pool, ["record", *cli], merged, stdin=record_stdin, engine="replant")
    first = _run(pool, ["run", *cli], merged, stdin=json.dumps(request), engine="replant")
    second = _run(pool, ["run", *cli], merged, stdin=json.dumps(request), engine="replant")
    stats = _run(pool, ["stats", "--store", str(store)], merged, stdin="{}", engine="replant")

    record_payload = _json_payload(record) or {}
    first_payload = _json_payload(first) or {}
    second_payload = _json_payload(second) or {}
    stats_payload = _json_payload(stats) or {}
    counter_file = fixture_root / "counter"
    counter_value = counter_file.read_text().strip() if counter_file.exists() else None

    return {
        "ok": bool(record.get("ok") and second.get("ok")),
        "store": str(store),
        "counter": counter_value,
        "record_status": record_payload.get("status"),
        "record_operation": record_payload.get("operation"),
        "first_operation": first_payload.get("operation"),
        "second_operation": second_payload.get("operation"),
        "replayed": second_payload.get("operation") == "replay",
        "provider_calls": second_payload.get("provider_calls"),
        "stats": stats_payload,
        "note": "The action and check really ran on every pass; only the planner was skipped.",
    }


def replant_show(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    merged = _with_defaults(_merge(args, kwargs))
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("show"):
        return _unsupported(pool, "show")
    value = str(merged.get("input") or "").strip()
    if not value:
        return {"ok": False, "error": "input is required"}
    stdin = json.dumps({"prompt": value, "input": {}, "context": {}})
    result = _run(pool, ["show", "--store", _replant_store()], merged, stdin=stdin, engine="replant")
    payload = _json_payload(result)
    if payload:
        result.update(payload)
    return result


def _artifact_tracking(merged: dict[str, Any]) -> dict[str, Any]:
    """Whether the inputs recorded at verification still match the disk."""
    target = _artifacts_file(merged)
    if not target.is_file():
        return {
            "recorded": False,
            "valid": False,
            "changed": [],
            "note": "no artifact sidecar: this request was recorded without fingerprints",
        }
    try:
        changed = _changed_artifacts(merged)
    except ValueError as exc:
        return {"recorded": True, "valid": False, "changed": [], "error": str(exc)}
    return {"recorded": True, "valid": True, "changed": changed}


def _recipe_prerequisites(registry: str, recipe: dict[str, Any]) -> list[dict[str, Any]]:
    """Fingerprint files each recipe step depends on, and whether they survive."""
    try:
        specs = json.loads(Path(registry).expanduser().read_text())
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(specs, dict):
        return []
    prerequisites: list[dict[str, Any]] = []
    for phase in ("preconditions", "steps", "checks"):
        for call in recipe.get(phase) or []:
            if not isinstance(call, dict):
                continue
            spec = specs.get(str(call.get("tool") or "")) or {}
            files = [str(item) for item in (spec.get("fingerprint_files") or [])]
            missing = [item for item in files if not Path(item).expanduser().is_file()]
            prerequisites.append(
                {
                    "phase": phase,
                    "tool": call.get("tool"),
                    "fingerprint_files": files,
                    "missing": missing,
                }
            )
    return prerequisites


def physis_recipe_lookup(args: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Read-only: is there an approved recipe for this request, and is it tracked?

    Answers the reuse question before the model reasons: does a verified recipe
    exist, what does it depend on, and are those dependencies still present and
    unchanged. It never executes anything - approval stays with the operator's
    ``/physis approve <id>`` and execution with ``/physis replay <prompt>``.
    """
    merged = _with_defaults(_merge(args, kwargs))
    rejected = _reject_model_supplied(merged)
    if rejected:
        return rejected
    value = str(merged.get("input") or "").strip()
    if not value:
        return {"ok": False, "error": "input is required"}
    registry = _replay_registry(merged)
    if not registry or not Path(registry).expanduser().is_file():
        return {
            "ok": True,
            "found": False,
            "replayable": False,
            "reason": "no approved tools registry",
            "hint": (
                "the operator configures replant_tools, or approves a learned "
                "workflow with /physis approve <id>"
            ),
        }
    approval_error = None
    if not str(merged.get("replant_tools") or "").strip():
        approval_error = _verify_learned_approval(Path(registry).expanduser())
    try:
        pool = _pool_from_args(merged)
    except EngineError as exc:
        return _engine_error(exc)
    if not pool.supports("show"):
        return _unsupported(pool, "show")
    result = _run(
        pool,
        ["show", "--store", _replant_store()],
        merged,
        stdin=json.dumps({"prompt": value, "input": {}, "context": {}}),
        engine="replant",
    )
    if not result.get("ok") and not (result.get("stdout") or "").strip():
        return {
            "ok": False,
            "found": False,
            "error": result.get("error") or "replant show failed",
        }
    payload = _json_payload(result)
    record = payload if isinstance(payload, dict) else None
    if not record:
        return {
            "ok": True,
            "found": False,
            "replayable": False,
            "reason": "no verified recipe matches this request",
        }
    recipe = record.get("recipe") or {}
    prerequisites = _recipe_prerequisites(registry, recipe)
    tracked = bool(prerequisites) and all(not item["missing"] for item in prerequisites)
    artifacts = _artifact_tracking(merged)
    artifacts_ok = bool(artifacts.get("valid")) and not artifacts.get("changed")
    replayable = bool(tracked and artifacts_ok and not approval_error)
    return {
        "ok": True,
        "found": True,
        "replayable": replayable,
        "read_only": True,
        "record": {
            "id": record.get("id"),
            "recipe_hash": record.get("recipe_hash"),
            "engine_version": record.get("engine_version"),
            "strategy": record.get("strategy"),
            "preconditions": len(recipe.get("preconditions") or []),
            "steps": len(recipe.get("steps") or []),
            "checks": len(recipe.get("checks") or []),
        },
        "prerequisites": prerequisites,
        "tracked": tracked,
        "artifacts": artifacts,
        "approval": approval_error or "valid",
        "replayable_reason": (
            "approved, dependencies tracked, inputs unchanged"
            if replayable
            else "not replayable: see tracked, artifacts and approval"
        ),
        "note": (
            "Lookup only. Execution is the operator's /physis replay <prompt>; "
            "this tool cannot approve or run a recipe."
        ),
    }


HANDLERS = {
    "physis_engine_status": physis_engine_status,
    "physis_trace": physis_trace,
    "physis_observe": physis_observe,
    "physis_snapshot": physis_snapshot,
    "physis_context": physis_context,
    "physis_query": physis_query,
    "physis_why": physis_why,
    "physis_diff": physis_diff,
    "physis_classify": physis_classify,
    "physis_chain": physis_chain,
    "physis_grid": physis_grid,
    "physis_ingest": physis_ingest,
    "physis_observed": physis_observed,
    "physis_selftest": physis_selftest,
    "physis_calibrate_floor": physis_calibrate_floor,
    "replant_run": replant_run,
    "replant_stats": replant_stats,
    "replant_demo": replant_demo,
    "replant_show": replant_show,
    "physis_recipe_lookup": physis_recipe_lookup,
    "physis_candidates": physis_candidates,
}


# --------------------------------------------------------------------------- #
# Hermes registration
# --------------------------------------------------------------------------- #

def register_tools(ctx: Any) -> list[str]:
    """Register every declared tool on ``PluginContext``.

    Hermes' signature is ``register_tool(name, toolset, schema, handler)``.
    The toolset groups the tools in the UI; settings are captured per call so a
    config edit applies without reloading the plugin.
    """
    try:
        from .schemas import ALL_SCHEMAS
    except ImportError:  # pragma: no cover
        from schemas import ALL_SCHEMAS

    registered: list[str] = []
    for schema in ALL_SCHEMAS:
        name = schema["name"]
        handler = HANDLERS[name]
        declared = set((schema.get("parameters") or {}).get("properties") or {})

        def wrapped(args=None, _handler=handler, _ctx=ctx, _name=name, _declared=declared, **kwargs):
            # Read the live plugin config on every call so a config edit applies
            # without reloading the plugin. The model only ever gets to pass
            # arguments the schema declares: executable settings (engine_bin,
            # replant_tools, verify_cmd, ...) come from operator config alone,
            # so naming them as tool arguments is rejected here.
            user = _merge(args, kwargs)
            undeclared = sorted(set(user) - _declared)
            if undeclared:
                return json.dumps(
                    {
                        "ok": False,
                        "error": (
                            f"undeclared argument(s) rejected: {', '.join(undeclared)}"
                        ),
                        "tool": _name,
                        "hint": "only the arguments declared in the tool schema are accepted",
                    }
                )
            config = plugin_config(_ctx)
            merged = dict(config)
            for key, value in user.items():
                if value not in (None, ""):
                    merged[key] = value
                else:
                    merged.setdefault(key, config.get(key, DEFAULTS.get(key)))
            merged = _with_defaults(merged)
            # A relative path is the session's, not the gateway process's: hooks
            # and tools run in the gateway, whose cwd is the install root.
            cwd = _plugin_cwd(_ctx)
            raw_path = str(merged.get("path") or "").strip()
            merged["path"] = str(_resolve_path(raw_path, cwd)) if raw_path else cwd
            result = _handler(merged)
            if isinstance(result, str):
                return result
            try:
                return json.dumps(result, default=str)
            except (TypeError, ValueError):
                return str(result)

        ctx.register_tool(
            name,
            TOOLSET,
            schema,
            wrapped,
            description=schema.get("description", ""),
        )
        registered.append(name)
    return registered


def _live_config(config: Any) -> dict[str, Any]:
    """Settings for a hook: re-read per call when given the PluginContext.

    A config snapshot taken at load time silently ignores a setting the
    operator changes afterwards; tools.py already re-reads per call.
    """
    if hasattr(config, "get_config"):
        return plugin_config(config)
    return dict(config or DEFAULTS)


def _verify_cwd(paths: list[str], base: str = "") -> str:
    """Directory to run the operator's verify command from.

    The first changed file's parent is wrong for anything but a one-file
    project: ``cargo test``/``npm test``/``pytest`` expect the project root.
    Use the repository root shared by the changed files; when a change spans
    several repositories, fall back to their deepest common ancestor.
    """
    roots = sorted({_repo_root(item, base) for item in paths if str(item).strip()})
    if not roots:
        return str(_resolve_path(base) if base else Path.cwd())
    if len(roots) == 1:
        return roots[0]
    try:
        return str(Path(os.path.commonpath([str(Path(root).resolve()) for root in roots])))
    except ValueError:  # pragma: no cover - different drives on Windows
        return roots[0]


def _pre_context_packet(live: dict[str, Any], session: str, task: str,
                        base: str = "") -> str | None:
    """A small, fresh evidence packet for the model, or None to stay silent.

    Fail-open by construction: a missing store, a stale graph, no engine, weak
    retrieval or any error returns None and the turn proceeds unchanged. This
    reads an existing index only; it never ingests a source.
    """
    live = {**DEFAULTS, **live}
    root = _session_root(session) or _repo_root(base)
    if not root or not Path(root).is_dir():
        return None
    store = Path(_index_dir({"path": root}))
    if not store.is_dir():
        return None
    store_time = _store_mtime(store)
    if store_time <= 0:
        return None
    # A graph the repository has outgrown would inject stale evidence as if it
    # were current; skipping is cheaper and honest.
    if store_time < _newest_source_mtime(root) - 1.0:
        return None
    budget = max(100, min(4000, _int_or(live.get("pre_context_budget"), 300)))
    max_results = max(1, min(12, _int_or(live.get("pre_context_max_results"), 5)))
    min_score = float(live.get("pre_context_min_score") or 0.0)
    timeout = max(1, min(_int_or(live.get("timeout"), 20), 15))
    try:
        pool = _pool_from_args({"engine_bin": live.get("engine_bin", ""), "timeout": timeout})
    except EngineError:
        return None
    if not pool.supports("node-search"):
        return None
    result = pool.run(
        ["node-search", task, "--budget", str(budget), "--max", str(max_results)],
        cwd=root,
        timeout=timeout,
        env=_index_env({"path": root}),
    )
    if not result.get("ok"):
        return None
    results = _parse_node_results(result.get("stdout") or "")
    if not results:
        return None
    best = results[0]["score"]
    if best < min_score:
        return None
    lines = [f"[Physis context] repository {root}; index fresh; best match {best:.2f}."]
    for item in results:
        snippet = " ".join(item["content"].split())
        if len(snippet) > 80:
            snippet = snippet[:77] + "..."
        lines.append(
            f"  {item['rank']}. {item['score']:.2f} ({item['tokens']} tok) "
            f"{item['path']}: {snippet}"
        )
    lines.append(
        "Uncertainty: scores are embedder cosine similarity, not correctness. "
        "Treat these as retrieval hints and verify against the files."
    )
    packet = "\n".join(lines)
    key = f"{root}|{store_time:.0f}|{best:.3f}"
    with _CONTEXT_LOCK:
        if _LAST_CONTEXT.get(session) == (key, packet):
            return None  # already injected this exact packet this session
        if len(_LAST_CONTEXT) >= _MAX_SESSIONS and session not in _LAST_CONTEXT:
            _LAST_CONTEXT.pop(next(iter(_LAST_CONTEXT)))
        _LAST_CONTEXT[session] = (key, packet)
    return packet


def make_post_tool_call(config: Any):
    """Observe real work: bounded re-index, and (opt-in) learn replayable steps."""
    def _hook(
        tool_name=None,
        args=None,
        tool_args=None,
        result=None,
        status="ok",
        session_id="",
        **kwargs,
    ):
        live = _live_config(config)
        cwd = _plugin_cwd(config)
        # Hermes dispatches ``args``; ``tool_args`` is kept as an alias so a
        # caller using the older spelling still works.
        call_args = args if isinstance(args, dict) else tool_args
        try:
            if (
                live.get("auto_learn")
                and isinstance(call_args, dict)
                and str(status or "ok") != "error"
            ):
                _learn_observe(str(session_id or "default"), str(tool_name or ""), call_args)
        except Exception:
            pass

        try:
            if not live.get("auto_observe"):
                return None
            if tool_name not in {"write_file", "patch", "edit_file", "apply_patch"}:
                return None
            if not isinstance(call_args, dict):
                return None
            target = call_args.get("path") or call_args.get("file_path")
            if not target:
                return None
            # A relative path is the session's, not the gateway process's.
            folder = str(_resolve_path(str(target), cwd).parent)
            timeout = min(int(live.get("timeout") or 20), 8)
            pool = _pool_from_args(
                {"engine_bin": live.get("engine_bin", ""), "timeout": timeout}
            )
            if not pool.supports("scan"):
                return None
            # `scan` is idempotent and registers searchable nodes; `watch`
            # only appends to the observation log, so it would not make the
            # edited file queryable. The store is the repository's: the edited
            # file's own directory is scanned, but into the same graph the
            # repository root uses.
            pool.run(
                ["scan", folder],
                cwd=folder,
                timeout=timeout,
                env=_index_env({"path": folder}),
            )
        except Exception:
            return None
        try:
            if isinstance(call_args, dict):
                target = call_args.get("path") or call_args.get("file_path")
                if target:
                    _remember_root(str(session_id or "default"), str(target), cwd)
        except Exception:
            pass
        return None

    return _hook


def make_pre_llm_call(config: Any):
    """Remember the request, and (opt-in) inject a fresh evidence packet."""

    def _hook(session_id="", user_message="", **kwargs):
        session = str(session_id or "default")
        try:
            live = _live_config(config)
            if live.get("auto_learn") and isinstance(user_message, str) and user_message.strip():
                _learn_state(session)["user"] = user_message.strip()[:MAX_LEARN_COMMAND]
            if not live.get("pre_context"):
                return None
            if not isinstance(user_message, str) or not user_message.strip():
                return None
            packet = _pre_context_packet(
                live, session, user_message.strip(), _plugin_cwd(config)
            )
            if not packet:
                return None
            # Hermes appends this to the user message (never the system prompt).
            return {"context": packet}
        except Exception:
            return None

    return _hook


def make_pre_verify(config: Any):
    """Run the operator's own verification command after code edits.

    Hermes calls ``pre_verify`` once per turn when the agent edited files and is
    about to finish. A failing command keeps the turn going with the tail of the
    real output, so the deterministic check - not another model - decides
    whether the work is done. A passing one is also the moment a session earns
    the right to become a reusable recipe candidate.

    The command runs from the changed files' repository root, not from the first
    file's directory, and a timeout is a failure to report - never a silent pass.
    """
    def _hook(changed_paths=None, attempt=0, coding=False, session_id="", **kwargs):
        try:
            # One nudge per turn: attempt > 0 means the operator/message loop
            # already got the failure and the turn is allowed to finish.
            if attempt:
                return None
            live = _live_config(config)
            command = str(live.get("verify_cmd") or "").strip()
            if not command:
                return None
            paths = [str(item) for item in (changed_paths or []) if str(item).strip()]
            if not paths:
                return None
            cwd = _plugin_cwd(config)
            verify_cwd = _verify_cwd(paths, cwd)
            timeout = _int_or(live.get("verify_timeout"), 0) or min(
                _int_or(live.get("timeout"), 20), 300
            )
            try:
                proc = subprocess.run(
                    command,
                    shell=True,
                    cwd=verify_cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    env=child_env(),
                )
            except subprocess.TimeoutExpired:
                return {
                    "action": "continue",
                    "message": (
                        f"Physis verify timed out after {timeout}s: {command}\n"
                        "A timeout is not a pass. Raise verify_timeout (and "
                        "plugins.hook_callback_timeout, which bounds this hook) "
                        "or make the check faster."
                    ),
                }
            except OSError as exc:
                return {
                    "action": "continue",
                    "message": f"Physis verify could not run: {exc}: {command}",
                }
            if proc.returncode != 0:
                tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-15:]
                return {
                    "action": "continue",
                    "message": (
                        f"Physis verify failed (exit {proc.returncode}): {command}\n"
                        + "\n".join(tail)
                    ),
                }
            if live.get("auto_learn"):
                state = _learn_state(str(session_id or "default"))
                try:
                    _write_candidate(state, command)
                except Exception:
                    pass  # learning is best-effort, never a turn failure
            try:
                for item in paths:
                    _remember_root(str(session_id or "default"), item, cwd)
            except Exception:
                pass
            return None
        except Exception:
            return None

    return _hook


_COMMAND_TOOLS: dict[str, str] = {
    "status": "physis_engine_status",
    "recipes": "replant_stats",
    "replay": "replant_run",
    "candidates": "physis_candidates",
}


def make_physis_command(config: Any):
    """``/physis [status|recipes|candidates|replay|approve]`` - no model call to repeat work.

    ``approve`` is deliberately not a registered model tool: it turns shell
    steps a session recorded into a replayable recipe, so it must stay an
    operator action.
    """

    def _handler(raw_args: str = "", **kwargs):
        live = _live_config(config)
        parts = (raw_args or "").split(maxsplit=1)
        verb = (parts[0] if parts else "status").lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if verb not in _COMMAND_TOOLS and verb != "approve":
            return f"Usage: /physis {'|'.join([*_COMMAND_TOOLS, 'approve'])} [prompt|id]"
        payload: dict[str, Any] = dict(live)
        payload["path"] = _plugin_cwd(config)
        if verb == "replay":
            if not rest:
                return "Usage: /physis replay <prompt>"
            # The registry comes from operator config or the plugin-generated
            # learned registry in the profile dir - never from a repo path.
            payload["input"] = rest
        if verb == "approve":
            if not rest:
                return "Usage: /physis approve <candidate-id>"
            result = _approve_candidate(live, rest)
        else:
            result = HANDLERS[_COMMAND_TOOLS[verb]](payload)
        if verb == "replay":
            result = {
                key: result.get(key)
                for key in ("ok", "operation", "status", "provider_calls", "reason", "blocked", "changed", "error", "hint")
                if key in result
            }
        if verb == "approve":
            result = {
                key: result.get(key)
                for key in ("ok", "operation", "status", "provider_calls", "reason", "candidate_id", "error", "hint")
                if key in result
            }
        return json.dumps(result, default=str)

    return _handler

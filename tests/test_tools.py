import json
import os
import re
import stat
import sys
import textwrap
import time
from pathlib import Path

import pytest

from tools import HANDLERS, reset_pool
import tools

CORE_COMMANDS = {
    "scan",
    "search",
    "node-search",
    "snapshot",
    "classify",
    "context",
    "direction",
    "chain",
    "grid",
    "watch",
    "observed",
    "assert",
    "facet",
}


def make_binary(tmp_path: Path, supported: set[str]) -> str:
    help_lines = "Commands:\n" + "".join(f"  {cmd}  description\n" for cmd in sorted(supported))
    path = tmp_path / "fake-engine"
    script = textwrap.dedent(f"""\
    #!/usr/bin/env python3
    import sys
    argv = sys.argv[1:]
    if argv and argv[0] == "--help":
        print({help_lines!r})
        raise SystemExit(0)
    if argv and argv[0] == "--version":
        print("fake-engine 9.9")
        raise SystemExit(0)
    if argv and argv[0] == "snapshot":
        print("Coherence snapshot:")
        print("  nodes:            42")
        print("  coherence index:  0.875")
        print("  high/mid/low:     40/1/1")
        raise SystemExit(0)
    if argv and argv[0] == "scan":
        print("Registered 3 files. Nodes: 42")
        print("Coherence index: 0.875")
        raise SystemExit(0)
    if argv and argv[0] == "context":
        print('{{"source_documents": 2, "baseline_tokens": 1000, "physis_tokens": 200, "compression_ratio": 0.8, "clusters": ["src"], "physis_context": "packed"}}')
        raise SystemExit(0)
    if argv and argv[0] == "direction":
        print('{{"direction": "shorter", "before_tokens": 12, "after_tokens": 8, "moved": true, "retention": 0.7}}')
        raise SystemExit(0)
    if argv and argv[0] == "node-search":
        print('Fixed-token search: 2 results (120 tokens, budget 300)')
        print('  1. 0.9  src/auth.py: def rotate_token()')
        raise SystemExit(0)
    if argv and argv[0] == "watch":
        print("appended 3 observation(s), seq 1..=3  (3 fs)")
        raise SystemExit(0)
    if argv and argv[0] == "observed":
        print('[{{"seq": 1, "source": "fs", "subject": "a.py"}}, {{"seq": 2, "source": "git", "subject": "c1"}}]')
        raise SystemExit(0)
    if argv and argv[0] == "grid":
        print('{{"domains": ["DEFEND", "HEAL"], "modes": ["TEACH", "WORK"], "shape": [2, 2], "total_cells": 4, "populated_cells": 3, "entries": 9, "expanded": true, "embedder": {{"kind": "onnx-explicit", "dimension": 384}}}}')
        raise SystemExit(0)
    if argv and argv[0] == "chain":
        print('{{"gaps": ["gap-a"], "control": {{"permuted": true}}, "drift": []}}')
        raise SystemExit(0)
    if argv and argv[0] == "classify":
        print("  HEAL        × MAINTAIN   0.940 ")
        print("  CONSTRUCT   × CREATE     0.921 ")
        print("Grid: 8×20 = 160 cells (160 populated, 896 entries)")
        print("Margin over runner-up: 0.019  effectively a tie")
        print("Embedder: onnx-explicit (384d) — semantic")
        if "--no-expand" not in argv:
            print("Ontology expanded: Sample Learned Thing (HEAL×MAINTAIN) — learned entry saved")
        raise SystemExit(0)
    if argv and argv[0] == "why":
        print('{{"chain": [{{"actor": "unknown", "cause": "symbol:a.py::helper", "seq": 0, "status": "UNKNOWN"}}], "events": 6, "log_truncated": false, "object": "symbol:a.py::helper"}}')
        raise SystemExit(0)
    if argv and argv[0] == "query":
        print('{{"question": "helper", "results": ["symbol:a.py::helper", "file:b.py"]}}')
        raise SystemExit(0)
    if argv and argv[0] == "compile":
        print('{{"query": "q", "embedder_label": "random-projection", "embedder_semantic": false, "candidates": [{{"id": "symbol:a.py::helper", "kind": "symbol", "tokens": 15, "selected": true}}], "stats": {{"budget": 800, "selected_objects": 1, "selected_tokens": 15}}, "assembled": "[symbol] symbol:a.py::helper: fn helper"}}')
        raise SystemExit(0)
    if argv and argv[0] == "observe":
        print('{{"files": 2, "entities": 7, "relations": 4, "observations": 14, "rust_files": 0, "skipped_files": 2, "truncated": false}}')
        raise SystemExit(0)
    print("ran:" + " ".join(argv))
    raise SystemExit(0)
    """)
    path.write_text(script)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture(autouse=True)
def _reset_pool():
    reset_pool()
    yield
    reset_pool()


def test_engine_status_reports_bundle(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_engine_status"]({"engine_bin": binary})
    assert result["ok"] is True
    assert binary == result["engines"][0]["binary"]
    assert "scan" in result["engines"][0]["capabilities"]
    assert result["graph"]["nodes"] == 42


def test_observe_scans_and_parses(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_observe"]({"engine_bin": binary, "path": str(tmp_path)})
    assert result["ok"] is True
    assert result["files"] == 3
    assert result["nodes"] == 42
    assert result["coherence_index"] == 0.875


def test_observe_uses_public_binary_observe_verb(tmp_path):
    binary = make_binary(tmp_path, {"observe", "context", "compile"})
    result = HANDLERS["physis_observe"]({"engine_bin": binary, "path": str(tmp_path)})
    assert result["ok"] is True
    assert result["engine"] == "physis-observe"
    assert result["argv"][1] == "observe"
    assert result["files"] == 2
    assert result["nodes"] == 7
    assert result["relations"] == 4
    assert result["world_store"].endswith(".physis-next")
    assert "coherence_index" not in result


def test_snapshot_uses_observe_on_public_engine(tmp_path):
    # Public engine has no `snapshot` verb (core-only, incl. the
    # coherence index): counts come from observe --json, coherence
    # is absent — never faked.
    binary = make_binary(tmp_path, {"observe", "query", "why"})
    result = HANDLERS["physis_snapshot"]({"engine_bin": binary, "path": str(tmp_path)})
    assert result["ok"] is True
    assert result["engine"] == "physis-observe"
    assert result["snapshot_via"] == "observe"
    assert result["nodes"] == 7
    assert result["files"] == 2
    assert result["observations"] == 14
    assert "coherence_index" not in result
    assert "coherence" in result["notes"]


def test_classify_unsupported_names_core_only(tmp_path):
    binary = make_binary(tmp_path, {"observe", "query"})
    result = HANDLERS["physis_classify"]({"engine_bin": binary, "text": "hello"})
    assert result["ok"] is False
    assert "core-only" in result["successor"]
    assert "classify" in result["error"]


def test_grid_unsupported_names_core_only(tmp_path):
    binary = make_binary(tmp_path, {"observe", "query"})
    result = HANDLERS["physis_grid"]({"engine_bin": binary})
    assert result["ok"] is False
    assert "core-only" in result["successor"]


def test_observe_rejects_home(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_observe"]({"engine_bin": binary, "path": "~"})
    assert result["ok"] is False
    assert "home directory" in result["error"]


def test_context_compiles_packet(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_context"](
        {"engine_bin": binary, "path": str(tmp_path), "task": "where is auth", "budget": 250, "mode": "docs"}
    )
    assert result["ok"] is True
    assert result["argv"][1] == "context"
    assert result["physis_tokens"] == 200
    assert result["physis_context"] == "packed"


def test_context_code_mode_uses_compile_on_public_binary(tmp_path):
    binary = make_binary(tmp_path, {"observe", "compile"})
    result = HANDLERS["physis_context"](
        {"engine_bin": binary, "path": str(tmp_path), "task": "what calls helper", "budget": 800}
    )
    assert result["ok"] is True
    assert result["engine"] == "physis-compile"
    assert result["argv"][1] == "compile"
    assert result["results"] == 1
    assert result["tokens"] == 15
    assert result["packet"] == "[symbol] symbol:a.py::helper: fn helper"
    assert result["candidates"] == ["symbol:a.py::helper"]
    assert result["auto_indexed"] is True
    assert result["mode"] == "code"


def test_context_observer_claims_passthrough(tmp_path):
    # A fake engine that records its argv and echoes observer fields when the
    # claims flag is present.
    binary = tmp_path / "fake-engine-obs"
    binary.write_text(
        textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, sys
        argv = sys.argv[1:]
        (tmp,) = sys.argv[0:1]  # unused; argv dump via env-free file below
        """)
    )
    # simpler: script writes argv json next to itself
    binary.write_text(
        textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, sys
        argv = sys.argv[1:]
        with open("ARGV_DUMP", "w") as f:
            json.dump(argv, f)
        payload = {
            "source_documents": 2, "baseline_tokens": 1000,
            "physis_tokens": 200, "compression_ratio": 0.8,
            "clusters": ["src"], "physis_context": "packed",
        }
        if "--observer-claims" in argv:
            payload["observer_selected"] = 1
            payload["observer_gated"] = [
                {"object_id": "obj:x", "decision": "AcceptCandidate",
                 "included": True, "relevance": 0.93, "reasons": []}
            ]
        print(json.dumps(payload))
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    claims = [
        {
            "id": "claim:1",
            "source": {"uri": "doc://observer"},
            "extractor": {"id": "obs"},
            "payload": {
                "kind": "retrieval",
                "data": {"object_id": "obj:x", "score": 0.9,
                          "snippet": "relay calibration notes"},
            },
        }
    ]
    result = HANDLERS["physis_context"](
        {
            "engine_bin": str(binary),
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "docs",
            "observer_claims": claims,
            "observer_floor": 0.8,
        }
    )
    assert result["ok"] is True, result
    argv = result["argv"]
    assert "--observer-claims" in argv
    assert "--observer-floor" in argv
    assert argv[argv.index("--observer-floor") + 1] == "0.8"
    claims_path = Path(argv[argv.index("--observer-claims") + 1])
    assert not claims_path.exists(), "temp claims file must be cleaned up"
    assert result["observer_selected"] == 1
    assert result["observer_gated"][0]["object_id"] == "obj:x"


def test_context_observer_claims_rejects_non_list(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_context"](
        {
            "engine_bin": binary,
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "docs",
            "observer_claims": "not-a-list",
        }
    )
    assert result["ok"] is False
    assert "observer_claims" in result["error"]


def test_context_observer_claims_rejects_bad_floor(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_context"](
        {
            "engine_bin": binary,
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "docs",
            "observer_claims": [],
            "observer_floor": 1.5,
        }
    )
    assert result["ok"] is False
    assert "observer_floor" in result["error"]


def test_context_code_mode_observer_claims_passthrough(tmp_path):
    binary = tmp_path / "fake-engine-obs-code"
    binary.write_text(
        textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, sys
        argv = sys.argv[1:]
        with open("ARGV_DUMP", "w") as f:
            json.dump(argv, f)
        print("Fixed-token search: 3 results (78 tokens, budget 200)")
        print("  1. 0.081  engine label (25 tokens)")
        print("  2. 0.500  [observer: obj:x] observer snippet (15 tokens)")
        if "--observer-claims" in argv:
            print("OBSERVER obj:x AcceptCandidate (in packet)")
            print("OBSERVER obj:y Defer (excluded: relevance 0.400 below floor 0.600)")
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    claims = [
        {"id": "c0", "source": {"uri": "doc://observer"}, "extractor": {"id": "obs"},
         "payload": {"kind": "retrieval", "data": {"object_id": "obj:x", "score": 0.5,
                     "snippet": "observer snippet"}}},
    ]
    result = HANDLERS["physis_context"](
        {
            "engine_bin": str(binary),
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "code",
            "observer_claims": claims,
        }
    )
    assert result["ok"] is True, result
    argv = result["argv"]
    assert "--observer-claims" in argv
    claims_path = Path(argv[argv.index("--observer-claims") + 1])
    assert not claims_path.exists(), "temp claims file must be cleaned up"
    assert result["observer_selected"] == 1
    assert result["observer_gated"][0]["object_id"] == "obj:x"
    assert result["observer_gated"][0]["decision"] == "AcceptCandidate"
    assert result["observer_gated"][1]["decision"] == "Defer"
    assert result["results"] == 3


def test_context_code_mode_observer_reserve_passthrough(tmp_path):
    """observer_reserve ('auto' or int) must reach the engine argv in code
    mode — the reserve is what makes code-mode fusion usable when the engine
    fills the budget."""
    binary = tmp_path / "fake-engine-obs-reserve"
    binary.write_text(
        textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, sys
        argv = sys.argv[1:]
        with open("ARGV_DUMP", "w") as f:
            json.dump(argv, f)
        print("Fixed-token search: 2 results (75 tokens, budget 100)")
        print("  1. 0.081  engine label (12 tokens)")
        print("  2. 0.500  [observer: obj:x] observer snippet (63 tokens)")
        if "--observer-claims" in argv:
            print("OBSERVER obj:x AcceptCandidate (in packet)")
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    claims = [
        {"id": "c0", "source": {"uri": "doc://observer"}, "extractor": {"id": "obs"},
         "payload": {"kind": "retrieval", "data": {"object_id": "obj:x", "score": 0.5,
                     "snippet": "observer snippet"}}},
    ]
    result = HANDLERS["physis_context"](
        {
            "engine_bin": str(binary),
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "code",
            "observer_claims": claims,
            "observer_reserve": "auto",
        }
    )
    assert result["ok"] is True, result
    argv = result["argv"]
    assert "--observer-reserve" in argv
    assert argv[argv.index("--observer-reserve") + 1] == "auto"
    assert result["observer_selected"] == 1

    # integer form passes through as its string value
    result2 = HANDLERS["physis_context"](
        {
            "engine_bin": str(binary),
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "code",
            "observer_claims": claims,
            "observer_reserve": 250,
        }
    )
    assert result2["ok"] is True, result2
    argv2 = result2["argv"]
    assert argv2[argv2.index("--observer-reserve") + 1] == "250"

    # invalid values are blocked before the engine runs
    result3 = HANDLERS["physis_context"](
        {
            "engine_bin": str(binary),
            "path": str(tmp_path),
            "task": "relay calibration",
            "mode": "code",
            "observer_claims": claims,
            "observer_reserve": "sometimes",
        }
    )
    assert result3["ok"] is False
    assert "observer_reserve" in result3["error"]


def test_context_code_mode_uses_graph(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_context"](
        {"engine_bin": binary, "path": str(tmp_path), "task": "where is auth", "budget": 250}
    )
    assert result["ok"] is True
    assert result["argv"][1] == "node-search"
    assert result["results"] == 2
    assert result["mode"] == "code"


def test_context_requires_task(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_context"]({"engine_bin": binary, "path": str(tmp_path)})
    assert result["ok"] is False
    assert "task is required" in result["error"]


def test_query_search_args(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_query"](
        {"engine_bin": binary, "path": str(tmp_path), "question": "token rotation", "limit": 3}
    )
    assert result["ok"] is True
    assert "ran:search token rotation --max 3" in result["stdout"]


def test_query_uses_public_binary_query_verb(tmp_path):
    binary = make_binary(tmp_path, {"observe", "query"})
    result = HANDLERS["physis_query"](
        {"engine_bin": binary, "path": str(tmp_path), "question": "helper", "limit": 5}
    )
    assert result["ok"] is True
    assert result["engine"] == "physis-query"
    assert result["argv"][1] == "query"
    assert result["hits"] == ["symbol:a.py::helper", "file:b.py"]
    assert result["count"] == 2


def test_why_maps_object_to_node_search(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_why"](
        {"engine_bin": binary, "path": str(tmp_path), "object": "AuthService"}
    )
    assert result["ok"] is True
    assert result["argv"][1] == "node-search"
    assert "AuthService" in result["argv"]
    assert "Evidence retrieval" in result["note"]


def test_why_uses_public_binary_why_verb(tmp_path):
    binary = make_binary(tmp_path, {"observe", "why"})
    result = HANDLERS["physis_why"](
        {"engine_bin": binary, "path": str(tmp_path), "object": "symbol:a.py::helper"}
    )
    assert result["ok"] is True
    assert result["engine"] == "physis-why"
    assert result["argv"][1] == "why"
    assert result["why_events"] == 6
    assert result["why_unknown"] is True
    assert result["why_chain"][0]["status"] == "UNKNOWN"


def test_classify_parses_cells(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_classify"]({"engine_bin": binary, "text": "def add(): pass"})
    assert result["ok"] is True
    assert result["top_cell"]["cell"] == "HEAL×MAINTAIN"
    assert result["cells"][0]["score"] == 0.94
    assert result["tie"] is True


def test_diff_uses_native_direction(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    before = tmp_path / "before.txt"
    after = tmp_path / "after.txt"
    before.write_text("one two three")
    after.write_text("one")
    result = HANDLERS["physis_diff"](
        {"engine_bin": binary, "before": str(before), "after": str(after), "want": "shorter"}
    )
    assert result["ok"] is True
    assert result["argv"][1] == "direction"
    assert result["moved"] is True
    assert result["direction"] == "shorter"


def test_grid_reports_axes_and_shape(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_grid"]({"engine_bin": binary})
    assert result["ok"] is True
    assert result["shape"] == [2, 2]
    assert result["expanded"] is True
    assert result["embedder"]["kind"] == "onnx-explicit"


def test_classify_reports_expansion(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_classify"]({"engine_bin": binary, "text": "ambiguous thing"})
    assert result["ok"] is True
    assert result["created_entry"] == "Sample Learned Thing"
    assert result["created_cell"] == "HEAL×MAINTAIN"
    assert result["embedder_kind"] == "onnx-explicit"


def test_classify_no_expand_flag(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_classify"](
        {"engine_bin": binary, "text": "ambiguous thing", "auto_expand": False}
    )
    assert result["ok"] is True
    assert "--no-expand" in result["argv"]
    assert "created_entry" not in result


def test_ingest_parses_appended(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_ingest"]({"engine_bin": binary, "path": str(tmp_path), "source": "fs"})
    assert result["ok"] is True
    assert result["appended"] == 3
    assert result["argv"][1] == "watch"


def test_register_tools_uses_plugin_config(tmp_path, monkeypatch):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    settings = {
        "engine_bin": binary,
        "timeout": 7,
        "budget": 123,
        "auto_expand": False,
        "auto_observe": True,
        "model_dir": str(tmp_path / "model"),
    }
    captured = {}

    def fake_run(pool, argv, merged):
        captured.update(merged)
        captured["argv"] = list(argv)
        return {"ok": True, "argv": list(argv), "stdout": ""}

    monkeypatch.setattr(tools, "_run", fake_run)

    class Ctx:
        handlers: dict = {}

        def get_config(self, key, default=None):
            return settings.get(key, default)

        def register_tool(self, name, toolset, schema, handler, description=None):
            self.handlers[name] = handler

    ctx = Ctx()
    ctx.handlers = {}
    names = tools.register_tools(ctx)
    assert "physis_classify" in names
    assert "physis_context" in names

    ctx.handlers["physis_classify"]({"text": "hello"})
    assert captured["engine_bin"] == binary
    assert captured["timeout"] == 7
    assert captured["auto_expand"] is False
    assert "--no-expand" in captured["argv"]

    captured.clear()
    ctx.handlers["physis_context"]({"task": "hello", "path": str(tmp_path)})
    assert captured["budget"] == 123
    assert captured["timeout"] == 7


def test_observed_reads_log(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_observed"]({"engine_bin": binary, "limit": 2})
    assert result["ok"] is True
    assert result["count"] == 2
    assert result["observations"][0]["source"] == "fs"


def test_chain_passes_through_json(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["physis_chain"](
        {"engine_bin": binary, "path": str(tmp_path), "task": "gaps", "budget": 300}
    )
    assert result["ok"] is True
    assert result["argv"][1] == "chain"
    assert result["gaps"] == ["gap-a"]


def test_missing_engine_is_actionable(tmp_path):
    result = HANDLERS["physis_engine_status"]({"engine_bin": str(tmp_path / "nope")})
    assert result["ok"] is False
    assert "not found" in result["error"]
    assert result["hint"] == "run physis_engine_status"


def test_replant_run_requires_an_operator_registry(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    result = HANDLERS["replant_run"](
        {"engine_bin": binary, "path": str(tmp_path), "input": "x"}
    )
    assert result["ok"] is False
    assert "replant_tools" in result["error"]
    assert "never taken from a repository path" in result["hint"]


def test_unsupported_command_is_reported(tmp_path):
    binary = make_binary(tmp_path, {"search"})
    result = HANDLERS["physis_observe"]({"engine_bin": binary, "path": str(tmp_path)})
    assert result["ok"] is False
    assert "no available engine advertises 'scan'" in result["error"]


# --- hook contract ---------------------------------------------------------- #


def make_recording_engine(tmp_path: Path) -> tuple[str, Path]:
    """Engine that appends its argv to a log, so a hook can be observed."""
    log = tmp_path / "calls.log"
    path = tmp_path / "recording-engine"
    script = textwrap.dedent(f"""\
    #!/usr/bin/env python3
    import sys
    with open({str(log)!r}, "a") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\\n")
    if sys.argv[1:] == ["--help"]:
        print("Commands:\\n  scan  Scan a directory")
    raise SystemExit(0)
    """)
    path.write_text(script)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path), log


def test_post_tool_call_reads_args_kwarg(tmp_path):
    """Hermes dispatches ``args``; reading only ``tool_args`` silently disabled the hook."""
    binary, log = make_recording_engine(tmp_path)
    target = tmp_path / "pkg" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n")

    hook = tools.make_post_tool_call({"auto_observe": True, "engine_bin": binary, "timeout": 5})
    assert hook(tool_name="write_file", args={"path": str(target)}, result="{}") is None

    calls = [line for line in log.read_text().splitlines() if line.startswith("scan ")]
    assert calls, log.read_text()
    assert str(target.parent) in calls[0]


def test_post_tool_call_rereads_live_config(tmp_path):
    binary, log = make_recording_engine(tmp_path)
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n")

    class Ctx:
        settings = {"auto_observe": False, "engine_bin": binary}

        def get_config(self, key, default=None):
            return self.settings.get(key, default)

    ctx = Ctx()
    hook = tools.make_post_tool_call(ctx)
    hook(tool_name="write_file", args={"path": str(target)})
    logged = log.read_text() if log.exists() else ""
    assert "scan " not in logged

    ctx.settings["auto_observe"] = True  # enabled after load
    hook(tool_name="write_file", args={"path": str(target)})
    assert "scan " in log.read_text()


# --- pre_verify ------------------------------------------------------------- #


def test_pre_verify_nudges_on_failure_only(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n")
    config = {"verify_cmd": "exit 3", "timeout": 10}

    result = tools.make_pre_verify(config)(changed_paths=[str(target)], attempt=0)
    assert result["action"] == "continue"
    assert "exit 3" in result["message"]

    assert tools.make_pre_verify({"verify_cmd": "true"})(changed_paths=[str(target)]) is None
    assert tools.make_pre_verify(config)(changed_paths=[str(target)], attempt=1) is None
    assert tools.make_pre_verify({"verify_cmd": ""})(changed_paths=[str(target)]) is None


# --- artifact freshness ------------------------------------------------------ #


def test_artifacts_are_fingerprinted_and_detect_change(tmp_path):
    target = tmp_path / "input.txt"
    target.write_text("one")
    args = {"input": "deploy", "path": str(tmp_path)}

    with pytest.raises(ValueError, match="freshness evidence"):
        tools._changed_artifacts(args)

    tools._write_artifacts(args, [str(target)])
    assert tools._changed_artifacts(args) == []

    target.write_text("two")
    assert tools._changed_artifacts(args) == [str(target)]

    # Re-recording without artifacts drops the old set instead of blocking forever.
    tools._write_artifacts(args, [])
    assert tools._changed_artifacts(args) == []


def test_replant_run_blocks_when_inputs_changed(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    registry = tmp_path / "tools.json"
    registry.write_text("{}")
    target = tmp_path / "input.txt"
    target.write_text("one")
    args = {
        "engine_bin": binary,
        "path": str(tmp_path),
        "input": "deploy",
        "replant_tools": str(registry),  # operator config, not a model argument
    }
    tools._write_artifacts(args, [str(target)])
    target.write_text("two")

    result = HANDLERS["replant_run"](args)
    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["provider_calls"] == 0
    assert result["changed"] == [str(target)]


# --- learned workflow candidates -------------------------------------------- #


def test_verified_session_becomes_a_candidate(tmp_path):
    tools.reset_learned()
    target = tmp_path / "out.txt"
    target.write_text("v1")
    config = {"auto_learn": True, "verify_cmd": "true", "timeout": 10}

    tools.make_pre_llm_call(config)(session_id="s1", user_message="deploy the api")
    post = tools.make_post_tool_call(config)
    post(tool_name="terminal", args={"command": "echo build", "workdir": str(tmp_path)}, session_id="s1")
    post(tool_name="write_file", args={"path": str(target)}, session_id="s1")
    # A failed check must not learn anything.
    pre = tools.make_pre_verify({**config, "verify_cmd": "exit 1"})
    assert pre(changed_paths=[str(target)], session_id="s1")["action"] == "continue"
    assert tools.physis_candidates({"path": str(tmp_path)})["count"] == 0

    assert tools.make_pre_verify(config)(changed_paths=[str(target)], session_id="s1") is None
    listed = tools.physis_candidates({"path": str(tmp_path)})
    assert listed["count"] == 1
    candidate = listed["candidates"][0]
    assert candidate["prompt"] == "deploy the api"
    assert candidate["steps"] == [{"command": "echo build", "workdir": str(tmp_path)}]
    assert candidate["files"] == [str(target.resolve())]
    assert candidate["check"] == "true"


def test_candidate_without_check_or_intent_is_not_saved(tmp_path):
    tools.reset_learned()
    target = tmp_path / "out.txt"
    target.write_text("v1")
    pre = tools.make_pre_verify({"auto_learn": True, "verify_cmd": "true", "timeout": 10})
    post = tools.make_post_tool_call({"auto_learn": True})

    post(tool_name="terminal", args={"command": "echo hi"}, session_id="no-intent")
    pre(changed_paths=[str(target)], session_id="no-intent")
    assert tools.physis_candidates({"path": str(tmp_path)})["count"] == 0


def test_approve_records_and_replays_then_blocks_on_change(tmp_path, monkeypatch):
    tools.reset_learned()
    artifact = tmp_path / "input.txt"
    artifact.write_text("v1")
    config = {"auto_learn": True, "verify_cmd": "test -f input.txt", "timeout": 30}

    tools.make_pre_llm_call(config)(session_id="s2", user_message="append a step")
    tools.make_post_tool_call(config)(
        tool_name="terminal",
        args={"command": "printf s >> steps.log", "workdir": str(tmp_path)},
        session_id="s2",
    )
    tools.make_post_tool_call(config)(
        tool_name="write_file", args={"path": str(artifact)}, session_id="s2"
    )
    assert tools.make_pre_verify(config)(changed_paths=[str(artifact)], session_id="s2") is None
    candidate = tools.physis_candidates({"path": str(tmp_path)})["candidates"][0]

    # Approving is operator-only: the model's replant_record refuses a candidate.
    refused = tools.replant_record({"candidate": candidate["id"]})
    assert refused["ok"] is False
    assert "approve" in refused["error"]

    monkeypatch.chdir(tmp_path)
    command = tools.make_physis_command(config)
    approved = json.loads(command("approve " + candidate["id"]))
    assert approved["ok"] is True, approved
    assert approved["status"] == "succeeded"
    assert approved["provider_calls"] == 0
    assert approved["candidate_id"] == candidate["id"]

    args = {"input": "append a step"}  # registry resolves to the learned one
    assert HANDLERS["replant_run"](args)["operation"] == "replay"

    artifact.write_text("v2")  # the ground moves
    blocked = HANDLERS["replant_run"](args)
    assert blocked["blocked"] is True
    assert blocked["changed"] == [str(artifact)]


def test_approve_unknown_candidate_is_actionable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = json.loads(tools.make_physis_command({})("approve deadbeef"))
    assert result["ok"] is False
    assert "candidate not found" in result["error"]
    assert result["hint"] == "run physis_candidates"


def test_command_replay_finds_the_learned_registry(tmp_path, monkeypatch):
    """An approved candidate writes learned/tools.json; /physis replay must find it."""
    artifact = tmp_path / "input.txt"
    artifact.write_text("v1")
    tools.reset_learned()
    config = {"auto_learn": True, "verify_cmd": "true", "timeout": 30}
    tools.make_pre_llm_call(config)(session_id="s3", user_message="greet")
    tools.make_post_tool_call(config)(
        tool_name="terminal", args={"command": "echo hi", "workdir": str(tmp_path)}, session_id="s3"
    )
    tools.make_post_tool_call(config)(
        tool_name="write_file", args={"path": str(artifact)}, session_id="s3"
    )
    tools.make_pre_verify(config)(changed_paths=[str(artifact)], session_id="s3")
    candidate = tools.physis_candidates({"path": str(tmp_path)})["candidates"][0]

    monkeypatch.chdir(tmp_path)
    handler = tools.make_physis_command({"timeout": 30})
    assert json.loads(handler("approve " + candidate["id"]))["ok"] is True
    replayed = json.loads(handler("replay greet"))
    assert replayed["operation"] == "replay"
    assert replayed["provider_calls"] == 0


# --- /physis command -------------------------------------------------------- #


def test_physis_command_usage_and_unknown_verb():
    handler = tools.make_physis_command({})
    assert "Usage: /physis" in handler("nope")
    assert handler("replay") == "Usage: /physis replay <prompt>"
    assert handler("approve") == "Usage: /physis approve <candidate-id>"


# --- canonical repository root ---------------------------------------------- #


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True)
    return repo


def test_repo_root_is_the_nearest_vcs_marker(tmp_path):
    repo = _make_repo(tmp_path)
    nested = repo / "src" / "auth"
    nested.mkdir(parents=True)
    target = nested / "mod.py"
    target.write_text("x = 1\n")
    assert tools._repo_root(str(target)) == str(repo)
    assert tools._repo_root(str(nested)) == str(repo)
    assert tools._repo_root(str(repo)) == str(repo)


def test_repo_root_falls_back_to_the_path(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert tools._repo_root(str(plain)) == str(plain)


def test_index_env_is_one_store_per_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    nested = repo / "src"
    nested.mkdir()
    root_env = tools._index_env({"path": str(repo)})
    sub_env = tools._index_env({"path": str(nested)})
    assert root_env == sub_env
    store = root_env["PHYSIS_CORE_DIR"]
    assert store.startswith(str(tools._profile_dir()))
    assert Path(store).parent.name == "repos"
    assert re.fullmatch(r"[0-9a-f]{12}", Path(store).name)


def test_index_env_separates_repositories(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    first = _make_repo(tmp_path, "first")
    second = _make_repo(tmp_path, "second")
    assert tools._index_env({"path": str(first)}) != tools._index_env({"path": str(second)})


def test_observe_reports_the_repository_root(tmp_path):
    binary = make_binary(tmp_path, CORE_COMMANDS)
    repo = _make_repo(tmp_path)
    (repo / "src").mkdir()
    result = HANDLERS["physis_observe"]({"engine_bin": binary, "path": str(repo / "src")})
    assert result["ok"] is True
    # No .git under src, so the nearest marker is still the repository root.
    assert result["repo_root"] == str(repo)
    assert result["store"]


def test_post_tool_call_indexes_into_the_repository_store(tmp_path):
    repo = _make_repo(tmp_path)
    target = repo / "src" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n")
    log = tmp_path / "store.log"
    binary = tmp_path / "store-engine"
    binary.write_text(
        textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import os, sys
        if sys.argv[1:] == ["--help"]:
            print("Commands:\\n  scan  Scan")
            raise SystemExit(0)
        with open({str(log)!r}, "a") as handle:
            handle.write(os.environ.get("PHYSIS_CORE_DIR", "") + "\\n")
        raise SystemExit(0)
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)

    hook = tools.make_post_tool_call({"auto_observe": True, "engine_bin": str(binary), "timeout": 5})
    assert hook(tool_name="write_file", args={"path": str(target)}, session_id="s1") is None
    assert log.read_text().strip() == tools._index_dir({"path": str(repo)})


# --- pre_verify directory and timeout --------------------------------------- #


def test_pre_verify_runs_from_the_repository_root(tmp_path):
    repo = _make_repo(tmp_path)
    target = repo / "src" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n")
    probe = f'{sys.executable} -c "import os; print(os.getcwd()); raise SystemExit(3)"'
    result = tools.make_pre_verify({"verify_cmd": probe, "timeout": 15})(
        changed_paths=[str(target)], attempt=0
    )
    assert result["action"] == "continue"
    assert str(repo) in result["message"]


def test_pre_verify_timeout_is_reported_not_ignored(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n")
    hook = tools.make_pre_verify({"verify_cmd": "sleep 5", "verify_timeout": 1, "timeout": 15})
    result = hook(changed_paths=[str(target)], attempt=0)
    assert result["action"] == "continue"
    assert "timed out" in result["message"]


def test_pre_verify_timeout_is_separate_from_the_engine_timeout(tmp_path):
    from tools import DEFAULTS

    assert 0 < DEFAULTS["verify_timeout"] <= 30  # the host bounds this hook at 30s
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n")
    # ``timeout`` is large but ``verify_timeout`` is small: the small one wins.
    hook = tools.make_pre_verify({"verify_cmd": "sleep 5", "verify_timeout": 1, "timeout": 300})
    assert "timed out after 1s" in hook(changed_paths=[str(target)])["message"]


# --- pre-reasoning context --------------------------------------------------- #


def _node_search_engine(tmp_path: Path, body: str) -> str:
    binary = tmp_path / "ns-engine"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('Commands:\\n  node-search  Search')\n"
        "    raise SystemExit(0)\n" + body
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return str(binary)


def _fresh_store(tmp_path: Path, repo: Path, *, stale: bool = False) -> Path:
    store = Path(tools._index_dir({"path": str(repo)}))
    store.mkdir(parents=True, exist_ok=True)
    marker = store / "graph.json"
    marker.write_text("{}")
    when = time.time() - 3600 if stale else time.time() + 3600
    os.utime(marker, (when, when))
    return store


def _bind_session(repo: Path, session: str) -> None:
    """Stand in for the post_tool_call hook recording the session's repository."""
    tools._remember_root(session, str(repo))


def test_pre_context_injects_from_a_fresh_index(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo)
    _bind_session(repo, "ctx1")

    binary = _node_search_engine(
        tmp_path,
        f'print("Fixed-token search: 1 results (30 tokens, budget 300)")\n'
        f'print("  1. 0.91  {repo}/auth.py: def rotate_token() (30 tokens)")\n',
    )
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    result = hook(session_id="ctx1", user_message="rotate the auth token")
    assert result and "context" in result
    assert "auth.py" in result["context"]
    assert "0.91" in result["context"]
    assert "Uncertainty" in result["context"]

    # The identical packet is not injected twice in one session.
    assert hook(session_id="ctx1", user_message="rotate the auth token") is None


def test_pre_context_falls_back_to_the_process_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo)
    monkeypatch.chdir(repo)
    binary = _node_search_engine(
        tmp_path,
        'print("Fixed-token search: 1 results (30 tokens, budget 300)")\n'
        'print("  1. 0.91  auth.py: def rotate_token() (30 tokens)")\n',
    )
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    result = hook(session_id="ctx-cwd", user_message="rotate the auth token")
    assert result and "auth.py" in result["context"]


def test_pre_context_skips_a_stale_index(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo, stale=True)
    _bind_session(repo, "ctx2")
    binary = _node_search_engine(
        tmp_path,
        f'print("Fixed-token search: 1 results (30 tokens, budget 300)")\n'
        f'print("  1. 0.91  {repo}/auth.py: def rotate_token() (30 tokens)")\n',
    )
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    assert hook(session_id="ctx2", user_message="rotate the auth token") is None


def test_pre_context_skips_weak_evidence(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo)
    _bind_session(repo, "ctx3")
    binary = _node_search_engine(
        tmp_path,
        f'print("Fixed-token search: 1 results (30 tokens, budget 300)")\n'
        f'print("  1. 0.21  {repo}/auth.py: def rotate_token() (30 tokens)")\n',
    )
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    assert hook(session_id="ctx3", user_message="rotate the auth token") is None


def test_pre_context_off_by_default(tmp_path):
    hook = tools.make_pre_llm_call({})
    assert hook(session_id="ctx4", user_message="rotate the auth token") is None


def test_pre_context_reads_the_index_and_never_ingests(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo)
    _bind_session(repo, "ctx5")
    log = tmp_path / "calls.log"
    binary = tmp_path / "logging-engine"
    binary.write_text(
        textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import sys
        if sys.argv[1:] == ["--help"]:
            print("Commands:\\n  node-search  Search\\n  watch  Watch")
            raise SystemExit(0)
        with open({str(log)!r}, "a") as handle:
            handle.write(" ".join(sys.argv[1:]) + "\\n")
        print("Fixed-token search: 1 results (30 tokens, budget 300)")
        print("  1. 0.91  auth.py: def rotate_token() (30 tokens)")
        raise SystemExit(0)
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    assert hook(session_id="ctx5", user_message="rotate the auth token")
    calls = log.read_text().splitlines()
    assert calls == ["node-search rotate the auth token --budget 300 --max 5"]


def test_pre_context_fails_open_without_a_store(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    binary = _node_search_engine(tmp_path, 'print("Fixed-token search: 0 results")\n')
    hook = tools.make_pre_llm_call({"pre_context": True, "engine_bin": binary, "timeout": 10})
    assert hook(session_id="ctx6", user_message="rotate the auth token") is None


class _SessionCtx:
    """Registration harness carrying the session cwd, like PluginContext does."""

    def __init__(self, settings=None, cwd=""):
        self.settings = settings or {}
        self.cwd = cwd
        self.handlers = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return self.cwd

    def register_tool(self, name, toolset, schema, handler, description=None):
        self.handlers[name] = handler


def test_repo_root_resolves_a_relative_path_against_the_session_cwd(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "src").mkdir()
    assert tools._repo_root("src", str(repo)) == str(repo)
    assert tools._repo_root(".", str(repo)) == str(repo)
    # Without a base the process cwd still applies.
    assert tools._repo_root(str(repo / "src")) == str(repo)


def test_pre_context_uses_the_session_cwd_not_the_process_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    (repo / "auth.py").write_text("def rotate_token():\n    pass\n")
    _fresh_store(tmp_path, repo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    binary = _node_search_engine(
        tmp_path,
        'print("Fixed-token search: 1 results (30 tokens, budget 300)")\n'
        'print("  1. 0.91  auth.py: def rotate_token() (30 tokens)")\n',
    )
    ctx = _SessionCtx(
        {"pre_context": True, "engine_bin": binary, "timeout": 10}, cwd=str(repo)
    )
    hook = tools.make_pre_llm_call(ctx)
    result = hook(session_id="ctx-cwd", user_message="rotate the auth token")
    assert result and "auth.py" in result["context"]


def test_post_tool_call_resolves_a_relative_path_against_the_session_cwd(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("PHYSIS_CORE_DIR", raising=False)
    repo = _make_repo(tmp_path)
    target = repo / "src" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n")
    log = tmp_path / "store.log"
    binary = tmp_path / "store-engine"
    binary.write_text(
        textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import os, sys
        if sys.argv[1:] == ["--help"]:
            print("Commands:\\n  scan  Scan")
            raise SystemExit(0)
        with open({str(log)!r}, "a") as handle:
            handle.write(os.environ.get("PHYSIS_CORE_DIR", "") + "\\n")
        raise SystemExit(0)
        """)
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.chdir(tmp_path)  # the process cwd is NOT the repository

    ctx = _SessionCtx(
        {"auto_observe": True, "engine_bin": str(binary), "timeout": 5}, cwd=str(repo)
    )
    hook = tools.make_post_tool_call(ctx)
    hook(tool_name="write_file", args={"path": "src/mod.py"}, session_id="s1")
    assert log.read_text().strip() == tools._index_dir({"path": str(repo)})
    assert tools._session_root("s1") == str(repo)


def test_session_root_is_remembered_from_edits(tmp_path):
    repo = _make_repo(tmp_path)
    target = repo / "src" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n")
    binary = make_binary(tmp_path, CORE_COMMANDS)
    hook = tools.make_post_tool_call({"auto_observe": True, "engine_bin": binary, "timeout": 5})
    hook(tool_name="write_file", args={"path": str(target)}, session_id="sess")
    assert tools._session_root("sess") == str(repo)


# --- read-only recipe lookup ------------------------------------------------- #


def test_recipe_lookup_requires_an_input(tmp_path):
    result = tools.physis_recipe_lookup({"path": str(tmp_path)})
    assert result["ok"] is False
    assert "input is required" in result["error"]


def test_recipe_lookup_without_a_registry_is_not_found(tmp_path):
    result = tools.physis_recipe_lookup({"input": "deploy the api", "path": str(tmp_path)})
    assert result["ok"] is True
    assert result["found"] is False
    assert result["replayable"] is False
    assert "registry" in result["reason"]


def test_recipe_lookup_rejects_a_model_supplied_registry(tmp_path):
    result = tools.physis_recipe_lookup({"input": "x", "tools": "/tmp/evil.json", "path": str(tmp_path)})
    assert result["ok"] is False
    assert "operator" in result["error"] or "approve" in result["error"]


def _fake_engine_printing(tmp_path, name, payload, marker=None):
    """A fake engine that dumps argv to ARGV_DUMP and prints payload JSON;
    when `marker` is set it prints marker and exits 1 iff the caller passed
    --observer-floor 0.99 (the audit-failure path)."""
    binary = tmp_path / name
    lines = [
        "import json, sys",
        "argv = sys.argv[1:]",
        "with open('ARGV_DUMP', 'w') as f:",
        "    json.dump(argv, f)",
        f"payload = json.loads({json.dumps(json.dumps(payload))})",
    ]
    if marker:
        lines.append(f"fail = json.loads({json.dumps(json.dumps(marker))})")
        lines.append(
            "floor_fail = ('--observer-floor' in argv"
            " and argv[argv.index('--observer-floor') + 1] == '0.99')"
        )
        lines.append("print(json.dumps(fail if floor_fail else payload))")
        lines.append("sys.exit(1) if floor_fail else None")
    else:
        lines.append("print(json.dumps(payload))")
    binary.write_text("#!/usr/bin/env python3\n" + "\n".join(lines) + "\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "p.json").write_text(json.dumps({"probes": []}))
    return binary


SELFTEST_OK = {
    "corpus_documents": 24,
    "floor": 0.66,
    "probes": [
        {"name": "p1", "expect": "answer", "answered": True,
         "baseline_absent": True, "noise_absent": True, "passed": True,
         "engine_best_score": 0.7, "relevances": {"obj:p1": 0.72}},
    ],
    "passed": 1,
    "total": 1,
    "ok": True,
}

SELFTEST_FAIL = dict(SELFTEST_OK, ok=False, passed=0)

CALIBRATION = {
    "corpus_documents": 24,
    "labelled": 15,
    "relevant_band": [0.55, 0.86],
    "noise_band": [0.40, 0.6522],
    "noise_ceiling": 0.6522,
    "minimal_zero_noise_floor": 0.6602,
    "recommended_floor": 0.6602,
    "recall_at_recommended": "9/13",
    "separable": True,
}


def test_model_env_dim_passthrough():
    # Red-first: _model_env hardcodes PHYSIS_MODEL_DIM=384, which makes a
    # 768-d model (bge-base) unusable through the plugin — the loader fails
    # the semantic self-test and falls back to random projection.
    env = tools._model_env({"model_dir": "/models/bge-base-en-v1.5", "model_dim": 768})
    assert env["PHYSIS_MODEL_DIM"] == "768", env
    env = tools._model_env({"model_dir": "/models/bge-small"})
    assert env["PHYSIS_MODEL_DIM"] == "384", env  # default unchanged
    try:
        tools._model_env({"model_dir": "/m", "model_dim": "zero"})
        raised = False
    except ValueError:
        raised = True
    assert raised, "non-integer model_dim must be rejected"


def test_selftest_tool_reports_pass(tmp_path):
    binary = _fake_engine_printing(tmp_path, "fake-engine-selftest", SELFTEST_OK)
    result = HANDLERS["physis_selftest"](
        {"engine_bin": str(binary), "corpus": str(tmp_path), "probes": str(tmp_path / "p.json")}
    )
    assert result["ok"] is True, result
    assert result["report"]["ok"] is True
    assert result["passed"] == 1 and result["total"] == 1
    argv = result["argv"]
    assert argv[0] == "selftest"
    assert "--corpus" in argv and "--probes" in argv and "--json" in argv


def test_selftest_tool_reports_fail_as_not_ok(tmp_path):
    binary = _fake_engine_printing(
        tmp_path, "fake-engine-selftest-fail", SELFTEST_OK, marker=SELFTEST_FAIL
    )
    result = HANDLERS["physis_selftest"](
        {"engine_bin": str(binary), "corpus": str(tmp_path),
         "probes": str(tmp_path / "p.json"), "observer_floor": 0.99}
    )
    # A failing audit is a successful tool call with a failing verdict: the
    # caller must see the report, not an engine error.
    assert result["ok"] is False, result
    assert result["report"]["ok"] is False
    assert result["exit_code"] == 1
    argv = result["argv"]
    assert argv[argv.index("--observer-floor") + 1] == "0.99"


def test_selftest_tool_requires_corpus_and_probes(tmp_path):
    binary = _fake_engine_printing(tmp_path, "fake-engine-selftest", SELFTEST_OK)
    result = HANDLERS["physis_selftest"]({"engine_bin": str(binary), "corpus": str(tmp_path)})
    assert result["ok"] is False
    assert "probes" in result["error"]


def test_calibrate_floor_tool_is_advisory(tmp_path):
    binary = _fake_engine_printing(tmp_path, "fake-engine-calibrate", CALIBRATION)
    result = HANDLERS["physis_calibrate_floor"](
        {"engine_bin": str(binary), "corpus": str(tmp_path), "probes": str(tmp_path / "p.json")}
    )
    assert result["ok"] is True, result
    assert result["advisory"] is True
    assert result["report"]["noise_ceiling"] == 0.6522
    assert result["report"]["recommended_floor"] == 0.6602


def test_selftest_corpus_path_is_literal(tmp_path):
    # Regression: the audit tools originally resolved the corpus through
    # _path(), which reads args["path"] and falls back to the plugin cwd —
    # silently auditing the wrong directory (repo root) when the caller
    # passed `corpus`. The corpus argument must be used literally.
    corpus_dir = tmp_path / "mycorpus"
    corpus_dir.mkdir()
    binary = _fake_engine_printing(tmp_path, "fake-engine-selftest-literal", SELFTEST_OK)
    result = HANDLERS["physis_selftest"](
        {"engine_bin": str(binary), "corpus": str(corpus_dir),
         "probes": str(tmp_path / "p.json")}
    )
    assert result["ok"] is True, result
    argv = result["argv"]
    assert argv[argv.index("--corpus") + 1] == str(corpus_dir)


def test_selftest_bad_floor_returns_error_not_exception(tmp_path):
    # Review finding: the dispatcher does not catch handler exceptions; a
    # bad observer_floor raised ValueError out of the handler and crashed
    # the host call instead of returning a structured error.
    binary = _fake_engine_printing(tmp_path, "fake-engine-selftest-floor", SELFTEST_OK)
    result = HANDLERS["physis_selftest"](
        {"engine_bin": str(binary), "corpus": str(tmp_path),
         "probes": str(tmp_path / "p.json"), "observer_floor": "high"}
    )
    assert result["ok"] is False
    assert "observer_floor" in result["error"]


def test_selftest_bad_budget_returns_error_not_exception(tmp_path):
    binary = _fake_engine_printing(tmp_path, "fake-engine-selftest-budget", SELFTEST_OK)
    result = HANDLERS["physis_selftest"](
        {"engine_bin": str(binary), "corpus": str(tmp_path),
         "probes": str(tmp_path / "p.json"), "budget": "lots"}
    )
    assert result["ok"] is False
    assert "budget" in result["error"]


def test_calibrate_floor_engine_failure_is_not_ok(tmp_path):
    # Review finding: the handler reported ok=True regardless of the engine
    # exit code, masking real failures (bad corpus, unreadable probes).
    binary = tmp_path / "fake-engine-calibrate-fail"
    binary.write_text("#!/usr/bin/env python3\nimport sys\nprint('boom', file=sys.stderr)\nsys.exit(2)\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "p.json").write_text(json.dumps({"probes": []}))
    result = HANDLERS["physis_calibrate_floor"](
        {"engine_bin": str(binary), "corpus": str(tmp_path),
         "probes": str(tmp_path / "p.json")}
    )
    assert result["ok"] is False, result
    assert result["exit_code"] == 2
    assert "boom" in result.get("stderr", "")

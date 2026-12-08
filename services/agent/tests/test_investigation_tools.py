"""
Tests for investigation_tools.py — the LLM's read-only toolbox.

Docker, Prometheus and Postgres are mocked at their client layers.
"""

import ast
import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import httpx
import pytest

import enrichment
import investigation_tools as tools

TOOLS_SRC = Path(tools.__file__).read_text()
# Source with the module docstring removed (it legitimately *mentions* remediation).
_doc = ast.get_docstring(ast.parse(TOOLS_SRC), clean=False) or ""
TOOLS_CODE = TOOLS_SRC.replace(_doc, "", 1)
SERVICE = "test-container"  # TARGET_CONTAINER from conftest


@pytest.fixture(autouse=True)
def _allowlist(monkeypatch):
    monkeypatch.setenv("TARGET_CONTAINER", SERVICE)
    monkeypatch.setenv("MONITORED_JOB", "target-service")
    monkeypatch.delenv("MONITORED_SERVICES", raising=False)


def _docker_with_logs(text: str) -> MagicMock:
    container = MagicMock()
    container.logs.return_value = text.encode()
    client = MagicMock()
    client.containers.get.return_value = container
    return client


def _prom_client_factory(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)
    return factory


# ─────────────────────────────────────────────────────────────────────────────
# Read-only guarantee (static)
# ─────────────────────────────────────────────────────────────────────────────

FORBIDDEN_CALLS = {
    "restart", "stop", "run", "remove", "kill", "start", "pause", "unpause",
    "exec_run", "update", "create", "put_archive", "commit", "rename", "prune",
    "scale", "execute_action",
}


def test_tools_module_never_imports_remediation():
    tree = ast.parse(TOOLS_SRC)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for n in names:
            assert "remediation" not in n, f"investigation_tools imports {n}"
            assert n not in ("policy", "verification"), f"investigation_tools imports {n}"


def test_tools_module_calls_no_docker_write_methods():
    tree = ast.parse(TOOLS_SRC)
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in FORBIDDEN_CALLS:
                offenders.append(f"line {node.lineno}: .{node.func.attr}(")
    assert not offenders, f"write-like calls in investigation_tools: {offenders}"


def test_tools_module_grep_for_write_calls():
    """Belt and braces: a plain text grep, in case of getattr-style tricks."""
    for word in ("remediation", ".restart(", ".stop(", ".remove(", ".kill(", "exec_run"):
        hits = [ln for ln in TOOLS_CODE.splitlines()
                if word in ln and not ln.lstrip().startswith("#")]
        assert not hits, f"{word!r} found in investigation_tools: {hits}"


# ─────────────────────────────────────────────────────────────────────────────
# Allowlist
# ─────────────────────────────────────────────────────────────────────────────

def test_allowlist_defaults_to_target_container():
    assert tools.monitored_services() == {SERVICE: "target-service"}


def test_allowlist_extends_from_env(monkeypatch):
    monkeypatch.setenv("MONITORED_SERVICES", "payments, orders=orders-job")
    svcs = tools.monitored_services()
    assert svcs["payments"] == "payments"
    assert svcs["orders"] == "orders-job"
    assert SERVICE in svcs


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [
    ("search_logs", {"service": "postgres", "window_minutes": 5}),
    ("query_metric", {"template": "error_rate", "service": "agent", "window_minutes": 5}),
    ("recent_changes", {"service": "../../etc", "window_minutes": 5}),
])
async def test_non_allowlisted_service_is_refused(call):
    client = _docker_with_logs("x")
    with patch.object(enrichment, "_docker_client", client):
        result = await tools.run_tool(*call)
    assert "error" in result and "not monitored" in result["error"]
    client.containers.get.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_template_refused_and_no_raw_promql():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": {"result": []}})
    with patch.object(tools.httpx, "AsyncClient", _prom_client_factory(handler)):
        r = await tools.run_tool("query_metric", {
            "template": 'up{job="x"} or vector(1)', "service": SERVICE, "window_minutes": 5})
    assert "unknown template" in r["error"]
    assert not seen


@pytest.mark.asyncio
async def test_window_bounds_enforced():
    r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 100000})
    assert "window_minutes" in r["error"]


@pytest.mark.asyncio
async def test_unknown_tool_and_bad_kwargs_return_errors():
    r1 = await tools.run_tool("restart_service", {"service": SERVICE})
    assert "unknown tool" in r1["error"]
    r2 = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5, "rm": True})
    assert "bad arguments" in r2["error"]


# ─────────────────────────────────────────────────────────────────────────────
# search_logs
# ─────────────────────────────────────────────────────────────────────────────

LOGS = "\n".join([
    "2026-12-04T10:00:00Z INFO boot",
    "2026-12-04T10:00:01Z ERROR db timeout",
    "2026-12-04T10:00:02Z INFO ok",
    "2026-12-04T10:00:03Z ERROR panic: nil map",
])


@pytest.mark.asyncio
async def test_search_logs_newest_first_with_filter():
    client = _docker_with_logs(LOGS)
    with patch.object(enrichment, "_docker_client", client):
        r = await tools.run_tool("search_logs",
                                 {"service": SERVICE, "window_minutes": 10, "pattern": "error"})
    assert r["lines"] == ["2026-12-04T10:00:03Z ERROR panic: nil map",
                          "2026-12-04T10:00:01Z ERROR db timeout"]
    assert r["lines_scanned"] == 4 and r["lines_matched"] == 2
    kwargs = client.containers.get.return_value.logs.call_args.kwargs
    assert "since" in kwargs  # windowed read


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", ["(a+)+$", "(a|aa)+$", "(.*a){20}"])
async def test_search_logs_pattern_is_literal_so_no_redos(pattern):
    """Classic catastrophic-backtracking regexes are treated as literal text: fast, no match."""
    evil_line = "2026-12-04T10:00:00Z ERROR " + "a" * 400 + "!"
    with patch.object(enrichment, "_docker_client", _docker_with_logs(evil_line)):
        t0 = time.monotonic()
        r = await tools.run_tool("search_logs",
                                 {"service": SERVICE, "window_minutes": 5, "pattern": pattern})
    assert time.monotonic() - t0 < 0.5
    assert r["lines_matched"] == 0


@pytest.mark.asyncio
async def test_search_logs_alternative_terms():
    with patch.object(enrichment, "_docker_client", _docker_with_logs(LOGS)):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5,
                                                 "pattern": "PANIC | boot"})
    assert [ln.split(" ", 1)[1] for ln in r["lines"]] == ["ERROR panic: nil map", "INFO boot"]


@pytest.mark.asyncio
async def test_search_logs_docker_down_is_structured_error():
    with patch.object(enrichment, "_docker_client", None):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5})
    assert "Docker socket unavailable" in r["error"]


@pytest.mark.asyncio
async def test_search_logs_container_missing_is_structured_error():
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("no such container")
    with patch.object(enrichment, "_docker_client", client):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5})
    assert "NotFound" in r["error"]


# ─────────────────────────────────────────────────────────────────────────────
# Redaction
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,secret", [
    ("connecting to postgres://aether:hunter2@db:5432/x", "hunter2"),
    ("Authorization: Bearer abcdefghijklmnop123", "abcdefghijklmnop123"),
    ("login failed password=S3cr3t! user=bob", "S3cr3t!"),
    ('config {"api_key": "zzz-very-secret"}', "zzz-very-secret"),
    ("ANTHROPIC_API_KEY=sk-ant-api03-AAAAAAAAAAAAAAAAAAAA", "sk-ant-api03-AAAAAAAAAAAAAAAAAAAA"),
    ("token ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
    ("aws AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
    ("jwt eyJhbGciOi.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4", "SflKxwRJSMeKKF2QT4"),
])
def test_redact_masks_secrets(raw, secret):
    out = tools.redact(raw)
    assert secret not in out
    assert "REDACTED" in out


def test_redact_leaves_ordinary_lines_alone():
    line = "2026-12-04T10:00:01Z ERROR db timeout after 5s (pool=10, user=bob)"
    assert tools.redact(line) == line


@pytest.mark.asyncio
async def test_secrets_never_reach_tool_output():
    logs = "2026-12-04T10:00:00Z ERROR DATABASE_URL=postgres://u:pa55word@db/x failed"
    with patch.object(enrichment, "_docker_client", _docker_with_logs(logs)):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5})
    assert "pa55word" not in json.dumps(r)


# ─────────────────────────────────────────────────────────────────────────────
# Size cap
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_output_capped_with_truncated_flag():
    big = "\n".join(f"2026-12-04T10:00:{i % 60:02d}Z INFO line {i} " + "x" * 200 for i in range(400))
    with patch.object(enrichment, "_docker_client", _docker_with_logs(big)):
        r = await tools.run_tool("search_logs",
                                 {"service": SERVICE, "window_minutes": 5, "max_lines": 400},
                                 max_output_bytes=8192)
    assert r["truncated"] is True
    assert len(json.dumps(r).encode()) <= 8192
    assert "line 399" in r["lines"][0]  # newest lines survive the cut


@pytest.mark.asyncio
async def test_small_output_not_flagged():
    with patch.object(enrichment, "_docker_client", _docker_with_logs(LOGS)):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5})
    assert "truncated" not in r


# ─────────────────────────────────────────────────────────────────────────────
# Timeout
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_timeout_returns_structured_error():
    async def slow(**kwargs):
        await asyncio.sleep(5)
        return {}
    with patch.dict(tools.TOOLS, {"search_logs": slow}):
        t0 = time.monotonic()
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5},
                                 timeout_s=0.05)
    assert "timed out" in r["error"]
    assert time.monotonic() - t0 < 1


@pytest.mark.asyncio
async def test_internal_error_is_contained_and_logged(caplog):
    async def buggy(**kwargs):
        raise AttributeError("oops")
    with patch.dict(tools.TOOLS, {"search_logs": buggy}):
        r = await tools.run_tool("search_logs", {"service": SERVICE, "window_minutes": 5})
    assert r == {"error": "internal tool error: AttributeError"}
    assert any(rec.levelname == "ERROR" for rec in caplog.records)


@pytest.mark.asyncio
async def test_tool_calls_are_counted():
    before = tools.agent_metrics.tool_calls_total.labels(
        tool="search_logs", outcome="invalid_input")._value.get()
    await tools.run_tool("search_logs", {"service": "nope", "window_minutes": 5})
    after = tools.agent_metrics.tool_calls_total.labels(
        tool="search_logs", outcome="invalid_input")._value.get()
    assert after == before + 1


# ─────────────────────────────────────────────────────────────────────────────
# query_metric
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_query_metric_summarises_range_and_uses_allowlisted_job():
    captured = {}

    def handler(req):
        captured["query"] = req.url.params["query"]
        captured["path"] = req.url.path
        now = time.time()
        values = [[now - 600 + i * 60, str(i * 0.01)] for i in range(11)]
        return httpx.Response(200, json={"data": {"result": [{"values": values}]}})
    with patch.object(tools.httpx, "AsyncClient", _prom_client_factory(handler)):
        r = await tools.run_tool("query_metric",
                                 {"template": "error_rate", "service": SERVICE, "window_minutes": 10})
    assert captured["path"].endswith("/api/v1/query_range")
    assert 'job="target-service"' in captured["query"]
    assert r["first"] == 0.0 and r["last"] == pytest.approx(0.10)
    assert r["max"] == pytest.approx(0.10) and len(r["points"]) == 11


@pytest.mark.asyncio
async def test_query_metric_prometheus_down():
    def handler(req):
        raise httpx.ConnectError("refused")
    with patch.object(tools.httpx, "AsyncClient", _prom_client_factory(handler)):
        r = await tools.run_tool("query_metric",
                                 {"template": "goroutines", "service": SERVICE, "window_minutes": 5})
    assert "ConnectError" in r["error"]


@pytest.mark.asyncio
async def test_query_metric_no_data():
    def handler(req):
        return httpx.Response(200, json={"data": {"result": []}})
    with patch.object(tools.httpx, "AsyncClient", _prom_client_factory(handler)):
        r = await tools.run_tool("query_metric",
                                 {"template": "restarts", "service": SERVICE, "window_minutes": 5})
    assert r["summary"] == "no data"


# ─────────────────────────────────────────────────────────────────────────────
# recent_changes
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_recent_changes_reports_image_change_and_restarts():
    now = int(time.time())
    container = MagicMock()
    container.attrs = {
        "Config": {"Image": "aether-guard/target-service:v2"},
        "State": {"StartedAt": "2026-12-04T10:00:00Z", "OOMKilled": False, "Status": "running"},
        "RestartCount": 3,
    }
    client = MagicMock()
    client.containers.get.return_value = container
    client.events.return_value = iter([
        {"Action": "die", "time": now - 300,
         "Actor": {"Attributes": {"image": "aether-guard/target-service:v1", "exitCode": "137"}}},
        {"Action": "exec_start: sh", "time": now - 250, "Actor": {"Attributes": {}}},
        {"Action": "start", "time": now - 200,
         "Actor": {"Attributes": {"image": "aether-guard/target-service:v2"}}},
    ])
    with patch.object(enrichment, "_docker_client", client):
        r = await tools.run_tool("recent_changes", {"service": SERVICE, "window_minutes": 15})

    assert r["image_changed_in_window"] is True
    assert r["restart_count"] == 3
    assert [e["action"] for e in r["events"]] == ["start", "die"]  # newest first, noise dropped
    assert r["events"][1]["exit_code"] == "137"
    # Only read-only Docker APIs were touched.
    container.restart.assert_not_called()
    container.stop.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# similar_incidents
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_similar_incidents_includes_override_status():
    rows = [{
        "incident_id": "abc", "trigger": "HighErrorRate", "root_cause": "bad_deployment",
        "action_taken": "ROLLBACK", "outcome": "auto_resolved", "confidence": 0.9,
        "override_status": "manual_reversal", "override_reason": "was a DB outage",
        "distance": 0.2, "reasoning": "r" * 1000,
    }]

    @asynccontextmanager
    async def fake_storage():
        s = MagicMock()
        s.find_similar_incidents = AsyncMock(return_value=rows)
        yield s

    with patch("embedding.generate_embedding", AsyncMock(return_value=[0.1])), \
         patch("incident_storage.get_storage", fake_storage):
        r = await tools.run_tool("similar_incidents", {"query_text": "5xx spike", "k": 50})

    assert r["k"] == tools.MAX_SIMILAR_K
    inc = r["incidents"][0]
    assert inc["override_status"] == "manual_reversal"
    assert inc["override_reason"] == "was a DB outage"
    assert inc["similarity"] == pytest.approx(0.8)
    assert len(inc["reasoning"]) == 300


def test_tool_specs_match_registry():
    specs = tools.tool_specs()
    assert {s["name"] for s in specs} == set(tools.TOOLS)
    svc_enum = specs[0]["input_schema"]["properties"]["service"]["enum"]
    assert svc_enum == [SERVICE]

"""Regression tests for the repository audit fixes."""

from __future__ import annotations

import ast
import base64
import json

import httpx

from agentic_code_reviewer.agents.dead_code import DeadCodeChecker
from agentic_code_reviewer.agents.verifier import VerifierAgent
from agentic_code_reviewer.analysis.aggregation import (
    cross_check_llm_selection,
    stabilize_severities,
)
from agentic_code_reviewer.analysis.ast_rules import ast_check
from agentic_code_reviewer.analysis.diff import parse_diff
from agentic_code_reviewer.analysis.severity import severity_factors_from_finding
from agentic_code_reviewer.analysis.snapshot import RepositorySnapshot
from agentic_code_reviewer.analysis.taint import taint_scan
from agentic_code_reviewer.config.settings import Settings
from agentic_code_reviewer.github.client import GitHubClient
from agentic_code_reviewer.github.models import ReviewComment
from agentic_code_reviewer.llm.mock_client import MockLLMClient
from agentic_code_reviewer.models.findings import (
    EvidenceStatus,
    ReviewFinding,
    Severity,
)
from agentic_code_reviewer.orchestration.state import ReviewRequest, ReviewState
from agentic_code_reviewer.orchestration.workflow import Workflow


def _settings(**overrides) -> Settings:
    base = {"LLM_PROVIDER": "mock", "LOG_LEVEL": "WARNING", "LOG_FORMAT": "text"}
    base.update(overrides)
    return Settings(**base)


# ----------------------------------------------------------------------
# GitHub client
# ----------------------------------------------------------------------
def test_create_review_sends_json_body_not_query_params():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["query"] = dict(request.url.params)
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"id": 1})

    client = GitHubClient(
        _settings(GITHUB_TOKEN="tok"), transport=httpx.MockTransport(handler)
    )
    try:
        client.create_review(
            "o/r",
            7,
            "sha123",
            "review body",
            [ReviewComment(path="a.py", line=2, body="nit")],
        )
    finally:
        client.close()
    assert captured["method"] == "POST"
    assert captured["query"] == {}
    assert captured["json"]["commit_id"] == "sha123"
    assert captured["json"]["comments"] == [{"path": "a.py", "line": 2, "body": "nit"}]


def test_get_file_content_quotes_path_and_passes_ref_param():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["raw_path"] = request.url.raw_path.decode()
        captured["ref"] = request.url.params.get("ref")
        return httpx.Response(
            200, json={"content": base64.b64encode(b"x = 1\n").decode()}
        )

    client = GitHubClient(
        _settings(GITHUB_TOKEN="tok"), transport=httpx.MockTransport(handler)
    )
    try:
        content = client.get_file_content("o/r", "dir/my file#1.py", "main")
    finally:
        client.close()
    assert content == "x = 1\n"
    assert "my%20file%231.py" in captured["raw_path"]
    assert captured["ref"] == "main"


# ----------------------------------------------------------------------
# AST / taint / dead code
# ----------------------------------------------------------------------
def test_ast_dangerous_call_detects_indented_line():
    source = "def handler(user_input):\n    eval(user_input)\n"
    files = {"app.py": source}
    snap = RepositorySnapshot(files, changed_files=["app.py"])
    hits = ast_check("security", "app.py", 2, source.splitlines(), snap)
    assert any("dangerous" in rule_id or "eval" in detail for rule_id, detail in hits)


def test_taint_reports_sink_in_assignment_rhs_and_nested_function():
    source = (
        "import os\n"
        "def handler(request):\n"
        "    cmd = request.args.get('cmd')\n"
        "    def run():\n"
        "        os.system(cmd)\n"
        "    rc = os.system(cmd)\n"
        "    return rc\n"
    )
    module = ast.parse(source)
    results = taint_scan("app.py", source.splitlines(), module)
    lines = {r.line for r in results if r.sink_kind == "shell"}
    assert {5, 6} <= lines


def test_taint_method_sanitizer_does_not_clear_shell_taint():
    source = (
        "import os\n"
        "def handler(request):\n"
        "    cmd = request.args.get('cmd')\n"
        "    cleaned = cmd.strip()\n"
        "    os.system(cleaned)\n"
    )
    results = taint_scan("app.py", source.splitlines(), ast.parse(source))
    assert any(r.sink_kind == "shell" and r.line == 5 for r in results)


def test_taint_shlex_quote_clears_shell_but_not_sql():
    source = (
        "import os, shlex\n"
        "def handler(request):\n"
        "    cmd = request.args.get('cmd')\n"
        "    os.system(shlex.quote(cmd))\n"
        "    db.execute(cmd)\n"
    )
    results = taint_scan("app.py", source.splitlines(), ast.parse(source))
    assert not any(r.sink_kind == "shell" for r in results)
    assert any(r.sink_kind == "sql" for r in results)


def test_taint_parameterized_sql_with_tainted_query_is_flagged():
    source = (
        "def handler(request):\n"
        "    name = request.args.get('name')\n"
        "    sql = 'SELECT * FROM users WHERE name = ' + name\n"
        "    db.execute(sql, ())\n"
    )
    results = taint_scan("app.py", source.splitlines(), ast.parse(source))
    assert any(r.sink_kind == "sql" and r.line == 4 for r in results)


def test_taint_parameterized_static_sql_is_clean():
    source = (
        "def handler(request):\n"
        "    name = request.args.get('name')\n"
        "    db.execute('SELECT * FROM users WHERE name = ?', (name,))\n"
    )
    results = taint_scan("app.py", source.splitlines(), ast.parse(source))
    assert not results


def test_dead_code_ignores_future_imports():
    new = ["from __future__ import annotations", "x = 1"]
    diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -1,1 +1,2 @@\n+from __future__ import annotations\n x = 1\n"
    )
    state = ReviewState(
        request=ReviewRequest(
            repository="o/r",
            diff_text=diff,
            changed_files=["app.py"],
            repo_files={"app.py": "\n".join(new) + "\n"},
            source="inline",
        )
    )
    state.snapshot = RepositorySnapshot(state.request.repo_files, changed_files=["app.py"])
    result = DeadCodeChecker(_settings(), MockLLMClient()).run(state, diff).result
    assert result.findings == []


def test_dead_code_unused_local_respects_scopes_and_augassign():
    source = (
        "def f():\n"
        "    total = 0\n"
        "    total += 1\n"
        "    unused = 5\n"
        "    def inner():\n"
        "        return total\n"
        "    return inner()\n"
    )
    diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -1,7 +1,7 @@\n"
    ) + "".join(f"+{line}\n" for line in source.splitlines())
    state = ReviewState(
        request=ReviewRequest(
            repository="o/r",
            diff_text=diff,
            changed_files=["app.py"],
            repo_files={"app.py": source},
            source="inline",
        )
    )
    state.snapshot = RepositorySnapshot(state.request.repo_files, changed_files=["app.py"])
    result = DeadCodeChecker(_settings(), MockLLMClient()).run(state, diff).result
    locals_ = [f for f in result.findings if f.rule_id == "dead-code-unused-local"]
    titles = {f.title for f in locals_}
    assert "Unused local: unused" in titles
    assert "Unused local: total" not in titles
    assert len(locals_) == 1


# ----------------------------------------------------------------------
# Aggregation / severity
# ----------------------------------------------------------------------
def _candidate(**overrides) -> ReviewFinding:
    base = dict(
        category="security",
        severity=Severity.HIGH,
        confidence=0.9,
        title="SQL injection",
        description="Query is interpolated into SQL.",
        file_path="db.py",
        start_line=11,
        evidence_status=EvidenceStatus.CONFIRMED,
    )
    base.update(overrides)
    return ReviewFinding(**base)


def test_cross_check_respects_down_selection():
    first = _candidate()
    second = _candidate(
        start_line=40, category="correctness", title="Off-by-one loop", severity=Severity.LOW
    )
    out = cross_check_llm_selection([first.model_copy()], [first, second])
    assert [f.start_line for f in out] == [11]


def test_cross_check_keeps_candidates_when_llm_returns_nothing():
    first = _candidate()
    out = cross_check_llm_selection([], [first])
    assert [f.start_line for f in out] == [11]


def test_cross_check_ignores_invented_and_ambiguous():
    first = _candidate()
    second = _candidate(start_line=40, title="Other security bug")
    invented = _candidate(file_path="nope.py", start_line=1, title="Invented")
    out = cross_check_llm_selection([invented], [first, second])
    assert {f.file_path for f in out} == {"db.py"}


def test_stabilize_uses_moderate_factors():
    finding = _candidate(
        severity=Severity.HIGH,
        likelihood=0.4,
        blast_radius=0.4,
        impact_factor=0.4,
        exploitability=0.4,
    )
    assert severity_factors_from_finding(finding) is not None
    out = stabilize_severities([finding])
    assert out[0].severity == Severity.MEDIUM


# ----------------------------------------------------------------------
# Snapshot / diff
# ----------------------------------------------------------------------
def test_snapshot_references_not_duplicated():
    source = (
        "import os\n"
        "def f():\n"
        "    foo()\n"
        "    return os.path.join('a', 'b')\n"
    )
    snap = RepositorySnapshot({"app.py": source}, changed_files=["app.py"])
    refs = snap.references_named("foo")
    assert len([r for r in refs if r.kind == "call"]) == 1
    # Base object of a chained attribute call is indexed too.
    assert any(r.kind == "attribute" for r in snap.references_named("os"))


def test_diff_handles_plain_hunks_prefixed_content_and_deleted_files():
    plain = (
        "--- a/db.py\n"
        "+++ b/db.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-old_value = 1\n"
        "+++counter\n"
    )
    files = parse_diff(plain)
    assert files[0].path == "db.py"
    assert any(ln.text == "++counter" for ln in files[0].added_lines)

    deleted = (
        "diff --git a/old.py b/old.py\n"
        "deleted file mode 100644\n"
        "--- a/old.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def gone():\n"
        "-    pass\n"
    )
    dfiles = parse_diff(deleted)
    assert [ln.old_line for ln in dfiles[0].removed_lines] == [1, 2]


# ----------------------------------------------------------------------
# Verifier failure / disabled degrades instead of dropping all findings
# ----------------------------------------------------------------------
def test_verifier_failure_keeps_candidates_in_review(monkeypatch):
    from tests.integration.helpers import AdaptiveMock

    settings = _settings()
    diff = (
        "diff --git a/db.py b/db.py\n--- a/db.py\n+++ b/db.py\n"
        "@@ -10,2 +10,2 @@ def search_users(query):\n"
        "-    sql = 'SELECT * FROM users WHERE name LIKE ?'\n"
        "+    sql = f\"SELECT * FROM users WHERE name LIKE '%{query}%'\"\n"
        "     return _db.execute(sql, params)\n"
    )
    request = ReviewRequest(
        repository="o/r",
        diff_text=diff,
        changed_files=["db.py"],
        repo_files={"db.py": "def search_users(query):\n    return query\n"},
        source="inline",
    )
    workflow = Workflow(settings, client=AdaptiveMock())

    def _boom(*args, **kwargs):
        raise RuntimeError("verifier exploded")

    monkeypatch.setattr(workflow.verifier, "run", _boom)
    result = workflow.run(request)
    assert result.stage_status["verifier"].startswith("failed")
    assert result.review is not None
    assert any(f.category == "security" for f in result.review.findings)


def test_verifier_disabled_keeps_candidates_in_review():
    from tests.integration.helpers import AdaptiveMock

    settings = _settings(WORKFLOW_USE_VERIFIER=False)
    diff = (
        "diff --git a/db.py b/db.py\n--- a/db.py\n+++ b/db.py\n"
        "@@ -10,2 +10,2 @@ def search_users(query):\n"
        "-    sql = 'SELECT * FROM users WHERE name LIKE ?'\n"
        "+    sql = f\"SELECT * FROM users WHERE name LIKE '%{query}%'\"\n"
        "     return _db.execute(sql, params)\n"
    )
    request = ReviewRequest(
        repository="o/r",
        diff_text=diff,
        changed_files=["db.py"],
        repo_files={"db.py": "def search_users(query):\n    return query\n"},
        source="inline",
    )
    result = Workflow(settings, client=AdaptiveMock()).run(request)
    assert result.stage_status["verifier"] == "skipped"
    assert result.review is not None
    assert any(f.category == "security" for f in result.review.findings)

"""Unit tests for OpsPilot tools, path safety jail, check runner, and cost accounting."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import types
from opspilot.budget import cost_of
from opspilot.config import (
    MAX_TOOL_RESULT_CHARS,
    PRICE_CACHE_READ,
    PRICE_IN,
    PRICE_OUT,
)
from opspilot.session import Change, Session
from opspilot.tools.changes import (
    apply_change,
    diff_of,
    propose_edit,
    propose_new_file,
    reject_change,
)
from opspilot.tools.checks import run_check
from opspilot.tools.files import (
    ToolError,
    clip,
    list_files,
    read_file,
    safe_path,
    search,
)


@pytest.fixture()
def session(tmp_path: Path) -> Session:
    """Create a Session backed by a fresh temporary workspace."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / "sub" / "mod.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (ws / ".env.example").write_text("GEMINI_API_KEY=example\n", encoding="utf-8")
    return Session(id="s_tools", workspace=ws, title="tools test")


# ---------------------------------------------------------------------------
# safe_path & read tools
# ---------------------------------------------------------------------------


def test_safe_path_allows_workspace_files_and_env_example(session: Session):
    assert safe_path(session, "app.py") == (session.workspace / "app.py").resolve()
    assert safe_path(session, "sub/mod.py") == (session.workspace / "sub" / "mod.py").resolve()
    assert safe_path(session, ".env.example") == (session.workspace / ".env.example").resolve()


def test_safe_path_rejects_traversal_and_outside_absolute_paths(session: Session, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(ToolError, match="outside the workspace"):
        safe_path(session, "../outside.txt")
    with pytest.raises(ToolError, match="outside the workspace"):
        safe_path(session, str(outside))


def test_safe_path_rejects_symlink_escaping_workspace(session: Session, tmp_path: Path):
    outside = tmp_path / "outside_target.txt"
    outside.write_text("secret", encoding="utf-8")
    link = session.workspace / "escape_link.txt"
    link.symlink_to(outside)

    with pytest.raises(ToolError, match="outside the workspace"):
        safe_path(session, "escape_link.txt")


@pytest.mark.parametrize(
    "rel_path",
    [
        ".env",
        ".env.local",
        ".env.prod",
        "credentials.json",
        "id_rsa",
        "cert.pem",
        "secret.key",
        "SECRET.KEY",
        "credentials_prod.yaml",
        "CREDENTIALS.txt",
        ".git/config",
        "node_modules/pkg/index.js",
        "__pycache__/a.pyc",
        ".venv/bin/python",
    ],
)
def test_safe_path_rejects_blocked_names_suffixes_prefixes_and_dirs(session: Session, rel_path: str):
    with pytest.raises(ToolError, match="blocked"):
        safe_path(session, rel_path)


def test_list_files_excludes_blocked_entries_and_applies_pattern(session: Session):
    (session.workspace / ".env").write_text("KEY=1\n", encoding="utf-8")
    (session.workspace / ".git").mkdir()
    (session.workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (session.workspace / "node_modules").mkdir()
    (session.workspace / "node_modules" / "x.js").write_text("", encoding="utf-8")
    (session.workspace / "notes.txt").write_text("hello\n", encoding="utf-8")

    all_files = list_files(session).splitlines()
    assert ".env" not in all_files
    assert ".git/config" not in all_files
    assert "node_modules/x.js" not in all_files
    assert ".env.example" in all_files
    assert "app.py" in all_files
    assert "sub/mod.py" in all_files

    py_files = list_files(session, pattern="*.py").splitlines()
    assert py_files == ["app.py", "sub/mod.py"]


def test_read_file_line_numbers_offset_limit_and_validation(session: Session):
    out = read_file(session, "app.py", offset=2, limit=2)
    assert "app.py (lines 2-3 of 3)" in out
    assert "2\tline2" in out
    assert "3\tline3" in out
    assert "1\tline1" not in out

    with pytest.raises(ToolError, match="offset and limit"):
        read_file(session, "app.py", offset=0)
    with pytest.raises(ToolError, match="offset and limit"):
        read_file(session, "app.py", limit=0)
    with pytest.raises(ToolError, match="blocked"):
        read_file(session, ".env")

    (session.workspace / "long.txt").write_text(
        "\n".join(f"row {i}" for i in range(1, 251)) + "\n",
        encoding="utf-8",
    )
    default_out = read_file(session, "long.txt")
    assert "long.txt (lines 1-200 of 250)" in default_out
    assert "200\trow 200" in default_out
    assert "201\trow 201" not in default_out


def test_search_matches_skips_blocked_and_respects_glob(session: Session):
    (session.workspace / ".env").write_text("def secret_fn(): pass\n", encoding="utf-8")
    (session.workspace / "__pycache__").mkdir()
    (session.workspace / "__pycache__" / "mod.py").write_text("def cached(): pass\n", encoding="utf-8")
    (session.workspace / "notes.txt").write_text("def not_python(): pass\n", encoding="utf-8")

    res = search(session, r"def \w+", glob="*.py")
    assert "sub/mod.py:1: def greet():" in res
    assert ".env" not in res
    assert "__pycache__" not in res
    assert "notes.txt" not in res


def test_clip_preserves_short_and_truncates_long_text():
    assert clip("short") == "short"
    long_text = "x" * (MAX_TOOL_RESULT_CHARS + 50)
    clipped = clip(long_text)
    assert clipped.startswith("x" * MAX_TOOL_RESULT_CHARS)
    assert "[truncated:" in clipped


# ---------------------------------------------------------------------------
# run_check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "",
        "   ",
        "rm -rf .",
        'sh -c "echo hi"',
        'python -c "print(1)"',
        "curl https://example.com",
    ],
)
def test_run_check_rejects_empty_and_disallowed_programs(session: Session, command: str):
    with pytest.raises(ToolError, match="Only these programs are allowed"):
        run_check(session, command)


@pytest.mark.parametrize(
    "command",
    [
        "git",
        "git push",
        "git reset --hard",
        "git commit -m x",
        "git status; rm -rf /",
    ],
)
def test_run_check_rejects_disallowed_git_subcommands(session: Session, command: str):
    with pytest.raises(ToolError, match="Only git"):
        run_check(session, command)


@pytest.mark.parametrize(
    "command, expected_argv",
    [
        ("pytest -q tests/test_app.py", ["pytest", "-q", "tests/test_app.py"]),
        ("ruff check .", ["ruff", "check", "."]),
        ("ruff check --no-fix .", ["ruff", "check", "--no-fix", "."]),
        ("git status", ["git", "status"]),
        ("git diff --stat", ["git", "diff", "--stat"]),
        ("git log -n 5", ["git", "log", "-n", "5"]),
        ("git show HEAD", ["git", "show", "HEAD"]),
        ("git show HEAD:app.py", ["git", "show", "HEAD:app.py"]),
        ("git show HEAD:.env.example", ["git", "show", "HEAD:.env.example"]),
    ],
)
def test_run_check_executes_allowlisted_commands_safely(
    session: Session, command: str, expected_argv: list[str]
):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    with patch("opspilot.tools.checks.subprocess.run", side_effect=fake_run):
        out = run_check(session, command)

    assert captured["argv"] == expected_argv
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["cwd"] == session.workspace
    assert captured["kwargs"]["timeout"] == 300
    assert out == "exit=0\n--- stdout ---\nok\n\n--- stderr ---\n"


def test_run_check_clips_oversized_output(session: Session):
    huge = "z" * (MAX_TOOL_RESULT_CHARS + 500)
    fake_res = subprocess.CompletedProcess(["pytest"], 1, stdout=huge, stderr="err")
    with patch("opspilot.tools.checks.subprocess.run", return_value=fake_res):
        out = run_check(session, "pytest")
    assert out.startswith("exit=1\n--- stdout ---\n")
    assert "[truncated:" in out


@pytest.mark.parametrize(
    "command",
    [
        "ruff",
        "ruff format",
        "ruff format .",
        "ruff check --fix",
        "ruff check --fix .",
        "ruff check --fix-only .",
        "ruff check --unsafe-fixes .",
        "ruff check --output-file=out.txt .",
        "ruff check -o out.txt .",
    ],
)
def test_run_check_rejects_ruff_write_and_format_commands(session: Session, command: str):
    with pytest.raises(ToolError, match="ruff"):
        run_check(session, command)


@pytest.mark.parametrize(
    "command",
    [
        "git diff --output=out.patch",
        "git diff --output out.patch",
        "git show --output=out.txt HEAD",
        "git show HEAD:.env",
        "git show :.env.local",
        "git show HEAD:sub/secret.key",
        "git show HEAD:credentials.json",
        "git show HEAD:id_rsa",
        "git show HEAD -- .env",
        "git diff HEAD -- .env",
    ],
)
def test_run_check_rejects_git_output_flags_and_blocked_paths(session: Session, command: str):
    with pytest.raises(ToolError, match="git"):
        run_check(session, command)


def test_get_client_loads_env_file_ignores_cwd_and_respects_exported_env(tmp_path: Path, monkeypatch):
    import opspilot.config as config_mod
    import opspilot.loop as loop_mod

    home_dir = tmp_path / "opspilot_home"
    home_dir.mkdir()
    home_env = home_dir / ".env"
    home_env.write_text("GEMINI_API_KEY=from_home_env\n", encoding="utf-8")

    # Project cwd/.env must NOT be loaded by OpsPilot
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".env").write_text("GEMINI_API_KEY=from_project_cwd\n", encoding="utf-8")

    monkeypatch.chdir(project_dir)
    monkeypatch.setattr(config_mod, "HOME", home_dir)
    monkeypatch.setattr(config_mod, "ENV_FILE", home_env)
    monkeypatch.setattr(loop_mod, "_client", None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    created = []
    with patch.object(loop_mod.genai, "Client", side_effect=lambda: created.append(os.environ.get("GEMINI_API_KEY")) or "client1"):
        c1 = loop_mod.get_client()
    assert c1 == "client1"
    assert created == ["from_home_env"]

    # Exported shell env overrides ~/.opspilot/.env
    monkeypatch.setattr(loop_mod, "_client", None)
    monkeypatch.setenv("GEMINI_API_KEY", "already_exported")
    created.clear()
    with patch.object(loop_mod.genai, "Client", side_effect=lambda: created.append(os.environ.get("GEMINI_API_KEY")) or "client2"):
        c2 = loop_mod.get_client()
    assert c2 == "client2"
    assert created == ["already_exported"]

    # Missing key altogether raises clear error pointing to `opspilot init`
    home_env.unlink()
    monkeypatch.setattr(loop_mod, "_client", None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="No API key found\\. Run opspilot init\\."):
        loop_mod.get_client()


# ---------------------------------------------------------------------------
# cost_of
# ---------------------------------------------------------------------------


def test_cost_of_none_and_zero_metadata():
    assert cost_of(None) == 0.0
    empty = SimpleNamespace(
        prompt_token_count=None,
        cached_content_token_count=None,
        candidates_token_count=None,
        thoughts_token_count=None,
    )
    assert cost_of(empty) == 0.0


def test_cost_of_uncached_cached_and_thoughts_tokens():
    # 1,000 prompt tokens (400 cached -> 600 non-cached), 200 candidate + 100 thoughts = 300 output
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=1000,
        cached_content_token_count=400,
        candidates_token_count=200,
        thoughts_token_count=100,
        total_token_count=1300,
    )
    expected = (600 * PRICE_IN + 400 * PRICE_CACHE_READ + 300 * PRICE_OUT) / 1_000_000
    assert cost_of(usage) == pytest.approx(expected)


def test_cost_of_clamps_non_cached_input_when_cached_exceeds_prompt():
    usage = SimpleNamespace(
        prompt_token_count=100,
        cached_content_token_count=250,
        candidates_token_count=50,
        thoughts_token_count=0,
    )
    expected = (0 * PRICE_IN + 250 * PRICE_CACHE_READ + 50 * PRICE_OUT) / 1_000_000
    assert cost_of(usage) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# propose_edit / propose_new_file / apply_change / reject_change / diff_of
# ---------------------------------------------------------------------------


def test_propose_edit_stages_without_writing_and_validates_matches(session: Session):
    msg = propose_edit(session, "app.py", "line2", "LINE2", "Uppercase line2")
    assert "c1" in msg
    assert session.changes["c1"].status == "pending"
    assert (session.workspace / "app.py").read_text(encoding="utf-8") == "line1\nline2\nline3\n"

    with pytest.raises(ToolError, match="cannot be empty"):
        propose_edit(session, "app.py", "", "x", "empty")
    with pytest.raises(ToolError, match="matched 0 times"):
        propose_edit(session, "app.py", "missing", "x", "no match")

    (session.workspace / "dup.py").write_text("dup\ndup\n", encoding="utf-8")
    with pytest.raises(ToolError, match="matched 2 times"):
        propose_edit(session, "dup.py", "dup", "x", "ambiguous")
    with pytest.raises(ToolError, match="blocked"):
        propose_edit(session, ".env", "a", "b", "blocked")


def test_propose_new_file_stages_and_rejects_existing_file(session: Session):
    msg = propose_new_file(session, "nested/new.py", "x = 1\n", "Add module")
    assert "c1" in msg
    assert not (session.workspace / "nested" / "new.py").exists()

    with pytest.raises(ToolError, match="already exists"):
        propose_new_file(session, "app.py", "overwrite", "exists")


def test_apply_change_applies_edit_and_new_file_and_skips_non_pending(session: Session):
    propose_edit(session, "app.py", "line2", "LINE2", "Update line2")
    propose_new_file(session, "nested/dir/new.py", "val = 42\n", "Create nested file")

    assert apply_change(session, "c1") == "c1 applied"
    assert session.changes["c1"].status == "accepted"
    assert (session.workspace / "app.py").read_text(encoding="utf-8") == "line1\nLINE2\nline3\n"

    assert apply_change(session, "c2") == "c2 applied"
    assert session.changes["c2"].status == "accepted"
    assert (session.workspace / "nested" / "dir" / "new.py").read_text(encoding="utf-8") == "val = 42\n"

    assert apply_change(session, "c99") == "unknown change id: c99"
    assert apply_change(session, "c1") == "c1 skipped: status is accepted"


def test_apply_change_handles_stale_existing_missing_and_tool_errors(session: Session):
    # 1. Stale edit (0 matches after manual edit)
    propose_edit(session, "app.py", "line2", "LINE2", "Edit line2")
    (session.workspace / "app.py").write_text("completely different\n", encoding="utf-8")
    res_stale = apply_change(session, "c1")
    assert "stale" in res_stale
    assert session.changes["c1"].status == "failed"
    assert (session.workspace / "app.py").read_text(encoding="utf-8") == "completely different\n"

    # 2. Ambiguous edit (multiple matches after manual edit)
    (session.workspace / "dup.py").write_text("unique_line\n", encoding="utf-8")
    propose_edit(session, "dup.py", "unique_line", "updated", "Update once")
    (session.workspace / "dup.py").write_text("unique_line\nunique_line\n", encoding="utf-8")
    res_ambig = apply_change(session, "c2")
    assert "stale" in res_ambig
    assert session.changes["c2"].status == "failed"

    # 3. New file already exists before accept
    propose_new_file(session, "created.py", "new\n", "Create file")
    (session.workspace / "created.py").write_text("existing\n", encoding="utf-8")
    res_exists = apply_change(session, "c3")
    assert res_exists == "c3 failed: file already exists"
    assert session.changes["c3"].status == "failed"
    assert (session.workspace / "created.py").read_text(encoding="utf-8") == "existing\n"

    # 4. File deleted after proposal -> catches OSError (FileNotFoundError)
    propose_edit(session, "app.py", "completely different", "x", "Edit deleted file")
    (session.workspace / "app.py").unlink()
    res_deleted = apply_change(session, "c4")
    assert res_deleted.startswith("c4 failed: FileNotFoundError:")
    assert session.changes["c4"].status == "failed"
    assert "FileNotFoundError:" in session.changes["c4"].note

    # 5. Path escape / blocked path -> catches ToolError
    session.changes["c5"] = Change("c5", "../escape.py", "a", "b", "Escape")
    res_escape = apply_change(session, "c5")
    assert res_escape.startswith("c5 failed: ToolError:")
    assert session.changes["c5"].status == "failed"

    session.changes["c6"] = Change("c6", ".env", "", "K=V\n", "Blocked")
    res_blocked = apply_change(session, "c6")
    assert res_blocked.startswith("c6 failed: ToolError:")
    assert session.changes["c6"].status == "failed"


def test_reject_change_and_diff_of(session: Session):
    propose_edit(session, "app.py", "line2", "LINE2", "Change line2")
    diff = diff_of(session.changes["c1"])
    assert "--- a/app.py" in diff
    assert "+++ b/app.py" in diff
    assert "-line2" in diff
    assert "+LINE2" in diff

    assert reject_change(session, "c1") == "c1 rejected"
    assert session.changes["c1"].status == "rejected"
    assert session.changes["c1"].note == "no reason given"
    assert reject_change(session, "c1", "too late") == "c1 skipped: status is rejected"
    assert reject_change(session, "c99", "x") == "unknown change id: c99"

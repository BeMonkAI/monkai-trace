"""Tests for the Claude Code integration: transcript parsing, incremental
upload + offsets, token resolution, the hook entrypoint, watch, and the
settings.json hook install/uninstall."""

import json
import logging
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from monkai_trace import cli
from monkai_trace.client import MonkAIClient
from monkai_trace.integrations.claude_code import (
    ClaudeCodeTracer,
    resolve_token,
    run_hook,
)


def _write_jsonl(path: Path, lines: list) -> Path:
    path.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    return path


def _turn(user: str, text: str) -> list:
    return [
        {"type": "user", "message": {"content": user}},
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-4",
                "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 5, "output_tokens": 4},
            },
        },
    ]


SAMPLE_SESSION = [
    {"type": "user", "message": {"content": "List the files"}},
    {
        "type": "assistant",
        "message": {
            "model": "claude-opus-4",
            "content": [
                {"type": "text", "text": "Sure, listing now."},
                {"type": "tool_use", "name": "Bash", "input": {"cmd": "ls"}, "id": "t1"},
            ],
            "usage": {"input_tokens": 12, "output_tokens": 8},
        },
    },
]

TWO_TURNS = _turn("first question", "first answer") + _turn("second question", "second answer")


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """Keep offsets and token resolution off the real home dir."""
    monkeypatch.setenv("MONKAI_TRACE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MONKAI_TRACE_TOKEN_FILE", str(tmp_path / "no_token_file"))
    monkeypatch.delenv("MONKAI_TRACE_TOKEN", raising=False)
    yield


def _mock_client(monkeypatch, inserted=1):
    mock = Mock(spec=MonkAIClient)
    mock.upload_records_batch.return_value = {
        "total_inserted": inserted,
        "total_records": inserted,
        "failures": [],
    }
    monkeypatch.setattr("monkai_trace.integrations.claude_code.MonkAIClient", lambda *a, **k: mock)
    return mock


class _StdIn:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


# --- parsing ---------------------------------------------------------------


def test_parse_session_builds_records(tmp_path):
    session = _write_jsonl(tmp_path / "abc123.jsonl", SAMPLE_SESSION)
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)

    records = tracer._parse_session(session)

    assert len(records) == 1
    rec = records[0]
    assert rec.session_id == "abc123"
    assert rec.namespace == "claude-code"
    assert [m.role for m in rec.msg] == ["user", "assistant", "tool"]
    assert rec.input_tokens == 12
    assert rec.output_tokens == 8


def test_parse_session_empty_file(tmp_path):
    empty = _write_jsonl(tmp_path / "empty.jsonl", [])
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)
    assert tracer._parse_session(empty) == []


# --- token resolution ------------------------------------------------------


def test_resolve_token_env_wins(monkeypatch):
    monkeypatch.setenv("MONKAI_TRACE_TOKEN", "tk_env")
    assert resolve_token() == "tk_env"


def test_resolve_token_from_file(tmp_path, monkeypatch):
    tok = tmp_path / "tok"
    tok.write_text("tk_file\n", encoding="utf-8")
    monkeypatch.setenv("MONKAI_TRACE_TOKEN_FILE", str(tok))
    assert resolve_token() == "tk_file"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")
def test_resolve_token_warns_when_file_readable_by_others(tmp_path, monkeypatch, caplog):
    tok = tmp_path / "tok"
    tok.write_text("tk_file\n", encoding="utf-8")
    tok.chmod(0o644)
    monkeypatch.setenv("MONKAI_TRACE_TOKEN_FILE", str(tok))
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.claude_code"):
        assert resolve_token() == "tk_file"
    assert "chmod 600" in caplog.text
    assert "tk_file" not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")
def test_resolve_token_no_warning_when_file_private(tmp_path, monkeypatch, caplog):
    tok = tmp_path / "tok"
    tok.write_text("tk_file\n", encoding="utf-8")
    tok.chmod(0o600)
    monkeypatch.setenv("MONKAI_TRACE_TOKEN_FILE", str(tok))
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.claude_code"):
        assert resolve_token() == "tk_file"
    assert "chmod 600" not in caplog.text


def test_resolve_token_none_when_no_env_no_file():
    assert resolve_token() is None


# --- incremental upload + offsets ------------------------------------------


def test_upload_session_incremental_skips_already_uploaded(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "s.jsonl", TWO_TURNS)
    mock = _mock_client(monkeypatch, inserted=2)
    tracer = ClaudeCodeTracer(tracer_token="tk", namespace="claude-code")

    first = tracer.upload_session_incremental(str(session))
    assert first["total_inserted"] == 2
    assert first["skipped"] == 0

    second = tracer.upload_session_incremental(str(session))
    assert second["total_records"] == 0
    assert second["skipped"] == 2
    assert mock.upload_records_batch.call_count == 1  # no re-upload


def test_upload_session_incremental_uploads_only_new_turn(tmp_path, monkeypatch):
    session = tmp_path / "grow.jsonl"
    _write_jsonl(session, _turn("q1", "a1"))
    mock = _mock_client(monkeypatch, inserted=1)
    tracer = ClaudeCodeTracer(tracer_token="tk", namespace="claude-code")

    tracer.upload_session_incremental(str(session))  # uploads turn 1
    _write_jsonl(session, TWO_TURNS)  # transcript grew to 2 turns
    result = tracer.upload_session_incremental(str(session))

    assert result["skipped"] == 1
    assert result["total_inserted"] == 1  # only the new turn
    # second call uploaded exactly one new record (the 2nd turn)
    _, args, _ = mock.upload_records_batch.mock_calls[1]
    assert len(args[0]) == 1


def test_parse_session_sets_inserted_at_from_transcript_timestamp(tmp_path):
    lines = _turn("q1", "a1") + _turn("q2", "a2")
    lines[0]["timestamp"] = "2026-07-02T10:00:00.000Z"
    lines[2]["timestamp"] = "2026-07-02T10:05:00.000Z"
    session = _write_jsonl(tmp_path / "ts.jsonl", lines)
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)

    records = tracer._parse_session(session)

    assert [r.inserted_at for r in records] == [
        "2026-07-02T10:00:00.000Z",
        "2026-07-02T10:05:00.000Z",
    ]
    assert records[0].to_api_format()["inserted_at"] == "2026-07-02T10:00:00.000Z"


def test_upload_failure_does_not_advance_offset(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "f.jsonl", TWO_TURNS)
    mock = _mock_client(monkeypatch)
    mock.upload_records_batch.return_value = {
        "total_inserted": 0,
        "total_records": 2,
        "failures": [{"chunk_index": 0, "error": "503"}],
    }
    tracer = ClaudeCodeTracer(tracer_token="tk", namespace="claude-code")

    tracer.upload_session_incremental(str(session))
    retry = tracer.upload_session_incremental(str(session))

    assert retry["skipped"] == 0  # nothing was marked as sent
    _, args, _ = mock.upload_records_batch.mock_calls[1]
    assert len(args[0]) == 2  # both turns retried


def test_partial_failure_advances_only_to_first_failed_chunk(tmp_path, monkeypatch):
    lines = []
    for i in range(150):
        lines += _turn(f"q{i}", f"a{i}")
    session = _write_jsonl(tmp_path / "p.jsonl", lines)
    mock = _mock_client(monkeypatch)
    mock.upload_records_batch.return_value = {
        "total_inserted": 100,
        "total_records": 150,
        "failures": [{"chunk_index": 1, "error": "timeout"}],
    }
    tracer = ClaudeCodeTracer(tracer_token="tk", namespace="claude-code")

    tracer.upload_session_incremental(str(session))
    retry = tracer.upload_session_incremental(str(session))

    assert retry["skipped"] == 100
    _, args, _ = mock.upload_records_batch.mock_calls[1]
    assert len(args[0]) == 50  # only the failed chunk is resent


def test_save_offset_concurrent_writers_keep_every_session():
    from concurrent.futures import ThreadPoolExecutor

    from monkai_trace.integrations.claude_code import _load_offsets, _save_offset

    def write(worker):
        for n in range(1, 31):
            _save_offset(f"s{worker}", n)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(write, range(16)))

    assert _load_offsets() == {f"s{w}": 30 for w in range(16)}


# --- session metadata (repo / branch / entrypoint) --------------------------


def _git_repo(path: Path, remote: str = None) -> Path:
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def _session_in(tmp_path: Path, cwd: str, **extra) -> list:
    first = {"type": "user", "message": {"content": "q"}, "cwd": cwd,
             "gitBranch": "feat/x", "entrypoint": "cli", "version": "2.1.284", **extra}
    lines = [first] + _turn("q2", "a2")[1:]
    session = _write_jsonl(tmp_path / "meta.jsonl", lines)
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)
    return tracer._parse_session(session)


def test_metadata_has_repo_from_remote_and_no_absolute_path(tmp_path):
    repo = _git_repo(tmp_path / "hub", remote="https://tok3n@github.com/BeMonkAI/monkai-agent-hub.git")

    records = _session_in(tmp_path, str(repo))

    assert records[0].metadata == {
        "repo": "BeMonkAI/monkai-agent-hub",
        "project": "hub",
        "branch": "feat/x",
        "entrypoint": "cli",
        "client_version": "2.1.284",
    }
    payload = json.dumps(records[0].to_api_format())
    assert str(tmp_path) not in payload  # cwd never sent
    assert "tok3n" not in payload  # remote credentials never sent


def test_metadata_ssh_remote(tmp_path):
    repo = _git_repo(tmp_path / "trace", remote="git@github.com:BeMonkAI/monkai-trace.git")
    assert _session_in(tmp_path, str(repo))[0].metadata["repo"] == "BeMonkAI/monkai-trace"


def test_metadata_repo_without_remote_falls_back_to_folder(tmp_path):
    repo = _git_repo(tmp_path / "scratch")
    meta = _session_in(tmp_path, str(repo))[0].metadata
    assert meta["repo"] == "scratch" and meta["project"] == "scratch"


def test_metadata_worktree_resolves_to_parent_project(tmp_path):
    import subprocess

    repo = _git_repo(tmp_path / "sortimento", remote="https://github.com/BeMonkAI/sortimento-engineer")
    wt = repo / ".claude" / "worktrees" / "fix-x"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)

    meta = _session_in(tmp_path, str(wt))[0].metadata

    assert meta["repo"] == "BeMonkAI/sortimento-engineer"
    assert meta["project"] == "sortimento"


def test_metadata_outside_git_keeps_session_fields(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    meta = _session_in(tmp_path, str(plain), entrypoint="sdk-cli")[0].metadata
    assert meta == {"entrypoint": "sdk-cli", "client_version": "2.1.284"}  # no repo, no branch


def test_metadata_follows_cwd_per_turn(tmp_path):
    # Sessions often start in $HOME and move into repos/worktrees mid-way.
    hub = _git_repo(tmp_path / "hub", remote="https://github.com/BeMonkAI/monkai-agent-hub")
    trace = _git_repo(tmp_path / "trace", remote="https://github.com/BeMonkAI/monkai-trace")
    home = tmp_path / "home"
    home.mkdir()
    lines = []
    for cwd, branch in [(home, "HEAD"), (hub, "fix/a"), (trace, "feat/b")]:
        turn = _turn("q", "a")
        turn[0].update({"cwd": str(cwd), "gitBranch": branch, "entrypoint": "cli"})
        lines += turn
    session = _write_jsonl(tmp_path / "multi.jsonl", lines)
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)

    metas = [r.metadata for r in tracer._parse_session(session)]

    assert metas == [
        {"entrypoint": "cli"},
        {"repo": "BeMonkAI/monkai-agent-hub", "project": "hub", "branch": "fix/a", "entrypoint": "cli"},
        {"repo": "BeMonkAI/monkai-trace", "project": "trace", "branch": "feat/b", "entrypoint": "cli"},
    ]


def test_metadata_absent_when_transcript_has_no_cwd(tmp_path):
    session = _write_jsonl(tmp_path / "nocwd.jsonl", SAMPLE_SESSION)
    tracer = ClaudeCodeTracer(tracer_token="tk_test", namespace="claude-code", auto_upload=False)
    rec = tracer._parse_session(session)[0]
    assert rec.metadata is None
    assert "metadata" not in rec.to_api_format()


# --- run_hook --------------------------------------------------------------


def test_run_hook_uploads_session(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "sess.jsonl", SAMPLE_SESSION)
    monkeypatch.setenv("MONKAI_TRACE_TOKEN", "tk_test")
    mock = _mock_client(monkeypatch)

    payload = json.dumps({"transcript_path": str(session), "session_id": "sess"})
    assert run_hook(stdin=_StdIn(payload)) == 0
    mock.upload_records_batch.assert_called_once()


def test_run_hook_incremental_second_call_noop(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "sess.jsonl", SAMPLE_SESSION)
    monkeypatch.setenv("MONKAI_TRACE_TOKEN", "tk_test")
    mock = _mock_client(monkeypatch)

    payload = json.dumps({"transcript_path": str(session)})
    run_hook(stdin=_StdIn(payload))
    run_hook(stdin=_StdIn(payload))  # nothing new to upload
    assert mock.upload_records_batch.call_count == 1


def test_run_hook_token_from_file(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "sess.jsonl", SAMPLE_SESSION)
    tok = tmp_path / "tok"
    tok.write_text("tk_file", encoding="utf-8")
    monkeypatch.setenv("MONKAI_TRACE_TOKEN_FILE", str(tok))
    mock = _mock_client(monkeypatch)

    payload = json.dumps({"transcript_path": str(session)})
    assert run_hook(stdin=_StdIn(payload)) == 0
    mock.upload_records_batch.assert_called_once()  # token came from file


def test_run_hook_without_token_skips_upload(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "sess.jsonl", SAMPLE_SESSION)
    # autouse fixture already removes env + points token file at a missing path
    monkeypatch.setattr(
        "monkai_trace.integrations.claude_code.ClaudeCodeTracer",
        Mock(side_effect=AssertionError("tracer must not be built without token")),
    )
    payload = json.dumps({"transcript_path": str(session)})
    assert run_hook(stdin=_StdIn(payload)) == 0


def test_run_hook_no_transcript_path():
    assert run_hook(stdin=_StdIn(json.dumps({"session_id": "x"}))) == 0


def test_run_hook_invalid_json_does_not_raise():
    assert run_hook(stdin=_StdIn("not-json{{")) == 0


def test_run_hook_upload_failure_is_swallowed(tmp_path, monkeypatch):
    session = _write_jsonl(tmp_path / "sess.jsonl", SAMPLE_SESSION)
    monkeypatch.setenv("MONKAI_TRACE_TOKEN", "tk_test")
    mock = _mock_client(monkeypatch)
    mock.upload_records_batch.side_effect = RuntimeError("network down")
    payload = json.dumps({"transcript_path": str(session)})
    assert run_hook(stdin=_StdIn(payload)) == 0  # never propagates


# --- watch -----------------------------------------------------------------


def test_watch_uploads_incrementally_then_stops(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    _write_jsonl(proj / "a.jsonl", SAMPLE_SESSION)
    _mock_client(monkeypatch, inserted=1)
    tracer = ClaudeCodeTracer(tracer_token="tk", namespace="claude-code")

    result = tracer.watch(str(proj), interval=0, max_iterations=1)
    assert result["iterations"] == 1
    assert result["total_inserted"] == 1


# --- install/uninstall hook ------------------------------------------------


@pytest.fixture
def fake_settings(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(cli, "CLAUDE_SETTINGS", settings_path)
    return settings_path


def _all_commands(settings_path: Path, event: str = "SessionEnd") -> list:
    data = json.loads(settings_path.read_text())
    return [i["command"] for h in data["hooks"][event] for i in h["hooks"]]


def test_install_hook_registers_resolvable_command(fake_settings):
    assert cli.main(["install-hook"]) == 0
    cmds = _all_commands(fake_settings)
    # command carries the stable marker and an absolute/`-m` invocation
    assert any(cli.HOOK_MARKER in c for c in cmds)
    assert any(("/" in c) or ("-m monkai_trace.cli" in c) for c in cmds)


def test_install_hook_is_idempotent(fake_settings):
    assert cli.main(["install-hook"]) == 0
    assert cli.main(["install-hook"]) == 0  # no-op
    monkai = [c for c in _all_commands(fake_settings) if cli.HOOK_MARKER in c]
    assert len(monkai) == 1


def test_install_hook_preserves_existing_hooks(fake_settings):
    fake_settings.write_text(
        json.dumps(
            {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "other"}]}]}}
        )
    )
    assert cli.main(["install-hook"]) == 0
    cmds = _all_commands(fake_settings)
    assert "other" in cmds
    assert any(cli.HOOK_MARKER in c for c in cmds)


def test_install_hook_token_file_is_baked(fake_settings):
    assert cli.main(["install-hook", "--token-file", "/home/me/.tok"]) == 0
    cmds = _all_commands(fake_settings)
    assert any("MONKAI_TRACE_TOKEN_FILE=" in c and "/home/me/.tok" in c for c in cmds)


def test_install_hook_default_registers_stop_and_sessionend(fake_settings):
    # Default now registers BOTH: Stop (per-turn, near-realtime) + SessionEnd
    # (end-of-session safety net). Incremental offset makes the overlap a no-op.
    assert cli.main(["install-hook"]) == 0
    for event in ("Stop", "SessionEnd"):
        cmds = _all_commands(fake_settings, event=event)
        assert any(cli.HOOK_MARKER in c for c in cmds), f"missing hook on {event}"


def test_install_hook_default_is_idempotent_across_events(fake_settings):
    assert cli.main(["install-hook"]) == 0
    assert cli.main(["install-hook"]) == 0  # no-op on both events
    for event in ("Stop", "SessionEnd"):
        monkai = [c for c in _all_commands(fake_settings, event=event) if cli.HOOK_MARKER in c]
        assert len(monkai) == 1, f"duplicate hook on {event}"


def test_install_hook_custom_event(fake_settings):
    # A single --event overrides the dual default — only Stop is registered.
    assert cli.main(["install-hook", "--event", "Stop"]) == 0
    cmds = _all_commands(fake_settings, event="Stop")
    assert any(cli.HOOK_MARKER in c for c in cmds)
    assert "SessionEnd" not in json.loads(fake_settings.read_text()).get("hooks", {})


def test_uninstall_hook_removes_only_monkai(fake_settings):
    cli.main(["install-hook"])
    assert cli.main(["uninstall-hook"]) == 0
    data = json.loads(fake_settings.read_text())
    assert "SessionEnd" not in data.get("hooks", {})


def test_uninstall_hook_no_settings(fake_settings):
    assert not fake_settings.exists()
    assert cli.main(["uninstall-hook"]) == 0

"""Offline contract checks for the standalone FreeHand CLI adapter."""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[1] / "scripts" / "hb-freehand"


def _pack(root: Path) -> Path:
    pack = root / "pack"
    (pack / "bin").mkdir(parents=True)
    (pack / "bin" / "python").symlink_to(sys.executable)
    share = pack / "share" / "polar-freehand"
    (share / "runtime").mkdir(parents=True)
    (share / "pack-manifest.json").write_text(json.dumps({
        "pack_name": "freehand_c6dbc2f_20261207_v4",
        "upstream_commit": "c6dbc2f34c87cfe62bab71ac62a9408dffc6135e",
    }))
    (share / "prompt.md").write_text("You are a coding agent.\n")
    (share / "runtime" / "agent.py").write_text(
        """import json, os, sys
from pathlib import Path
s = Path(os.environ['FREEHAND_SESSION'])
status = os.environ.get('FAKE_FREEHAND_STATUS', 'done')
(s / '.state').mkdir()
(s / 'log').mkdir()
(s / '.state' / 'meta.json').write_text(json.dumps({
    'status': status, 'model_calls': 2, 'tool_calls': 3, 'bash_calls': 2,
    'input_tokens': 19, 'output_tokens': 12,
}))
(s / 'log' / 'journal.jsonl').write_text(json.dumps({
    'kind': 'model_call', 'model': 'TestModel:1.2.3',
}) + '\\n')
if status == 'error':
    trace = s.parent / f'.{s.name}.trace'
    trace.mkdir()
    (trace / 'requests.jsonl').write_text(json.dumps({
        'kind': 'response', 'ok': False, 'status': 429,
    }) + '\\n')
sys.exit(1 if status == 'error' else 0)
"""
    )
    return pack


def _invoke(tmp_path: Path, *, status: str = "done", pack: Path | None = None,
            reasoning_effort: str | None = None):
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "HBF_FREEHAND_PACK_DIR": str(pack or _pack(tmp_path)),
        "HBF_FREEHAND_MODEL": "test/model",
        "HBF_FREEHAND_API_BASE": "http://127.0.0.1:8123/v1",
        "OPENAI_API_KEY": "temporary-proxy-token",
        "FAKE_FREEHAND_STATUS": status,
    }
    env.pop("HBF_TASK_STATE_DIR", None)
    env.pop("HBF_FREEHAND_REASONING_EFFORT", None)
    if reasoning_effort is not None:
        env["HBF_FREEHAND_REASONING_EFFORT"] = reasoning_effort
    result = subprocess.run([sys.executable, str(WRAPPER), "write answer.txt"],
                            cwd=workspace, env=env, text=True, capture_output=True, check=False)
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    assert result.stderr == ""
    assert "temporary-proxy-token" not in result.stdout
    return result, json.loads(lines[0]), home / ".freehand-hbf" / "freehand-session", workspace


def test_freehand_wrapper_configures_native_session_and_metrics(tmp_path: Path) -> None:
    result, event, session, workspace = _invoke(tmp_path)
    assert result.returncode == 0
    assert event["type"] == "hbf_freehand_result"
    assert event["status"] == "done"
    assert event["native_exit_code"] == 0
    assert event["failure_kind"] is None
    assert event["response_models"] == ["TestModel:1.2.3"]
    assert event["reasoning_effort"] == "default"
    assert event["stats"] == {
        "agent_steps": 3, "agent_tool_calls": 3, "agent_shell_commands": 2,
        "agent_llm_calls": 2, "agent_input_tokens": 19,
        "agent_output_tokens": 12, "agent_total_tokens": 31,
    }
    config = json.loads((session / "config.json").read_text())
    assert config["provider"] == "openai-chat"
    assert config["api_base"] == "http://127.0.0.1:8123/v1"
    assert config["workdir"] == str(workspace)
    assert config["reasoning_effort"] is None
    assert config["max_output_tokens"] == 2500
    assert config["request_extra"] == {
        "temperature": 0.5, "top_p": 0.95, "presence_penalty": 0,
        "provider": {"sort": "price"},
    }
    policy = config["shell_environment_policy"]
    assert policy["ignore_default_excludes"] is False
    excluded = ("*KEY*", "*SECRET*", "*TOKEN*", *policy["exclude"])
    shell_env = {name: value for name, value in {
        "OPENAI_API_KEY": "temporary-proxy-token", "PATH": "/usr/bin",
    }.items() if not any(fnmatch.fnmatchcase(name.upper(), pattern.upper()) for pattern in excluded)}
    assert shell_env == {"PATH": "/usr/bin"}
    assert "temporary-proxy-token" not in (session / "config.json").read_text()
    assert "write answer.txt" in (session / "task.md").read_text()


def test_freehand_wrapper_sets_high_effort_on_every_model_request(tmp_path: Path) -> None:
    result, event, session, _ = _invoke(tmp_path, reasoning_effort="high")
    assert result.returncode == 0
    assert event["reasoning_effort"] == "high"
    config = json.loads((session / "config.json").read_text())
    assert config["reasoning_effort"] == "high"
    assert config["request_extra"]["reasoning_effort"] == "high"


def test_freehand_wrapper_rejects_unsupported_effort(tmp_path: Path) -> None:
    result, event, session, _ = _invoke(tmp_path, reasoning_effort="max")
    assert result.returncode == 1
    assert event["failure_kind"] == "infrastructure"
    assert not session.exists()


def test_freehand_wrapper_classifies_terminal_rate_limit_for_retry(tmp_path: Path) -> None:
    result, event, _, _ = _invoke(tmp_path, status="error")
    assert result.returncode == 1
    assert event["status"] == "error"
    assert event["native_exit_code"] == 1
    assert event["failure_kind"] == "infrastructure"
    assert event["retryable"] is True
    assert event["message"] == "Provider HTTP 429"


def test_freehand_wrapper_counts_native_refusal_as_model_failure(tmp_path: Path) -> None:
    result, event, _, _ = _invoke(tmp_path, status="stopped_refusal")
    assert result.returncode == 0
    assert event["status"] == "stopped_refusal"
    assert event["failure_kind"] == "model"
    assert event["retryable"] is False
    assert event["message"] == "FreeHand stopped: stopped_refusal"


def test_freehand_wrapper_rejects_wrong_pack_before_launch(tmp_path: Path) -> None:
    pack = _pack(tmp_path)
    (pack / "share" / "polar-freehand" / "pack-manifest.json").write_text(json.dumps({
        "pack_name": "wrong-pack", "upstream_commit": "wrong-commit",
    }))
    result, event, session, _ = _invoke(tmp_path, pack=pack)
    assert result.returncode == 1
    assert event["failure_kind"] == "infrastructure"
    assert event["retryable"] is False
    assert not session.exists()

"""FreeHand terminal telemetry and run validity in HBF CLI mode."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from harness_bench import runner_cli
from harness_bench.core import Task, VerifyResult


def _event(**overrides):
    value = {
        "type": "hbf_freehand_result",
        "status": "done",
        "native_exit_code": 0,
        "stats": {"agent_steps": 2, "agent_tool_calls": 1, "agent_shell_commands": 1,
                  "agent_llm_calls": 2, "agent_input_tokens": 30,
                  "agent_output_tokens": 10, "agent_total_tokens": 40},
        "response_models": ["test-model:build"],
        "failure_kind": None,
        "retryable": False,
        "message": "",
    }
    value.update(overrides)
    return json.dumps(value)


def test_freehand_terminal_requires_one_valid_event():
    assert runner_cli._freehand_result(_event())["status"] == "done"
    assert runner_cli._freehand_result(_event() + "\n" + _event()) is None
    assert runner_cli._freehand_result(_event(stats={"agent_total_tokens": -1})) is None


def test_freehand_success_retains_native_metrics_and_model_version(monkeypatch, tmp_path: Path):
    task = Task("task_fake_freehand", "FreeHand", "Solve", lambda _ws: VerifyResult(True, "ok"))
    monkeypatch.setattr(runner_cli, "_load_env_from_dotenv", lambda: None)
    monkeypatch.setattr(runner_cli, "_subprocess_env_with_token", lambda: None)
    monkeypatch.setattr(runner_cli, "_run_cli_subprocess", lambda *_a, **_kw:
                        subprocess.CompletedProcess(["hb-freehand"], 0, _event(), ""))

    result = runner_cli.run_task_cli(task, cli_command="hb-freehand", artifacts_root=tmp_path)

    assert result.passed is True
    assert result.agent_steps == 2
    assert result.agent_total_tokens == 40
    assert result.execution_history[-1]["freehand"]["response_models"] == ["test-model:build"]
    assert result.execution_history[-1]["freehand"]["reasoning_level"] == "default"


def test_freehand_missing_terminal_is_infrastructure_not_model_failure(monkeypatch, tmp_path: Path):
    def should_not_verify(_ws):
        raise AssertionError("invalid native run must not reach verifier")

    task = Task("task_fake_freehand", "FreeHand", "Solve", should_not_verify)
    monkeypatch.setattr(runner_cli, "_load_env_from_dotenv", lambda: None)
    monkeypatch.setattr(runner_cli, "_subprocess_env_with_token", lambda: None)
    monkeypatch.setattr(runner_cli, "_run_cli_subprocess", lambda *_a, **_kw:
                        subprocess.CompletedProcess(["hb-freehand"], 0, "", ""))

    result = runner_cli.run_task_cli(task, cli_command="hb-freehand", artifacts_root=tmp_path)

    assert result.passed is False
    assert result.failure_kind == "infrastructure"
    assert "terminal event" in result.error

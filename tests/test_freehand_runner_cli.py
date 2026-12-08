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


def test_freehand_high_wrapper_retains_retryable_provider_failure(monkeypatch, tmp_path: Path):
    from harness_bench.runner import results_to_payload

    def should_not_verify(_ws):
        raise AssertionError("provider failure must not reach verifier")

    task = Task("task_fake_freehand_high", "FreeHand high", "Solve", should_not_verify)
    monkeypatch.setattr(runner_cli, "_load_env_from_dotenv", lambda: None)
    monkeypatch.setattr(runner_cli, "_subprocess_env_with_token", lambda: None)
    terminal = _event(
        status="error", native_exit_code=1, stats={"agent_llm_calls": 0},
        response_models=[], failure_kind="infrastructure", retryable=True,
        message="Provider HTTP 502", reasoning_effort="high",
    )
    monkeypatch.setattr(runner_cli, "_run_cli_subprocess", lambda *_a, **_kw:
                        subprocess.CompletedProcess(["hb-freehand-high"], 1, terminal, ""))

    result = runner_cli.run_task_cli(
        task, cli_command="hb-freehand-high", transient_retries=0, artifacts_root=tmp_path,
    )

    assert result.passed is False
    assert result.failure_kind == "infrastructure"
    assert result.error == "Provider HTTP 502"
    assert result.execution_history[-1]["freehand"]["reasoning_level"] == "high"
    assert results_to_payload([result])["measurement_valid"] is False


def test_freehand_timeout_retains_only_persisted_native_metrics(monkeypatch, tmp_path: Path):
    """A timed-out in-flight tool must not be added to the native snapshot."""
    from harness_bench.runner import results_to_payload

    def should_not_verify(_workspace):
        raise AssertionError("timed-out FreeHand execution must remain a fail")

    task = Task("task_fake_freehand_timeout", "FreeHand timeout", "Solve", should_not_verify)
    monkeypatch.setattr(runner_cli, "_load_env_from_dotenv", lambda: None)
    monkeypatch.setattr(runner_cli, "_subprocess_env_with_token", lambda: None)

    def fake_sandbox(argv, *, home, **_kwargs):
        session = home / ".freehand-hbf" / "freehand-session"
        (session / ".state").mkdir(parents=True)
        (session / "log").mkdir()
        (session / ".state" / "meta.json").write_text(json.dumps({
            "status": "running", "model_calls": 3, "tool_calls": 7,
            "bash_calls": 5, "input_tokens": 100, "output_tokens": 20,
        }))
        # The next tool was dispatched but not included in the last completed
        # native snapshot. Counting journal dispatches here would overstate steps.
        (session / "log" / "journal.jsonl").write_text(
            json.dumps({"kind": "tool_call", "tool": "bash"}) + "\n"
        )
        return argv

    def fake_run(argv, *, timeout, **_kwargs):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(runner_cli, "sandbox_argv", fake_sandbox)
    monkeypatch.setattr(runner_cli, "_run_cli_subprocess", fake_run)
    result = runner_cli.run_task_cli(
        task, cli_command="hb-freehand", isolation="bwrap", artifacts_root=tmp_path,
    )

    assert result.passed is False
    assert result.failure_kind == "timeout"
    assert result.agent_steps == result.agent_tool_calls == 7
    assert result.agent_shell_commands == 5
    assert result.agent_llm_calls == 3
    assert result.agent_input_tokens == 100
    assert result.agent_output_tokens == 20
    assert result.agent_total_tokens == 120
    entry = result.execution_history[-1]
    assert entry["agent_timed_out"] is True
    assert entry["freehand_timeout_metrics"] == "native_meta_snapshot_lower_bound"
    assert "freehand" not in entry
    assert (
        Path(entry["execution"])
        / "private_state/1/.freehand-hbf/freehand-session/.state/meta.json"
    ).is_file()

    payload = results_to_payload([result])
    assert payload["measurement_valid"] is True
    assert payload["passed"] == 0
    assert payload["steps"] == 7
    assert payload["tokens"] == 120
    assert payload["step_metric_coverage"] == payload["token_metric_coverage"] == 1

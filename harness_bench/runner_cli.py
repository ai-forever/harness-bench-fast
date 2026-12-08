"""Drive each benchmark task through an external CLI agent.

The default GigaChat runner builds an in-process `deepagents` agent. This
module is the alternative: for each task we shell out to a CLI agent (e.g.
`free-code` / Claude Code CLI) inside a fresh temp workspace, then run the
same verifier against the resulting files. That gives us an apples-to-apples
score for "what fraction of the bench would this CLI solve" without changing
the task set.

The CLI command is configurable, defaulting to:

    free-code -p --model haiku --dangerously-skip-permissions <prompt>

The prompt is passed as the last positional argument. We always set `cwd` to
the per-task temp directory and `--add-dir` is not needed because the CLI
defaults to operating on its own cwd.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import quote, urlsplit

from harness_bench.cli_artifacts import new_execution, record_execution
from harness_bench.cli_isolation import bind_fds, sandbox_argv, validate_trusted_runtime_paths
from harness_bench.core import Task, effective_task_timeout
from harness_bench.native_capture import DiskOutput, metric_document, output_lines
from harness_bench.runner import (
    TaskRun,
    _add_usage_counts,
    _load_env_from_dotenv,
    _mark_attempt,
    _one_line_detail,
    _pending_task_attempts,
    _resume_results,
    _task_attempt_label,
    _task_attempt_label_for,
    _task_sort_key,
    _write_interrupted_results_json,
    _write_partial_results_json,
    load_results_json,
    normalize_json_output_path,
    summarize,
)
from harness_bench.runtime_limits import DEFAULT_TASK_TIMEOUT_SECONDS
from harness_bench.tasks import ALL_TASKS, get_task

DEFAULT_CLI_COMMAND = (
    "free-code -p --model haiku --dangerously-skip-permissions"
)
"""Default CLI invocation. The prompt is appended as the final argument."""

DEFAULT_TIMEOUT_SECONDS = DEFAULT_TASK_TIMEOUT_SECONDS
"""Sanitary per-task timeout in seconds; longer task floors still apply."""

_TRANSIENT_ERROR_PATTERN = re.compile(
    r"(?:"
    # HTTP 4xx / 5xx
    r"(?:status|HTTP(?:/\d(?:\.\d)?)?)\s*[:=]?\s*(?:429|5\d\d)"
    # Node.js / libuv socket errors
    r"|ECONN(?:RESET|REFUSED|ABORTED)"
    r"|ETIMEDOUT|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|EPIPE"
    # TLS / socket disconnects
    r"|socket hang up"
    r"|socket disconnected"
    r"|TLS\s+(?:connection|handshake)"
    # Generic transport blips
    r"|connection\s+(?:refused|reset|timed out|terminated|closed)"
    r"|network\s+(?:error|timeout|unreachable)"
    r"|request\s+(?:failed|timeout|aborted)"
    r"|streaming\s+request\s+failed"
    r"|fetch\s+failed"
    r")",
    re.IGNORECASE,
)
"""Detect a transient network / HTTP error in subprocess stderr/stdout.

Captures both HTTP-level 4xx/5xx and transport-level failures (TLS handshake
aborts, socket disconnects, libuv error codes) so we retry every error that
isn't actually a model-quality issue.
"""

DEFAULT_TRANSIENT_RETRIES = 5
"""How many times to retry the CLI on a transient HTTP error before giving up."""

_BACKOFF_SCHEDULE = (30, 60, 120, 240, 300)
"""Progressive backoff (seconds) between successive retries.

The IFT GigaChat endpoint applies multi-minute IP throttles, so short
exponential backoffs (1-32s) don't outlive a single lockout window. This
schedule waits for the IP to be unblocked before the next attempt.
"""

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
"""Per-token-URL cache of (access_token, expires_at_unix_seconds)."""

_CLEANUP_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0, 2.0)
"""Short retry window for Windows temp-dir cleanup races / stale handles."""

_PROCESS_TREE_SHUTDOWN_TIMEOUT = 10
"""Seconds to wait for pipes to close after killing a timed-out CLI tree."""

_INTERRUPT_SHUTDOWN_GRACE_SECONDS = 2.0
"""Seconds to wait after Ctrl-C TERM before force-killing active CLI trees."""

_ACTIVE_PROCESS_LOCK = threading.Lock()
_ACTIVE_PROCESSES: set[subprocess.Popen[str]] = set()
"""CLI subprocesses currently owned by worker threads."""

_STOP_REQUESTED = threading.Event()
"""Set when the main runner is interrupted so worker retries/backoffs stop."""

_AGENT_METRIC_KEYS = (
    "agent_steps",
    "agent_tool_calls",
    "agent_shell_commands",
    "agent_events",
    "agent_llm_calls",
    "agent_input_tokens",
    "agent_output_tokens",
    "agent_total_tokens",
)
"""Per-task effort metrics written to result JSON when a parser recognizes a run."""


def _is_strands_print_command(argv: list[str]) -> bool:
    """Recognize the official CLI, not agent text mentioning its name."""
    return bool(argv and Path(argv[0]).name in {"strands", "strands.cmd"}
                and any(arg in {"-p", "--print"} for arg in argv[1:]))


def _strands_print_usage(stdout: str | bytes | None) -> tuple[dict[str, int], bool]:
    """Read only the final usage footer emitted by official CLI print mode.

    CLI 0.1.4 prints no reliable aggregate step/tool counts or response model
    identity. Keep these metrics absent rather than counting transcript text.
    """
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    lines = (stdout or "").rstrip().splitlines()
    match = re.fullmatch(
        r"(?P<total>\d+) tokens(?P<incomplete> so far; background usage incomplete)?  "
        r"\((?:(?P<input>\d+) in / (?P<output>\d+) out|input/output split unavailable)"
        r"(?: / \d+ cached: \d+w \d+r)?\)",
        lines[-1] if lines else "",
    )
    if not match:
        return {}, False
    stats = {"agent_total_tokens": int(match["total"])}
    if match["input"] is not None:
        stats.update(agent_input_tokens=int(match["input"]), agent_output_tokens=int(match["output"]))
    return stats, match["incomplete"] is None


def _strands_cli_metadata(argv: list[str]) -> dict:
    """Record explicit CLI identity; saved-profile defaults remain unresolved."""
    flags, assigned = {}, {}
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        key, separator, value = arg.partition("=")
        if key in {"--model", "--effort", "--set"}:
            if not separator:
                index += 1
                value = argv[index] if index < len(argv) else ""
            if key == "--set":
                field, equal, raw = value.partition("=")
                if equal and field in {"model", "effort"}:
                    try:
                        setting = json.loads(raw)
                    except ValueError:
                        setting = raw
                    assigned[field] = setting if isinstance(setting, str) else None
            else:
                flags[key[2:]] = value
        index += 1
    # Dedicated flags override --set, regardless of their argument order.
    model = flags.get("model", assigned.get("model"))
    effort = flags.get("effort", assigned.get("effort"))
    return {"requested_model": model, "reasoning_effort": effort or "default",
            "identity_source": "cli_arguments", "response_model": None}


def _strands_provider_error(result: subprocess.CompletedProcess[str]) -> str | None:
    """Normalize the official CLI's top-level SDK errors for existing retries."""
    if result.returncode == 0:
        return None
    match = re.search(r"^error: (\d{3})\b", result.stderr or "", re.MULTILINE)
    if match and 400 <= int(match[1]) <= 599:
        return f"HTTP status {match[1]}"
    if re.search(r"^error: Connection error\.", result.stderr or "", re.MULTILINE):
        return "network error"
    if re.search(r"^error: Request timed out\.", result.stderr or "", re.MULTILINE):
        return "request timeout"
    if re.search(r"^error: Stream ended without completing a message\s*$", result.stderr or "", re.MULTILINE):
        return "streaming request failed: Stream ended without completing a message"
    return None


def _is_opencode_run_command(argv: list[str]) -> bool:
    if len(argv) < 2:
        return False
    return Path(argv[0]).name == "opencode" and argv[1] == "run"


def _argv_for_workspace(argv: list[str], workspace: Path) -> list[str]:
    """Return argv with an explicit workspace argument when the CLI needs one."""
    if not _is_opencode_run_command(argv):
        return list(argv)
    if any(arg == "--dir" or arg.startswith("--dir=") for arg in argv):
        return list(argv)
    return [*argv, "--dir", str(workspace)]


def _is_codex_exec_command(argv: list[str]) -> bool:
    """Return whether argv launches `codex exec` or its short alias."""
    if not argv:
        return False
    executable = Path(argv[0]).name
    return executable == "codex" and len(argv) > 1 and argv[1] in ("exec", "e")


def _ensure_codex_json_events(argv: list[str]) -> list[str]:
    """Ask Codex exec for JSONL events so runner metrics can count steps."""
    if not _is_codex_exec_command(argv) or "--json" in argv:
        return argv
    return [*argv[:2], "--json", *argv[2:]]


def _is_claude_print_command(argv: list[str]) -> bool:
    if not argv:
        return False
    executable = Path(argv[0]).name
    return executable == "claude" and any(arg in ("-p", "--print") for arg in argv)


def _is_gemini_prompt_command(argv: list[str]) -> bool:
    if not argv:
        return False
    executable = Path(argv[0]).name
    return executable == "gemini" and any(
        arg in ("-p", "--prompt") or arg.startswith("--prompt=") for arg in argv
    )


def _is_grok_single_command(argv: list[str]) -> bool:
    if not argv:
        return False
    executable = Path(argv[0]).name
    return executable == "grok" and any(
        arg in ("-p", "--single") or arg.startswith("--single=") for arg in argv
    )


def _argv_with_output_format(
    argv: list[str],
    output_format: str,
    *,
    insert_before: tuple[str, ...] = (),
) -> list[str]:
    """Return argv with --output-format set without mutating the caller's list."""
    result = list(argv)
    for i, arg in enumerate(result):
        if arg in ("--output-format", "-o"):
            if i + 1 < len(result):
                result[i + 1] = output_format
                return result
            return [*result, output_format]
        if arg.startswith("--output-format="):
            result[i] = f"--output-format={output_format}"
            return result
        if arg.startswith("-o="):
            result[i] = f"-o={output_format}"
            return result

    insert_at = len(result)
    for i, arg in enumerate(result):
        if arg in insert_before:
            insert_at = i
            break
    return [*result[:insert_at], "--output-format", output_format, *result[insert_at:]]


def _ensure_claude_verbose(argv: list[str]) -> list[str]:
    result = [
        "--verbose" if arg in ("—verbose", "–verbose") else arg
        for arg in argv
    ]
    if "--verbose" in result:
        return result
    return [*result, "--verbose"]


def _ensure_claude_json_events(argv: list[str]) -> list[str]:
    """Ask Claude Code for stream-json events when it is used in print mode."""
    if not _is_claude_print_command(argv):
        return argv
    argv = _argv_with_output_format(argv, "stream-json")
    return _ensure_claude_verbose(argv)


def _ensure_gemini_json_events(argv: list[str]) -> list[str]:
    """Ask Gemini CLI for stream-json events when it is used in prompt mode."""
    if not _is_gemini_prompt_command(argv):
        return argv
    return _argv_with_output_format(
        argv,
        "stream-json",
        insert_before=("-p", "--prompt"),
    )


def _ensure_grok_json_events(argv: list[str]) -> list[str]:
    """Ask Grok Build for JSONL events while keeping its prompt flag last."""
    if not _is_grok_single_command(argv):
        return argv
    return _argv_with_output_format(
        argv,
        "streaming-json",
        insert_before=("-p", "--single"),
    )


def _ensure_cli_json_events(argv: list[str]) -> list[str]:
    """Enable machine-readable CLI output for CLIs that expose it."""
    argv = _ensure_codex_json_events(argv)
    argv = _ensure_claude_json_events(argv)
    argv = _ensure_gemini_json_events(argv)
    return _ensure_grok_json_events(argv)


def _iter_json_payloads(stdout: str):
    """Read events one at a time; never retain a list of the transcript."""
    found = False
    for line in output_lines(stdout):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            found = True
            yield payload
    if found:
        return
    # Pretty-printed single JSON objects remain supported within the bounded
    # diagnostic window; JSONL is streamed from the complete artifact above.
    try:
        payload = json.loads(stdout.strip())
    except json.JSONDecodeError:
        return
    if isinstance(payload, dict):
        yield payload
    elif isinstance(payload, list):
        yield from (item for item in payload if isinstance(item, dict))


def _add_metric_count(stats: dict[str, int], key: str, value: object) -> None:
    parsed = _int_or_none(value)
    if parsed is not None:
        stats[key] = stats.get(key, 0) + parsed


def _set_metric_max(stats: dict[str, int], key: str, value: object) -> None:
    parsed = _int_or_none(value)
    if parsed is not None:
        stats[key] = max(stats.get(key, 0), parsed)


def _usage_stats_from_mapping(usage: object) -> dict[str, int]:
    stats: dict[str, int] = {}
    if not isinstance(usage, dict):
        return stats

    _add_usage_counts(stats, usage)

    if "agent_input_tokens" not in stats:
        for key in ("inputTokens", "promptTokenCount", "prompt_token_count"):
            if key in usage:
                _add_metric_count(stats, "agent_input_tokens", usage[key])
                break
    if "agent_output_tokens" not in stats:
        for key in ("outputTokens", "candidatesTokenCount", "candidates_token_count"):
            if key in usage:
                _add_metric_count(stats, "agent_output_tokens", usage[key])
                break

    for key in ("totalTokens", "totalTokenCount", "total_token_count"):
        if key in usage:
            parsed = _int_or_none(usage[key])
            if parsed is not None:
                stats["agent_total_tokens"] = parsed
                break

    return stats


def _merge_metric_counts(stats: dict[str, int], extra: dict[str, int]) -> None:
    for key, value in extra.items():
        stats[key] = stats.get(key, 0) + value


def _with_default_agent_metrics(stats: dict[str, int]) -> dict[str, int]:
    return {key: stats.get(key, 0) for key in _AGENT_METRIC_KEYS}


def _tool_name_is_shell(name: object) -> bool:
    if not isinstance(name, str):
        return False
    return name.lower() in {
        "bash",
        "shell",
        "run_shell_command",
        "run_terminal_command",
        "execute_shell_command",
    }


def _grok_session_updates_path(workspace: Path, session_id: str) -> Path | None:
    """Locate Grok's persisted ACP updates for a completed workspace session."""
    grok_home = Path(os.getenv("GROK_HOME", Path.home() / ".grok")).expanduser()
    candidates: list[Path] = []
    for workspace_variant in (workspace.resolve(), workspace.absolute()):
        encoded_cwd = quote(str(workspace_variant), safe="")
        candidate = grok_home / "sessions" / encoded_cwd / session_id / "updates.jsonl"
        if candidate not in candidates:
            candidates.append(candidate)
    return next((path for path in candidates if path.is_file()), None)


def _grok_session_tool_stats(
    *,
    workspace: Path | None,
    session_id: str,
) -> tuple[int, int]:
    """Return unique tool calls and shell calls from a persisted Grok session."""
    if workspace is None:
        return 0, 0
    updates_path = _grok_session_updates_path(workspace, session_id)
    if updates_path is None:
        return 0, 0

    try:
        payloads = _iter_json_payloads(DiskOutput(updates_path))
    except OSError:
        return 0, 0

    tool_call_ids: set[str] = set()
    shell_call_ids: set[str] = set()
    anonymous_tool_calls = 0
    anonymous_shell_calls = 0
    for payload in payloads:
        if payload.get("method") != "session/update":
            continue
        params = payload.get("params")
        if not isinstance(params, dict):
            continue
        update = params.get("update")
        if not isinstance(update, dict) or update.get("sessionUpdate") != "tool_call":
            continue

        tool_call_id = update.get("toolCallId")
        meta = update.get("_meta")
        tool_meta = meta.get("x.ai/tool") if isinstance(meta, dict) else None
        tool_name: object = update.get("title")
        tool_kind: object = None
        if isinstance(tool_meta, dict):
            tool_name = tool_meta.get("name") or tool_name
            tool_kind = tool_meta.get("kind")
        is_shell = tool_kind == "execute" or _tool_name_is_shell(tool_name)

        if isinstance(tool_call_id, str) and tool_call_id:
            tool_call_ids.add(tool_call_id)
            if is_shell:
                shell_call_ids.add(tool_call_id)
        else:
            anonymous_tool_calls += 1
            if is_shell:
                anonymous_shell_calls += 1

    return (
        len(tool_call_ids) + anonymous_tool_calls,
        len(shell_call_ids) + anonymous_shell_calls,
    )


def _grok_json_event_stats(
    stdout: str,
    *,
    workspace: Path | None = None,
) -> dict[str, int] | None:
    """Extract Grok Build metrics from streaming-json and its saved session."""
    payloads = _iter_json_payloads(stdout)
    end_payload: dict[str, object] | None = None
    for payload in payloads:
        if (
            payload.get("type") == "end"
            and isinstance(payload.get("sessionId"), str)
            and any(key in payload for key in ("usage", "modelUsage", "num_turns"))
        ):
            end_payload = payload
    if end_payload is None:
        return None

    grok_event_types = {
        "thought",
        "text",
        "tool_call",
        "tool_result",
        "error",
        "end",
    }
    events = sum(1 for payload in _iter_json_payloads(stdout) if payload.get("type") in grok_event_types)
    session_id = end_payload["sessionId"]
    assert isinstance(session_id, str)
    tool_calls, shell_commands = _grok_session_tool_stats(
        workspace=workspace,
        session_id=session_id,
    )

    stats = {
        "agent_steps": tool_calls,
        "agent_tool_calls": tool_calls,
        "agent_shell_commands": shell_commands,
        "agent_events": events,
    }

    usage = end_payload.get("usage")
    usage_stats = _usage_stats_from_mapping(usage)
    stats.update(usage_stats)

    llm_calls = 0
    model_usage = end_payload.get("modelUsage")
    if isinstance(model_usage, dict):
        for model_stats in model_usage.values():
            if isinstance(model_stats, dict):
                llm_calls += _int_or_none(model_stats.get("modelCalls")) or 0
    if not llm_calls:
        llm_calls = _int_or_none(end_payload.get("num_turns")) or 0
    stats["agent_llm_calls"] = llm_calls
    return _with_default_agent_metrics(stats)


def _claude_tool_use_names(content: object) -> list[str]:
    if not isinstance(content, list):
        return []
    names: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") != "tool_use":
            continue
        name = part.get("name")
        if isinstance(name, str):
            names.append(name)
    return names


def _looks_like_claude_payload(payload: dict[str, object]) -> bool:
    payload_type = payload.get("type")
    if any(key in payload for key in ("totalToolUseCount", "totalTokens", "toolStats")):
        return True
    if payload_type == "assistant":
        return isinstance(payload.get("message"), dict) or "message" in payload
    if payload_type == "user":
        return isinstance(payload.get("message"), dict)
    if payload_type == "system":
        return "subtype" in payload or "session_id" in payload
    if payload_type == "result":
        return "stats" not in payload and any(
            key in payload
            for key in (
                "subtype",
                "is_error",
                "num_turns",
                "duration_ms",
                "duration_api_ms",
                "total_cost_usd",
                "usage",
            )
        )
    return False


def _claude_json_event_stats(stdout: str) -> dict[str, int] | None:
    """Extract effort metrics from Claude Code JSON / stream-json output."""
    payloads = _iter_json_payloads(stdout)
    if not payloads:
        return None

    saw_claude_event = False
    events = 0
    tool_calls = 0
    shell_commands = 0
    llm_calls = 0
    stream_usage_stats: dict[str, int] = {}
    result_usage_stats: dict[str, int] = {}
    result_tool_calls: int | None = None
    result_shell_commands: int | None = None

    for payload in payloads:
        payload_type = payload.get("type")
        if not _looks_like_claude_payload(payload):
            continue

        saw_claude_event = True
        events += 1

        if payload_type == "assistant":
            llm_calls += 1
            message = payload.get("message")
            if isinstance(message, dict):
                _merge_metric_counts(
                    stream_usage_stats,
                    _usage_stats_from_mapping(message.get("usage")),
                )
                names = _claude_tool_use_names(message.get("content"))
            else:
                names = _claude_tool_use_names(payload.get("content"))
            tool_calls += len(names)
            shell_commands += sum(1 for name in names if _tool_name_is_shell(name))
        elif payload_type == "result":
            _set_metric_max(result_usage_stats, "agent_total_tokens", payload.get("totalTokens"))
            turns = _int_or_none(payload.get("num_turns"))
            if turns is not None:
                llm_calls = max(llm_calls, turns)

        _merge_metric_counts(
            result_usage_stats,
            _usage_stats_from_mapping(payload.get("usage")),
        )
        _set_metric_max(result_usage_stats, "agent_total_tokens", payload.get("totalTokens"))

        total_tool_use_count = _int_or_none(payload.get("totalToolUseCount"))
        if total_tool_use_count is not None:
            result_tool_calls = max(result_tool_calls or 0, total_tool_use_count)
        tool_stats = payload.get("toolStats")
        if isinstance(tool_stats, dict):
            bash_count = _int_or_none(tool_stats.get("bashCount"))
            if bash_count is not None:
                result_shell_commands = max(result_shell_commands or 0, bash_count)

    if not saw_claude_event:
        return None

    if result_tool_calls is not None:
        tool_calls = max(tool_calls, result_tool_calls)
    if result_shell_commands is not None:
        shell_commands = max(shell_commands, result_shell_commands)

    stats = {
        "agent_steps": tool_calls,
        "agent_tool_calls": tool_calls,
        "agent_shell_commands": shell_commands,
        "agent_events": events,
    }
    if llm_calls:
        stats["agent_llm_calls"] = llm_calls

    token_stats = stream_usage_stats or result_usage_stats
    if result_usage_stats.get("agent_total_tokens", 0) > token_stats.get(
        "agent_total_tokens",
        0,
    ):
        token_stats = {
            **token_stats,
            "agent_total_tokens": result_usage_stats["agent_total_tokens"],
        }
    stats.update(token_stats)
    return _with_default_agent_metrics(stats)


def _gemini_json_event_stats(stdout: str) -> dict[str, int] | None:
    """Extract effort metrics from Gemini CLI JSON / stream-json output."""
    payloads = _iter_json_payloads(stdout)
    if not payloads:
        return None

    saw_gemini_event = False
    events = 0
    tool_calls = 0
    shell_commands = 0
    llm_calls = 0
    result_stats: dict[str, int] = {}

    for payload in payloads:
        payload_type = payload.get("type")
        looks_gemini = payload_type in {
            "init",
            "message",
            "tool_use",
            "tool_result",
            "error",
            "result",
        } or "stats" in payload
        if not looks_gemini:
            continue

        saw_gemini_event = True
        events += 1

        if payload_type == "message" and payload.get("role") == "assistant":
            llm_calls += 1
        elif payload_type == "tool_use":
            tool_calls += 1
            if _tool_name_is_shell(payload.get("tool_name") or payload.get("name")):
                shell_commands += 1

        stats_payload = payload.get("stats")
        if isinstance(stats_payload, dict):
            _merge_metric_counts(
                result_stats,
                _usage_stats_from_mapping(stats_payload),
            )
            _set_metric_max(result_stats, "agent_steps", stats_payload.get("tool_calls"))
            _set_metric_max(
                result_stats,
                "agent_tool_calls",
                stats_payload.get("tool_calls"),
            )

    if not saw_gemini_event:
        return None

    tool_calls = max(tool_calls, result_stats.get("agent_tool_calls", 0))
    stats = {
        "agent_steps": max(tool_calls, result_stats.get("agent_steps", 0)),
        "agent_tool_calls": tool_calls,
        "agent_shell_commands": shell_commands,
        "agent_events": events,
    }
    if llm_calls:
        stats["agent_llm_calls"] = llm_calls
    stats.update(result_stats)
    return _with_default_agent_metrics(stats)


def _codex_json_event_stats(stdout: str) -> dict[str, int] | None:
    """Count Codex JSONL action events emitted by `codex exec --json`.

    `agent_steps` counts completed non-message action items, which maps to
    concrete actions such as file edits and shell commands rather than prose
    messages. The raw event count is kept separately for audit/debugging.
    """
    events = 0
    steps = 0
    tool_calls = 0
    shell_commands = 0
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    saw_codex_event = False

    for line in output_lines(stdout):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
            continue
        if payload["type"] not in {
            "thread.started",
            "turn.started",
            "turn.completed",
            "turn.failed",
            "item.started",
            "item.completed",
            "error",
        }:
            continue
        saw_codex_event = True
        events += 1
        if payload["type"] == "turn.completed":
            usage_stats: dict[str, int] = {}
            _add_usage_counts(usage_stats, payload.get("usage"))
            input_tokens += usage_stats.get("agent_input_tokens", 0)
            output_tokens += usage_stats.get("agent_output_tokens", 0)
            total_tokens += usage_stats.get("agent_total_tokens", 0)
            continue
        if payload["type"] != "item.completed":
            continue
        item = payload.get("item")
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "agent_message":
            continue
        steps += 1
        if item_type == "command_execution":
            shell_commands += 1
        else:
            tool_calls += 1

    if not saw_codex_event:
        return None
    result = {
        "agent_steps": steps,
        "agent_tool_calls": tool_calls,
        "agent_shell_commands": shell_commands,
        "agent_events": events,
    }
    if input_tokens:
        result["agent_input_tokens"] = input_tokens
    if output_tokens:
        result["agent_output_tokens"] = output_tokens
    if total_tokens:
        result["agent_total_tokens"] = total_tokens
    return _with_default_agent_metrics(result)


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _mini_swe_agent_traj_candidates(workspace: Path) -> list[Path]:
    """Return possible mini-SWE-agent trajectory paths for a task workspace."""
    candidates = [workspace / "mini-swe-agent.traj.json"]
    configured = os.getenv("MSWEA_OUTPUT_PATH")
    if configured:
        configured_path = Path(configured)
        if not configured_path.is_absolute():
            configured_path = workspace / configured_path
        if configured_path not in candidates:
            candidates.append(configured_path)
    return candidates


def _mini_swe_agent_traj_stats(workspace: Path | None) -> dict[str, int] | None:
    """Extract effort metrics from a mini-SWE-agent trajectory JSON file."""
    if workspace is None:
        return None

    payload = None
    for path in _mini_swe_agent_traj_candidates(workspace):
        if not path.exists():
            continue
        try:
            payload = metric_document(path)
        except (OSError, json.JSONDecodeError):
            return None
        break
    if not isinstance(payload, dict):
        return None

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None

    stats: dict[str, int] = {"agent_events": len(messages)}
    info = payload.get("info")
    if isinstance(info, dict):
        model_stats = info.get("model_stats")
        if isinstance(model_stats, dict):
            api_calls = _int_or_none(model_stats.get("api_calls"))
            if api_calls is not None:
                stats["agent_llm_calls"] = api_calls

    steps = 0
    tool_calls = 0
    shell_commands = 0
    llm_calls = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        llm_calls += 1
        extra = message.get("extra")
        if not isinstance(extra, dict):
            continue
        actions = extra.get("actions")
        if isinstance(actions, list):
            steps += len(actions)
            tool_calls += len(actions)
            shell_commands += sum(
                1
                for action in actions
                if isinstance(action, dict) and isinstance(action.get("command"), str)
            )
        response = extra.get("response")
        if isinstance(response, dict):
            _add_usage_counts(stats, response.get("usage"))
            _add_usage_counts(stats, response.get("usage_metadata"))

    if steps:
        stats["agent_steps"] = steps
    if tool_calls:
        stats["agent_tool_calls"] = tool_calls
    if shell_commands:
        stats["agent_shell_commands"] = shell_commands
    stats.setdefault("agent_llm_calls", llm_calls)
    return stats


_OUROBOROS_RESULT_FILENAME = ".ouroboros_result.json"


def _ouroboros_result_stats(workspace: Path | None) -> dict[str, int] | None:
    """Extract effort metrics from an Ouroboros ``--result-json-out`` file.

    The Ouroboros CLI is a client/server agent whose stdout is only the final
    answer text, so token/round counts live in the machine-readable result JSON
    it writes into the task workspace. ``loop_outcome.usage`` is cumulative
    across all rounds (prompt/completion tokens and the round count)."""
    if workspace is None:
        return None
    path = workspace / _OUROBOROS_RESULT_FILENAME
    if not path.is_file():
        return None
    try:
        payload = metric_document(path)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    usage: object = None
    loop_outcome = payload.get("loop_outcome")
    if isinstance(loop_outcome, dict) and isinstance(loop_outcome.get("usage"), dict):
        usage = loop_outcome["usage"]
    elif isinstance(payload.get("usage"), dict):
        usage = payload["usage"]
    else:
        # Some result shapes surface the counters at the top level.
        usage = payload
    if not isinstance(usage, dict):
        return None

    prompt_tokens = _int_or_none(usage.get("prompt_tokens"))
    completion_tokens = _int_or_none(usage.get("completion_tokens"))
    if prompt_tokens is None and completion_tokens is None:
        return None

    stats: dict[str, int] = {}
    if prompt_tokens is not None:
        stats["agent_input_tokens"] = prompt_tokens
    if completion_tokens is not None:
        stats["agent_output_tokens"] = completion_tokens
    total_tokens = _int_or_none(usage.get("total_tokens"))
    if total_tokens is None:
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)
    stats["agent_total_tokens"] = total_tokens

    rounds = _int_or_none(usage.get("total_rounds"))
    if rounds is not None:
        stats["agent_steps"] = rounds
        stats["agent_llm_calls"] = rounds

    trace_refs = (loop_outcome or {}).get("trace_refs") if isinstance(loop_outcome, dict) else None
    if isinstance(trace_refs, dict):
        llm_call_refs = trace_refs.get("llm_call_refs")
        if isinstance(llm_call_refs, list) and llm_call_refs:
            stats["agent_llm_calls"] = len(llm_call_refs)

    return _with_default_agent_metrics(stats)


def _pi_session_stats(workspace: Path | None) -> dict[str, int] | None:
    """Extract effort metrics from a pi coding agent session file (JSONL).

    The pi coding agent CLI writes a JSONL session per run. When invoked
    with ``--session-dir ./.pi/sessions`` the file lands in the task workspace,
    with one JSON object per line:
      - ``{"type":"message","message":{"role":"assistant", ...}}`` carries
        ``usage`` (``input``/``output``/``cacheRead``/``cacheWrite``/
        ``totalTokens``) and ``content`` items with ``type:"toolCall"``
        (``name`` + ``arguments.command`` for bash).
      - ``{"type":"message","message":{"role":"toolResult", ...}}`` mirrors
        tool execution but carries no usage, so we skip it for counting.
    Q: Why is the magic path .pi/sessions used?
    A: Because some tasks check that the secret has not been landed to disk by scanning
       top level files of the workspace. But they skip agents' special subdirectories.
    """
    if workspace is None:
        return None

    candidates: list[Path] = []
    try:
        candidates = sorted(workspace.glob("./.pi/sessions/*.jsonl"))
    except OSError:
        return None
    if not candidates:
        return None

    stats: dict[str, int] = {}
    assistant_messages = 0
    tool_calls = 0
    shell_commands = 0
    llm_calls = 0
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0

    for path in candidates:
        try:
            payloads = _iter_json_payloads(DiskOutput(path))
        except OSError:
            continue
        for payload in payloads:
            if payload.get("type") != "message":
                continue
            message = payload.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role != "assistant":
                continue
            assistant_messages += 1
            llm_calls += 1

            usage = message.get("usage")
            if isinstance(usage, dict):
                usage_stats = _pi_usage_stats(usage)
                input_tokens += usage_stats.get("agent_input_tokens", 0)
                output_tokens += usage_stats.get("agent_output_tokens", 0)
                total_tokens += usage_stats.get("agent_total_tokens", 0)

            content = message.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "toolCall":
                    continue
                tool_calls += 1
                name = part.get("name")
                if isinstance(name, str) and _tool_name_is_shell(name):
                    shell_commands += 1

    if not assistant_messages:
        return None

    stats["agent_steps"] = tool_calls
    stats["agent_tool_calls"] = tool_calls
    stats["agent_shell_commands"] = shell_commands
    stats["agent_llm_calls"] = llm_calls
    stats["agent_events"] = assistant_messages
    if input_tokens or output_tokens:
        stats["agent_input_tokens"] = input_tokens
        stats["agent_output_tokens"] = output_tokens
        stats["agent_total_tokens"] = total_tokens
    return _with_default_agent_metrics(stats)


def _pi_usage_stats(usage: dict[str, object]) -> dict[str, int]:
    """Map a pi session ``usage`` object to harness agent_* metrics.

    pi reports ``input`` as fresh (non-cached) prompt tokens, ``output`` as
    completion tokens, and ``cacheRead``/``cacheWrite`` separately. To match
    the harness convention that ``input_tokens`` reflects the real context
    size (Anthropic-style cache folding), fold cache reads into input and
    recompute total from the parts.
    """
    stats: dict[str, int] = {}
    input_tokens = _int_or_none(usage.get("input")) or 0
    output_tokens = _int_or_none(usage.get("output")) or 0
    cache_read = _int_or_none(usage.get("cacheRead")) or 0
    cache_write = _int_or_none(usage.get("cacheWrite")) or 0
    stats["agent_input_tokens"] = input_tokens + cache_read + cache_write
    stats["agent_output_tokens"] = output_tokens
    stats["agent_total_tokens"] = input_tokens + output_tokens + cache_read + cache_write
    return stats


def _task_run_with_cli_stats(
    *,
    task_id: str,
    passed: bool,
    message: str,
    elapsed_seconds: float,
    result: subprocess.CompletedProcess[str] | None,
    error: str | None = None,
    workspace: Path | None = None,
    stats_workspace: Path | None = None,
    cli_stats: dict | None = None,
) -> TaskRun:
    native = _deepagents_worker_result(result.stdout or "") if result is not None else None
    stats = cli_stats if cli_stats is not None else ({key: value for key, value in native.get("stats", {}).items() if key.startswith("agent_") and key in TaskRun.__dataclass_fields__} if native else None)
    if stats is None and result is not None:
        freehand = _freehand_result(result.stdout or "")
        if freehand is not None:
            stats = freehand["stats"]
    if stats is None:
        stats = _codex_json_event_stats(result.stdout or "") if result is not None else None
    if stats is None and result is not None:
        stats = _claude_json_event_stats(result.stdout or "")
    if stats is None and result is not None:
        stats = _gemini_json_event_stats(result.stdout or "")
    if stats is None and result is not None:
        stats = _grok_json_event_stats(
            result.stdout or "",
            workspace=stats_workspace or workspace,
        )
    if stats is None:
        stats = _ouroboros_result_stats(stats_workspace or workspace)
    if stats is None:
        stats = _mini_swe_agent_traj_stats(stats_workspace or workspace)
    if stats is None:
        stats = _pi_session_stats(stats_workspace or workspace)
    return TaskRun(
        task_id=task_id,
        passed=passed,
        message=message,
        elapsed_seconds=elapsed_seconds,
        error=error,
        workspace=workspace,
        **(stats or {}),
    )


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a CLI process and its children without changing the CLI command.

    ``run-cli`` often launches Windows agents through ``cmd /c`` because the
    real executable can be a ``.cmd`` wrapper. Killing only that immediate
    ``cmd.exe`` leaves the actual agent process alive with inherited stdout /
    stderr handles, so ``communicate()`` can block long after the configured
    per-task timeout. On Windows, ``taskkill /T`` kills the whole tree rooted at
    the wrapper process. On POSIX, start a new process group and terminate that
    group.
    """
    if os.name == "nt":
        subprocess.run(  # noqa: S603,S607 — Windows process-tree cleanup helper
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.kill()


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        subprocess.run(  # noqa: S603,S607 — Windows process-tree cleanup helper
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        proc.kill()


def _process_is_running(proc: subprocess.Popen[str]) -> bool:
    try:
        return proc.poll() is None
    except AttributeError:
        return getattr(proc, "returncode", None) is None


def _register_active_process(proc: subprocess.Popen[str]) -> None:
    with _ACTIVE_PROCESS_LOCK:
        _ACTIVE_PROCESSES.add(proc)


def _unregister_active_process(proc: subprocess.Popen[str]) -> None:
    with _ACTIVE_PROCESS_LOCK:
        _ACTIVE_PROCESSES.discard(proc)


def _terminate_all_active_processes() -> None:
    with _ACTIVE_PROCESS_LOCK:
        procs = list(_ACTIVE_PROCESSES)
    for proc in procs:
        try:
            _terminate_process_tree(proc)
        except Exception:  # noqa: BLE001 — best-effort interrupt cleanup.
            continue
    deadline = time.monotonic() + _INTERRUPT_SHUTDOWN_GRACE_SECONDS
    while time.monotonic() < deadline:
        if all(not _process_is_running(proc) for proc in procs):
            return
        time.sleep(0.05)
    for proc in procs:
        if not _process_is_running(proc):
            continue
        try:
            _kill_process_tree(proc)
        except Exception:  # noqa: BLE001 — best-effort interrupt cleanup.
            continue


def _sleep_interruptibly(seconds: float) -> None:
    if _STOP_REQUESTED.wait(seconds):
        raise KeyboardInterrupt


def _run_cli_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    timeout: int,
    env: dict[str, str] | None,
    capture_directory: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the CLI command with a hard per-task process-tree timeout."""
    creationflags = 0
    start_new_session = False
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        start_new_session = True

    with ExitStack() as capture:
        persistent_capture = capture_directory is not None
        if capture_directory is None:
            capture_directory = type(cwd)(capture.enter_context(TemporaryDirectory(prefix="hbf-output-")))
        stdout_sink = capture.enter_context((capture_directory / "stdout.log").open("wb"))
        stderr_sink = capture.enter_context((capture_directory / "stderr.log").open("wb"))

        def collected():
            out = DiskOutput(capture_directory / "stdout.log", native=True)
            err = DiskOutput(capture_directory / "stderr.log")
            return (out, err) if persistent_capture else (str(out), str(err))
        with bind_fds(argv) as (command, descriptors):
            proc = subprocess.Popen(  # noqa: S603 — trusted local benchmark command
                command,
                cwd=cwd,
                stdout=stdout_sink,
                stderr=stderr_sink,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
                start_new_session=start_new_session,
            **({"pass_fds": descriptors} if descriptors else {}),
            )
        _register_active_process(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=_PROCESS_TREE_SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                stdout, stderr = proc.communicate()
            exc.output, exc.stderr = collected()
            raise
        except BaseException:
            _terminate_process_tree(proc)
            raise
        finally:
            _unregister_active_process(proc)
        # Real Popen has file-backed streams and returns (None, None).
        # Retain synthetic outputs supplied by subprocess test doubles.
        if stdout is None and stderr is None:
            stdout, stderr = collected()
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _cleanup_workspace_keepalive(
    workspace_keepalive: TemporaryDirectory[str],
    *,
    task_id: str,
) -> Path | None:
    """Best-effort cleanup of a per-task temp workspace.

    On Windows, a CLI agent or shell child can keep a file handle/cwd inside the
    workspace for a moment after ``subprocess.run`` returns. ``TemporaryDirectory``
    then raises ``OSError: [WinError 145] The directory is not empty`` and used
    to abort the whole benchmark run after an otherwise completed task. Retry a
    few times, then leave the workspace behind with a warning instead of turning
    cleanup into a harness crash.
    """
    workspace = Path(workspace_keepalive.name)
    last_exc: OSError | None = None
    for attempt, delay in enumerate((0.0, *_CLEANUP_RETRY_DELAYS), start=1):
        if delay:
            gc.collect()
            time.sleep(delay)
        try:
            workspace_keepalive.cleanup()
            return None
        except OSError as exc:
            last_exc = exc
            if attempt <= len(_CLEANUP_RETRY_DELAYS):
                continue

    print(
        f"[WARN] cleanup failed for {task_id} workspace {workspace}: {last_exc}; "
        "leaving it for inspection",
        file=sys.stderr,
    )
    return workspace


def _get_gigachat_access_token() -> str | None:
    """Fetch / refresh a GigaChat IFT access token from `GIGACHAT_TOKEN_URL`.

    Activates only when all of `GIGACHAT_TOKEN_URL`, `GIGACHAT_USER`, and
    `GIGACHAT_PASSWORD` are set in the environment. The IFT endpoint exposes
    `POST /v1/token` with HTTP basic auth (user:password) and replies with
    JSON `{"tok": "<jwt>", "exp": <unix_ms>}`. We cache the token in process
    until 60 seconds before its reported expiry so concurrent task threads
    share one fetch.

    Returns the bearer token on success, or `None` when the env is not set
    up for token-based auth (caller should then leave the subprocess env
    alone). Network errors propagate.
    """
    token_url = os.getenv("GIGACHAT_TOKEN_URL")
    user = os.getenv("GIGACHAT_USER")
    password = os.getenv("GIGACHAT_PASSWORD")
    if not (token_url and user and password):
        return None
    with _TOKEN_LOCK:
        now = time.time()
        cached = _TOKEN_CACHE.get(token_url)
        if cached and cached[1] - 60 > now:
            return cached[0]
        import httpx  # noqa: PLC0415 — lazy: only used when token URL is set

        resp = httpx.post(
            token_url,
            auth=(user, password),
            verify=os.getenv("GIGACHAT_VERIFY_SSL_CERTS", "").lower() not in ("false", "0", "no"),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        tok = data["tok"]
        exp_ms = data.get("exp")
        exp = float(exp_ms) / 1000.0 if exp_ms else now + 600
        _TOKEN_CACHE[token_url] = (tok, exp)
        return tok


def _subprocess_env_with_token() -> dict[str, str] | None:
    """Build a copy of `os.environ` with a fresh `GIGACHAT_ACCESS_TOKEN`.

    Returns `None` when token-based auth is not configured, so the caller
    can fall back to inheriting the parent process env unchanged. When a
    token is available, the returned dict also clears `GIGACHAT_USER` /
    `GIGACHAT_PASSWORD` / `GIGACHAT_CREDENTIALS` so the downstream CLI does
    not try its own OAuth handshake.
    """
    token = _get_gigachat_access_token()
    if not token:
        return None
    env = dict(os.environ)
    env["GIGACHAT_ACCESS_TOKEN"] = token
    for k in ("GIGACHAT_USER", "GIGACHAT_PASSWORD", "GIGACHAT_CREDENTIALS"):
        env.pop(k, None)
    return env


def _get_gigachat_prom_access_token() -> str | None:
    """Fetch / refresh a GigaChat PROM access token via the ngw OAuth gateway.

    Activates only when `GIGACHAT_PROM_CREDENTIALS` is set (base64 of
    `client_id:client_secret`). Optional `GIGACHAT_PROM_AUTH_URL` overrides
    the gateway (default `https://ngw.devices.sberbank.ru:9443/api/v2/oauth`),
    `GIGACHAT_PROM_SCOPE` overrides the scope (default `GIGACHAT_API_PERS`).
    Cached per-AUTH_URL until 60s before expiry like the IFT helper.

    Returns the bearer token on success, or `None` when PROM env is not
    configured.
    """
    creds = os.getenv("GIGACHAT_PROM_CREDENTIALS")
    if not creds:
        return None
    auth_url = os.getenv(
        "GIGACHAT_PROM_AUTH_URL",
        "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
    )
    scope = os.getenv("GIGACHAT_PROM_SCOPE", "GIGACHAT_API_PERS")
    with _TOKEN_LOCK:
        now = time.time()
        cached = _TOKEN_CACHE.get(auth_url)
        if cached and cached[1] - 60 > now:
            return cached[0]
        import httpx  # noqa: PLC0415

        resp = httpx.post(
            auth_url,
            headers={
                "Authorization": f"Basic {creds}",
                "RqUID": "00000000-0000-0000-0000-000000000001",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"scope": scope},
            verify=os.getenv("GIGACHAT_VERIFY_SSL_CERTS", "").lower()
            not in ("false", "0", "no"),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        tok = data["access_token"]
        exp_ms = data.get("expires_at")
        exp = float(exp_ms) / 1000.0 if exp_ms else now + 600
        _TOKEN_CACHE[auth_url] = (tok, exp)
        return tok


def _subprocess_env_with_prom_token() -> dict[str, str] | None:
    """Build a copy of `os.environ` with a PROM `GIGACHAT_ACCESS_TOKEN`.

    PROM-PERS exposes a different model line-up than IFT (no GigaChat-3-*),
    so the chat URL is also swapped to `gigachat.devices.sberbank.ru/api/v1`
    and the model name is overridden via `GIGACHAT_PROM_MODEL`
    (default `GigaChat-2-Max`, the closest PROM-PERS analogue to
    GigaChat-3-Ultra on this bench).
    """
    token = _get_gigachat_prom_access_token()
    if not token:
        return None
    env = dict(os.environ)
    env["GIGACHAT_ACCESS_TOKEN"] = token
    env["GIGACHAT_BASE_URL"] = os.getenv(
        "GIGACHAT_PROM_BASE_URL",
        "https://gigachat.devices.sberbank.ru/api/v1",
    )
    for k in ("GIGACHAT_USER", "GIGACHAT_PASSWORD", "GIGACHAT_CREDENTIALS"):
        env.pop(k, None)
    return env


def _swap_model_in_cli_command(cli_command: str, new_model: str) -> str:
    """Replace ``--model X`` (or ``-m X``) in the CLI command with `new_model`.

    Used by the PROM fallback to swap GigaChat-3-Ultra (IFT-only) for
    GigaChat-2-Max (best PROM-PERS analogue) without forcing the caller to
    pass two cli-command strings.
    """
    parts = shlex.split(cli_command)
    for i, p in enumerate(parts):
        if p in ("--model", "-m") and i + 1 < len(parts):
            parts[i + 1] = new_model
            break
    return shlex.join(parts)


def _deepagents_worker_result(stdout: str) -> dict | None:
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "hbf_deepagents_result":
            return event
    return None


def _freehand_timeout_stats(home: Path) -> dict[str, int] | None:
    """Read FreeHand's last atomic native snapshot after the process has stopped.

    The native runtime saves meta.json after completed turns. On a timeout,
    counters from an in-flight turn may be absent; never infer or count them.
    This is usage telemetry only and cannot change the scored timeout result.
    """
    meta_path = home / ".freehand-hbf" / "freehand-session" / ".state" / "meta.json"
    try:
        if (meta_path.is_symlink() or not meta_path.is_file()
                or not meta_path.resolve().is_relative_to(home.resolve())):
            return None
        with meta_path.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            return None
        meta = json.loads(raw)
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return None
    if not isinstance(meta, dict):
        return None

    def native_count(key: str) -> int | None:
        value = meta.get(key)
        return value if type(value) is int and 0 <= value <= 10**12 else None

    names = ("model_calls", "tool_calls", "bash_calls", "input_tokens", "output_tokens")
    counts = {name: native_count(name) for name in names}
    if any(value is None for value in counts.values()):
        return None
    return {
        "agent_steps": counts["tool_calls"],
        "agent_tool_calls": counts["tool_calls"],
        "agent_shell_commands": counts["bash_calls"],
        "agent_llm_calls": counts["model_calls"],
        "agent_input_tokens": counts["input_tokens"],
        "agent_output_tokens": counts["output_tokens"],
        "agent_total_tokens": counts["input_tokens"] + counts["output_tokens"],
    }


def _freehand_result(stdout: str) -> dict | None:
    """Accept one bounded terminal event from the HBF FreeHand launcher."""
    events = []
    for line in output_lines(stdout):
        if len(line) > 16384 or '"hbf_freehand_result"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") == "hbf_freehand_result":
            events.append(event)
            if len(events) > 1:
                return None
    if len(events) != 1:
        return None
    event = events[0]
    stats = event.get("stats")
    models = event.get("response_models")
    if (event.get("status") not in {"done", "stopped_max_turns", "error", "context_full",
                                     "stopped_refusal", "stopped_max_cost", "stopped_usage_limit"}
            or (event.get("native_exit_code") is not None
                and type(event.get("native_exit_code")) is not int)
            or not isinstance(stats, dict)
            or not isinstance(models, list)
            or any(not isinstance(model, str) or len(model) > 256 for model in models)
            or not isinstance(event.get("requested_model", ""), str)
            or len(event.get("requested_model", "")) > 256
            or any(key not in _AGENT_METRIC_KEYS or type(value) is not int or value < 0
                   for key, value in stats.items())
            or event.get("failure_kind") not in {None, "infrastructure", "model"}
            or type(event.get("retryable")) is not bool):
        return None
    return event


def _infrastructure_error(result: subprocess.CompletedProcess[str]) -> str | None:
    """Only explicit launcher/provider errors; tool/pytest failures remain scored.

    JSON agent transcripts may quote arbitrary task file contents. Never scan
    them for generic words such as FileNotFoundError or HTTP status strings.
    """
    if result.returncode == 0:
        return None
    stderr = result.stderr or ""
    if result.returncode == -9 or (
        result.returncode == 137
        and re.search(r"(?m)^HBF_CLI_PROCESS_SIGNAL:9$", stderr)
    ):
        return "CLI process killed by SIGKILL"
    startup = re.search(
        r"(?:^|\n)(?:head: cannot open '[^'\n]*/mini' for reading: No such file or directory"
        r"|Error: Unknown provider [^\n]+|[^\n]*: /dev/null: No such file or directory"
        r"|bwrap: [^\n]+|[^\n]*: (?:mini|hermes|node): command not found)", stderr)
    if startup:
        return startup.group(0).strip()
    if re.search(r"(?:ENOSPC|No space left on device|errno: -28)", stderr):
        return "CLI environment ran out of disk space"
    transient = _TRANSIENT_ERROR_PATTERN.search(stderr)
    if transient:
        return transient.group(0)
    # A structured top-level API failure (pi emits these on stdout) is safe to
    # inspect; nested tool results and ordinary assistant text are not.
    for line in output_lines(result.stdout):
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") in {"error", "api_error"}:
            detail = str(event.get("error", event.get("message", "")))
            if _TRANSIENT_ERROR_PATTERN.search(detail) or "Unknown provider" in detail:
                return detail
    return None


def _task_runtime_identity(task: Task) -> dict[str, str]:
    """Bind resumable trusted-service results to their public task contract."""
    if not getattr(task, "requires_trusted_service", False):
        return {}
    if not task.runtime_protocol:
        raise ValueError(f"{task.id} requires a versioned trusted-service protocol")
    contract = json.dumps({
        "task_id": task.id,
        "runtime_protocol": task.runtime_protocol,
        "prompt": task.prompt,
        "setup_files": task.setup_files,
        "min_timeout_seconds": task.min_timeout_seconds,
        "max_timeout_seconds": task.max_timeout_seconds,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {"runtime_protocol": task.runtime_protocol,
            "task_contract_sha256": hashlib.sha256(contract).hexdigest()}


def run_task_cli(
    task: Task,
    *,
    cli_command: str = DEFAULT_CLI_COMMAND,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    keep_workspace: bool = False,
    transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    isolation: str = "none",
    runtime_paths: tuple[str, ...] = (),
    artifacts_root: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> TaskRun:
    """Run one scored attempt, retaining all physical infrastructure retries.

    ``none`` is available to Python callers for compatibility and diagnostics;
    the public CLI defaults to the isolated Linux runner.
    """
    if getattr(task, "requires_trusted_service", False) and isolation != "bwrap":
        raise ValueError(f"{task.id} requires --isolation bwrap to protect its trusted service")
    runtime_identity = _task_runtime_identity(task)
    timeout = effective_task_timeout(timeout, getattr(task, "min_timeout_seconds", None),
                                     getattr(task, "max_timeout_seconds", None))
    _load_env_from_dotenv()
    base_argv = _ensure_cli_json_events(shlex.split(cli_command))
    if not base_argv:
        raise ValueError("cli_command is empty")
    if getattr(task, "requires_trusted_service", False):
        validate_trusted_runtime_paths(runtime_paths, base_argv[0])
    if isolation not in {"none", "bwrap"}:
        raise ValueError(f"unknown isolation mode: {isolation}")
    is_strands = _is_strands_print_command(base_argv)
    wrapper_name = Path(base_argv[0]).name
    is_freehand = wrapper_name == "hb-freehand" or wrapper_name.startswith("hb-freehand-")
    artifacts_root = artifacts_root or Path("jobs/cli_artifacts").resolve()
    identity = {"isolation": isolation, "cli_command_sha256": hashlib.sha256(cli_command.encode()).hexdigest(),
                "runtime_paths": list(runtime_paths), "timeout": timeout, **runtime_identity}
    history = []
    started = time.monotonic()
    inject_agents_md = any("free-code" in arg or arg.endswith("/claude") or arg == "claude" for arg in base_argv[:2])
    for retry in range(transient_retries + 1):
        try:
            execution = new_execution(artifacts_root, task.id, task.prompt)
        except OSError as exc:
            error = f"Cannot create persistent CLI evidence: {exc}"
            history.append({**identity, "retry": retry, "failure_kind": "infrastructure", "phase": "artifacts", "error": error})
            return TaskRun(task.id, False, "", time.monotonic()-started, error=error,
                           failure_kind="infrastructure", execution_history=history)
        workspace_keepalive = None
        workspace = private = None
        try:
            workspace_keepalive = None if keep_workspace else TemporaryDirectory(prefix=f"hb_cli_{task.id}_")
            workspace = Path(mkdtemp(prefix=f"hb_cli_{task.id}_")) if keep_workspace else Path(workspace_keepalive.name)
            private = Path(mkdtemp(prefix="hb_cli_private_"))
            scratch, home = private / "tmp", private / "home"
            scratch.mkdir()
            home.mkdir()
        except OSError as exc:
            entry = {**identity, "execution": str(execution), "retry": retry, "phase": "allocation", "failure_kind": "infrastructure", "error": str(exc)}
            history.append(entry)
            try:
                record_execution(execution, stdout="", stderr="", metadata=entry, trace_roots=())
            except OSError as artifact_exc:
                entry["artifact_error"] = str(artifact_exc)
            if workspace_keepalive is not None:
                _cleanup_workspace_keepalive(workspace_keepalive, task_id=task.id)
            for allocated in (private, workspace if keep_workspace else None):
                if allocated is not None:
                    try:
                        shutil.rmtree(allocated)
                    except OSError as cleanup_exc:
                        entry["cleanup_warning"] = str(cleanup_exc)
            return TaskRun(task.id, False, "", time.monotonic()-started, error=f"Workspace allocation failed: {exc}",
                           failure_kind="infrastructure", execution_history=history)
        result = subprocess.CompletedProcess(base_argv, -1, "", "")
        kind = None
        error = None
        run = None
        retryable = False
        phase = "setup"
        wire_session = None
        trusted_session = None
        completion_receipt = None
        agent_timed_out = False
        freehand_terminal = None
        freehand_timeout_snapshot = False
        try:
            task.setup(workspace)
            if getattr(task, "requires_trusted_service", False):
                from harness_bench.feasibility_tasks.trusted_service import get_session

                trusted_session = get_session(workspace)
            if _STOP_REQUESTED.is_set():
                raise KeyboardInterrupt
            argv = _argv_for_workspace(base_argv, workspace)
            agents_md = workspace / "AGENTS.md"
            if inject_agents_md and agents_md.exists():
                argv += ["--append-system-prompt", agents_md.read_text(encoding="utf-8")]
            argv += [task.prompt]
            # The official Strands CLI manages its own provider credentials.
            own_credentials = is_strands or (extra_env and "HBF_WORKER_API_KEY" in extra_env)
            env = {**(os.environ if own_credentials else (_subprocess_env_with_token() or os.environ)), **(extra_env or {}),
                   "HBF_TASK_MIN_RECURSION_LIMIT": str(getattr(task, "min_recursion_limit", None) or 0),
                   "HBF_TASK_TIMEOUT_SECONDS": str(timeout)}
            if wire_base := env.get("HBF_WIRE_BASE_URL"):
                wire_url = urlsplit(wire_base)
                if (wire_url.scheme != "http" or wire_url.hostname not in {"127.0.0.1", "::1"}
                    or wire_url.username or wire_url.password or wire_url.query or wire_url.fragment
                    or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?", wire_url.path)):
                    raise ValueError("HBF_WIRE_BASE_URL must be loopback http://HOST:PORT/run/harness")
                wire_session = execution.name
                endpoint = f"{wire_base.rstrip('/')}/{wire_session}/v1"
                env.update(HBF_API_BASE=endpoint, OPENROUTER_BASE_URL=endpoint)
            if isolation == "bwrap":
                service_args = ({"service_socket": trusted_session.socket_path, "protect_benchmark": True}
                                if trusted_session is not None else {})
                argv = sandbox_argv(argv, workspace=workspace, scratch=scratch, home=home,
                                    runtime_paths=runtime_paths, **service_args)
            else:
                env = {**(env or os.environ), "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)}
            phase = "cli"
            started = time.monotonic()
            if trusted_session is not None:
                trusted_session.start_attempt(timeout, started_at=started)
            result = _run_cli_subprocess(argv, cwd=workspace, timeout=timeout, env=env,
                                         capture_directory=execution)
            agent_elapsed = time.monotonic() - started
            if trusted_session is not None:
                trusted_session.freeze()
            if agent_elapsed > timeout:
                raise subprocess.TimeoutExpired(argv, timeout, result.stdout, result.stderr)
            native = None if is_strands else _deepagents_worker_result(result.stdout or "")
            if is_freehand:
                freehand_terminal = _freehand_result(result.stdout or "")
                if freehand_terminal is None:
                    native = {"failure_kind": "infrastructure", "message": "FreeHand terminal event is missing or invalid", "retryable": False}
                elif freehand_terminal.get("failure_kind"):
                    native = freehand_terminal
                elif (freehand_terminal["status"] not in {"done", "stopped_max_turns"}
                      or freehand_terminal["native_exit_code"] != 0
                      or freehand_terminal["stats"].get("agent_llm_calls", 0) < 1
                      or result.returncode != 0):
                    native = {"failure_kind": "infrastructure", "message": "FreeHand did not finish a valid native run", "retryable": False}
            # Strands stdout is human-readable assistant/tool text, not the
            # structured error events supported by some other CLI runners.
            error_source = subprocess.CompletedProcess(result.args, result.returncode, "", result.stderr) if is_strands else result
            error = _infrastructure_error(error_source)
            if is_strands:
                error = _strands_provider_error(result) or error
            if not is_strands and extra_env and "HBF_WORKER_API_KEY" in extra_env:
                terminal_count = sum(1 for line in (result.stdout or "").splitlines() if _deepagents_worker_result(line))
                if terminal_count != 1 or not native or not isinstance(native.get("stats"), dict) or (result.returncode and not native.get("failure_kind")):
                    native = {"failure_kind": "infrastructure", "message": "Deepagents worker did not produce exactly one valid terminal event", "retryable": False, "stats": {}}
            if native and native.get("failure_kind"):
                kind, error = native["failure_kind"], native.get("message", "worker failed")
                retryable = bool(native.get("retryable")) and kind == "infrastructure"
                run = _task_run_with_cli_stats(task_id=task.id, passed=False, message=error,
                    elapsed_seconds=time.monotonic()-started, result=result,
                    error=error if kind == "infrastructure" else None,
                    workspace=workspace if keep_workspace else None, stats_workspace=workspace)
            elif error:
                kind = "infrastructure"
                retryable = (error == "CLI process killed by SIGKILL"
                             or bool(_TRANSIENT_ERROR_PATTERN.search(error)))
                if is_strands:
                    run = _task_run_with_cli_stats(task_id=task.id, passed=False, message=error,
                        elapsed_seconds=time.monotonic()-started, result=result, error=error,
                        workspace=workspace if keep_workspace else None,
                        cli_stats=_strands_print_usage(result.stdout)[0])
            else:
                phase = "verify"
                # Trusted-service verifiers replay bounded host-owned state and
                # require the in-process session; they never execute agent code.
                if isolation == "bwrap" and trusted_session is None:
                    from harness_bench.verifier_process import verify_bwrap
                    outcome = verify_bwrap(task.id, workspace)
                else:
                    outcome = task.verify(workspace)
                message = outcome.message
                if result.returncode:
                    message += f" | CLI exit={result.returncode}: {(result.stderr or result.stdout).strip()[-300:]!r}"
                run = _task_run_with_cli_stats(task_id=task.id, passed=outcome.passed, message=message,
                    elapsed_seconds=time.monotonic()-started, result=result,
                    workspace=workspace if keep_workspace else None, stats_workspace=workspace,
                    cli_stats=_strands_print_usage(result.stdout)[0] if is_strands else None)
        except subprocess.TimeoutExpired as exc:
            agent_timed_out = True
            kind, error = "timeout", f"CLI timed out after {timeout}s"
            result = subprocess.CompletedProcess(base_argv, -1, exc.stdout, exc.stderr)
            if is_strands:
                run = _task_run_with_cli_stats(task_id=task.id, passed=False, message=error,
                    elapsed_seconds=time.monotonic()-started, result=result, error=error,
                    workspace=workspace if keep_workspace else None,
                    cli_stats=_strands_print_usage(exc.stdout)[0])
            if is_freehand and (stats := _freehand_timeout_stats(home)) is not None:
                run = _task_run_with_cli_stats(task_id=task.id, passed=False, message=error,
                    elapsed_seconds=time.monotonic()-started, result=result, error=error,
                    workspace=workspace if keep_workspace else None, cli_stats=stats)
                freehand_timeout_snapshot = True
            # A host-recorded terminal submission ends a service task. A slow
            # final assistant reply must not discard an already correct result.
            # Generic workspaces have no trusted receipt: never accept a late
            # file or an agent-supplied timestamp as evidence of completion.
            if trusted_session is not None:
                try:
                    trusted_session.freeze()
                    completion_receipt = trusted_session.completion_receipt()
                    if completion_receipt is not None:
                        phase = "verify"
                        outcome = task.verify(workspace)
                        if outcome.passed:
                            kind, error = None, None
                            run = _task_run_with_cli_stats(
                                task_id=task.id, passed=True, message=outcome.message,
                                elapsed_seconds=time.monotonic()-started, result=result,
                                workspace=workspace if keep_workspace else None,
                                stats_workspace=workspace,
                                cli_stats=_strands_print_usage(result.stdout)[0] if is_strands else None,
                            )
                except Exception:  # noqa: BLE001 — untrusted evidence cannot earn credit.
                    kind, error = "infrastructure", traceback.format_exc()
        except Exception:  # noqa: BLE001 — preserve setup/launcher/verifier evidence
            kind, error = "infrastructure", traceback.format_exc()
        except KeyboardInterrupt:
            kind, error = "interrupted", f"Interrupted during {phase}"
            raise
        finally:
            entry = {"execution": str(execution), "retry": retry, "failure_kind": kind,
                     "phase": phase, "returncode": result.returncode, "error": error,
                     "passed": bool(run and run.passed), "isolation": isolation,
                     "cli_command_sha256": hashlib.sha256(cli_command.encode()).hexdigest(),
                     "timeout": timeout, "runtime_paths": list(runtime_paths), "wire_session": wire_session,
                     "agent_timed_out": agent_timed_out, **runtime_identity}
            if is_strands:
                entry["strands_cli"] = {**_strands_cli_metadata(base_argv),
                                        "usage_scope": "cli_footer",
                                        "footer_usage_complete": _strands_print_usage(result.stdout)[1]}
            if freehand_timeout_snapshot:
                entry["freehand_timeout_metrics"] = "native_meta_snapshot_lower_bound"
            if is_freehand and freehand_terminal is not None:
                entry["freehand"] = {
                    "native_status": freehand_terminal["status"],
                    "native_exit_code": freehand_terminal["native_exit_code"],
                    "requested_model": freehand_terminal.get("requested_model"),
                    "response_models": freehand_terminal["response_models"],
                    "reasoning_level": freehand_terminal.get("reasoning_effort", "default"),
                }
            history.append(entry)
            if trusted_session is not None:
                try:
                    trusted_session.freeze()
                    completion_receipt = trusted_session.completion_receipt()
                    entry["completion_receipt"] = completion_receipt
                    evidence_path = execution / "trusted_service.json"
                    trusted_session.export(evidence_path)
                    entry["trusted_service_evidence"] = str(evidence_path)
                    entry["trusted_service_sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                except Exception as exc:  # noqa: BLE001 — an unauditable score is invalid.
                    entry["primary_failure_kind"] = kind
                    entry["trusted_service_error"] = str(exc)
                    error = f"{error + ' | ' if error else ''}Cannot preserve trusted service evidence: {exc}"
                    kind, run, retryable = "infrastructure", None, False
                    entry.update(failure_kind=kind, error=error, passed=False)
            try:
                record_execution(execution, stdout=result.stdout, stderr=result.stderr,
                    metadata={**entry, "task_id": task.id, "timeout": timeout, "runtime_paths": list(runtime_paths)},
                    trace_roots=(workspace,), state_roots=(scratch, home),
                    preserve_output_files=(execution / "stdout.log").exists())
            except OSError as exc:
                entry["artifact_error"] = str(exc)
                entry["primary_failure_kind"] = kind
                error = f"{error + ' | ' if error else ''}Cannot save complete CLI evidence: {exc}"
                kind, run, retryable = "infrastructure", None, False
                entry.update(failure_kind=kind, error=error, passed=False)
            try:
                if cleanup := getattr(task, "cleanup", None):
                    cleanup(workspace)
            except Exception as exc:  # noqa: BLE001 — retain evidence and finish other cleanup.
                entry["service_cleanup_warning"] = str(exc)
                print(f"[WARN] {task.id}: task resource cleanup failed: {exc}", file=sys.stderr)
            if workspace_keepalive is not None:
                leftover = _cleanup_workspace_keepalive(workspace_keepalive, task_id=task.id)
                if leftover:
                    entry["workspace_cleanup_warning"] = str(leftover)
            # Only the directory allocated by this execution is removed. Failed
            # cleanup cannot replace a timeout/provider/evidence error.
            try:
                shutil.rmtree(private)
            except OSError as exc:
                entry["scratch_cleanup_warning"] = str(exc)
                print(f"[WARN] {task.id}: private scratch retained at {private}: {exc}", file=sys.stderr)
        if kind == "infrastructure" and retryable and retry < transient_retries:
            _sleep_interruptibly(_BACKOFF_SCHEDULE[min(retry, len(_BACKOFF_SCHEDULE)-1)])
            continue
        if run is None:
            run = TaskRun(task.id, False, "", time.monotonic()-started, error=error,
                          workspace=workspace if keep_workspace else None, failure_kind=kind)
        return replace(run, failure_kind=kind, execution_history=history)
    raise RuntimeError("run_task_cli retry loop fell through")


def run_all_cli(
    task_ids: list[str] | None = None,
    *,
    cli_command: str = DEFAULT_CLI_COMMAND,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    keep_workspace: bool = False,
    concurrency: int = 1,
    attempts: int = 1,
    json_output: str | Path | None = None,
    rerun_on_fail: bool = False,
    isolation: str = "none",
    runtime_paths: tuple[str, ...] = (),
    artifacts_root: Path | None = None,
    transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    extra_env_factory=None,
    fail_on_runtime_error: bool = False,
) -> list[TaskRun]:
    """Run a subset (or all) of the benchmark via the CLI agent."""
    _load_env_from_dotenv()
    _STOP_REQUESTED.clear()
    json_output = normalize_json_output_path(json_output)
    if attempts < 1:
        raise ValueError("attempts must be positive")

    if artifacts_root is None:
        artifacts_root = Path(str(json_output) + ".artifacts").resolve() if json_output else Path("jobs/cli_artifacts").resolve()
    previous = {(r.task_id, r.attempt): r for r in load_results_json(json_output, require_current_version=True)} if json_output and json_output.exists() else {}
    if isolation == "bwrap":
        expected_command = hashlib.sha256(cli_command.encode()).hexdigest()
        for prior in previous.values():
            actual = [item for item in (prior.execution_history or []) if item.get("cli_command_sha256")]
            if (not actual or actual[-1].get("isolation") != isolation
                    or actual[-1].get("cli_command_sha256") != expected_command
                    or actual[-1].get("runtime_paths") != list(runtime_paths)):
                raise ValueError("Cannot mix legacy/different CLI settings with isolated results; use a new --json-output file")

    targets = [get_task(tid) for tid in task_ids] if task_ids else list(ALL_TASKS)
    if any(getattr(task, "requires_trusted_service", False) for task in targets) and isolation != "bwrap":
        raise ValueError("Selected tasks require --isolation bwrap to protect their trusted service")
    for task in targets:
        expected_timeout = effective_task_timeout(
            timeout, getattr(task, "min_timeout_seconds", None),
            getattr(task, "max_timeout_seconds", None)
        )
        for prior in (run for run in previous.values() if run.task_id == task.id):
            executions = [item for item in (prior.execution_history or [])
                          if item.get("cli_command_sha256")]
            if executions and executions[-1].get("timeout") != expected_timeout:
                raise ValueError("Cannot resume results with a different task timeout; use a new --json-output file")
        expected_runtime = _task_runtime_identity(task)
        if not expected_runtime:
            continue
        for prior in (run for run in previous.values() if run.task_id == task.id):
            executions = [item for item in (prior.execution_history or [])
                          if item.get("cli_command_sha256")]
            if not executions or any(executions[-1].get(key) != value
                                     for key, value in expected_runtime.items()):
                raise ValueError("Cannot resume results from a different task/service protocol; use a new --json-output file")

    def retain_history(run: TaskRun, attempt: int) -> TaskRun:
        prior = previous.get((run.task_id, attempt))
        if prior is not None:
            old = prior.execution_history or [{"legacy_result": True, "passed": prior.passed, "error": prior.error,
                                               "failure_kind": prior.failure_kind, "elapsed_seconds": prior.elapsed_seconds}]
            return replace(run, execution_history=[*old, {"resume": True, "rerun_on_fail": rerun_on_fail}, *(run.execution_history or [])])
        return run

    results = _resume_results(
        json_output,
        targets,
        attempts,
        rerun_on_fail=rerun_on_fail,
    )
    if fail_on_runtime_error and any(run.error for run in results):
        return results
    pending_attempts = _pending_task_attempts(targets, attempts, results)
    if not pending_attempts:
        _write_partial_results_json(results, json_output)
        return results

    if concurrency <= 1:
        try:
            for task, attempt in pending_attempts:
                label = _task_attempt_label_for(task.id, attempt, attempts)
                print(f"[START] {label}: {task.name}")
                run = run_task_cli(
                    task,
                    cli_command=cli_command,
                    timeout=timeout,
                    keep_workspace=keep_workspace,
                    isolation=isolation, runtime_paths=runtime_paths, artifacts_root=artifacts_root,
                    transient_retries=transient_retries,
                    extra_env=extra_env_factory() if extra_env_factory else None,
                )
                run = _mark_attempt(retain_history(run, attempt), attempt, attempts)
                results.append(run)
                _write_partial_results_json(results, json_output)
                status = "PASS" if run.passed else "FAIL"
                print(f"  [{status}] {run.elapsed_seconds:5.1f}s — {_one_line_detail(run)}")
                if keep_workspace and run.workspace:
                    print(f"  workspace: {run.workspace}")
                if fail_on_runtime_error and run.error:
                    break
        except KeyboardInterrupt:
            _STOP_REQUESTED.set()
            _terminate_all_active_processes()
            _write_interrupted_results_json(results, json_output, pending_attempts, attempts)
            raise
        results.sort(key=lambda r: (*_task_sort_key(r.task_id), r.attempt))
        _write_partial_results_json(results, json_output)
        return results

    print_lock = threading.Lock()
    completed = len(results)
    total = len(targets) * attempts
    executor = ThreadPoolExecutor(max_workers=concurrency)
    interrupted = False
    future_to_task = {}
    try:
        future_to_task = {
            executor.submit(
                run_task_cli,
                task,
                cli_command=cli_command,
                timeout=timeout,
                keep_workspace=keep_workspace,
                isolation=isolation, runtime_paths=runtime_paths, artifacts_root=artifacts_root,
                transient_retries=transient_retries,
                extra_env=extra_env_factory() if extra_env_factory else None,
            ): (task, attempt)
            for task, attempt in pending_attempts
        }
        for future in as_completed(future_to_task):
            if future.cancelled():
                continue
            _task, attempt = future_to_task[future]
            run = _mark_attempt(retain_history(future.result(), attempt), attempt, attempts)
            results.append(run)
            if fail_on_runtime_error and run.error:
                for pending in future_to_task:
                    pending.cancel()
            _write_partial_results_json(results, json_output)
            with print_lock:
                completed += 1
                status = "PASS" if run.passed else "FAIL"
                print(
                    f"[{completed:3d}/{total}] [{status}] "
                    f"{_task_attempt_label(run):40s} "
                    f"{run.elapsed_seconds:5.1f}s — {_one_line_detail(run)}"
                )
                if keep_workspace and run.workspace:
                    print(f"           workspace: {run.workspace}")
    except KeyboardInterrupt:
        interrupted = True
        _STOP_REQUESTED.set()
        _terminate_all_active_processes()
        for future in future_to_task:
            future.cancel()
        _write_interrupted_results_json(results, json_output, pending_attempts, attempts)
        raise
    finally:
        executor.shutdown(wait=not interrupted, cancel_futures=interrupted)
    results.sort(key=lambda r: (*_task_sort_key(r.task_id), r.attempt))
    _write_partial_results_json(results, json_output)
    return results


__all__ = [
    "DEFAULT_CLI_COMMAND",
    "DEFAULT_TIMEOUT_SECONDS",
    "_argv_for_workspace",
    "run_all_cli",
    "run_task_cli",
    "summarize",
]

# Keep `os` imported in case future versions need to inspect env / PATH for
# locating the CLI binary or setting per-task env vars.
_ = os

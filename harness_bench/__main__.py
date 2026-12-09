"""Command-line entry point for the benchmark.

Examples:

    # List all tasks
    uv run python -m harness_bench list

    # Run the whole benchmark against GigaChat (uses .env for credentials)
    uv run python -m harness_bench run

    # Run a couple of tasks and keep the temp workspaces for inspection
    uv run python -m harness_bench run --task task_01_create_hello --task task_06_toggle_debug --keep

    # Sanity-check verifiers without any LLM calls
    uv run python -m harness_bench verify-gold
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from harness_bench.core import VerifyResult, effective_task_timeout
from harness_bench.harbor_export import export_harbor_dataset
from harness_bench.metrics import default_metric_ks
from harness_bench.runner import (
    TaskRun,
    load_results_json,
    normalize_json_output_path,
    run_all,
    set_results_json_command,
    summarize,
    verify_gold,
)
from harness_bench.runner_cli import (
    DEFAULT_CLI_COMMAND,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TRANSIENT_RETRIES,
    _task_runtime_identity,
    run_all_cli,
)
from harness_bench.runner_openrouter import DEFAULT_OPENROUTER_MODEL
from harness_bench.runner_openrouter import run_all as run_all_openrouter
from harness_bench.runner_pure import run_all as run_all_pure
from harness_bench.tasks import ALL_TASKS, SUITES, get_task
from harness_bench.versioning import (
    CURRENT_TASK_SET_REVISION,
    TASK_SET_REVISIONS,
    TASK_SET_VERSION,
    task_number,
    validate_task_set_metadata,
)


def _has_runtime_error(results: Sequence[object]) -> bool:
    return any(bool(getattr(r, "error", None)) for r in results)


def _exit_code(
    results: Sequence[object],
    *,
    allow_task_failures: bool,
    fail_on_runtime_error: bool = False,
) -> int:
    """Return the process exit code for a completed benchmark run."""
    if any(getattr(r, "failure_kind", None) == "infrastructure" for r in results):
        return 1
    if fail_on_runtime_error and _has_runtime_error(results):
        return 1
    if allow_task_failures:
        return 0
    return 0 if all(getattr(r, "passed", False) for r in results) else 1


def _has_task_range(args: argparse.Namespace) -> bool:
    return getattr(args, "from_task", None) is not None or getattr(args, "to_task", None) is not None


def _selected_tasks(args: argparse.Namespace) -> list:
    """The `--suite` tasks, narrowed to `--from-task`..`--to-task` (task numbers, inclusive)."""
    tasks = SUITES[getattr(args, "suite", "default")]
    if not _has_task_range(args):
        return tasks
    low = getattr(args, "from_task", None) or 1
    high = getattr(args, "to_task", None)
    return [
        task
        for task in tasks
        if (number := task_number(task.id)) is not None
        and number >= low
        and (high is None or number <= high)
    ]


def _task_ids(args: argparse.Namespace) -> list[str] | None:
    """Explicit `--task` ids win; otherwise the suite, narrowed by a task-number range."""
    if getattr(args, "task", None):
        return args.task
    if getattr(args, "suite", "default") == "default" and not _has_task_range(args):
        return None
    return [task.id for task in _selected_tasks(args)]


def _validate_task_range(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not _has_task_range(args):
        return
    if getattr(args, "task", None):
        parser.error("--task cannot be combined with --from-task/--to-task")
    low, high = getattr(args, "from_task", None), getattr(args, "to_task", None)
    if (low is not None and low < 1) or (high is not None and high < 1):
        parser.error("--from-task/--to-task take task numbers starting at 1")
    if low is not None and high is not None and low > high:
        parser.error(f"--from-task {low} is after --to-task {high}")
    if not _selected_tasks(args):
        parser.error("no tasks in the selected --suite fall inside --from-task/--to-task")


def _cmd_list(args: argparse.Namespace) -> int:
    tasks = _selected_tasks(args)
    if args.json:
        errors = validate_task_set_metadata(ALL_TASKS)
        if errors:
            raise ValueError("Invalid task metadata:\n" + "\n".join(errors))
        index = [
            {
                "id": task.id,
                "prompt": task.prompt,
                "requires_trusted_service": task.requires_trusted_service,
                "min_timeout_seconds": task.min_timeout_seconds,
                "max_timeout_seconds": task.max_timeout_seconds,
                "timeout_sec": effective_task_timeout(
                    DEFAULT_TIMEOUT_SECONDS, task.min_timeout_seconds, task.max_timeout_seconds
                ),
            }
            for task in tasks
        ]
        print(json.dumps(index, ensure_ascii=False, allow_nan=False))
        return 0
    for task in tasks:
        tags = f"  [{', '.join(task.tags)}]" if task.tags else ""
        print(f"  {task.id} — {task.name}{tags}")
    print(f"\nTotal: {len(tasks)} tasks")
    if tasks is ALL_TASKS:
        print(f"Task-set version: {TASK_SET_VERSION}")
    return 0


def _cmd_version(args: argparse.Namespace) -> int:
    errors = validate_task_set_metadata(ALL_TASKS)
    if args.json:
        payload = {
            "task_set_version": TASK_SET_VERSION,
            "task_count": len(ALL_TASKS),
            "expected_task_count": CURRENT_TASK_SET_REVISION.total_tasks,
            "revisions": [
                {
                    "version": revision.version,
                    "introduced": revision.introduced,
                    "total_tasks": revision.total_tasks,
                    "added_task_numbers": list(revision.added_task_numbers),
                    "modules": list(revision.modules),
                    "notes": revision.notes,
                }
                for revision in TASK_SET_REVISIONS
            ],
            "metadata_errors": errors,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Task-set version: {TASK_SET_VERSION}")
        print(f"Current tasks: {len(ALL_TASKS)}")
        print()
        print("Revisions:")
        for revision in TASK_SET_REVISIONS:
            print(
                f"  {revision.version:7s} {revision.introduced}  "
                f"+{revision.added_range:7s} total={revision.total_tasks:3d}  "
                f"{revision.notes}"
            )
        if errors:
            print()
            print("Metadata check failed:")
            for error in errors:
                print(f"  - {error}")
    return 1 if args.check and errors else 0


def _maybe_report_json(args: argparse.Namespace, _results: list) -> None:
    json_output = getattr(args, "json_output", None)
    if json_output:
        print(f"\nWrote results JSON to {json_output}")


def _announce_json_output(args: argparse.Namespace) -> None:
    json_output = getattr(args, "json_output", None)
    if json_output:
        print(f"Writing results JSON to {json_output}")


def _metric_ks_for_args(
    args: argparse.Namespace,
) -> tuple[tuple[int, ...], tuple[int, ...]] | None:
    if args.attempts == 1 and not args.pass_at and not args.pass_hat:
        return None
    return _resolve_metric_ks(args)


def _summarize_run(
    results: list,
    metric_ks: tuple[tuple[int, ...], tuple[int, ...]] | None,
) -> None:
    if metric_ks is None:
        summarize(results)
        return
    pass_at_ks, pass_hat_ks = metric_ks
    summarize(results, pass_at_ks=pass_at_ks, pass_hat_ks=pass_hat_ks)


def _cmd_run(args: argparse.Namespace) -> int:
    metric_ks = _metric_ks_for_args(args)
    _announce_json_output(args)
    results = run_all(
        task_ids=_task_ids(args),
        keep_workspace=args.keep,
        recursion_limit=args.recursion_limit,
        concurrency=args.concurrency,
        attempts=args.attempts,
        json_output=args.json_output,
        rerun_on_fail=args.rerun_on_fail,
    )
    _summarize_run(results, metric_ks)
    _maybe_report_json(args, results)
    return _exit_code(results, allow_task_failures=args.allow_task_failures)


def _cmd_run_openrouter(args: argparse.Namespace) -> int:
    from harness_bench.cli_isolation import load_manifest

    metric_ks = _metric_ks_for_args(args)
    _announce_json_output(args)
    results = run_all_openrouter(
        task_ids=_task_ids(args),
        model_name=args.model,
        keep_workspace=args.keep,
        recursion_limit=args.recursion_limit,
        max_tokens=args.max_tokens,
        concurrency=args.concurrency,
        harness_profile=args.harness_profile,
        attempts=args.attempts,
        json_output=args.json_output,
        transient_attempts=args.transient_attempts,
        fail_on_runtime_error=args.fail_on_runtime_error,
        rerun_on_fail=args.rerun_on_fail,
        forward_reasoning_history=args.forward_reasoning_history,
        compact_at_tokens=args.compact_at_tokens,
        prompt_cache=args.prompt_cache,
        no_subagents=args.no_subagents,
        responses_api=args.responses_api,
        isolation=args.isolation,
        runtime_paths=load_manifest(args.sandbox_manifest),
        artifacts_root=args.artifacts_dir,
        rli=args.rli,
    )
    _summarize_run(results, metric_ks)
    _maybe_report_json(args, results)
    return _exit_code(
        results,
        allow_task_failures=args.allow_task_failures,
        fail_on_runtime_error=args.fail_on_runtime_error,
    )


def _cmd_run_pure(args: argparse.Namespace) -> int:
    metric_ks = _metric_ks_for_args(args)
    _announce_json_output(args)
    results = run_all_pure(
        task_ids=_task_ids(args),
        keep_workspace=args.keep,
        recursion_limit=args.recursion_limit,
        concurrency=args.concurrency,
        attempts=args.attempts,
        json_output=args.json_output,
        rerun_on_fail=args.rerun_on_fail,
    )
    _summarize_run(results, metric_ks)
    _maybe_report_json(args, results)
    return _exit_code(results, allow_task_failures=args.allow_task_failures)


def _cmd_run_cli(args: argparse.Namespace) -> int:
    from harness_bench.cli_isolation import load_manifest

    metric_ks = _metric_ks_for_args(args)
    _announce_json_output(args)
    results = run_all_cli(
        task_ids=_task_ids(args),
        cli_command=args.cli_command,
        cli_prompt_stdin=args.cli_prompt_stdin,
        timeout=args.timeout,
        keep_workspace=args.keep,
        concurrency=args.concurrency,
        attempts=args.attempts,
        json_output=args.json_output,
        rerun_on_fail=args.rerun_on_fail,
        isolation=args.isolation,
        runtime_paths=load_manifest(args.sandbox_manifest),
        artifacts_root=args.artifacts_dir,
        transient_retries=args.transient_retries,
    )
    _summarize_run(results, metric_ks)
    _maybe_report_json(args, results)
    return _exit_code(results, allow_task_failures=args.allow_task_failures)


def _infer_attempts_from_results(results: Sequence[TaskRun]) -> int:
    if not results:
        return 1
    attempts_by_task: dict[str, int] = {}
    for result in results:
        attempts_by_task[result.task_id] = attempts_by_task.get(result.task_id, 0) + 1
    observed_attempts = max(attempts_by_task.values(), default=1)
    declared_attempts = max(
        (getattr(result, "attempts", 1) or 1 for result in results),
        default=1,
    )
    return max(observed_attempts, declared_attempts)


def _metric_ks_for_results(
    args: argparse.Namespace,
    results: Sequence[TaskRun],
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    attempts = _infer_attempts_from_results(results)
    if attempts == 1 and not args.pass_at and not args.pass_hat:
        return (1,), ()
    return _resolve_metric_ks_for_attempts(attempts, args.pass_at, args.pass_hat)


def _cmd_summarize_json(args: argparse.Namespace) -> int:
    results = load_results_json(args.json_path)
    pass_at_ks, pass_hat_ks = _metric_ks_for_results(args, results)
    summarize(
        results,
        pass_at_ks=pass_at_ks,
        pass_hat_ks=pass_hat_ks,
        include_failures=False,
    )
    return 0


def _cmd_verify_gold(args: argparse.Namespace) -> int:
    results = verify_gold(task_ids=_task_ids(args))
    failed = [r for r in results if not r.passed]
    print()
    print("=" * 64)
    print(f"Gold-verification: {len(results) - len(failed)}/{len(results)} OK")
    if failed:
        print()
        print("Verifier failures (likely bugs in the verifier or gold solution):")
        for r in failed:
            head = (r.message or "").splitlines()
            print(f"  - {r.task_id}: {head[0] if head else ''}")
        return 1
    return 0


def _cmd_apply_gold(args: argparse.Namespace) -> int:
    task = get_task(args.task)
    if getattr(task, "requires_trusted_service", False):
        raise ValueError("This task needs an active trusted host service; use verify-gold for a reference check or the isolated CLI runner for an execution")
    workspace = Path(args.workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    task.apply_gold(workspace)
    print(f"Applied gold solution for {task.id} in {workspace}")
    return 0


def _cmd_verify_task(args: argparse.Namespace) -> int:
    task = get_task(args.task)
    workspace = Path(args.workspace)
    evidence = getattr(args, "trusted_evidence", None)
    if getattr(task, "requires_trusted_service", False):
        if evidence is None:
            raise ValueError("This task requires --trusted-evidence from the isolated host execution; workspace files alone cannot establish its service history")
        from harness_bench.feasibility_tasks.io_utils import _read_regular
        from harness_bench.feasibility_tasks.trusted_service import (
            MAX_EVIDENCE_BYTES,
            evidence_context,
            get_session,
        )

        evidence = Path(evidence).resolve()
        if evidence.is_relative_to(workspace.resolve()):
            raise ValueError("Trusted evidence must be outside the agent workspace")
        metadata = json.loads(_read_regular(evidence.parent / "execution.json", 2_000_000))
        if (not isinstance(metadata, dict) or metadata.get("task_id") != task.id
                or metadata.get("isolation") != "bwrap"
                or any(metadata.get(key) != value for key, value in _task_runtime_identity(task).items())
                or metadata.get("trusted_service_sha256") != hashlib.sha256(
                    _read_regular(evidence, MAX_EVIDENCE_BYTES)).hexdigest()):
            raise ValueError("Trusted evidence does not match the host execution metadata/task protocol")
        if metadata.get("failure_kind") is not None or metadata.get("phase") != "verify":
            result = VerifyResult(False, "host execution did not complete within the valid scoring protocol: "
                                  + str(metadata.get("failure_kind") or metadata.get("phase")))
        else:
            with evidence_context(workspace, evidence):
                if metadata.get("agent_timed_out"):
                    receipt = get_session(workspace).completion_receipt()
                    if (receipt is None or receipt != metadata.get("completion_receipt")
                            or receipt["timeout_seconds"] != metadata.get("timeout")):
                        raise ValueError("Timed-out execution lacks matching trusted completion receipt")
                result = task.verify(workspace)
            if result.passed != metadata.get("passed"):
                raise ValueError("Replayed score does not match the recorded host execution")
    elif evidence is not None:
        raise ValueError("--trusted-evidence applies only to tasks with a trusted host service")
    else:
        result = task.verify(workspace)
    if args.json:
        print(
            json.dumps(
                {
                    "task_id": task.id,
                    "workspace": str(workspace),
                    "passed": result.passed,
                    "message": result.message,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        status = "OK" if result.passed else "BAD"
        print(f"[{status}] {task.id}: {result.message}")
    return 0 if result.passed else 1


def _cmd_export_harbor(args: argparse.Namespace) -> int:
    result = export_harbor_dataset(
        args.output,
        task_ids=_task_ids(args),
        org=args.org,
        dataset=args.dataset,
        clean=args.clean,
    )
    print(f"Exported {result.task_count} Harbor task(s) to {result.output_dir}")
    return 0


def _add_json_output(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--json-output",
        dest="json_output",
        nargs="?",
        const="",
        default="",
        type=normalize_json_output_path,
        metavar="PATH",
        help=(
            "Write a machine-readable JSON report (aggregate pass_rate, steps, "
            "tokens, plus a per-task breakdown with tags) to this path. Bare "
            "filenames are stored under jobs/. Enabled by default with a "
            "timestamped JSON file under jobs/; if PATH is omitted or is a "
            "directory path, the filename is generated from the current "
            "timestamp. If the file exists, completed task attempts are loaded "
            "from it and skipped."
        ),
    )
    p.add_argument(
        "--rerun-on-fail",
        action="store_true",
        help=(
            "When continuing from an existing JSON report, rerun saved task "
            "attempts whose passed field is false. Successful attempts remain "
            "checkpointed; each failed attempt is rerun once per invocation."
        ),
    )


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer, got {value!r}"
        ) from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return parsed


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {value!r}")
    return parsed


def _add_metric_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-k",
        "--attempts",
        type=_positive_int,
        default=1,
        help=(
            "Run each selected task N independent times. Default: 1. "
            "Use N > 1 to compute pass@K / pass^K for K=1..N."
        ),
    )
    _add_pass_metric_args(parser)


def _add_pass_metric_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pass-at",
        "--pass@",
        dest="pass_at",
        action="append",
        type=_positive_int,
        metavar="K",
        help=(
            "Print pass@K (at least one of K attempts passes). Repeatable. "
            "Defaults to all K values from 1 to --attempts."
        ),
    )
    parser.add_argument(
        "--pass-hat",
        "--pass-caret",
        "--pass^",
        dest="pass_hat",
        action="append",
        type=_positive_int,
        metavar="K",
        help=(
            "Print pass^K (all K attempts pass). Repeatable. "
            "Defaults to all K values from 1 to --attempts."
        ),
    )


def _resolve_metric_ks_for_attempts(
    attempts: int,
    pass_at: Sequence[int] | None,
    pass_hat: Sequence[int] | None,
    *,
    attempts_label: str = "attempts",
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    default_pass_at, default_pass_hat = default_metric_ks(attempts)
    pass_at_ks = tuple(pass_at) if pass_at else default_pass_at
    pass_hat_ks = tuple(pass_hat) if pass_hat else default_pass_hat
    too_large = [k for k in (*pass_at_ks, *pass_hat_ks) if k > attempts]
    if too_large:
        joined = ", ".join(str(k) for k in too_large)
        raise SystemExit(f"Metric k cannot exceed {attempts_label} ({attempts}); got: {joined}")
    return pass_at_ks, pass_hat_ks


def _resolve_metric_ks(args: argparse.Namespace) -> tuple[tuple[int, ...], tuple[int, ...]]:
    return _resolve_metric_ks_for_attempts(
        args.attempts,
        args.pass_at,
        args.pass_hat,
        attempts_label="--attempts",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m harness_bench")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List all benchmark tasks")
    p_list.add_argument("--json", action="store_true", help="Emit the selected task index as JSON")
    p_list.set_defaults(func=_cmd_list)

    p_version = sub.add_parser("version", help="Show benchmark task-set version metadata")
    p_version.add_argument("--json", action="store_true", help="Print metadata as JSON")
    p_version.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if task registry and version metadata disagree",
    )
    p_version.set_defaults(func=_cmd_version)

    p_summarize_json = sub.add_parser(
        "summarize-json",
        help="Summarize an existing benchmark results JSON",
    )
    p_summarize_json.add_argument("json_path", type=Path, help="Path to a results JSON")
    _add_pass_metric_args(p_summarize_json)
    p_summarize_json.set_defaults(func=_cmd_summarize_json)

    p_run = sub.add_parser("run", help="Run benchmark with the GigaChat agent")
    p_run.add_argument(
        "--task",
        action="append",
        help="Task id (repeatable). Run all tasks if omitted.",
    )
    p_run.add_argument(
        "--keep",
        action="store_true",
        help="Keep temp workspaces for inspection",
    )
    p_run.add_argument(
        "--recursion-limit",
        type=int,
        default=0,
        help="Optional graph step cap per task; 0 means unlimited (default)",
    )
    p_run.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Run up to N tasks in parallel (default: 1; uses a thread pool, "
        "each task still has its own isolated TemporaryDirectory).",
    )
    _add_metric_args(p_run)
    _add_json_output(p_run)
    p_run.add_argument(
        "--allow-task-failures",
        action="store_true",
        help=(
            "Exit 0 when the harness completes even if some benchmark tasks fail. "
            "Useful for smoke tests that validate runner mechanics rather than model quality."
        ),
    )
    p_run.set_defaults(func=_cmd_run)

    p_or = sub.add_parser(
        "run-openrouter",
        help=(
            "Run benchmark with a deepagents agent backed by an OpenRouter model "
            "(no GigaChat-specific harness profile applied)."
        ),
    )
    p_or.add_argument("--task", action="append", help="Task id (repeatable)")
    p_or.add_argument(
        "--model",
        default=DEFAULT_OPENROUTER_MODEL,
        help=f"OpenRouter model id (default: {DEFAULT_OPENROUTER_MODEL}).",
    )
    p_or.add_argument("--keep", action="store_true", help="Keep temp workspaces")
    p_or.add_argument("--recursion-limit", type=int, default=0,
                        help="Optional graph step cap; 0 means unlimited (default).")
    p_or.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help=(
            "Optional ChatOpenAI max_tokens override. Leave unset to preserve "
            "the provider/model default."
        ),
    )
    p_or.add_argument("--concurrency", type=int, default=1)
    p_or.add_argument(
        "--rli",
        action="store_true",
        help=(
            "Run task tools and verification in isolated RLI sessions. "
            "Requires --isolation none. The image must contain this task-set version; "
            "override the environment with HARNESS_BENCH_RLI_ENV and HARNESS_BENCH_RLI_VERSION."
        ),
    )
    p_or.add_argument(
        "--transient-attempts",
        type=int,
        default=5,
        help=(
            "Total attempts for transient model HTTP/timeout/transport errors "
            "before counting the task as failed (default: 5)."
        ),
    )
    p_or.add_argument(
        "--forward-reasoning-history",
        action="store_true",
        help=(
            "Replay assistant reasoning traces (reasoning_content / reasoning) "
            "in subsequent model requests. Changes token spend and scores, so "
            "runs that differ in this flag are not comparable."
        ),
    )
    p_or.add_argument(
        "--compact-at-tokens",
        type=int,
        default=None,
        help=(
            "Make deepagents auto-compact (summarize) the conversation once a "
            "prompt reaches this many tokens by deepagents' approximate count, "
            "e.g. 128000. Default: deepagents' fallback of 170000 for models "
            "without a profile. Changes agent behavior on long tasks."
        ),
    )
    p_or.add_argument(
        "--prompt-cache",
        action="store_true",
        help=(
            "Ask the gateway to cache the prompt prefix (top-level "
            "cache_control, honored for Anthropic models on OpenRouter-style "
            "gateways). Cuts cost; does not change model inputs."
        ),
    )
    p_or.add_argument(
        "--no-subagents",
        action="store_true",
        help=(
            "Disable deepagents' auto-added general-purpose subagent (no `task` "
            "tool), so the whole trajectory stays in one context."
        ),
    )
    p_or.add_argument(
        "--responses-api",
        action="store_true",
        help=(
            "Call the model through the OpenAI Responses API instead of Chat "
            "Completions, with reasoning items kept encrypted and replayed each "
            "turn. Needed for models that reject reasoning_effort together "
            "with tools on Chat Completions (e.g. openai/gpt-6-luna)."
        ),
    )
    _add_metric_args(p_or)
    p_or.add_argument(
        "--harness-profile",
        dest="harness_profile",
        default=None,
        help=(
            "Bridge a registered built-in deepagents harness profile onto the "
            "chosen OpenRouter model so it actually applies (e.g. "
            "'anthropic:claude-sonnet-4-6' for the built-in Claude Sonnet 4.6 "
            "profile). The GigaChat profile is never registered by this runner."
        ),
    )
    _add_json_output(p_or)
    p_or.add_argument(
        "--allow-task-failures",
        action="store_true",
        help="Exit 0 when the harness completes even if some benchmark tasks fail.",
    )
    p_or.add_argument(
        "--fail-on-runtime-error",
        action="store_true",
        help=(
            "Exit non-zero and stop scheduling more tasks when a task fails with "
            "an agent/runtime exception recorded in the JSON error field."
        ),
    )
    p_or.add_argument("--isolation", choices=("bwrap", "none"), default="bwrap",
                      help="Per-task Linux worker sandbox (default); none retains the diagnostic in-process runner")
    p_or.add_argument("--sandbox-manifest", type=Path, help="Additional trusted runtime paths for editable dependencies")
    p_or.add_argument("--artifacts-dir", type=Path, help="Persistent per-execution model/tool evidence")
    p_or.set_defaults(func=_cmd_run_openrouter)

    p_pure = sub.add_parser(
        "run-pure",
        help=(
            "Run benchmark with pure deepagents + GigaChat "
            "(without deepagents_gigachat register_harness)."
        ),
    )
    p_pure.add_argument("--task", action="append", help="Task id (repeatable)")
    p_pure.add_argument("--keep", action="store_true", help="Keep temp workspaces")
    p_pure.add_argument("--recursion-limit", type=int, default=0,
                        help="Optional graph step cap; 0 means unlimited (default).")
    p_pure.add_argument("--concurrency", type=int, default=1)
    _add_metric_args(p_pure)
    _add_json_output(p_pure)
    p_pure.add_argument(
        "--allow-task-failures",
        action="store_true",
        help="Exit 0 when the harness completes even if some benchmark tasks fail.",
    )
    p_pure.set_defaults(func=_cmd_run_pure)

    p_gold = sub.add_parser(
        "verify-gold",
        help="Sanity-check verifiers against the gold solutions (no LLM calls)",
    )
    p_gold.add_argument("--task", action="append", help="Task id (repeatable)")
    p_gold.set_defaults(func=_cmd_verify_gold)

    p_apply_gold = sub.add_parser(
        "apply-gold",
        help="Apply one task's gold solution to a workspace (no Docker required)",
    )
    p_apply_gold.add_argument("--task", required=True, help="Task id")
    p_apply_gold.add_argument(
        "--workspace",
        default=".",
        help="Workspace path to modify (default: current directory)",
    )
    p_apply_gold.set_defaults(func=_cmd_apply_gold)

    p_verify_task = sub.add_parser(
        "verify-task",
        help="Run one task verifier against a workspace (no Docker required)",
    )
    p_verify_task.add_argument("--task", required=True, help="Task id")
    p_verify_task.add_argument(
        "--workspace",
        default=".",
        help="Workspace path to inspect (default: current directory)",
    )
    p_verify_task.add_argument("--json", action="store_true", help="Print result as JSON")
    p_verify_task.add_argument(
        "--trusted-evidence", type=Path,
        help="Host-owned service evidence outside the workspace, required for wave 19 replay",
    )
    p_verify_task.set_defaults(func=_cmd_verify_task)

    p_harbor = sub.add_parser(
        "export-harbor",
        help="Generate a local Harbor dataset from the benchmark task registry",
    )
    p_harbor.add_argument(
        "--output",
        default="harbor_dataset",
        help="Output directory (default: harbor_dataset)",
    )
    p_harbor.add_argument(
        "--task",
        action="append",
        help="Task id (repeatable). Export all tasks if omitted.",
    )
    p_harbor.add_argument("--org", default="ai-forever", help="Harbor org namespace")
    p_harbor.add_argument(
        "--dataset",
        default="harness-bench-fast",
        help="Harbor dataset name",
    )
    p_harbor.add_argument(
        "--clean",
        action="store_true",
        help="Delete the output directory before exporting",
    )
    p_harbor.set_defaults(func=_cmd_export_harbor)

    p_cli = sub.add_parser(
        "run-cli",
        help=(
            "Run benchmark via an external CLI agent (default: "
            f"`{DEFAULT_CLI_COMMAND}`)."
        ),
    )
    p_cli.add_argument(
        "--task",
        action="append",
        help="Task id (repeatable). Run all tasks if omitted.",
    )
    p_cli.add_argument(
        "--keep",
        action="store_true",
        help="Keep temp workspaces for inspection",
    )
    p_cli.add_argument(
        "--cli-command",
        default=DEFAULT_CLI_COMMAND,
        help=(
            "Shell command-line prefix invoked per task. The task prompt is "
            "appended as the final argument unless --cli-prompt-stdin is set. Default: "
            f"'{DEFAULT_CLI_COMMAND}'."
        ),
    )
    p_cli.add_argument(
        "--cli-prompt-stdin",
        action="store_true",
        help="Send the task prompt on stdin instead of appending an argument.",
    )
    p_cli.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Sanitary per-task timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    p_cli.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Run up to N tasks in parallel (default: 1).",
    )
    _add_metric_args(p_cli)
    p_cli.add_argument(
        "--transient-retries",
        type=_nonnegative_int,
        default=DEFAULT_TRANSIENT_RETRIES,
        help="Extra whole-task attempts after transient CLI failures (0 disables retries).",
    )
    _add_json_output(p_cli)
    p_cli.add_argument(
        "--allow-task-failures",
        action="store_true",
        help="Exit 0 when the harness completes even if some benchmark tasks fail.",
    )
    p_cli.add_argument("--isolation", choices=("bwrap", "none"), default="bwrap",
                       help="Per-task allowlisted Linux sandbox (default: bwrap); none is diagnostic only.")
    p_cli.add_argument("--sandbox-manifest", type=Path, help="JSON runtime_paths allowlist for custom CLI dependencies")
    p_cli.add_argument("--artifacts-dir", type=Path, help="Persistent per-execution stdout, stderr, prompts and native traces")
    p_cli.set_defaults(func=_cmd_run_cli)

    for command in ("list", "run", "run-openrouter", "run-pure", "run-cli", "verify-gold"):
        sub.choices[command].add_argument(
            "--suite",
            choices=sorted(SUITES),
            default="default",
            help=(
                "Task suite when no --task is given: 'default' is the scored "
                f"task registry (531 tasks, v{TASK_SET_VERSION}, including calibration controls); 'light' selects tasks 1-391, "
                "'medium' selects historical tasks 392-471 plus ten selected wave21 tasks (90 total); "
                "'medium-historical80' selects tasks 392-471; 'long' is the long-context "
                "wave (tasks 392-411), 'reflect' is the tool-reflection "
                "wave inside it (tasks 412-431), 'feasibility' is wave 19 (tasks 432-471), "
                "'general-hard' is wave 20 (tasks 472-511); 'composite-hard' "
                "is the selected ten-task wave 21; 'composite-hard-calibration' "
                "retains all twenty original coupled workflows (tasks 512-531)."
            ),
        )
    for command in ("list", "run", "run-openrouter", "run-pure", "run-cli", "verify-gold", "export-harbor"):
        sub.choices[command].add_argument(
            "--from-task",
            type=int,
            metavar="N",
            help="Only tasks numbered N or higher (inclusive), e.g. 1; narrows --suite.",
        )
        sub.choices[command].add_argument(
            "--to-task",
            type=int,
            metavar="M",
            help="Only tasks numbered M or lower (inclusive), e.g. 391 to leave out the long wave.",
        )
    return parser


def _command_for_argv(argv: list[str] | None) -> str:
    args = sys.argv[1:] if argv is None else argv
    return shlex.join(["python", "-m", "harness_bench", *args])


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_task_range(parser, args)
    set_results_json_command(_command_for_argv(argv))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user; shutdown complete.", file=sys.stderr)
        return 130
    finally:
        set_results_json_command(None)


if __name__ == "__main__":
    sys.exit(main())

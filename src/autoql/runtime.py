"""Shared persistence and bounded subprocess execution; no agent access to host shell."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading
import time
from dataclasses import asdict, dataclass


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Limits:
    analysis_max_model_calls: int = 30
    analysis_max_tool_calls: int = 60
    spec_repair_limit: int = 2
    evidence_refresh_limit: int = 3
    # Unified per-attempt model-call budget (covers retrieval, draft edits, and retries).
    query_model_calls_per_attempt: int = 14
    # Unified per-attempt model-call budget for Stage 3 RefinementAgent (aligned with Stage 1).
    refinement_model_calls_per_attempt: int = 14
    # Retained for backward-compatible Limits JSON; tool calls are no longer separately capped.
    query_tool_calls_per_attempt: int = 10
    search_queries_per_call: int = 4
    retrieval_top_k: int = 2
    document_max_chars: int = 5120
    # Caps consecutive malformed/DSML replies within query_model_calls_per_attempt.
    query_parse_retries: int = 2
    max_compile_repairs: int = 3
    max_semantic_repairs: int = 3
    max_query_attempts: int = 7
    max_query_model_calls: int = 100
    generalization_max_compile_repairs: int = 3
    generalization_max_semantic_repairs: int = 4
    generalization_max_query_attempts: int = 7
    generalization_max_query_model_calls: int = 100
    early_stop_stagnant_rounds: int = 2
    seed_max_model_calls: int = 25
    seed_max_tool_calls: int = 60
    seed_semantic_max_regens: int = 2
    router_max_rounds: int = 3
    router_max_model_calls: int = 6
    variant_max_model_calls: int = 20
    variant_max_tool_calls: int = 40
    # 0 = uncapped (select all genuinely applicable strategies among active V2 strategies).
    variant_max_active_strategies: int = 0
    variant_v2_batch_max_model_calls: int = 24
    variant_v2_batch_max_tool_calls: int = 48
    orig_alert_explosion_factor: int = 5
    orig_alert_explosion_floor: int = 50
    llm_transport_retries: int = 7
    llm_request_timeout_seconds: int = 600
    llm_connect_timeout_seconds: int = 30
    llm_read_timeout_seconds: int = 300
    llm_write_timeout_seconds: int = 60
    llm_pool_timeout_seconds: int = 30
    retrieval_timeout_seconds: int = 30
    compile_timeout_seconds: int = 180
    database_run_timeout_seconds: int = 300
    task_wall_timeout_seconds: int = 0
    generalization_task_wall_timeout_seconds: int = 0
    query_graph_recursion_limit: int = 512

    def __post_init__(self):
        if any(not isinstance(v, int) or v < 0 for v in asdict(self).values()):
            raise ValueError('Limits must be nonnegative integers')


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    os.replace(temporary, path)


def write_json(path: Path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, default=str) + '\n')


def compute_deadline(timeout_seconds: int | float | None) -> float | None:
    """Return an epoch deadline for positive timeout_seconds, or None when disabled (0)."""
    if timeout_seconds is None or timeout_seconds <= 0:
        return None
    return time.time() + float(timeout_seconds)


def remaining(deadline: float | None, timeout: float) -> float:
    if deadline is None:
        return float(timeout)
    value = min(timeout, deadline - time.time())
    if value <= 0:
        raise BudgetExceeded('Task wall-clock budget exhausted')
    return value


def command(args: list[str], timeout=120, cwd=None) -> str:
    from autoql.thread_limits import (
        TRANSIENT_RESOURCE_RETRY_DELAYS,
        is_transient_resource_error,
        with_codeql_jvm_args,
    )
    effective_args = with_codeql_jvm_args(args)
    delays = TRANSIENT_RESOURCE_RETRY_DELAYS
    for attempt in range(len(delays) + 1):
        try:
            result = subprocess.run(effective_args, cwd=cwd, capture_output=True, timeout=timeout)
        except BlockingIOError:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            raise
        if not result.returncode:
            return result.stdout.decode('utf-8', errors='replace')
        stderr_text = result.stderr.decode('utf-8', errors='replace')
        stdout_text = result.stdout.decode('utf-8', errors='replace')
        if attempt < len(delays) and is_transient_resource_error(stderr_text + '\n' + stdout_text):
            time.sleep(delays[attempt])
            continue
        raise RuntimeError(stderr_text[-12000:])
    raise RuntimeError('Command failed unexpectedly')

from typing import TypedDict


class QueryState(TypedDict, total=False):
    messages: list
    query_code: str
    query_path: str
    final_query_path: str
    target_only_verified_path: str
    candidate_count: int
    generation_phase: str
    attempt: int
    calls: int
    tool_calls: int
    parse_retries: int
    compile_repairs: int
    semantic_repairs: int
    stagnant_rounds: int
    evidence_request_count: int
    evidence_request: dict
    history: list
    feedback: str
    route: str
    final_status: str
    stop_reason: str
    evaluation: dict
    last_compilable_query: str
    best_query: dict | None
    baseline_orig_non_target_alerts: int
    use_best_as_repair_base: bool
    seed_alignment: dict
    seed_lock: dict
    variant_suite_lock: dict
    variant_generation: dict
    four_dim_evaluation: dict

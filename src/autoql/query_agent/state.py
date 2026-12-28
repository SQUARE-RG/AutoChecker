from typing import TypedDict


class QueryState(TypedDict, total=False):
    messages: list
    query_code: str
    query_path: str
    final_query_path: str
    target_only_verified_path: str
    candidate_count: int
    q0_candidate: int
    workflow_stage: str
    resume_from_q0_mode: bool
    generation_phase: str
    attempt: int
    calls: int
    tool_calls: int
    retrieval_tool_calls: int
    draft_tool_calls: int
    draft_modified: bool
    parse_retries: int
    compile_repairs: int
    semantic_repairs: int
    gen_attempts: int
    gen_compile_repairs: int
    gen_semantic_repairs: int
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
    rejected_attempts: list
    orig_regressed: bool
    attempt_include_ast: bool
    seed_alignment: dict
    seed_lock: dict
    variant_suite_lock: dict
    variant_generation: dict
    four_dim_evaluation: dict

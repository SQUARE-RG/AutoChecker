"""CLI entry point for running AutoQL in a selected pipeline mode."""
from __future__ import annotations

from autoql.thread_limits import configure_process_thread_limits

# Apply CPU/thread limits before any heavy numerical/ML/Chroma library is imported.
configure_process_thread_limits()

import argparse
from dataclasses import asdict, replace
import hashlib
from pathlib import Path
import shutil
import time
import traceback
import json
import fcntl

from autoql.runtime import Limits, BudgetExceeded, compute_deadline, write_json, write_text
from autoql.task_loader import (PatchTask, UnsupportedInput, load_task,
                                validate_codeql_databases)
from autoql.timing import CURRENT, TimingRecorder, timing_span


def _load_v2_spec(path: Path) -> dict:
    from autoql.analysis_agent.schemas import VulnerabilitySpec
    value = json.loads(path.read_text(encoding='utf-8'))
    return VulnerabilitySpec.model_validate(value).model_dump()


def _load_query_state(path: Path, deadline: float) -> dict | None:
    if not path.is_file():
        return None
    from langchain_core.messages import messages_from_dict
    state = json.loads(path.read_text(encoding='utf-8'))
    state['messages'] = messages_from_dict(state.get('messages', []))
    # A parser upgrade may be able to consume an already completed response
    # without spending another model call or changing the saved deadline.
    if (state.get('final_status') == 'budget_exhausted' and
            state.get('route') == 'finish' and
            state.get('feedback', '').startswith((
                'Return exactly one complete query_code:',
                'Return exactly one complete ```query fenced block'))):
        from autoql.query_agent.nodes import extract_query
        try:
            extract_query(state['messages'][-1].content)
        except (ValueError, IndexError, TypeError):
            pass
        else:
            write_json(path.parent / 'parser_recovery.json', {
                'reason': 'Parser now accepts the saved complete query response',
                'preserved_deadline': deadline,
                'additional_model_calls': 0,
            })
            state.update(route='extract', final_status='')
    return state


def _fresh_initial_query_state(evidence_request_count: int) -> dict:
    """Start initial generation without consuming a candidate iteration."""
    return {
        'candidate_count': 0,
        'attempt': 0,
        'q0_candidate': 0,
        'workflow_stage': 'q0_synthesis',
        'resume_from_q0_mode': False,
        'compile_repairs': 0,
        'semantic_repairs': 0,
        'gen_attempts': 0,
        'gen_compile_repairs': 0,
        'gen_semantic_repairs': 0,
        'evidence_request_count': evidence_request_count,
        'history': [],
        'query_code': '',
        'query_path': '',
        'feedback': '',
        'generation_phase': 'initial',
        'final_status': '',
        'route': 'prep',
    }


def _resolve_q0_source(
    source: Path,
    *,
    cve: str | None = None,
    commit: str | None = None,
) -> dict:
    """Resolve and validate an existing Q0 run directory (or .ql file inside it)."""
    resolved = Path(source).resolve()
    if resolved.is_file():
        q0_dir = resolved.parent
        q0_query_path = resolved
    elif resolved.is_dir():
        q0_dir = resolved
        target_only = q0_dir / 'target_only_verified.ql'
        final_ql = q0_dir / 'final.ql'
        q0_query_path = target_only if target_only.is_file() else final_ql
    else:
        raise FileNotFoundError(f'--resume-from-q0 path does not exist: {source}')

    if not q0_query_path.is_file():
        raise FileNotFoundError(
            f'--resume-from-q0 requires target_only_verified.ql or final.ql under {q0_dir}'
        )
    spec_path = q0_dir / 'vuln_spec.json'
    if not spec_path.is_file():
        raise FileNotFoundError(
            f'--resume-from-q0 requires vuln_spec.json alongside the Q0 query in {q0_dir}'
        )
    manifest_path = q0_dir / 'manifest.json'
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if cve and manifest.get('cve_id') and manifest['cve_id'].upper() != cve.upper():
            raise ValueError(
                f"--resume-from-q0 CVE mismatch: source has {manifest['cve_id']}, requested {cve}"
            )
        if commit and manifest.get('fix_commit') and manifest['fix_commit'].lower() != commit.lower():
            raise ValueError(
                f"--resume-from-q0 commit mismatch: source has {manifest['fix_commit']}, requested {commit}"
            )
    return {
        'q0_dir': q0_dir,
        'q0_query_path': q0_query_path,
        'spec_path': spec_path,
        'analysis_context_path': q0_dir / 'analysis_context.json',
        'retrieval_cache_path': q0_dir / 'retrieval_cache.json',
        'evidence_ast_dir': q0_dir / 'evidence_ast',
    }


def _stage_resume_from_q0_initial_state(
    q0_info: dict,
    spec: dict,
    output: Path,
    codeql_pack: Path,
) -> dict:
    """Seed candidate-1.ql and initial Stage 2 QueryState from a pre-verified Q0."""
    from autoql.query_agent.nodes import validate_query_text

    raw_q0 = q0_info['q0_query_path'].read_text(encoding='utf-8')
    q0_code = validate_query_text(raw_q0)
    target_only_dst = output / 'target_only_verified.ql'
    query_path = Path(codeql_pack) / 'candidate-1.ql'
    write_text(target_only_dst, q0_code)
    write_text(query_path, q0_code)
    write_text(output / 'attempts' / '1' / 'query.ql', q0_code)
    write_json(output / 'attempts' / '1' / 'vuln_spec.json', spec)
    write_json(output / 'q0_source_metadata.json', {
        'source_dir': str(q0_info['q0_dir']),
        'source_query_path': str(q0_info['q0_query_path']),
        'query_sha256': hashlib.sha256(q0_code.encode('utf-8')).hexdigest(),
    })
    return {
        'candidate_count': 1,
        'attempt': 1,
        'q0_candidate': 1,
        'workflow_stage': 'generalization',
        'resume_from_q0_mode': True,
        'compile_repairs': 0,
        'semantic_repairs': 0,
        'gen_attempts': 0,
        'gen_compile_repairs': 0,
        'gen_semantic_repairs': 0,
        'stagnant_rounds': 0,
        'evidence_request_count': 0,
        'history': [f"Seeded Q0 from {q0_info['q0_query_path']}"],
        'query_code': q0_code,
        'query_path': str(query_path),
        'target_only_verified_path': str(target_only_dst),
        'feedback': '',
        'generation_phase': 'initial',
        'final_status': '',
        'route': 'compile',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--commit', help='Complete 40-character fix commit SHA')
    source.add_argument('--cve', help='CVE ID resolved through project_info.csv, for example CVE-2022-25842')
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--output', type=Path)
    parser.add_argument('--dataset', type=Path)
    parser.add_argument('--limits', type=Path, help='JSON overrides for default budgets/timeouts')
    parser.add_argument('--run-mode', choices=('analysis', 'full'), default='analysis',
                        help='analysis stops after vuln_spec; full continues through query verification')
    parser.add_argument('--preflight-only', action='store_true',
                        help='full mode only: validate databases, CodeQL and ground truth without LLM calls')
    parser.add_argument('--resume', action='store_true', help='Resume --output without resetting budgets/deadline')
    parser.add_argument('--resume-from-q0', type=Path,
                        help='Existing Q0 run directory (or .ql file inside one) to run Stage 2 generalization directly without re-running Analysis or Q0 synthesis')
    parser.add_argument('--seed-buggy-db', type=Path, help='Existing seed_buggy_db directory for anchor alignment gate')
    parser.add_argument('--seed-fixed-db', type=Path, help='Existing seed_fixed_db directory for anchor alignment gate')
    parser.add_argument('--seed-buggy-src', type=Path, help='Optional companion seed_buggy_src directory')
    parser.add_argument('--seed-fixed-src', type=Path, help='Optional companion seed_fixed_src directory')
    parser.add_argument('--seed-verification', type=Path, help='Optional companion seed_verification.json path')
    parser.add_argument('--seed-target-mapping', type=Path, help='Optional explicit seed_target_mapping.json path')
    parser.add_argument('--enable-seed-gate', action='store_true',
                        help='Enable existing-seed dual-DB alignment gate even if seed paths are absent (records missing items)')
    parser.add_argument('--enable-generalization', action='store_true',
                        help='Enable full closed-loop generalization verification (lazy SeedAgent + Router + frozen VariantAgent + 3 stop points)')
    parser.add_argument('--variant-mode', choices=('v1', 'v2'), default='v1',
                        help='Variant generalization engine: v1 (Dim1/Dim2 paired) or v2 (MaD-guided 13-strategy packed dual DB)')
    parser.add_argument('--variant-dimensions', nargs='+',
                        default=['dim1_context_syntax', 'dim2_interproc_dependency'],
                        help='Active variant dimensions when --enable-generalization is set with --variant-mode v1')
    args = parser.parse_args()
    if args.preflight_only and args.run_mode != 'full':
        parser.error('--preflight-only belongs to full mode and is unavailable in analysis mode')
    if args.resume_from_q0:
        if args.run_mode != 'full' or args.preflight_only:
            parser.error('--resume-from-q0 requires --run-mode full without --preflight-only')
        if args.resume:
            parser.error('--resume-from-q0 cannot be combined with --resume')
        if not (args.enable_generalization or args.enable_seed_gate or args.seed_buggy_db or args.seed_fixed_db):
            parser.error('--resume-from-q0 requires --enable-generalization (or --enable-seed-gate)')
    input_label = args.commit[:12] if args.commit else args.cve.upper()
    default_suffix = '-gen-' if args.resume_from_q0 else '-'
    output = args.output or args.root / 'autoql_runs' / (input_label + default_suffix + time.strftime('%Y%m%d-%H%M%S'))
    q0_info = None
    if args.resume_from_q0:
        q0_info = _resolve_q0_source(args.resume_from_q0, cve=args.cve, commit=args.commit)
        if q0_info['q0_dir'].resolve() == output.resolve():
            raise ValueError(
                'Use a fresh --output directory for --resume-from-q0 so the original Q0 run artifacts remain intact'
            )
    limits = Limits(**json.loads(args.limits.read_text())) if args.limits else Limits()
    if args.enable_generalization:
        limits = replace(
            limits,
            task_wall_timeout_seconds=max(
                limits.task_wall_timeout_seconds, limits.generalization_task_wall_timeout_seconds
            ),
        )
    deadline = compute_deadline(limits.task_wall_timeout_seconds)
    final = {'final_status': 'infrastructure_error', 'manual_review': 'pending'}
    owned_run = False
    run_lock = None
    llm = None
    timing = TimingRecorder()
    timing_token = CURRENT.set(timing)
    session_span = timing.span('task.session', 'session')
    session_span.__enter__()
    try:
        if args.resume:
            if not args.output:
                raise ValueError('--resume requires --output')
            manifest = json.loads((output / 'manifest.json').read_text())
            if args.commit and manifest['fix_commit'] != args.commit.lower():
                raise ValueError('Resume commit does not match manifest')
            if args.cve and manifest['cve_id'].upper() != args.cve.upper():
                raise ValueError('Resume CVE does not match manifest')
            task = PatchTask(**{k: v for k, v in manifest.items() if k in PatchTask.__dataclass_fields__})
            if args.cve:
                task.input_kind = 'cve'
            limits = Limits(**json.loads((output / 'limits.json').read_text()))
            if (output / 'run_control.json').exists():
                control = json.loads((output / 'run_control.json').read_text())
                deadline = control['deadline']
                saved_mode = control.get('run_mode', 'full')
                if saved_mode == 'full' and args.run_mode == 'analysis':
                    raise ValueError('Cannot resume a full run in analysis-only mode')
            if (output / 'budget.json').exists():
                deadline = json.loads((output / 'budget.json').read_text())['deadline']
            prior = json.loads((output / 'result.json').read_text()) if (output / 'result.json').exists() else {}
            completed = prior.get('final_status')
            if (completed == 'query_verified' or
                    args.run_mode == 'analysis' and completed == 'analysis_completed' or
                    args.preflight_only and completed == 'preflight_passed'):
                final = prior
                return 0
        else:
            task = load_task(args.commit, args.root.resolve(), output, args.dataset, cve=args.cve)
        run_lock = (output / '.run.lock').open('a')
        fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owned_run = True
        timing.attach(output, resume=args.resume)
        write_json(output / 'run_control.json', {'deadline': deadline, 'run_mode': args.run_mode})
        write_json(output / 'limits.json', asdict(limits))
        codeql = None
        evaluator = None
        if args.run_mode == 'full':
            from autoql.query_agent.codeql import CodeQL
            from autoql.query_agent.evaluator import Evaluator
            with timing_span('preflight', 'stage'):
                databases = validate_codeql_databases(task)
                codeql = CodeQL(output, limits, deadline)
                buggy_methods = codeql.structure(task.buggy_db_path, 'buggy')
                fixed_methods = codeql.structure(task.fixed_db_path, 'fixed')
                evaluator = Evaluator(task, buggy_methods, fixed_methods)
            write_json(output / 'preflight.json', {
                'databases': databases,
                'buggy_functions': len(buggy_methods),
                'fixed_functions': len(fixed_methods),
                'granularity': evaluator.granularity,
                'fixed_mapping_unresolved': evaluator.mapping_unknown,
                'deleted_targets': evaluator.deleted,
                'java_pack': str(codeql.java_pack),
            })

        if args.preflight_only:
            final['final_status'] = 'preflight_passed'
        else:
            from autoql.llm import StreamingLLM
            from autoql.analysis_agent.agent import AnalysisAgent
            from autoql.analysis_agent.evidence_registry import EvidenceRegistry
            from autoql.analysis_agent.vulnerability_metadata import load_vulnerability_metadata
            context_path = output / 'analysis_context.json'
            spec_path = output / 'vuln_spec.json'
            llm = StreamingLLM(args.root, output, limits, deadline)
            if q0_info is not None:
                spec = _load_v2_spec(q0_info['spec_path'])
                write_json(spec_path, spec)
                if q0_info['analysis_context_path'].is_file():
                    shutil.copy2(q0_info['analysis_context_path'], context_path)
                if q0_info['retrieval_cache_path'].is_file():
                    shutil.copy2(q0_info['retrieval_cache_path'], output / 'retrieval_cache.json')
                if q0_info['evidence_ast_dir'].is_dir():
                    shutil.copytree(
                        q0_info['evidence_ast_dir'],
                        output / 'evidence_ast',
                        dirs_exist_ok=True,
                    )
                analysis = None
            else:
                if args.resume and context_path.exists():
                    vulnerability_metadata = json.loads(context_path.read_text())
                else:
                    vulnerability_metadata = load_vulnerability_metadata(task)
                    if vulnerability_metadata is not None:
                        write_json(context_path, vulnerability_metadata)
                analysis = AnalysisAgent(
                    task, EvidenceRegistry(task), llm, limits,
                    vulnerability_metadata)
                spec = (_load_v2_spec(spec_path)
                        if args.resume and spec_path.exists() else analysis.run())

            if args.run_mode == 'analysis':
                final.update(
                    final_status='analysis_completed',
                    evidence_count=len(spec['evidence']))
            else:
                from autoql.query_agent.graph import run_query
                from autoql.query_agent.tools import RetrievalContext
                retrieval = RetrievalContext(output, limits)
                if q0_info is not None:
                    initial = _stage_resume_from_q0_initial_state(
                        q0_info, spec, output, codeql.pack)
                else:
                    initial = (_load_query_state(output / 'query_state.json', deadline)
                               if args.resume else None)
                refresh_path = output / 'evidence_refresh.json'
                refresh_state = (json.loads(refresh_path.read_text())
                                 if refresh_path.exists() else {})
                refresh_count = refresh_state.get('count', 0)

                def complete_refresh(before_spec, reason, request_index,
                                     request_dir):
                    request_record = {
                        'request_index': request_index,
                        'reason': reason,
                        'status': 'analysis_running',
                    }
                    write_json(request_dir / 'request.json', request_record)
                    write_json(refresh_path, {
                        'count': request_index,
                        'status': 'analysis_running',
                        'request_dir': str(request_dir),
                    })
                    updated = analysis.refresh_evidence(
                        before_spec, reason, request_index)
                    write_json(request_dir / 'vuln_spec.after.json', updated)
                    brief_path = output / 'analysis_brief.json'
                    if brief_path.exists():
                        write_json(
                            request_dir / 'analysis_brief.json',
                            json.loads(brief_path.read_text()))
                    request_record.update(
                        status='completed', evidence_changed=True)
                    write_json(request_dir / 'request.json', request_record)
                    write_json(refresh_path, {
                        'count': request_index,
                        'status': 'completed',
                        'request_dir': str(request_dir),
                    })
                    # Commit the latest root spec last. On resume, the completed
                    # versioned artifact is authoritative and repairs this copy.
                    write_json(spec_path, updated)
                    return updated

                refresh_status = refresh_state.get('status')
                request_dir_value = refresh_state.get('request_dir')
                if (refresh_count and refresh_status == 'completed' and
                        request_dir_value):
                    completed_path = (Path(request_dir_value) /
                                      'vuln_spec.after.json')
                    if completed_path.exists():
                        spec = _load_v2_spec(completed_path)
                        write_json(spec_path, spec)
                    if (initial is None or
                            initial.get('evidence_request_count', 0) <
                            refresh_count or
                            initial.get('final_status') == 'needs_evidence'):
                        initial = _fresh_initial_query_state(refresh_count)
                elif (refresh_count and
                      refresh_status in ('requested', 'analysis_running') and
                      request_dir_value):
                    pending_dir = Path(request_dir_value)
                    request_record = json.loads(
                        (pending_dir / 'request.json').read_text())
                    before_spec = _load_v2_spec(
                        pending_dir / 'vuln_spec.before.json')
                    spec = complete_refresh(
                        before_spec, request_record['reason'], refresh_count,
                        pending_dir)
                    initial = _fresh_initial_query_state(refresh_count)
                elif initial is None:
                    initial = _fresh_initial_query_state(refresh_count)
                else:
                    initial.setdefault(
                        'evidence_request_count', refresh_count)

                variants_dir = output / 'variants'
                has_existing_seed_artifacts = any(
                    (variants_dir / name).exists()
                    for name in (
                        'seed_buggy_db',
                        'seed_fixed_db',
                        'seed_verification.json',
                        'seed_lock.json',
                    )
                )
                seed_gate_requested = bool(
                    args.enable_seed_gate
                    or args.seed_buggy_db
                    or args.seed_fixed_db
                    or args.seed_buggy_src
                    or args.seed_fixed_src
                    or args.seed_verification
                    or args.seed_target_mapping
                    or has_existing_seed_artifacts
                )
                variant_gate = None
                if args.enable_generalization:
                    from autoql.variant_gen.orchestrator import build_full_generalization_gate
                    variant_gate = build_full_generalization_gate(
                        task=task,
                        spec=spec,
                        output_dir=output,
                        codeql=codeql,
                        evaluator=evaluator,
                        llm=llm,
                        limits=limits,
                        deadline=deadline,
                        variant_mode=args.variant_mode,
                        active_dimensions=tuple(args.variant_dimensions),
                        seed_buggy_db=args.seed_buggy_db,
                        seed_fixed_db=args.seed_fixed_db,
                        seed_buggy_src=args.seed_buggy_src,
                        seed_fixed_src=args.seed_fixed_src,
                        seed_verification_path=args.seed_verification,
                        seed_target_mapping_path=args.seed_target_mapping,
                    )
                elif seed_gate_requested:
                    from autoql.variant_gen.variant_gate import VariantGenerationGate
                    variant_gate = VariantGenerationGate(
                        output_dir=output,
                        codeql=codeql,
                        evaluator=evaluator,
                        limits=limits,
                        task=task,
                        seed_buggy_db=args.seed_buggy_db,
                        seed_fixed_db=args.seed_fixed_db,
                        seed_buggy_src=args.seed_buggy_src,
                        seed_fixed_src=args.seed_fixed_src,
                        seed_verification_path=args.seed_verification,
                        seed_target_mapping_path=args.seed_target_mapping,
                    )

                while True:
                    if variant_gate is not None:
                        state = run_query(
                            task, spec, llm, retrieval, codeql, evaluator, limits,
                            initial, variant_gate=variant_gate)
                    else:
                        state = run_query(
                            task, spec, llm, retrieval, codeql, evaluator, limits,
                            initial)
                    final.update({
                        key: value for key, value in state.items()
                        if key not in ('messages', 'query_code', 'best_query')
                    })
                    if isinstance(state.get('best_query'), dict):
                        final['best_query'] = {
                            k: v for k, v in state['best_query'].items()
                            if k not in ('query_code', 'evaluation')
                        }
                    if state['final_status'] != 'needs_evidence':
                        final.pop('evidence_request', None)
                        break
                    if (state.get('candidate_count', 0) != 0 or
                            state.get('generation_phase') != 'initial'):
                        raise RuntimeError(
                            'needs_evidence escaped a non-initial query stage')
                    if refresh_count >= limits.evidence_refresh_limit:
                        final.update(
                            final_status='needs_review',
                            reason='evidence_request_limit_reached')
                        break
                    refresh_count += 1
                    request_dir = (
                        output / 'evidence_requests' / str(refresh_count))
                    reason = state['evidence_request']['reason']
                    write_json(request_dir / 'vuln_spec.before.json', spec)
                    write_json(request_dir / 'request.json', {
                        'request_index': refresh_count,
                        'reason': reason,
                        'status': 'requested',
                    })
                    write_json(refresh_path, {
                        'count': refresh_count,
                        'status': 'requested',
                        'request_dir': str(request_dir),
                    })
                    spec = complete_refresh(
                        spec, reason, refresh_count, request_dir)
                    initial = _fresh_initial_query_state(refresh_count)
                    if args.enable_generalization:
                        from autoql.variant_gen.orchestrator import build_full_generalization_gate
                        variant_gate = build_full_generalization_gate(
                            task=task,
                            spec=spec,
                            output_dir=output,
                            codeql=codeql,
                            evaluator=evaluator,
                            llm=llm,
                            limits=limits,
                            deadline=deadline,
                            variant_mode=args.variant_mode,
                            active_dimensions=tuple(args.variant_dimensions),
                            seed_buggy_db=args.seed_buggy_db,
                            seed_fixed_db=args.seed_fixed_db,
                            seed_buggy_src=args.seed_buggy_src,
                            seed_fixed_src=args.seed_fixed_src,
                            seed_verification_path=args.seed_verification,
                            seed_target_mapping_path=args.seed_target_mapping,
                        )
    except UnsupportedInput as exc:
        final.update(final_status='unsupported_input', reason=str(exc))
    except BudgetExceeded as exc:
        final.update(final_status='budget_exhausted', reason=str(exc))
    except Exception as exc:
        final.update(final_status='infrastructure_error', error_type=type(exc).__name__, reason=str(exc))
        traceback.print_exc()
    finally:
        if llm:
            try:
                llm.close()
            except Exception as exc:
                final['client_cleanup_error'] = type(exc).__name__
        session_span.__exit__(None, None, None)
        CURRENT.reset(timing_token)
        # Never replace an existing run; loader enforces a fresh output directory.
        if owned_run:
            timing.summarize(final['final_status'])
            write_json(output / 'result.json', final)
        if run_lock:
            run_lock.close()
        print('AutoQL status:', final['final_status'], 'Artifacts:', output, flush=True)
    return 0 if final['final_status'] in (
        'query_verified', 'preflight_passed', 'analysis_completed') else 1


if __name__ == '__main__':
    raise SystemExit(main())

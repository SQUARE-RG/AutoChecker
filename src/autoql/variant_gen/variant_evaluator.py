"""Multi-dimension paired variant query evaluation and 4-quadrant diagnosis."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
from typing import Any

from autoql.runtime import BudgetExceeded, write_json

from .seed_alignment import evaluate_seed_side_sarif
from .seed_inputs import sha256_file
from .variant_prompts import get_dimension_spec
from .variant_verifier import _query_db_callables

_DIAGNOSIS_TEMPLATES: dict[str, dict[str, tuple[str, str]]] = {
    'dim1_context_syntax': {
        'buggy_miss': (
            'dim1_buggy_overfit',
            '[Dim-1: Vulnerability Naming/Syntax Overfit] The query passed on the original seed '
            'but missed the target in v1_buggy (renamed outer class/method/variables + local syntax refactor). '
            'Remove hardcoded outer class/method/variable names and relax rigid local AST nesting.',
        ),
        'fixed_hit': (
            'dim1_fixed_overfit_or_too_broad',
            '[Dim-1: Fix-Side Naming/Syntax Overfit or Overly Broad Match] The query still alerted on '
            'v1_fixed after renaming and local syntax refactoring. Ensure the repair/guard recognition '
            'does not depend on original variable/method names or rigid inline expression nesting.',
        ),
        'inverted': (
            'dim1_inverted_logic',
            '[Dim-1: Inverted Detection Logic] The query missed v1_buggy while alerting on v1_fixed. '
            'Re-examine the core vulnerability vs. repair predicates.',
        ),
    },
    'dim2_interproc_dependency': {
        'buggy_miss': (
            'dim2_buggy_intraproc_only',
            '[Dim-2: Intraprocedural-Only Vulnerability Match] The query passed on the original seed '
            'but missed v2_buggy after the vulnerability path was split across helper method calls. '
            'Use interprocedural (global) dataflow or transitive call tracking instead of single-method matching.',
        ),
        'fixed_hit': (
            'dim2_fixed_intraproc_only_or_too_broad',
            '[Dim-2: Intraprocedural-Only Fix Recognition] The query still alerted on v2_fixed after '
            'the repair/configuration step was factored into a helper method. Track repair/guard/configuration '
            'calls transitively across helper methods instead of requiring them inside the same method.',
        ),
        'inverted': (
            'dim2_inverted_logic',
            '[Dim-2: Inverted Detection Logic] The query missed v2_buggy while alerting on v2_fixed. '
            'Re-examine interprocedural vulnerability vs. repair predicates.',
        ),
    },
}


def classify_variant_pair(
    buggy_eval: dict[str, Any],
    fixed_eval: dict[str, Any],
    *,
    dimension: str = 'dim1_context_syntax',
    variant_id: str | None = None,
    fixed_target_deleted: bool = False,
) -> dict[str, Any]:
    """Compute the 4-quadrant verdict and actionable QueryAgent diagnosis for any dimension pair."""
    spec = get_dimension_spec(dimension)
    vid = variant_id or spec['variant_id']
    pfx = spec['prefix']
    templates = _DIAGNOSIS_TEMPLATES.get(dimension) or _DIAGNOSIS_TEMPLATES['dim1_context_syntax']

    buggy_hit = bool(buggy_eval['target_hit'])
    if fixed_target_deleted:
        fixed_hit = bool(fixed_eval['total_alerts'] > 0)
    else:
        fixed_hit = bool(fixed_eval['target_hit'])

    if buggy_hit and not fixed_hit:
        verdict = 'PASS'
        reason = None
        feedback = ''
    elif not buggy_hit and not fixed_hit:
        verdict = 'FAIL'
        reason, feedback = templates['buggy_miss']
    elif buggy_hit and fixed_hit:
        verdict = 'FAIL'
        reason, feedback = templates['fixed_hit']
    else:
        verdict = 'FAIL'
        reason, feedback = templates['inverted']

    return {
        'dimension': dimension,
        'variant_id': vid,
        'passed': verdict == 'PASS',
        'verdict': verdict,
        'failure_reason': reason,
        'repair_feedback': feedback,
        'buggy_target_hit': buggy_hit,
        'fixed_target_hit': fixed_hit,
        'buggy_non_target_alerts': buggy_eval['non_target_alert_count'],
        'fixed_non_target_alerts': fixed_eval['non_target_alert_count'],
        f'{pfx}_buggy_target_hit': buggy_hit,
        f'{pfx}_fixed_target_hit': fixed_hit,
        f'{pfx}_buggy_non_target_alerts': buggy_eval['non_target_alert_count'],
        f'{pfx}_fixed_non_target_alerts': fixed_eval['non_target_alert_count'],
        f'{pfx}_buggy': buggy_eval,
        f'{pfx}_fixed': fixed_eval,
    }


def classify_dim1_pair(
    buggy_eval: dict[str, Any],
    fixed_eval: dict[str, Any],
    *,
    fixed_target_deleted: bool = False,
) -> dict[str, Any]:
    """Backward-compatible wrapper for Dimension 1 pair classification."""
    return classify_variant_pair(
        buggy_eval,
        fixed_eval,
        dimension='dim1_context_syntax',
        variant_id='v1_rename_and_reformat',
        fixed_target_deleted=fixed_target_deleted,
    )


def evaluate_query_on_variant_pair(
    *,
    codeql: Any,
    query_path: Path | str,
    var_buggy_db: Path | str,
    var_fixed_db: Path | str,
    var_buggy_src: Path | str,
    var_fixed_src: Path | str,
    ground_truth: dict[str, Any],
    output_dir: Path | str,
    dimension: str | None = None,
    attempt_label: str | int = 1,
) -> dict[str, Any]:
    """Run a candidate query in parallel on (<prefix>_buggy_db, <prefix>_fixed_db) and evaluate against ground_truth."""
    dim = dimension or ground_truth.get('dimension') or 'dim1_context_syntax'
    spec = get_dimension_spec(dim)
    pfx = spec['prefix']
    vid = ground_truth.get('variant_id') or spec['variant_id']

    qpath = Path(query_path).resolve()
    out = Path(output_dir).resolve()
    eval_dir = out / 'variants' / f'eval_{pfx}' / str(attempt_label)
    eval_dir.mkdir(parents=True, exist_ok=True)

    if ground_truth.get('applicable') is False:
        report = {
            'dimension': dim,
            'variant_id': vid,
            'query_path': str(qpath),
            'query_sha256': sha256_file(qpath) if qpath.is_file() else None,
            'applicable': False,
            'skip_reason': ground_truth.get('skip_reason'),
            'passed': True,
            'verdict': 'SKIPPED',
            'failure_reason': None,
            'repair_feedback': '',
        }
        write_json(eval_dir / f'{pfx}_eval_report.json', report)
        return report

    buggy_db = Path(var_buggy_db).resolve()
    fixed_db = Path(var_fixed_db).resolve()
    buggy_src = Path(var_buggy_src).resolve()
    fixed_src = Path(var_fixed_src).resolve()

    buggy_sarif_path = eval_dir / f'{pfx}_buggy.sarif'
    fixed_sarif_path = eval_dir / f'{pfx}_fixed.sarif'

    def _run_side(db: Path, sarif_path: Path, side: str):
        return codeql.analyze_to(str(db), str(qpath), sarif_path, f'{pfx}-{attempt_label}-{side}')

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_buggy = pool.submit(_run_side, buggy_db, buggy_sarif_path, 'buggy')
            f_fixed = pool.submit(_run_side, fixed_db, fixed_sarif_path, 'fixed')
            buggy_sarif, buggy_run = f_buggy.result()
            fixed_sarif, fixed_run = f_fixed.result()
    except BudgetExceeded:
        raise
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError, OSError) as exc:
        report = {
            'dimension': dim,
            'variant_id': vid,
            'query_path': str(qpath),
            'query_sha256': sha256_file(qpath) if qpath.is_file() else None,
            'passed': False,
            'verdict': 'EXEC_FAILED',
            'failure_reason': 'variant_query_exec_failed',
            'exec_error': {'error_type': type(exc).__name__, 'message': str(exc)[-4000:]},
            'repair_feedback': '',
        }
        write_json(eval_dir / f'{pfx}_eval_report.json', report)
        return report

    buggy_callables = _query_db_callables(
        codeql=codeql, db_dir=buggy_db, out_dir=eval_dir, tag=f'eval_{pfx}_{attempt_label}_buggy',
    )
    fixed_callables = _query_db_callables(
        codeql=codeql, db_dir=fixed_db, out_dir=eval_dir, tag=f'eval_{pfx}_{attempt_label}_fixed',
    )

    granularity = ground_truth.get('granularity', 'function')
    buggy_gt = ground_truth.get('buggy') or {}
    fixed_gt = ground_truth.get('fixed') or {}
    fixed_deleted = bool(fixed_gt.get('target_deleted', False))

    buggy_eval = evaluate_seed_side_sarif(
        buggy_sarif,
        source_root=str(buggy_src),
        methods=buggy_callables,
        mapped_targets=buggy_gt.get('targets', []),
        granularity=granularity,
        side='buggy',
        target_deleted=False,
    )
    buggy_eval['sarif'] = str(buggy_sarif_path)

    fixed_eval = evaluate_seed_side_sarif(
        fixed_sarif,
        source_root=str(fixed_src),
        methods=fixed_callables,
        mapped_targets=fixed_gt.get('targets', []),
        granularity=granularity,
        side='fixed',
        target_deleted=fixed_deleted,
    )
    fixed_eval['sarif'] = str(fixed_sarif_path)

    result = classify_variant_pair(
        buggy_eval,
        fixed_eval,
        dimension=dim,
        variant_id=vid,
        fixed_target_deleted=fixed_deleted,
    )
    result.update({
        'applicable': True,
        'query_path': str(qpath),
        'query_sha256': sha256_file(qpath),
        f'{pfx}_buggy_db': str(buggy_db),
        f'{pfx}_fixed_db': str(fixed_db),
        'runs': {'buggy': buggy_run, 'fixed': fixed_run},
    })
    write_json(eval_dir / f'{pfx}_eval_report.json', result)
    return result


def evaluate_query_on_dim1_pair(
    *,
    codeql: Any,
    query_path: Path | str,
    v1_buggy_db: Path | str,
    v1_fixed_db: Path | str,
    v1_buggy_src: Path | str,
    v1_fixed_src: Path | str,
    ground_truth: dict[str, Any],
    output_dir: Path | str,
    attempt_label: str | int = 1,
) -> dict[str, Any]:
    """Backward-compatible wrapper for Dimension 1 query evaluation."""
    return evaluate_query_on_variant_pair(
        codeql=codeql,
        query_path=query_path,
        var_buggy_db=v1_buggy_db,
        var_fixed_db=v1_fixed_db,
        var_buggy_src=v1_buggy_src,
        var_fixed_src=v1_fixed_src,
        ground_truth=ground_truth,
        output_dir=output_dir,
        dimension='dim1_context_syntax',
        attempt_label=attempt_label,
    )


__all__ = [
    'classify_dim1_pair',
    'classify_variant_pair',
    'evaluate_query_on_dim1_pair',
    'evaluate_query_on_variant_pair',
]

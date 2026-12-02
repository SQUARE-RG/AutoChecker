"""Standalone multi-dimension DeepAgent-based VariantAgent (Dim 1, Dim 2, ...)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import threading
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends.protocol import EditResult, WriteResult
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage, ToolMessage, messages_to_dict
from langchain_core.tools import tool

from autoql.analysis_agent.agent import ReadOnlySourceBackend
from autoql.llm import TrackedChatModel
from autoql.runtime import BudgetExceeded, Limits, remaining, write_json

from .seed_verifier import _list_java_files
from .variant_prompts import (
    VariantBuildSummary,
    get_dimension_spec,
    render_variant_user_prompt,
)
from .variant_verifier import VariantBuildVerifier

VARIANT_WRITE_PREFIXES = (
    '/work/variants/v1_buggy_src/',
    '/work/variants/v1_fixed_src/',
)


class VariantWorkspaceBackend(ReadOnlySourceBackend):
    """Read-only /seed_buggy and /seed_fixed; writable ONLY under /work/variants/<prefix>_{buggy,fixed}_src/*.java."""

    def __init__(self, root_dir, virtual_mode=True, prefix: str = 'v1', **kwargs):
        super().__init__(root_dir=root_dir, virtual_mode=virtual_mode, **kwargs)
        self.prefix = prefix
        self.allowed_write_prefixes = (
            f'/work/variants/{prefix}_buggy_src/',
            f'/work/variants/{prefix}_fixed_src/',
        )

    def _writable_java_path(self, file_path: str) -> bool:
        if not isinstance(file_path, str):
            return False
        if '..' in file_path.split('/') or '\\' in file_path:
            return False
        return file_path.startswith(self.allowed_write_prefixes) and file_path.endswith('.java')

    def write(self, file_path, content):
        if not self._writable_java_path(file_path):
            return WriteResult(
                error=(
                    'Write denied: only .java files under '
                    f'{self.allowed_write_prefixes[0]} or {self.allowed_write_prefixes[1]} are writable.'
                )
            )
        return super().write(file_path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        if not self._writable_java_path(file_path):
            return EditResult(
                error=(
                    'Edit denied: only .java files under '
                    f'{self.allowed_write_prefixes[0]} or {self.allowed_write_prefixes[1]} are writable.'
                )
            )
        return super().edit(file_path, old_string, new_string, replace_all)


class VariantPolicy(AgentMiddleware):
    """Enforces VariantAgent tool whitelist, budgets, logging, and PASS-before-submit."""

    ALLOWED = {
        'ls', 'glob', 'grep', 'read_file', 'write_file', 'edit_file',
        'write_todos', 'verify_variant_build', 'VariantBuildSummary',
    }

    def __init__(self, llm: Any, limits: Limits, output_dir: Path, verifier: VariantBuildVerifier):
        self.llm = llm
        self.limits = limits
        self.variants_dir = Path(output_dir) / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.verifier = verifier
        self.prefix = verifier.prefix
        self.model_calls = 0
        self.tool_calls = 0
        self.lock = threading.RLock()

    def wrap_model_call(self, request, handler):
        write_json(self.variants_dir / f'{self.prefix}_agent_messages.json', messages_to_dict(request.messages))
        tools = [t for t in request.tools if getattr(t, 'name', None) in self.ALLOWED]
        used_models = self.model_calls
        left_models = self.limits.variant_max_model_calls - used_models
        left_tools = self.limits.variant_max_tool_calls - self.tool_calls
        if left_models <= 0:
            raise BudgetExceeded(f'variant ({self.prefix}) model-call limit')
        self.model_calls += 1
        passed_now = self.verifier.is_current_passing()
        notice = (
            f'Runtime budget: {left_models} model calls, {left_tools} tool calls remain. '
            f'verify_variant_build current_pass={passed_now}. '
        )
        if passed_now:
            notice += 'Your latest verify_variant_build succeeded; submit VariantBuildSummary now.'
        elif left_models <= 4:
            notice += 'Prioritize finishing edits and calling verify_variant_build immediately.'
        if self.tool_calls >= self.limits.variant_max_tool_calls - 2 or used_models >= self.limits.variant_max_model_calls - 2:
            if passed_now:
                tools = [t for t in tools if getattr(t, 'name', None) == 'VariantBuildSummary']
            else:
                tools = [t for t in tools if getattr(t, 'name', None) in ('verify_variant_build', 'VariantBuildSummary')]
        return handler(request.override(
            tools=tools,
            messages=request.messages + [HumanMessage(content=notice)],
        ))

    def wrap_tool_call(self, request, handler):
        with self.lock:
            return self._tool_call(request, handler)

    def _tool_call(self, request, handler):
        remaining(self.llm.deadline, 1)
        call = request.tool_call
        name = call['name']
        if name not in self.ALLOWED:
            return ToolMessage(content='Tool unavailable.', tool_call_id=call['id'])
        hard_cap = self.limits.variant_max_tool_calls + (2 if name in ('verify_variant_build', 'VariantBuildSummary') else 0)
        if self.tool_calls >= hard_cap:
            return ToolMessage(
                content='Tool budget exhausted. Call verify_variant_build or finish.',
                tool_call_id=call['id'],
            )
        if name == 'VariantBuildSummary':
            if not self.verifier.is_current_passing():
                return ToolMessage(
                    content=(
                        'Rejected VariantBuildSummary: the most recent verify_variant_build call did NOT return PASS/SKIPPED '
                        'for the current files. Call verify_variant_build(ground_truth=...) and resolve any failures first.'
                    ),
                    tool_call_id=call['id'],
                )

        self.tool_calls += 1
        result = handler(request)
        with (self.variants_dir / f'{self.prefix}_agent_tools.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(
                json.dumps(
                    {'name': name, 'args': call.get('args'), 'result': str(result)[:4000]},
                    ensure_ascii=False,
                )
                + '\n'
            )
        return result


def stage_seed_sources_readonly(
    *,
    workspace_dir: Path,
    seed_buggy_src: Path,
    seed_fixed_src: Path,
) -> tuple[list[str], list[str]]:
    """Copy the small locked seed trees into workspace/seed_{buggy,fixed} for read-only agent access."""
    dst_buggy = workspace_dir / 'seed_buggy'
    dst_fixed = workspace_dir / 'seed_fixed'
    for dst, src in ((dst_buggy, seed_buggy_src), (dst_fixed, seed_fixed_src)):
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
    buggy_files = [p.relative_to(dst_buggy).as_posix() for p in _list_java_files(dst_buggy)]
    fixed_files = [p.relative_to(dst_fixed).as_posix() for p in _list_java_files(dst_fixed)]
    return buggy_files, fixed_files


class VariantAgent:
    """Generic DeepAgent generating paired variants for any registered generalization dimension."""

    def __init__(
        self,
        *,
        workspace_dir: Path | str,
        output_dir: Path | str,
        vulnerability_summary: str,
        seed_buggy_src: Path | str,
        seed_fixed_src: Path | str,
        verifier: VariantBuildVerifier,
        llm: Any,
        limits: Limits,
        dimension: str | None = None,
        seed_targets: dict[str, Any] | None = None,
        env_summary: dict[str, Any] | None = None,
    ):
        self.dimension = dimension or verifier.dimension
        self.dim_spec = get_dimension_spec(self.dimension)
        self.prefix = verifier.prefix

        self.workspace_dir = Path(workspace_dir).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.variants_dir = self.output_dir / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.vulnerability_summary = vulnerability_summary
        self.seed_buggy_src = Path(seed_buggy_src).resolve()
        self.seed_fixed_src = Path(seed_fixed_src).resolve()
        self.seed_targets = seed_targets
        self.env_summary = env_summary
        self.verifier = verifier
        self.llm = llm
        self.limits = limits
        self.messages: list[Any] = []

        self.seed_buggy_files, self.seed_fixed_files = stage_seed_sources_readonly(
            workspace_dir=self.workspace_dir,
            seed_buggy_src=self.seed_buggy_src,
            seed_fixed_src=self.seed_fixed_src,
        )

        @tool
        def verify_variant_build(ground_truth: dict[str, Any]) -> str:
            """Compile variant buggy/fixed trees separately, build CodeQL DBs, and verify dimension fidelity and ground_truth."""
            outcome = self.verifier.verify_build(ground_truth)
            return json.dumps(outcome, ensure_ascii=False, indent=2)

        self.policy = VariantPolicy(llm, limits, self.output_dir, verifier)
        self.agent = create_deep_agent(
            model=TrackedChatModel(gateway=llm, phase='variant'),
            tools=[verify_variant_build],
            system_prompt=self.dim_spec['system_prompt'],
            backend=VariantWorkspaceBackend(
                root_dir=str(self.workspace_dir),
                virtual_mode=True,
                prefix=self.prefix,
            ),
            middleware=[self.policy],
            response_format=ToolStrategy(VariantBuildSummary, handle_errors=True),
        )

    def run(self) -> dict[str, Any]:
        prompt = render_variant_user_prompt(
            dimension=self.dimension,
            vulnerability_summary=self.vulnerability_summary,
            seed_buggy_files=self.seed_buggy_files,
            seed_fixed_files=self.seed_fixed_files,
            seed_targets=self.seed_targets,
            env_summary=self.env_summary,
        )
        self.messages.append(HumanMessage(content=prompt))
        msg_path = self.variants_dir / f'{self.prefix}_agent_messages.json'
        try:
            result = self.agent.invoke({'messages': self.messages}, {'recursion_limit': 128})
            self.messages = result['messages']
            write_json(msg_path, messages_to_dict(self.messages))
            structured = result.get('structured_response')
            passed = self.verifier.is_current_passing()
            if not passed:
                self.verifier.mark_build_failed('VariantAgent finished without a passing verify_variant_build')
                return {'build_passed': False, 'applicable': True, 'summary': None, 'error': 'Did not pass verify_variant_build'}
            summary_dict = (
                structured.model_dump()
                if hasattr(structured, 'model_dump')
                else (structured if isinstance(structured, dict) else None)
            )
            return {
                'build_passed': True,
                'applicable': not self.verifier.last_skipped,
                'summary': summary_dict,
                'resolved_ground_truth': self.verifier.last_resolved_ground_truth,
                'error': None,
            }
        except BudgetExceeded as exc:
            write_json(msg_path, messages_to_dict(self.messages))
            if self.verifier.is_current_passing():
                return {
                    'build_passed': True,
                    'applicable': not self.verifier.last_skipped,
                    'summary': None,
                    'resolved_ground_truth': self.verifier.last_resolved_ground_truth,
                    'error': f'BudgetExceeded after PASS: {exc}',
                }
            self.verifier.mark_build_failed(f'BudgetExceeded: {exc}')
            return {'build_passed': False, 'applicable': True, 'summary': None, 'error': str(exc)}
        except Exception as exc:
            write_json(msg_path, messages_to_dict(self.messages))
            self.verifier.mark_build_failed(f'{type(exc).__name__}: {exc}')
            return {'build_passed': False, 'applicable': True, 'summary': None, 'error': f'{type(exc).__name__}: {exc}'}


__all__ = [
    'VARIANT_WRITE_PREFIXES',
    'VariantAgent',
    'VariantPolicy',
    'VariantWorkspaceBackend',
    'stage_seed_sources_readonly',
]

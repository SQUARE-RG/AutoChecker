"""Standalone DeepAgent-based SeedAgent constructing minimal seed_buggy_src and seed_fixed_src."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.backends.protocol import EditResult, WriteResult
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage, ToolMessage, messages_to_dict
from langchain_core.tools import tool

from autoql.analysis_agent.agent import ReadOnlySourceBackend
from autoql.llm import TrackedChatModel
from autoql.runtime import BudgetExceeded, Limits, remaining, write_json

from .seed_prompts import (
    SEED_AGENT_SYSTEM_PROMPT,
    SeedBuildSummary,
    render_seed_user_prompt,
)
from .seed_verifier import SeedBuildVerifier

ALLOWED_WRITE_PREFIXES = (
    '/work/variants/seed_buggy_src/',
    '/work/variants/seed_fixed_src/',
)


READ_ONLY_SOURCE_PREFIXES = ('/buggy', '/fixed', '/input')


class SeedWorkspaceBackend(ReadOnlySourceBackend):
    """Restrict writes strictly to .java files under /work/variants/seed_{buggy,fixed}_src/.

    Optionally mounts `/buggy`, `/fixed`, and `/input` read-only from a separate
    `source_root_dir` (e.g. a historical run's workspace) so replay pilots never
    copy large repositories or mutate `autoql_runs`.
    """

    def __init__(self, root_dir, virtual_mode=True, source_root_dir=None, **kwargs):
        super().__init__(root_dir=root_dir, virtual_mode=virtual_mode, **kwargs)
        self._source_backend = (
            FilesystemBackend(root_dir=str(source_root_dir), virtual_mode=virtual_mode)
            if source_root_dir and str(Path(source_root_dir).resolve()) != str(Path(root_dir).resolve())
            else None
        )

    @staticmethod
    def _is_source_path(path: str | None) -> bool:
        if not path:
            return False
        norm = path if path.startswith('/') else '/' + path
        return any(norm == p or norm.startswith(p + '/') for p in READ_ONLY_SOURCE_PREFIXES)

    @staticmethod
    def _writable_java_path(file_path: str) -> bool:
        if not isinstance(file_path, str):
            return False
        if '..' in file_path.split('/') or '\\' in file_path:
            return False
        return (
            file_path.startswith(ALLOWED_WRITE_PREFIXES)
            and file_path.endswith('.java')
        )

    def read(self, file_path: str, offset: int = 0, limit: int = 2000):
        if self._source_backend is not None and self._is_source_path(file_path):
            return self._source_backend.read(file_path, offset=offset, limit=limit)
        return super().read(file_path, offset=offset, limit=limit)

    def ls(self, path: str):
        if self._source_backend is not None:
            if self._is_source_path(path):
                return self._source_backend.ls(path)
            if path in ('', '/'):
                work_res = super().ls(path)
                src_res = self._source_backend.ls(path)
                entries = list(getattr(work_res, 'entries', None) or [])
                def _entry_path(item):
                    return item['path'] if isinstance(item, dict) else getattr(item, 'path', str(item))
                seen = {_entry_path(e) for e in entries}
                for e in getattr(src_res, 'entries', None) or []:
                    ep = _entry_path(e)
                    if ep not in seen and self._is_source_path(ep):
                        entries.append(e)
                        seen.add(ep)
                if hasattr(work_res, 'entries'):
                    return type(work_res)(entries=entries)
                return work_res
        return super().ls(path)

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None, *, max_count: int | None = None, context_lines: int = 0):
        if self._source_backend is not None and self._is_source_path(path):
            return self._source_backend.grep(
                pattern, path=path, glob=glob, max_count=max_count, context_lines=context_lines
            )
        return super().grep(pattern, path=path, glob=glob, max_count=max_count, context_lines=context_lines)

    def glob(self, pattern: str, path: str | None = None):
        if self._source_backend is not None and self._is_source_path(path):
            return self._source_backend.glob(pattern, path=path)
        return super().glob(pattern, path=path)

    def write(self, file_path, content):
        if not self._writable_java_path(file_path):
            return WriteResult(
                error=(
                    'Write denied: only .java files under '
                    '/work/variants/seed_buggy_src/ or /work/variants/seed_fixed_src/ are writable.'
                )
            )
        return super().write(file_path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        if not self._writable_java_path(file_path):
            return EditResult(
                error=(
                    'Edit denied: only .java files under '
                    '/work/variants/seed_buggy_src/ or /work/variants/seed_fixed_src/ are writable.'
                )
            )
        return super().edit(file_path, old_string, new_string, replace_all)


class SeedPolicy(AgentMiddleware):
    """Enforces SeedAgent tool whitelist, budgets, logging, context supplements, and PASS-before-submit."""

    ALLOWED = {
        'ls', 'glob', 'grep', 'read_file', 'write_file', 'edit_file',
        'write_todos', 'verify_seed_build', 'SeedBuildSummary',
    }

    def __init__(self, llm: Any, limits: Limits, output_dir: Path, verifier: SeedBuildVerifier, spec: dict[str, Any]):
        self.llm = llm
        self.limits = limits
        self.variants_dir = Path(output_dir) / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.verifier = verifier
        self.evidence_files = {
            (e.get('revision'), e.get('file'))
            for e in spec.get('evidence', [])
        }
        self.evidence_ranges = [
            (e.get('revision'), e.get('file'), int(e.get('start_line', 0)), int(e.get('end_line', 0)))
            for e in spec.get('evidence', [])
        ]
        self.tool_calls = 0
        self.invocation_model_start = 0
        self.supplements: list[dict[str, Any]] = []
        self.lock = threading.RLock()

    def start_invocation(self) -> None:
        """Reset per-invocation tool/model slice counters for initial run or semantic regeneration."""
        counts = getattr(self.llm, 'counts', None)
        self.invocation_model_start = int(counts.get('seed', 0)) if isinstance(counts, dict) else 0
        self.tool_calls = 0

    def _record_context_supplement(self, tool_name: str, args: dict[str, Any]) -> None:
        if tool_name == 'read_file':
            fpath = str(args.get('file_path') or '')
            if not (fpath.startswith('/buggy/') or fpath.startswith('/fixed/')):
                return
            rev = 'buggy' if fpath.startswith('/buggy/') else 'fix'
            rel = fpath.split('/', 2)[2]
            offset = int(args.get('offset') or 1)
            limit = int(args.get('limit') or 100)
            end = offset + limit - 1
            covered = any(
                r_rev == rev and r_file == rel and r_start <= offset and r_end >= end
                for r_rev, r_file, r_start, r_end in self.evidence_ranges
            )
            if not covered:
                self.supplements.append({
                    'tool': 'read_file',
                    'revision': rev,
                    'file': rel,
                    'offset': offset,
                    'limit': limit,
                    'outside_evidence_files': (rev, rel) not in self.evidence_files,
                })
                write_json(self.variants_dir / 'context_supplements.json', self.supplements)
        elif tool_name in ('grep', 'glob'):
            path = str(args.get('path') or '')
            if path.startswith('/buggy') or path.startswith('/fixed'):
                self.supplements.append({
                    'tool': tool_name,
                    'path': path,
                    'pattern': args.get('pattern'),
                })
                write_json(self.variants_dir / 'context_supplements.json', self.supplements)

    def wrap_model_call(self, request, handler):
        write_json(self.variants_dir / 'seed_agent_messages.json', messages_to_dict(request.messages))
        tools = [t for t in request.tools if getattr(t, 'name', None) in self.ALLOWED]
        counts = getattr(self.llm, 'counts', None)
        total_seed = int(counts.get('seed', 0)) if isinstance(counts, dict) else 0
        used_models = max(0, total_seed - self.invocation_model_start)
        if used_models >= self.limits.seed_max_model_calls:
            raise BudgetExceeded('seed invocation model-call limit')
        left_models = self.limits.seed_max_model_calls - used_models
        left_tools = self.limits.seed_max_tool_calls - self.tool_calls
        passed_now = (
            self.verifier.last_passed_sha256 is not None
            and self.verifier.last_passed_sha256 == self.verifier.current_source_sha256()
        )
        notice = (
            f'Runtime budget: {left_models} model calls, {left_tools} tool calls remain. '
            f'verify_seed_build current_pass={passed_now}. '
        )
        if passed_now:
            notice += 'Your latest verify_seed_build returned PASS on the current files; submit SeedBuildSummary now.'
        elif left_models <= 4:
            notice += 'Prioritize finishing edits and calling verify_seed_build immediately.'
        if self.tool_calls >= self.limits.seed_max_tool_calls - 2 or used_models >= self.limits.seed_max_model_calls - 2:
            if passed_now:
                tools = [t for t in tools if getattr(t, 'name', None) == 'SeedBuildSummary']
            else:
                tools = [t for t in tools if getattr(t, 'name', None) in ('verify_seed_build', 'SeedBuildSummary')]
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
            return ToolMessage(
                content='Tool unavailable.',
                tool_call_id=call['id'],
            )
        # Reserve 2 graceful finishing calls for verify_seed_build / SeedBuildSummary
        hard_cap = self.limits.seed_max_tool_calls + (2 if name in ('verify_seed_build', 'SeedBuildSummary') else 0)
        if self.tool_calls >= hard_cap:
            return ToolMessage(
                content='Tool budget exhausted. Call verify_seed_build or finish.',
                tool_call_id=call['id'],
            )
        if name == 'SeedBuildSummary':
            current_sha = self.verifier.current_source_sha256()
            if not current_sha or self.verifier.last_passed_sha256 != current_sha:
                return ToolMessage(
                    content=(
                        'Rejected SeedBuildSummary: the most recent verify_seed_build call did NOT return PASS '
                        'for the current files. Call verify_seed_build({}) and resolve any failures first.'
                    ),
                    tool_call_id=call['id'],
                )

        self.tool_calls += 1
        self._record_context_supplement(name, call.get('args') or {})
        result = handler(request)
        with (self.variants_dir / 'seed_agent_tools.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(
                json.dumps(
                    {'name': name, 'args': call.get('args'), 'result': str(result)[:4000]},
                    ensure_ascii=False,
                )
                + '\n'
            )
        return result


class SeedAgent:
    """DeepAgent that distills minimal seed_buggy_src / seed_fixed_src and verifies them."""

    def __init__(
        self,
        *,
        workspace_dir: Path | str,
        output_dir: Path | str,
        spec: dict[str, Any],
        verifier: SeedBuildVerifier,
        llm: Any,
        limits: Limits,
        seed_info: dict[str, Any] | None = None,
        env_summary: dict[str, Any] | None = None,
        source_workspace_dir: Path | str | None = None,
    ):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.source_workspace_dir = Path(source_workspace_dir).resolve() if source_workspace_dir else None
        self.output_dir = Path(output_dir).resolve()
        self.variants_dir = self.output_dir / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.spec = spec
        self.seed_info = seed_info
        self.env_summary = env_summary
        self.verifier = verifier
        self.llm = llm
        self.limits = limits
        self.messages: list[Any] = []

        @tool
        def verify_seed_build() -> str:
            """Compile seed_buggy_src and seed_fixed_src separately, build CodeQL DBs, and check structural fidelity."""
            outcome = self.verifier.verify_build()
            return json.dumps(outcome, ensure_ascii=False, indent=2)

        self.policy = SeedPolicy(llm, limits, self.output_dir, verifier, spec)
        self.agent = create_deep_agent(
            model=TrackedChatModel(gateway=llm, phase='seed'),
            tools=[verify_seed_build],
            system_prompt=SEED_AGENT_SYSTEM_PROMPT,
            backend=SeedWorkspaceBackend(
                root_dir=str(self.workspace_dir),
                virtual_mode=True,
                source_root_dir=self.source_workspace_dir,
            ),
            middleware=[self.policy],
            response_format=ToolStrategy(SeedBuildSummary, handle_errors=True),
        )

    def _invoke(self, user_prompt: str) -> dict[str, Any]:
        self.policy.start_invocation()
        self.messages.append(HumanMessage(content=user_prompt))
        try:
            result = self.agent.invoke({'messages': self.messages}, {'recursion_limit': 128})
            self.messages = result['messages']
            write_json(self.variants_dir / 'seed_agent_messages.json', messages_to_dict(self.messages))
            structured = result.get('structured_response')
            current_sha = self.verifier.current_source_sha256()
            passed = bool(current_sha and self.verifier.last_passed_sha256 == current_sha)
            if not passed:
                self.verifier.mark_build_failed('SeedAgent finished without a passing verify_seed_build')
                return {'build_passed': False, 'summary': None, 'error': 'Did not pass verify_seed_build'}
            summary_dict = (
                structured.model_dump()
                if hasattr(structured, 'model_dump')
                else (structured if isinstance(structured, dict) else None)
            )
            return {'build_passed': True, 'summary': summary_dict, 'error': None}
        except BudgetExceeded as exc:
            write_json(self.variants_dir / 'seed_agent_messages.json', messages_to_dict(self.messages))
            current_sha = self.verifier.current_source_sha256()
            if current_sha and self.verifier.last_passed_sha256 == current_sha:
                return {'build_passed': True, 'summary': None, 'error': f'BudgetExceeded after PASS: {exc}'}
            self.verifier.mark_build_failed(f'BudgetExceeded: {exc}')
            return {'build_passed': False, 'summary': None, 'error': str(exc)}
        except Exception as exc:
            write_json(self.variants_dir / 'seed_agent_messages.json', messages_to_dict(self.messages))
            self.verifier.mark_build_failed(f'{type(exc).__name__}: {exc}')
            return {'build_passed': False, 'summary': None, 'error': f'{type(exc).__name__}: {exc}'}

    def run(self) -> dict[str, Any]:
        prompt = render_seed_user_prompt(self.spec, self.seed_info, env_summary=self.env_summary)
        return self._invoke(prompt)

    def regenerate(self, *, regen_index: int, prompt: str, prior_alignment: dict[str, Any]):
        """Semantic alignment regeneration callback for VariantGenerationGate."""
        # Reset pass marker so agent must re-verify after editing
        self.verifier.last_passed_sha256 = None
        # Allow a fresh bounded budget slice for semantic regen if needed (capped per design doc)
        outcome = self._invoke(prompt)
        if not outcome['build_passed']:
            self.verifier.mark_build_failed(f'Regeneration attempt {regen_index} failed: {outcome["error"]}')
        return self.verifier.current_bundle()

"""Deep Agents repository exploration followed by fresh-context evidence validation."""
import json
import threading
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.backends.protocol import WriteResult, EditResult
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import (AIMessage, HumanMessage, ToolMessage,
                                     messages_from_dict, messages_to_dict)

from autoql.llm import TrackedChatModel
from autoql.runtime import BudgetExceeded, remaining, write_json
from autoql.timing import timed
from .prompts import explorer_system_prompt, spec_composer_prompt, spec_repair_prompt
from .schemas import AnalysisBrief
from .validator import (AnalysisBriefRecoveryError, SpecValidationError,
                        enriched_brief, finalize, recover_analysis_brief_text,
                        validate_brief)
from .vulnerability_metadata import prompt_section


class ReadOnlySourceBackend(FilesystemBackend):
    _READ_ONLY_PREFIXES = ('/buggy', '/fixed', '/input')

    def __init__(self, root_dir, virtual_mode=True, source_root_dir=None, **kwargs):
        super().__init__(root_dir=root_dir, virtual_mode=virtual_mode, **kwargs)
        self._source_backend = (
            FilesystemBackend(root_dir=str(source_root_dir), virtual_mode=virtual_mode)
            if source_root_dir and str(Path(source_root_dir).resolve()) != str(Path(root_dir).resolve())
            else None
        )

    @classmethod
    def _is_ro_source_path(cls, path):
        if not isinstance(path, str) or not path:
            return False
        norm = path if path.startswith('/') else '/' + path
        return any(norm == p or norm.startswith(p + '/') for p in cls._READ_ONLY_PREFIXES)

    def read(self, file_path, offset=0, limit=2000):
        if self._source_backend is not None and self._is_ro_source_path(file_path):
            return self._source_backend.read(file_path, offset=offset, limit=limit)
        return super().read(file_path, offset=offset, limit=limit)

    def ls(self, path):
        if self._source_backend is not None:
            if self._is_ro_source_path(path):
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
                    if ep not in seen and self._is_ro_source_path(ep):
                        entries.append(e)
                        seen.add(ep)
                if hasattr(work_res, 'entries'):
                    return type(work_res)(entries=entries)
                return work_res
        return super().ls(path)

    def grep(self, pattern, path=None, glob=None, *, max_count=None, context_lines=0):
        if self._source_backend is not None and self._is_ro_source_path(path):
            return self._source_backend.grep(
                pattern, path=path, glob=glob, max_count=max_count, context_lines=context_lines)
        return super().grep(pattern, path=path, glob=glob, max_count=max_count, context_lines=context_lines)

    def glob(self, pattern, path=None):
        if self._source_backend is not None and self._is_ro_source_path(path):
            return self._source_backend.glob(pattern, path=path)
        return super().glob(pattern, path=path)

    def write(self, file_path, content):
        if not file_path.startswith('/work/'):
            return WriteResult(error='Read-only input/source snapshot')
        return super().write(file_path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        if not file_path.startswith('/work/'):
            return EditResult(error='Read-only input/source snapshot')
        return super().edit(file_path, old_string, new_string, replace_all)


class AnalysisPolicy(AgentMiddleware):
    ALLOWED = {'ls', 'glob', 'grep', 'read_file', 'write_file', 'edit_file',
               'write_todos', 'AnalysisBrief'}

    def __init__(self, llm, limits, output):
        self.llm, self.limits, self.output = llm, limits, Path(output)
        self.calls = 0
        self.lock = threading.RLock()
        if (self.output / 'analysis_budget.json').exists():
            self.calls = json.loads((self.output / 'analysis_budget.json').read_text())['tool_calls']

    def wrap_model_call(self, request, handler):
        write_json(self.output / 'analysis_messages.json', messages_to_dict(request.messages))
        tools = [tool for tool in request.tools if getattr(tool, 'name', None) in self.ALLOWED]
        left = self.limits.analysis_max_model_calls - self.llm.counts['analysis']
        notice = (f'Runtime budget: {left} model calls, '
                  f'{self.limits.analysis_max_tool_calls - self.calls} tool calls remain. ')
        if left <= 6:
            notice += 'Stop broad exploration and submit AnalysisBrief with exact source coordinates now.'
        if (self.calls >= self.limits.analysis_max_tool_calls or
                self.llm.counts['analysis'] >= self.limits.analysis_max_model_calls - 1):
            tools = [tool for tool in tools if getattr(tool, 'name', None) == 'AnalysisBrief']
        return handler(request.override(
            tools=tools, messages=request.messages + [HumanMessage(content=notice)]))

    def wrap_tool_call(self, request, handler):
        with self.lock:
            return self._tool_call(request, handler)

    @timed('analysis.tool')
    def _tool_call(self, request, handler):
        remaining(self.llm.deadline, 1)
        call = request.tool_call
        if call['name'] not in self.ALLOWED or self.calls >= self.limits.analysis_max_tool_calls:
            return ToolMessage(content='Tool unavailable/budget exhausted. Finish analysis.',
                               tool_call_id=call['id'])
        self.calls += 1
        write_json(self.output / 'analysis_budget.json', {'tool_calls': self.calls})
        result = handler(request)
        with (self.output / 'analysis_tools.jsonl').open('a') as handle:
            handle.write(json.dumps({'name': call['name'], 'args': call['args'],
                                     'result': str(result)}, ensure_ascii=False) + '\n')
        return result


class AnalysisAgent:
    def __init__(self, task, registry, llm, limits, vulnerability_metadata=None, source_workspace_dir=None):
        self.task, self.registry, self.llm, self.limits = task, registry, llm, limits
        self.vulnerability_metadata = vulnerability_metadata
        self.messages = []
        messages_path = Path(task.output_dir) / 'analysis_messages.json'
        if messages_path.exists():
            self.messages = messages_from_dict(json.loads(messages_path.read_text()))

        self.policy = AnalysisPolicy(llm, limits, task.output_dir)
        self.agent = create_deep_agent(
            model=TrackedChatModel(gateway=llm), tools=[],
            system_prompt=explorer_system_prompt(),
            backend=ReadOnlySourceBackend(
                root_dir=task.workspace,
                virtual_mode=True,
                source_root_dir=source_workspace_dir,
            ),
            middleware=[self.policy],
            response_format=ToolStrategy(AnalysisBrief, handle_errors=True))

    @staticmethod
    def _composition_input(brief, current=None):
        value = {'analysis_brief': brief}
        if current is not None:
            value['current_output'] = current
        return json.dumps(value, ensure_ascii=False, indent=2)

    @staticmethod
    def _last_ai_text(messages):
        for message in reversed(messages):
            if not isinstance(message, AIMessage):
                continue
            content = message.content
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = ''.join(
                    item if isinstance(item, str) else str(item.get('text') or '')
                    for item in content if isinstance(item, (str, dict)))
            else:
                text = str(content or '')
            if text.strip():
                return text
        return ''

    def _compose(self, brief, current=None, issues=None):
        prompt = spec_repair_prompt(issues) if issues is not None else spec_composer_prompt()
        composer = create_agent(
            model=TrackedChatModel(gateway=self.llm), tools=[], system_prompt=prompt,
            response_format=ToolStrategy(AnalysisBrief, handle_errors=True))
        result = composer.invoke({'messages': [HumanMessage(
            content=self._composition_input(brief, current))]}, {'recursion_limit': 64})
        structured = result.get('structured_response')
        if structured is None:
            raise ValueError('Spec composer returned no structured response')
        return (structured.model_dump(exclude_none=True)
                if hasattr(structured, 'model_dump') else structured)

    def _initial_request(self, additional_request):
        sections = []
        metadata = prompt_section(getattr(self, 'vulnerability_metadata', None))
        if metadata:
            sections.append(metadata)
        sections.append(
            '## Commit message:\n' +
            json.dumps(self.task.fix_commit_message, ensure_ascii=False) +
            '\n\nPatch: /input/patch.diff\nBuggy source: /buggy\nFixed source: /fixed\n\n'
            'Analyze the patch and return vulnerability_summary with exact evidence locations. '
            'Use the displayed source line numbers for start_line and end_line.')
        request = '\n\n'.join(sections)
        if additional_request:
            request += '\n\nAdditional validation request:\n' + additional_request
        return request

    @staticmethod
    def _evidence_refresh_request(current_spec, reason, request_index):
        return (
            '## Evidence refresh request\n\n'
            'The Query Agent could not generate its first candidate query from '
            'the current source evidence.\n\n'
            f'Request number: {request_index}\n\n'
            '### Current vulnerability specification\n\n```json\n' +
            json.dumps(current_spec, ensure_ascii=False, indent=2) +
            '\n```\n\n'
            '### Missing evidence requested by the Query Agent\n\n' + reason +
            '\n\n### Task\n\n'
            'Inspect the buggy and fixed repositories only for the missing '
            'source-level relationship described above. Treat the request '
            'reason as a search objective, not as source-code evidence. '
            'Confirm it against the repository. Return one complete updated '
            'AnalysisBrief, not a patch or an evidence delta. Preserve valid '
            'existing evidence when relevant, and add, replace, expand, or '
            'remove evidence only when repository inspection supports it. The '
            'updated evidence locations must differ meaningfully from the '
            'current evidence and address the request.')

    @staticmethod
    def _location_set(spec):
        return {
            (entry['revision'], entry['file'], entry['start_line'],
             entry['end_line'])
            for entry in spec.get('evidence', [])
        }

    def _run_request(self, request, previous_spec=None, persist_latest=True):
        self.messages.append(HumanMessage(content=request))
        brief = None
        for correction in range(self.limits.spec_repair_limit + 1):
            result = self.agent.invoke({'messages': self.messages}, {'recursion_limit': 256})
            self.messages = result['messages']
            write_json(Path(self.task.output_dir) / 'analysis_messages.json',
                       messages_to_dict(self.messages))
            structured = result.get('structured_response')
            if structured is None:
                try:
                    structured = recover_analysis_brief_text(
                        self._last_ai_text(self.messages))
                except AnalysisBriefRecoveryError as exc:
                    raise ValueError(
                        'Analysis explorer returned no structured response and '
                        'its final text could not be recovered as AnalysisBrief: '
                        + str(exc)) from exc
            try:
                brief = validate_brief(structured, self.registry)
                if (previous_spec is not None and
                        self._location_set(brief.model_dump()) ==
                        self._location_set(previous_spec)):
                    raise SpecValidationError([{
                        'path': 'evidence',
                        'code': 'unchanged_evidence',
                        'message': (
                            'Evidence refresh must change at least one source '
                            'location to address the Query Agent request.'),
                    }])
                break
            except SpecValidationError as exc:
                if correction == self.limits.spec_repair_limit:
                    raise BudgetExceeded(
                        'Analysis brief validation exhausted: ' + str(exc)) from exc
                self.messages.append(HumanMessage(
                    content='AnalysisBrief location validation failed: ' +
                    json.dumps(exc.issues, ensure_ascii=False) +
                    '. Correct the summary and evidence coordinates.'))

        complete_brief = enriched_brief(brief, self.registry)
        write_json(Path(self.task.output_dir) / 'analysis_brief.json', complete_brief)

        # Spec Composer is intentionally disabled. The explorer already returns
        # the complete AnalysisBrief semantics; the program validates its source
        # locations, extracts canonical code from Git, and persists that result
        # directly. Keep _compose() available for a future optional validator.
        #
        # Previous flow (disabled):
        #   draft = self._compose(complete_brief)
        #   spec = finalize(draft, brief, self.registry)
        spec = finalize(brief, brief, self.registry)
        if persist_latest:
            write_json(Path(self.task.output_dir) / 'vuln_spec.json', spec)
        return spec

    @timed('analysis', 'stage')
    def run(self, additional_request=''):
        return self._run_request(self._initial_request(additional_request))

    @timed('analysis.refresh_evidence', 'stage')
    def refresh_evidence(self, current_spec, reason, request_index):
        request = self._evidence_refresh_request(
            current_spec, reason, request_index)
        return self._run_request(
            request, previous_spec=current_spec, persist_latest=False)

"""Run-scoped tools for CodeQL documentation and evidence AST inspection.

This follows the retrieval protocol used by ``src/codeql_agent/tools.py``:

* ``search_docs`` performs embedding retrieval across the language collections;
* results retain Chroma chunk IDs so repeated documents can be suppressed;
* prompts receive ``query``/``answer`` history entries with short answers; and
* ``get_doc_detail`` retrieves cached answers by exact original queries.

Unlike the standalone CodeQL agent, AutoQL persists the context so a resumed
run keeps the same retrieval history and document de-duplication state.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from langchain_core.tools import tool

from autoql.evidence_ast import extract_evidence_ast
from autoql.runtime import write_json, write_text
from .lsp_client import format_diagnostics
from .nodes import validate_query_text


JAVA_DOC_COLLECTIONS = (
    'java_codeql_stdlib',
    'java_codeql_language_guides',
    'codeql_ql_reference',
)

JAVA_DOC_GROUPS = (
    (('java_codeql_stdlib',), 2, 2),
    (('java_codeql_language_guides', 'codeql_ql_reference'), 2, 1),
)


def _query_chroma(query: str, collection_names: list[str], top_k: int):
    """Lazy import keeps module loading independent from the embedding stack."""
    from retriever.retriever_codeql_uniform import query_chroma_docs_with_ids
    return query_chroma_docs_with_ids(
        [query], collection_names, top_k=top_k)


def _query_chroma_groups(query: str):
    """Apply AutoQL's Java documentation diversity and size policy."""
    from retriever.retriever_codeql_uniform import (
        query_chroma_doc_groups_with_ids,
    )
    return query_chroma_doc_groups_with_ids(
        [query], [(list(names), candidates, results)
                  for names, candidates, results in JAVA_DOC_GROUPS])


def _make_summary(query: str, answer: str) -> str:
    clean = re.sub(r'\[doc [^\]]+\]', '', answer)
    return ' '.join(clean.split())[:120]


class RetrievalContext:
    """One AutoQL run's query-to-answer cache and Chroma chunk-ID history."""

    def __init__(self, output, limits, collection_names=None):
        self.output = Path(output)
        self.limits = limits
        self.use_java_group_policy = collection_names is None
        self.collection_names = list(collection_names or JAVA_DOC_COLLECTIONS)
        self.cache_path = self.output / 'retrieval_cache.json'
        self.entries: dict[str, dict] = {}
        if self.cache_path.is_file():
            try:
                cached = json.loads(self.cache_path.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                cached = {}
            # Ignore caches from the previous local-keyword implementation.
            self.entries = {
                query: entry for query, entry in cached.items()
                if isinstance(query, str) and isinstance(entry, dict) and
                isinstance(entry.get('answer'), str) and
                isinstance(entry.get('doc_ids'), list) and
                isinstance(entry.get('summary'), str)
            }
            # Normalize old summary formats while preserving answers and chunk
            # IDs. Rendering adds explicit query/answer field labels.
            for query, entry in self.entries.items():
                entry['summary'] = _make_summary(query, entry['answer'])

    def _persist(self):
        write_json(self.cache_path, self.entries)

    def seen_doc_ids(self) -> set[str]:
        return {
            doc_id
            for entry in self.entries.values()
            for doc_id in entry['doc_ids']
        }

    def find_entry_with_ids(self, doc_ids) -> str | None:
        wanted = set(doc_ids)
        for query, entry in self.entries.items():
            if wanted.intersection(entry['doc_ids']):
                return query
        return None

    def summaries(self, limit: int = 20) -> str:
        selected = list(self.entries.items())[:limit]
        if not selected:
            return '(none; call search_docs when documentation is needed)'
        return '\n'.join(
            f'query: {json.dumps(query, ensure_ascii=False)}\n'
            f'answer: {entry["summary"]}'
            for query, entry in selected)

    def search(self, queries):
        if isinstance(queries, str):
            queries = [queries]
        if not isinstance(queries, list) or not all(
                isinstance(query, str) and query.strip() for query in queries):
            return 'queries must be a non-empty string or a list of non-empty strings.'
        if len(queries) > self.limits.search_queries_per_call:
            return (f'At most {self.limits.search_queries_per_call} search terms '
                    'may be submitted per call.')

        sections = []
        for raw_query in queries:
            query = raw_query.strip()
            if query in self.entries:
                sections.append(
                    f'### Search: {query}\nAlready cached. Use '
                    f'get_doc_detail(queries=[{json.dumps(query)}]) for the '
                    'stored result.')
                continue

            if self.use_java_group_policy:
                pairs = _query_chroma_groups(query)
            else:
                pairs = _query_chroma(
                    query, self.collection_names,
                    self.limits.retrieval_top_k)
            if not pairs:
                sections.append(
                    f'### Search: {query}\nNo matching CodeQL documentation.')
                continue

            seen = self.seen_doc_ids()
            new_pairs = [
                (str(chunk_id), text) for chunk_id, text in pairs
                if str(chunk_id) not in seen
            ]
            if not new_pairs:
                previous = self.find_entry_with_ids(
                    [str(chunk_id) for chunk_id, _ in pairs])
                detail = (f' Use get_doc_detail(queries=['
                          f'{json.dumps(previous)}]) to read it.'
                          if previous else '')
                sections.append(
                    f'### Search: {query}\nAll matching chunks were already '
                    f'retrieved by query "{previous}".{detail}')
                continue

            answer = '\n\n'.join(
                f'[doc {chunk_id}]\n{text[:self.limits.document_max_chars]}'
                for chunk_id, text in new_pairs)
            self.entries[query] = {
                'answer': answer,
                'doc_ids': [chunk_id for chunk_id, _ in new_pairs],
                'summary': _make_summary(query, answer),
            }
            sections.append(f'### Search: {query}\n{answer}')

        self._persist()
        return '\n\n'.join(sections) if sections else 'No search terms supplied.'

    def tools(self):
        @tool
        def search_docs(queries: str | list[str]) -> str:
            """Search the Java CodeQL API & guide documentation collections.

            Pass up to the configured limit of concise English searches in one
            call. Use it for Java CodeQL stdlib API descriptions, QL language
            reference rules, and data-flow/query authoring guides.
            Each query returns up to three concise results (two standard library
            docs and one language-guide/QL-reference doc). For exact `.qll`
            library source definitions, signatures, or BarrierGuard/Sanitizer
            examples, prefer ``search_codeql_lib`` and ``read_codeql_lib``.
            Example: {"queries": ["TaintTracking Global ConfigSig",
            "MethodCall getArgument"]}. Results are cached by the exact query;
            repeated Chroma chunks are not sent twice.
            """
            return self.search(queries)

        @tool
        def get_doc_detail(queries: str | list[str]) -> str:
            """Return full cached results for one or more earlier searches.

            Copy each ``query`` value from RETRIEVAL HISTORY exactly and pass
            it in ``queries``. Do not pass the answer text or paraphrase the
            query. Example: {"queries": ["asExpr", "localFlowStep"]}.
            """
            if isinstance(queries, str):
                queries = [queries]
            if not isinstance(queries, list) or not queries or not all(
                    isinstance(query, str) and query for query in queries):
                return ('queries must be a non-empty string or a list of '
                        'non-empty strings.')
            sections = []
            for query in dict.fromkeys(queries):
                entry = self.entries.get(query)
                if entry is None:
                    sections.append(
                        f'### Detail: {query}\nQuery has not been searched. '
                        f'Call search_docs(queries=[{json.dumps(query)}]) first.')
                else:
                    sections.append(f'### Detail: {query}\n{entry["answer"]}')
            return '\n\n'.join(sections)

        return [search_docs, get_doc_detail]


class EvidenceAstContext:
    """Expose complete CodeQL PrintAst text for registered vuln_spec evidence."""

    def __init__(self, task, spec, limits, extractor=None):
        self.task = task
        self.spec = spec
        self.limits = limits
        self.extractor = extractor or extract_evidence_ast
        self.output = Path(task.output_dir)
        self.evidence = {
            entry['id']: entry
            for entry in spec.get('evidence', [])
            if isinstance(entry, dict) and isinstance(entry.get('id'), str)
        }
        self.cache: dict[str, str] = {}

    def get(self, evidence_id: str) -> str:
        if not isinstance(evidence_id, str) or evidence_id not in self.evidence:
            available = ', '.join(sorted(self.evidence)) or '(none)'
            return (
                f'Unknown evidence_id {evidence_id!r}. '
                f'Available evidence IDs: {available}.')
        if evidence_id in self.cache:
            return self.cache[evidence_id]

        destination = self.output / 'evidence_ast' / f'{evidence_id}-full.txt'
        if destination.is_file():
            try:
                cached_text = destination.read_text(encoding='utf-8')
            except OSError:
                cached_text = ''
            if cached_text.strip():
                self.cache[evidence_id] = cached_text
                return cached_text
        try:
            self.extractor(
                self.output, evidence_id, destination,
                timeout=self.limits.database_run_timeout_seconds,
                output_format='text', detail='full')
            text = destination.read_text(encoding='utf-8')
        except (ValueError, RuntimeError, OSError) as exc:
            return (
                f'CodeQL AST unavailable for evidence {evidence_id}: '
                f'{type(exc).__name__}: {exc}')
        self.cache[evidence_id] = text
        return text

    def tools(self):
        @tool
        def get_evidence_ast(evidence_ids: str | list[str]) -> str:
            """Return complete CodeQL Java PrintAst text for evidence items.

            Pass one or more exact IDs from VULNERABILITY SPEC, for example
            ``{"evidence_ids": ["E1", "E2"]}``. The tool automatically uses
            the buggy or fixed CodeQL database declared by each evidence item.
            Results are complete rather than relevance-pruned and may be large.
            """
            if isinstance(evidence_ids, str):
                evidence_ids = [evidence_ids]
            if not isinstance(evidence_ids, list) or not evidence_ids or not all(
                    isinstance(evidence_id, str) and evidence_id
                    for evidence_id in evidence_ids):
                return ('evidence_ids must be a non-empty string or a list of '
                        'non-empty strings.')
            return '\n\n'.join(
                f'### Evidence: {evidence_id}\n{self.get(evidence_id)}'
                for evidence_id in dict.fromkeys(evidence_ids))

        return [get_evidence_ast]


class QueryDraftContext:
    """Locked single-file draft workspace (<output_dir>/ql/draft.ql) for QueryAgent.

    Exposes ``read_query``, ``write_query``, and ``edit_query`` without any path
    parameter so the agent can safely write or locally edit the active query
    candidate without path errors or workspace escape.
    """

    MAX_READ_LINES = 200

    def __init__(self, output_dir: Path | str, lsp_client=None):
        self.output = Path(output_dir)
        self.draft_path = self.output / 'ql' / 'draft.ql'
        self.lsp_client = lsp_client
        self.modified = False

    def reset(self, initial_code: str = '') -> None:
        if initial_code and initial_code.strip():
            write_text(self.draft_path, initial_code.rstrip('\n') + '\n')
        elif self.draft_path.exists():
            try:
                self.draft_path.unlink()
            except OSError:
                write_text(self.draft_path, '')
        self.modified = False

    def sync_from_state(self, draft_modified: bool) -> None:
        self.modified = bool(draft_modified)

    def read_current(self) -> str:
        if not self.draft_path.is_file():
            return ''
        return self.draft_path.read_text(encoding='utf-8')

    def read_lines(self, start_line: int = 1, end_line: int = 120) -> str:
        text = self.read_current()
        if not text.strip():
            return 'draft.ql is currently empty. Call write_query(query_code=...) to create it.'
        lines = text.splitlines()
        total = len(lines)
        start = max(1, int(start_line))
        if start > total:
            return f'start_line={start} is beyond end of draft.ql ({total} lines).'
        end = min(total, max(start, int(end_line)), start + self.MAX_READ_LINES - 1)
        width = len(str(end))
        body = '\n'.join(f'{ln:>{width}} | {lines[ln - 1]}' for ln in range(start, end + 1))
        header = f'draft.ql (lines {start}-{end} of {total}):'
        if end < total:
            header += f' [use read_query(start_line={end + 1}, end_line={min(total, end + 120)}) for more]'
        return f'{header}\n{body}'

    def write_draft(self, query_code: str) -> str:
        try:
            validated = validate_query_text(query_code)
        except ValueError as exc:
            return f'Invalid query (draft.ql NOT updated): {exc}'
        write_text(self.draft_path, validated)
        self.modified = True
        line_count = len(validated.splitlines())
        if self.lsp_client is not None:
            return (
                f'Saved draft.ql ({line_count} lines). '
                'Call check_query() to check for CodeQL syntax/type errors before replying SUBMIT.'
            )
        return (
            f'Saved valid draft.ql ({line_count} lines). '
            'Stop calling tools and reply SUBMIT to compile and verify.'
        )

    def edit_draft(
        self,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        current = self.read_current()
        if not current.strip():
            return 'draft.ql is currently empty. Call write_query(query_code=...) first.'
        if not isinstance(old_string, str) or not old_string:
            return 'old_string must be a non-empty string.'
        if not isinstance(new_string, str):
            return 'new_string must be a string.'
        if old_string == new_string:
            return 'new_string is identical to old_string; no change was made to draft.ql.'

        count = current.count(old_string)
        if count == 0:
            return (
                'old_string not found in draft.ql. '
                'Call read_query(start_line, end_line) to inspect exact lines and whitespace.'
            )
        if count > 1 and not replace_all:
            return (
                f'old_string matched {count} occurrences in draft.ql. '
                'Include more surrounding lines to make it unique, or set replace_all=true.'
            )

        first_idx = current.find(old_string)
        replaced = count if replace_all else 1
        updated = (
            current.replace(old_string, new_string)
            if replace_all
            else current.replace(old_string, new_string, 1)
        )
        try:
            validated = validate_query_text(updated)
        except ValueError as exc:
            return f'Edit rejected because resulting draft.ql would be invalid: {exc}'

        write_text(self.draft_path, validated)
        self.modified = True

        # Render compact context snippet around first replacement for quick confirmation.
        lines = validated.splitlines()
        total = len(lines)
        start_ln = current[:first_idx].count('\n') + 1
        end_ln = start_ln + max(0, new_string.count('\n'))
        lo = max(1, start_ln - 3)
        hi = min(total, end_ln + 3)
        width = len(str(hi))
        snippet = '\n'.join(f'{ln:>{width}} | {lines[ln - 1]}' for ln in range(lo, hi + 1))
        next_step = (
            'After applying your edits, call check_query() to verify 0 errors before replying SUBMIT.'
            if self.lsp_client is not None
            else 'If no further edits are needed, stop calling tools and reply SUBMIT to compile and verify.'
        )
        return (
            f'Updated draft.ql ({total} lines, {replaced} replacement(s)).\n'
            f'{snippet}\n'
            f'{next_step}'
        )

    def check_draft(self) -> str:
        current = self.read_current()
        if not current.strip():
            return 'draft.ql is currently empty. Call write_query(query_code=...) first.'
        try:
            validate_query_text(current)
        except ValueError as exc:
            return f'Metadata/policy validation error in draft.ql: {exc}'
        if self.lsp_client is None:
            return (
                'Metadata/policy validation passed. CodeQL LSP checker is not configured; '
                'reply SUBMIT to run full compilation.'
            )
        result = self.lsp_client.check(self.draft_path, current)
        return format_diagnostics(result)

    def tools(self):
        @tool
        def read_query(start_line: int = 1, end_line: int = 120) -> str:
            """Read numbered lines from the active query file ``draft.ql``.

            Use this during compile_repair or semantic_repair to inspect lines
            cited by compiler diagnostics before applying ``edit_query``.
            """
            return self.read_lines(start_line=start_line, end_line=end_line)

        @tool
        def write_query(query_code: str) -> str:
            """Write or replace the complete Java CodeQL query in ``draft.ql``.

            Validates query metadata (``@kind``), ``select`` clause, placeholders,
            and library boundaries immediately before saving. After a successful
            write, stop calling tools and reply ``SUBMIT``.
            """
            return self.write_draft(query_code)

        @tool
        def edit_query(
            old_string: str,
            new_string: str,
            replace_all: bool = False,
        ) -> str:
            """Apply a targeted search-and-replace edit to ``draft.ql``.

            Prefer this over rewriting the entire query when fixing compiler
            errors or adjusting specific predicates. ``old_string`` must match
            exact text in ``draft.ql`` (without line-number prefixes).
            """
            return self.edit_draft(
                old_string=old_string,
                new_string=new_string,
                replace_all=replace_all,
            )

        result_tools = [read_query, write_query, edit_query]
        if self.lsp_client is not None:
            @tool
            def check_query() -> str:
                """Run fast CodeQL LSP syntax and type diagnostics on ``draft.ql``.

                Takes no arguments. Call this after ``write_query`` or batched
                ``edit_query`` calls to verify there are 0 errors before replying
                ``SUBMIT``. If errors are reported, fix them with ``edit_query``
                and re-run ``check_query``.
                """
                return self.check_draft()

            result_tools.append(check_query)
        return result_tools

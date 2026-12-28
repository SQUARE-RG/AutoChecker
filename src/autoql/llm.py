"""One streaming transport for both agents with per-physical-request accounting."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid
import asyncio
import httpx
from contextvars import copy_context

from dotenv import load_dotenv
from langchain_core.messages import message_chunk_to_message, messages_to_dict
from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict
from typing import Any

from .runtime import BudgetExceeded, remaining, write_json
from .timing import timed, timing_span


class TransientLLMError(RuntimeError):
    pass


# Transport failures that are safe to retry as a whole logical call. A dropped
# stream, reset connection, or proxy error is not a query/model error and the
# partial response is discarded before retrying.
TRANSIENT_TRANSPORT_ERRORS = (
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    httpx.TimeoutException,
)


class RequestDeadlineExceeded(TimeoutError):
    """A total request deadline is not blindly retried as a network failure."""


class TrackedChatModel(BaseChatModel):
    """Framework-owned calls, including summarization, use the same audited transport."""
    model_config = ConfigDict(arbitrary_types_allowed=True)
    gateway: Any
    phase: str = 'analysis'

    @property
    def _llm_type(self):
        return 'autoql-streaming-shared-provider'

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        message = self.gateway.call(messages, kwargs.get('tools', []), self.phase)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def get_num_tokens_from_messages(self, messages, tools=None):
        # Context sizing only, never billing; conservative character estimate.
        return sum(len(str(m.content)) // 2 + 16 for m in messages)


class StreamingLLM:
    def __init__(self, root: Path, output: Path, limits, deadline: float | None):
        load_dotenv(root / '.env')
        self.model_name = os.getenv('MODEL_NAME', 'deepseek')
        if 'deepseek' not in self.model_name:
            raise ValueError('Current shared model provider supports DeepSeek only')
        api_key = os.environ['DEEPSEEK_API_KEY']
        base_url = os.getenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')
        timeout = httpx.Timeout(
            limits.llm_read_timeout_seconds,
            connect=limits.llm_connect_timeout_seconds,
            write=limits.llm_write_timeout_seconds,
            pool=limits.llm_pool_timeout_seconds,
        )
        self._model_factory = lambda: ChatOpenAI(
            model=self.model_name,
            temperature=0.7,
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=timeout,
            streaming=True,
            stream_usage=True,
        )
        self._init_thread_id = threading.get_ident()
        self._state_lock = threading.RLock()
        self._thread_local = threading.local()
        self._thread_runtimes: list[tuple[Any, Any]] = []
        self.model = self._model_factory()
        self.output, self.limits, self.deadline = output, limits, deadline
        self.counts = {'analysis': 0, 'query': 0, 'seed': 0, 'router': 0, 'variant': 0}
        self.records = []
        if (output / 'budget.json').exists():
            saved = json.loads((output / 'budget.json').read_text())
            self.counts = saved['logical_calls']
            self.counts.setdefault('seed', 0)
            self.counts.setdefault('router', 0)
            self.counts.setdefault('variant', 0)
            self.deadline = saved['deadline']
        if (output / 'usage.jsonl').exists():
            self.records = [json.loads(line) for line in (output / 'usage.jsonl').read_text().splitlines() if line]
        self.prices = self._prices(root)
        self.checkpoint()

    def _get_state_lock(self) -> threading.RLock:
        lock = getattr(self, '_state_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._state_lock = lock
        return lock

    def _get_thread_runtime(self) -> tuple[Any, asyncio.Runner]:
        """Return a thread-isolated (model, asyncio.Runner) pair safe for concurrent calls."""
        tl = getattr(self, '_thread_local', None)
        if tl is None:
            with self._get_state_lock():
                tl = getattr(self, '_thread_local', None)
                if tl is None:
                    tl = threading.local()
                    self._thread_local = tl
        runner = getattr(tl, 'runner', None)
        model = getattr(tl, 'model', None)
        if runner is not None and model is not None:
            # If tests replaced self.model on the main/single thread, respect self.model.
            if getattr(self, '_model_factory', None) is None:
                return self.model, runner
            return model, runner

        with self._get_state_lock():
            runner = asyncio.Runner()
            factory = getattr(self, '_model_factory', None)
            if factory is not None and threading.get_ident() != getattr(self, '_init_thread_id', None):
                model = factory()
            else:
                model = self.model
            tl.runner = runner
            tl.model = model
            runtimes = getattr(self, '_thread_runtimes', None)
            if runtimes is None:
                runtimes = []
                self._thread_runtimes = runtimes
            runtimes.append((model, runner))
            return model, runner

    def close(self):
        with self._get_state_lock():
            runtimes = list(getattr(self, '_thread_runtimes', None) or [])
            if getattr(self, '_thread_runtimes', None) is not None:
                self._thread_runtimes.clear()
            legacy_runner = getattr(self, '_runner', None)
            if legacy_runner is not None:
                runtimes.append((getattr(self, 'model', None), legacy_runner))
                self._runner = None
            tl = getattr(self, '_thread_local', None)
            if tl is not None:
                self._thread_local = threading.local()

        seen_runners: set[int] = set()
        for model, runner in runtimes:
            if runner is None or id(runner) in seen_runners:
                continue
            seen_runners.add(id(runner))
            try:
                client = getattr(model, 'root_async_client', None) if model is not None else None
                if client is not None:
                    runner.run(client.close())
            except Exception:
                pass
            finally:
                runner.close()

    @staticmethod
    def _prices(root):
        # Read the project's literal price table without importing its global client.
        import ast
        source = root / 'src/llm_interface/llm_provider.py'
        for node in ast.parse(source.read_text()).body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == 'DEEPSEEK_PRICE_PER_1M_TOKENS' for t in node.targets
            ):
                return ast.literal_eval(node.value)
        return {}

    def checkpoint(self):
        with self._get_state_lock():
            write_json(self.output / 'budget.json', {'logical_calls': dict(self.counts), 'deadline': self.deadline})

    def _record(self, record):
        with self._get_state_lock():
            self.records.append(record)
            with (self.output / 'usage.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
            groups = {}
            known_extra_order = (
                'query_generalization',
                'seed',
                'router',
                'variant',
                'variant_planner',
                'variant_v2_buggy',
                'variant_v2_fixed',
                'variant_critic',
            )
            observed = {r.get('phase') for r in self.records if r.get('phase')}
            ordered_extra = [p for p in known_extra_order if p in observed]
            unknown_extra = sorted(
                observed - {'analysis', 'query', 'total'} - set(known_extra_order)
            )
            phases = ('analysis', 'query') + tuple(ordered_extra) + tuple(unknown_extra) + ('total',)
            for phase in phases:
                rows = [r for r in self.records if phase == 'total' or r['phase'] == phase]
                groups[phase] = {'physical_requests': len(rows),
                    'known_total_tokens': sum((r.get('usage') or {}).get('total_tokens', 0) for r in rows),
                    'known_input_tokens': sum((r.get('usage') or {}).get('input_tokens', 0) for r in rows),
                    'known_output_tokens': sum((r.get('usage') or {}).get('output_tokens', 0) for r in rows),
                    'known_cached_tokens': sum(((r.get('usage') or {}).get('input_token_details') or {}).get('cache_read', 0) for r in rows),
                    'known_reasoning_tokens': sum(((r.get('usage') or {}).get('output_token_details') or {}).get('reasoning', 0) for r in rows),
                    'unknown_usage_requests': sum(r['usage'] is None for r in rows),
                    'unknown_cost_requests': sum(r['cost'] is None for r in rows),
                    'known_cost_by_currency': {'CNY': sum(r['cost'] or 0 for r in rows)}}
            write_json(self.output / 'usage_summary.json', groups)

    @timed('llm.logical_call', 'llm')
    def call(self, messages, tools, phase):
        if phase == 'analysis':
            maximum = self.limits.analysis_max_model_calls
        elif phase == 'seed':
            maximum = self.limits.seed_max_model_calls * (1 + self.limits.seed_semantic_max_regens)
        elif phase == 'router':
            maximum = self.limits.router_max_model_calls
        elif phase in ('variant_v2_buggy', 'variant_v2_fixed'):
            maximum = self.limits.variant_v2_batch_max_model_calls
        elif phase in ('variant_planner', 'variant_critic'):
            maximum = 4
        elif phase == 'variant' or phase.startswith('variant'):
            maximum = self.limits.variant_max_model_calls * 4
        elif phase == 'query_generalization':
            maximum = self.limits.generalization_max_query_model_calls
        else:
            maximum = self.limits.max_query_model_calls
        with self._get_state_lock():
            self.counts.setdefault(phase, 0)
            remaining(self.deadline, 1)
            if self.counts[phase] >= maximum:
                raise BudgetExceeded(phase + ' model-call limit')
            self.counts[phase] += 1
            call_seq = self.counts[phase]
            self.checkpoint()
        logical = f'{phase}-{call_seq:03d}'
        archive = self.output / 'calls' / logical
        write_json(archive / 'messages.json', messages_to_dict(messages))
        attempts = 0
        previous_end = None

        def physical(_):
            nonlocal attempts, previous_end
            attempts += 1
            started = time.time()
            started_mono = time.monotonic()
            timeout = remaining(self.deadline, self.limits.llm_request_timeout_seconds)
            record = {'task_id': self.output.name, 'phase': phase, 'logical_call_id': logical,
                      'retry_index': attempts - 1, 'configured_model': self.model_name,
                      'request_local_id': str(uuid.uuid4()), 'started_at': started,
                      'usage': None, 'cost': None, 'currency': 'CNY', 'status': 'failed',
                      'pricing_source': 'project_DEEPSEEK_PRICE_PER_1M_TOKENS',
                      'pricing_recorded_at': started,
                      'price_snapshot': self.prices.get(self.model_name)}
            record.update(first_event_seconds=None, first_text_seconds=None,
                last_event_seconds=None, event_count=0, timeout_kind=None,
                request_timeout_seconds=timeout,
                read_timeout_seconds=self.limits.llm_read_timeout_seconds,
                retry_wait_before_seconds=0 if previous_end is None else started_mono - previous_end)
            aggregate = None
            async def consume(bound):
                nonlocal aggregate
                stream = bound.astream(messages, stream_usage=True,
                    timeout=httpx.Timeout(self.limits.llm_read_timeout_seconds,
                        connect=self.limits.llm_connect_timeout_seconds,
                        write=self.limits.llm_write_timeout_seconds,
                        pool=self.limits.llm_pool_timeout_seconds))
                deadline_scope = asyncio.timeout(timeout)
                try:
                    async with deadline_scope:
                        async for chunk in stream:
                            elapsed = time.monotonic() - started_mono
                            record['event_count'] += 1
                            if record['first_event_seconds'] is None:
                                record['first_event_seconds'] = elapsed
                            record['last_event_seconds'] = elapsed
                            aggregate = chunk if aggregate is None else aggregate + chunk
                            if isinstance(chunk.content, str) and chunk.content:
                                if record['first_text_seconds'] is None:
                                    record['first_text_seconds'] = elapsed
                                sys.stdout.write(chunk.content)
                                sys.stdout.flush()
                except TimeoutError as exc:
                    if deadline_scope.expired():
                        if (
                            self.deadline is not None
                            and self.deadline <= started + self.limits.llm_request_timeout_seconds
                        ):
                            record['timeout_kind'] = 'task_deadline'
                            raise BudgetExceeded('Task wall-clock budget exhausted during LLM request') from exc
                        record['timeout_kind'] = 'request_total'
                        raise RequestDeadlineExceeded('LLM request total deadline exceeded') from exc
                    raise
                finally:
                    await stream.aclose()
            try:
                thread_model, thread_runner = self._get_thread_runtime()
                bound = thread_model.bind_tools(tools) if tools else thread_model
                print(f'\n[{logical} request {attempts}]', flush=True)
                with timing_span('llm.physical_request', 'llm', phase=phase,
                                 logical_call_id=logical, retry_index=attempts - 1):
                    thread_runner.run(consume(bound), context=copy_context())
                if aggregate is None:
                    raise TransientLLMError('Empty stream')
                message = message_chunk_to_message(aggregate)
                if not message.content and not message.tool_calls:
                    raise TransientLLMError('Empty response')
                record['status'] = 'success'
                write_json(archive / f'response-{attempts}.json', messages_to_dict([message]))
                return message
            except Exception as exc:
                record['error_type'] = type(exc).__name__
                causes = []
                cause = exc
                while cause is not None and type(cause).__name__ not in causes:
                    causes.append(type(cause).__name__)
                    cause = cause.__cause__
                record['error_chain'] = causes
                if record['timeout_kind'] is None:
                    for kind in ('ReadTimeout', 'ConnectTimeout', 'WriteTimeout', 'PoolTimeout'):
                        if kind in causes:
                            record['timeout_kind'] = kind
                            break
                if isinstance(exc, (RequestDeadlineExceeded, BudgetExceeded)):
                    raise
                code = getattr(exc, 'status_code', None)
                if code is None:
                    resp = getattr(exc, 'response', None)
                    code = getattr(resp, 'status_code', None)
                if (isinstance(exc, (TransientLLMError, TimeoutError) + TRANSIENT_TRANSPORT_ERRORS)
                        or code == 429
                        or (isinstance(code, int) and code >= 500)
                        or any(s in type(exc).__name__.lower() for s in ('connection', 'timeout'))):
                    raise TransientLLMError(type(exc).__name__) from exc
                raise
            finally:
                if aggregate is not None:
                    record['usage'] = getattr(aggregate, 'usage_metadata', None)
                    meta = getattr(aggregate, 'response_metadata', {})
                    record['response_model'] = meta.get('model_name')
                    record['provider_request_id'] = meta.get('id') or meta.get('request_id')
                    if record['status'] != 'success':
                        write_json(archive / f'partial-{attempts}.json', messages_to_dict([aggregate]))
                usage, price = record['usage'], self.prices.get(self.model_name)
                if usage is not None and price:
                    incoming, outgoing = usage.get('input_tokens'), usage.get('output_tokens')
                    details = usage.get('input_token_details') or {}
                    cached = details.get('cache_read')
                    # Missing cache breakdown cannot support exact provider-tier costing.
                    if incoming is not None and outgoing is not None and cached is not None:
                        record['cost'] = (cached * price['input_cache_hit'] +
                            max(0, incoming - cached) * price['input_cache_miss'] +
                            outgoing * price['output']) / 1_000_000
                    record['cost_is_estimate'] = True
                record['ended_at'] = time.time()
                if record['cost'] is None:
                    record['cost_unknown_reason'] = ('usage_missing' if usage is None else
                        'price_missing' if not price else 'cache_or_token_breakdown_missing')
                record['duration_seconds'] = time.monotonic() - started_mono
                previous_end = time.monotonic()
                self._record(record)
                print(flush=True)

        return RunnableLambda(physical).with_retry(
            retry_if_exception_type=(TransientLLMError,),
            stop_after_attempt=self.limits.llm_transport_retries + 1,
            wait_exponential_jitter=True,
            exponential_jitter_params={'initial': 3, 'max': 60},
        ).invoke(None)

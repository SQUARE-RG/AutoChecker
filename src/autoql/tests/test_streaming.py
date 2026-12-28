from pathlib import Path
import tempfile
import time
import unittest
import asyncio
import httpx

from langchain_core.messages import AIMessageChunk, HumanMessage

from autoql.llm import StreamingLLM, RequestDeadlineExceeded
from autoql.runtime import Limits, BudgetExceeded


class FakeModel:
    def __init__(self, responses):
        self.responses = iter(responses)

    def bind_tools(self, tools):
        return self

    async def astream(self, messages, **kwargs):
        for item in next(self.responses):
            if isinstance(item, Exception):
                raise item
            yield item


class StreamingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.gateway = StreamingLLM.__new__(StreamingLLM)
        self.gateway.output = Path(self.temp.name)
        self.gateway.limits = Limits(llm_transport_retries=1)
        self.gateway.deadline = time.time() + 30
        self.gateway.counts = {'analysis': 0, 'query': 0}
        self.gateway.records = []
        self.gateway.model_name = 'test'
        self.gateway.prices = {'test': {'input_cache_hit': 1, 'input_cache_miss': 2, 'output': 3}}

    def tearDown(self):
        self.gateway.close()
        self.temp.cleanup()

    def test_hard_deadline_cancels_silent_stream_without_retry(self):
        class SilentModel:
            closed = False
            async def astream(self, *args, **kwargs):
                try:
                    await asyncio.sleep(10)
                    yield AIMessageChunk(content='too late')
                finally:
                    self.closed = True
        self.gateway.model = SilentModel()
        self.gateway.limits.llm_request_timeout_seconds = 0.03
        started = time.monotonic()
        with self.assertRaises(RequestDeadlineExceeded):
            self.gateway.call([], [], 'query')
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(self.gateway.model.closed)
        self.assertEqual(len(self.gateway.records), 1)
        self.assertEqual(self.gateway.records[0]['timeout_kind'], 'request_total')

    def test_task_deadline_and_partial_stream(self):
        class SlowModel:
            async def astream(self, *args, **kwargs):
                yield AIMessageChunk(content='partial')
                await asyncio.sleep(10)
        self.gateway.model = SlowModel()
        self.gateway.deadline = time.time() + 0.03
        with self.assertRaises(BudgetExceeded):
            self.gateway.call([], [], 'query')
        self.assertEqual(len(self.gateway.records), 1)
        row = self.gateway.records[0]
        self.assertEqual(row['timeout_kind'], 'task_deadline')
        self.assertEqual(row['event_count'], 1)
        self.assertIsNotNone(row['first_text_seconds'])

    def test_none_task_deadline_still_enforces_per_request_timeout(self):
        class SlowModel:
            async def astream(self, *args, **kwargs):
                yield AIMessageChunk(content='partial')
                await asyncio.sleep(10)
        self.gateway.model = SlowModel()
        self.gateway.deadline = None
        self.gateway.limits.llm_request_timeout_seconds = 0.03
        with self.assertRaises(RequestDeadlineExceeded):
            self.gateway.call([], [], 'query')
        self.assertEqual(len(self.gateway.records), 1)
        self.assertEqual(self.gateway.records[0]['timeout_kind'], 'request_total')

    def test_total_deadline_also_bounds_active_stream(self):
        class ActiveModel:
            async def astream(self, *args, **kwargs):
                while True:
                    yield AIMessageChunk(content='')
                    await asyncio.sleep(0.005)
        self.gateway.model = ActiveModel()
        self.gateway.limits.llm_request_timeout_seconds = 0.04
        with self.assertRaises(RequestDeadlineExceeded):
            self.gateway.call([], [], 'query')
        self.assertGreater(self.gateway.records[0]['event_count'], 1)
        self.assertEqual(len(self.gateway.records), 1)

    def test_idle_timeout_classified_and_retried(self):
        self.gateway.model = FakeModel([[httpx.ReadTimeout('idle')], [AIMessageChunk(content='ok')]])
        self.assertEqual(self.gateway.call([], [], 'query').content, 'ok')
        self.assertEqual(self.gateway.records[0]['timeout_kind'], 'ReadTimeout')
        self.assertGreater(self.gateway.records[1]['retry_wait_before_seconds'], 0)

    def test_remote_protocol_error_discards_partial_and_retries(self):
        self.gateway.model = FakeModel([
            [AIMessageChunk(content='partial'),
             httpx.RemoteProtocolError('peer closed connection')],
            [AIMessageChunk(content='ok')]])
        self.assertEqual(self.gateway.call([], [], 'query').content, 'ok')
        self.assertEqual(len(self.gateway.records), 2)
        self.assertEqual(self.gateway.records[0]['error_type'], 'RemoteProtocolError')
        self.assertIsNone(self.gateway.records[0]['usage'])
        self.assertEqual(self.gateway.records[1]['status'], 'success')
        self.assertEqual(self.gateway.counts['query'], 1)

    def test_stream_usage_counted_once(self):
        self.gateway.model = FakeModel([[AIMessageChunk(content='hi'), AIMessageChunk(content='', usage_metadata={
            'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12,
            'input_token_details': {'cache_read': 4}})]])
        self.assertEqual(self.gateway.call([HumanMessage(content='x')], [], 'query').content, 'hi')
        self.assertAlmostEqual(self.gateway.records[0]['cost'], 22 / 1_000_000)
        self.assertEqual(self.gateway.records[0]['usage']['total_tokens'], 12)

    def test_partial_retry_is_discarded_and_recorded(self):
        self.gateway.model = FakeModel([[AIMessageChunk(content='partial'), TimeoutError()],
                                       [AIMessageChunk(content='complete')]])
        self.assertEqual(self.gateway.call([], [], 'query').content, 'complete')
        self.assertEqual(len(self.gateway.records), 2)
        self.assertIsNone(self.gateway.records[0]['usage'])
        self.assertIsNone(self.gateway.records[0]['cost'])
        self.assertEqual(self.gateway.counts['query'], 1)

    def test_tool_stream_and_unknown_price(self):
        self.gateway.prices = {}
        self.gateway.model = FakeModel([[AIMessageChunk(content='', tool_call_chunks=[
            {'name': 'search_docs', 'args': '{"queries":', 'id': 'call1', 'index': 0}]),
            AIMessageChunk(content='', tool_call_chunks=[{'name': None, 'args': '["java"]}', 'id': None, 'index': 0}])]])
        result = self.gateway.call([], [], 'analysis')
        self.assertEqual(result.tool_calls[0]['args'], {'queries': ['java']})
        self.assertIsNone(self.gateway.records[0]['cost'])

    def test_budget(self):
        self.gateway.counts['query'] = self.gateway.limits.max_query_model_calls
        with self.assertRaises(BudgetExceeded):
            self.gateway.call([], [], 'query')

    def test_http_502_wrapper_error_is_retried_and_default_retries_raised(self):
        class Fake502Wrapper(Exception):
            def __init__(self):
                super().__init__('502 Bad Gateway')
                self.response = type('Resp', (), {'status_code': 502})()

        self.assertEqual(Limits().llm_transport_retries, 7)
        self.gateway.model = FakeModel([[Fake502Wrapper()], [AIMessageChunk(content='recovered')]])
        self.assertEqual(self.gateway.call([], [], 'query').content, 'recovered')
        self.assertEqual(len(self.gateway.records), 2)
        self.assertEqual(self.gateway.records[1]['status'], 'success')

    def test_usage_summary_records_all_v2_variant_phases_and_enforces_quotas(self):
        import json

        v2_phases = ('variant_planner', 'variant_v2_buggy', 'variant_v2_fixed', 'variant_critic')
        self.gateway.model = FakeModel([
            [AIMessageChunk(content='ok', usage_metadata={
                'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120,
                'input_token_details': {'cache_read': 40},
                'output_token_details': {'reasoning': 10},
            })]
            for _ in v2_phases
        ])
        for ph in v2_phases:
            self.gateway.call([HumanMessage(content=ph)], [], ph)

        summary = json.loads((self.gateway.output / 'usage_summary.json').read_text(encoding='utf-8'))
        for ph in v2_phases:
            self.assertIn(ph, summary)
            self.assertEqual(summary[ph]['physical_requests'], 1)
            self.assertEqual(summary[ph]['known_total_tokens'], 120)
            self.assertEqual(summary[ph]['known_reasoning_tokens'], 10)
        # Strict accounting invariant: sum of all non-total phases equals total
        sum_tokens = sum(v['known_total_tokens'] for k, v in summary.items() if k != 'total')
        sum_cost = sum(v['known_cost_by_currency']['CNY'] for k, v in summary.items() if k != 'total')
        self.assertEqual(sum_tokens, summary['total']['known_total_tokens'])
        self.assertAlmostEqual(sum_cost, summary['total']['known_cost_by_currency']['CNY'])

        # V2 phase quotas are enforced per phase (not silently routed into max_query_model_calls)
        self.gateway.counts['variant_v2_buggy'] = self.gateway.limits.variant_v2_batch_max_model_calls
        with self.assertRaises(BudgetExceeded):
            self.gateway.call([], [], 'variant_v2_buggy')
        self.gateway.counts['variant_planner'] = 4
        with self.assertRaises(BudgetExceeded):
            self.gateway.call([], [], 'variant_planner')

    def test_concurrent_v2_phase_calls_thread_safe_and_inherit_timing_context(self):
        from concurrent.futures import ThreadPoolExecutor
        import json
        from autoql.timing import CURRENT, TimingRecorder, submit_with_context, timing_span

        class ConcurrentAsyncModel:
            def __init__(self):
                self.in_flight = 0
                self.max_in_flight = 0

            def bind_tools(self, tools):
                return self

            async def astream(self, messages, **kwargs):
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
                try:
                    await asyncio.sleep(0.05)
                    tag = messages[0].content if messages else 'x'
                    yield AIMessageChunk(content=f'ok-{tag}', usage_metadata={
                        'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60,
                        'input_token_details': {'cache_read': 20},
                        'output_token_details': {'reasoning': 4},
                    })
                finally:
                    self.in_flight -= 1

        model_a = ConcurrentAsyncModel()
        model_b = ConcurrentAsyncModel()
        created = iter([model_a, model_b])
        self.gateway.model = model_a
        self.gateway._model_factory = lambda: next(created, model_b)
        self.gateway._init_thread_id = -1  # force worker threads to use _model_factory

        recorder = TimingRecorder()
        recorder.attach(self.gateway.output)
        tok = CURRENT.set(recorder)
        try:
            with timing_span('stage2.variant_build', 'step'):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = submit_with_context(
                        pool, self.gateway.call, [HumanMessage(content='b1')], [], 'variant_v2_buggy'
                    )
                    f2 = submit_with_context(
                        pool, self.gateway.call, [HumanMessage(content='f1')], [], 'variant_v2_fixed'
                    )
                    r1, r2 = f1.result(), f2.result()
        finally:
            CURRENT.reset(tok)

        self.assertEqual(r1.content, 'ok-b1')
        self.assertEqual(r2.content, 'ok-f1')
        summary = json.loads((self.gateway.output / 'usage_summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['variant_v2_buggy']['physical_requests'], 1)
        self.assertEqual(summary['variant_v2_fixed']['physical_requests'], 1)
        self.assertEqual(summary['total']['known_total_tokens'], 120)
        # Verify worker thread timing spans inherited the parent stage2.variant_build span
        events = [json.loads(l) for l in (self.gateway.output / 'timing_events.jsonl').read_text().splitlines() if l]
        parent_ids = {e['span_id'] for e in events if e['name'] == 'stage2.variant_build' and e['event'] == 'start'}
        llm_starts = [e for e in events if e['name'] == 'llm.logical_call' and e['event'] == 'start']
        self.assertEqual(len(llm_starts), 2)
        self.assertTrue(all(e['parent_id'] in parent_ids for e in llm_starts))


if __name__ == '__main__':
    unittest.main()

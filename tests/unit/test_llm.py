from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from geo_platform.core import (
    BudgetLimits,
    CompetitorSnapshot,
    ContentVersion,
    ModelConfigRefs,
    OptimizationTask,
    QueryItem,
)
from geo_platform.llm import (
    BudgetExceeded,
    BudgetTracker,
    ChatMessage,
    ChatRequest,
    ModelConfigError,
    ModelInvocationError,
    ModelRouter,
    OpenAICompatibleModel,
    ProviderProfile,
    ResponseFormat,
    TokenPricing,
    build_model,
    build_router,
)


NOW = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)
API_KEY = "sk-unit-test-secret"
BASE_URL = "https://internal.example/v1"


class ServiceError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def fake_response(
    content: str = "回答",
    *,
    finish_reason: str | None = "stop",
    usage: tuple[int, int, int] | None = (100, 50, 150),
    model: str = "fake-model",
):
    raw_usage = None
    if usage is not None:
        prompt, completion, total = usage
        raw_usage = SimpleNamespace(
            model_dump=lambda: {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
            }
        )
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        model=model,
        usage=raw_usage,
    )


class FakeCompletions:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class AsyncFakeCompletions:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def budget_tracker(
    *,
    max_rounds: int = 3,
    max_tool_calls: int = 6,
    max_model_calls: int = 5,
    max_tokens: int = 10_000,
    max_cost_cny: Decimal | str | None = None,
) -> BudgetTracker:
    return BudgetTracker(
        BudgetLimits(
            max_rounds=max_rounds,
            max_tool_calls=max_tool_calls,
            max_model_calls=max_model_calls,
            max_tokens=max_tokens,
            max_cost_cny=max_cost_cny,
        )
    )


def request(
    *, max_tokens: int = 50, response_format: ResponseFormat = ResponseFormat.TEXT
) -> ChatRequest:
    return ChatRequest(
        messages=(
            ChatMessage(role="system", content="只依据资料回答。"),
            ChatMessage(role="user", content="问题是什么？"),
        ),
        max_tokens=max_tokens,
        response_format=response_format,
    )


class StubModel:
    def __init__(self, model: str):
        self.model = model

    def invoke(self, request, *, budget=None):
        raise AssertionError("路由测试不应调用模型")

    async def ainvoke(self, request, *, budget=None):
        raise AssertionError("路由测试不应调用模型")


def make_task() -> OptimizationTask:
    version = ContentVersion.create(
        version_id="v0",
        entity_id="yunheng",
        version_number=0,
        html="<p>测试</p>",
        created_at=NOW,
    )
    competitor = CompetitorSnapshot.create(
        document_id="zhizao",
        title="智造ERP",
        html="<p>竞品</p>",
        captured_at=NOW,
    )
    return OptimizationTask(
        task_id="task-1",
        entity_id="yunheng",
        original_version=version,
        competitors=(competitor,),
        queries=(QueryItem(query_id="q1", text="问题"),),
        query_set_version="qset-1",
        approved_facts=(),
        model_refs=ModelConfigRefs(
            assessment="ref-assessment",
            diagnosis="ref-diagnosis",
            optimization="ref-optimization",
            verification="ref-verification",
        ),
        allowed_tools=frozenset({"entity_injection"}),
        budget=BudgetLimits(
            max_rounds=3,
            max_tool_calls=6,
            max_model_calls=5,
            max_tokens=10_000,
        ),
    )


class BudgetTests(unittest.TestCase):
    def test_tokens_are_reserved_then_settled(self):
        tracker = budget_tracker(max_model_calls=2, max_tokens=100)
        first = tracker.reserve_model_call(60)
        with self.assertRaises(BudgetExceeded) as caught:
            tracker.reserve_model_call(50)
        self.assertEqual(caught.exception.resource, "tokens")
        self.assertEqual(tracker.snapshot().tokens_used, 60)
        first.settle(tokens=40)
        second = tracker.reserve_model_call(50)
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.tokens_used, 90)
        self.assertEqual(snapshot.model_calls_used, 2)
        second.settle(tokens=50)
        self.assertEqual(tracker.snapshot().tokens_used, 90)

    def test_call_cost_and_missing_pricing_limits(self):
        tracker = budget_tracker(
            max_model_calls=3,
            max_tokens=1000,
            max_cost_cny=Decimal("1.0"),
        )
        first = tracker.reserve_model_call(100, Decimal("0.6"))
        with self.assertRaises(BudgetExceeded) as caught:
            tracker.reserve_model_call(100, Decimal("0.5"))
        self.assertEqual(caught.exception.resource, "cost_cny")
        first.settle(tokens=60, cost_cny=Decimal("0.2"))
        second = tracker.reserve_model_call(100, Decimal("0.5"))
        self.assertEqual(tracker.snapshot().cost_used_cny, Decimal("0.7"))
        second.settle(tokens=60, cost_cny=Decimal("0.2"))
        self.assertEqual(tracker.snapshot().cost_used_cny, Decimal("0.4"))

        missing_price = budget_tracker(max_cost_cny=Decimal("1.0"))
        with self.assertRaisesRegex(ValueError, "未配置价格"):
            missing_price.reserve_model_call(100)
        self.assertEqual(missing_price.snapshot().model_calls_used, 0)

    def test_round_tool_limits_and_double_settlement(self):
        tracker = budget_tracker(max_rounds=2, max_tool_calls=1)
        tracker.consume_round()
        tracker.consume_round()
        with self.assertRaises(BudgetExceeded) as rounds:
            tracker.consume_round()
        self.assertEqual(rounds.exception.resource, "rounds")
        tracker.consume_tool_call()
        with self.assertRaises(BudgetExceeded) as tools:
            tracker.consume_tool_call()
        self.assertEqual(tools.exception.resource, "tool_calls")

        reservation = tracker.reserve_model_call(10)
        reservation.settle(tokens=8)
        with self.assertRaisesRegex(RuntimeError, "已经结算"):
            reservation.settle(tokens=8)
        self.assertEqual(tracker.snapshot().tokens_used, 8)

    def test_parallel_reservations_never_exceed_limit(self):
        tracker = budget_tracker(max_model_calls=8, max_tokens=50)

        def reserve_once(index: int):
            try:
                tracker.reserve_model_call(10)
                return "reserved"
            except BudgetExceeded as exc:
                return exc.resource

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(reserve_once, range(8)))
        self.assertEqual(outcomes.count("reserved"), 5)
        self.assertEqual(outcomes.count("tokens"), 3)
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.tokens_used, 50)
        self.assertEqual(snapshot.model_calls_used, 5)


class ModelClientTests(unittest.TestCase):
    def test_sync_retry_counts_attempts_and_settles_budget(self):
        completions = FakeCompletions(
            ServiceError("rate limited", 429),
            ServiceError("rate limited", 429),
            fake_response(),
        )
        delays: list[float] = []
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=1500,
            max_retries=2,
            retry_backoff_seconds=0.25,
            client=client,
            sleep=delays.append,
        )
        tracker = budget_tracker(max_model_calls=3, max_tokens=10_000)
        response = model.invoke(
            request(max_tokens=50, response_format=ResponseFormat.JSON_OBJECT),
            budget=tracker,
        )

        self.assertEqual(response.attempts, 3)
        self.assertEqual(response.content, "回答")
        self.assertEqual(response.model, "fake-model")
        self.assertEqual(delays, [0.25, 0.5])
        self.assertEqual(len(completions.calls), 3)
        self.assertNotIn("tools", completions.calls[0])
        self.assertEqual(completions.calls[0]["max_tokens"], 50)
        self.assertEqual(
            completions.calls[0]["response_format"], {"type": "json_object"}
        )
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.model_calls_used, 3)
        self.assertEqual(snapshot.tokens_used, 150)

    def test_nonretryable_error_is_redacted_and_not_retried(self):
        completions = FakeCompletions(
            ServiceError(f"failed {API_KEY} at {BASE_URL}", 400)
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_retries=2,
            client=client,
            sleep=lambda delay: None,
        )
        tracker = budget_tracker(max_model_calls=3)
        with self.assertRaises(ModelInvocationError) as caught:
            model.invoke(request(), budget=tracker)
        error = caught.exception
        self.assertEqual(error.attempts, 1)
        self.assertFalse(error.retryable)
        self.assertEqual(error.status_code, 400)
        self.assertNotIn(API_KEY, str(error))
        self.assertNotIn("internal.example", str(error))
        self.assertIn("[REDACTED]", str(error))
        self.assertIsNone(error.__cause__)
        self.assertEqual(len(completions.calls), 1)
        self.assertEqual(tracker.snapshot().model_calls_used, 1)
        self.assertEqual(tracker.snapshot().tokens_used, 0)

    def test_timeout_retains_reserved_estimate_and_retries(self):
        completions = FakeCompletions(TimeoutError("timed out"), fake_response())
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=50,
            max_retries=1,
            retry_backoff_seconds=0,
            client=client,
            sleep=lambda delay: None,
        )
        tracker = budget_tracker(max_model_calls=3, max_tokens=10_000)
        response = model.invoke(request(max_tokens=50), budget=tracker)
        self.assertEqual(response.attempts, 2)
        self.assertEqual(len(completions.calls), 2)
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.model_calls_used, 2)
        self.assertGreater(snapshot.tokens_used, 150)

    def test_truncated_response_is_returned_without_retry(self):
        completions = FakeCompletions(fake_response(finish_reason="length"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_retries=2,
            client=client,
            sleep=lambda delay: None,
        )
        response = model.invoke(request())
        self.assertEqual(response.finish_reason, "length")
        self.assertEqual(response.attempts, 1)
        self.assertEqual(len(completions.calls), 1)

    def test_budget_blocks_next_call_and_retry_before_dispatch(self):
        completions = FakeCompletions(fake_response(), fake_response())
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=50,
            client=client,
        )
        tracker = budget_tracker(max_model_calls=1, max_tokens=500)
        model.invoke(request(), budget=tracker)
        with self.assertRaises(BudgetExceeded) as caught:
            model.invoke(request(), budget=tracker)
        self.assertEqual(caught.exception.resource, "model_calls")
        self.assertEqual(len(completions.calls), 1)

        retry_case = FakeCompletions(TimeoutError("timed out"))
        retry_client = SimpleNamespace(
            chat=SimpleNamespace(completions=retry_case)
        )
        retry_model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=50,
            max_retries=2,
            retry_backoff_seconds=0,
            client=retry_client,
            sleep=lambda delay: None,
        )
        with self.assertRaises(BudgetExceeded):
            retry_model.invoke(request(), budget=budget_tracker(max_model_calls=1))
        self.assertEqual(len(retry_case.calls), 1)

    def test_async_retry_uses_injected_sleep_and_settles_usage(self):
        completions = AsyncFakeCompletions(TimeoutError("timed out"), fake_response())
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        delays: list[float] = []

        async def fake_sleep(delay: float):
            delays.append(delay)

        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=50,
            max_retries=1,
            retry_backoff_seconds=0.1,
            async_client=client,
            async_sleep=fake_sleep,
        )
        tracker = budget_tracker(max_model_calls=3)
        response = asyncio.run(model.ainvoke(request(), budget=tracker))
        self.assertEqual(response.attempts, 2)
        self.assertEqual(delays, [0.1])
        self.assertEqual(tracker.snapshot().model_calls_used, 2)

    def test_cost_is_settled_from_actual_usage(self):
        completions = FakeCompletions(fake_response(usage=(100, 50, 150)))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        pricing = TokenPricing(
            input_per_million=Decimal("1"),
            output_per_million=Decimal("2"),
        )
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            max_tokens=50,
            pricing=pricing,
            client=client,
        )
        tracker = budget_tracker(max_model_calls=2, max_cost_cny=Decimal("1.0"))
        model.invoke(request(), budget=tracker)
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.tokens_used, 150)
        self.assertEqual(snapshot.cost_used_cny, Decimal("0.0002"))

    def test_missing_pricing_blocks_cost_limited_call(self):
        completions = FakeCompletions(fake_response())
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        model = OpenAICompatibleModel(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
            client=client,
        )
        tracker = budget_tracker(max_cost_cny=Decimal("1.0"))
        with self.assertRaisesRegex(ValueError, "未配置价格"):
            model.invoke(request(), budget=tracker)
        self.assertEqual(completions.calls, [])
        self.assertEqual(tracker.snapshot().model_calls_used, 0)


class FactoryAndRouterTests(unittest.TestCase):
    def test_profile_repr_is_redacted_and_profile_has_no_secrets(self):
        profile = ProviderProfile(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
        )
        model = build_model(profile)
        self.assertNotIn(API_KEY, repr(profile))
        self.assertNotIn("internal.example", repr(profile))
        public = model.profile()
        self.assertNotIn(API_KEY, str(public))
        self.assertNotIn("internal.example", str(public))
        self.assertEqual(public["model"], "fake-model")

    def test_constructing_models_does_not_create_http_clients(self):
        profile = ProviderProfile(
            base_url=BASE_URL,
            api_key=API_KEY,
            model="fake-model",
        )
        with patch("openai.OpenAI", side_effect=AssertionError("不应创建客户端")), patch(
            "openai.AsyncOpenAI", side_effect=AssertionError("不应创建客户端")
        ):
            model = build_model(profile)
            router = build_router({"ref-model": profile})
            self.assertEqual(model.profile()["model"], "fake-model")
            self.assertEqual(router.references(), frozenset({"ref-model"}))

    def test_router_resolves_roles_from_task(self):
        models = {
            "ref-assessment": StubModel("assessment"),
            "ref-diagnosis": StubModel("diagnosis"),
            "ref-optimization": StubModel("optimization"),
            "ref-verification": StubModel("verification"),
        }
        router = ModelRouter(models)
        task = make_task()
        self.assertIs(router.for_task(task, "assessment"), models["ref-assessment"])
        self.assertIs(router.for_task(task, "diagnosis"), models["ref-diagnosis"])
        self.assertIs(
            router.for_task(task, "optimization"), models["ref-optimization"]
        )
        self.assertIs(
            router.for_task(task, "verification"), models["ref-verification"]
        )
        with self.assertRaises(ModelConfigError):
            router.for_task(task, "master")
        with self.assertRaises(ModelConfigError):
            router.for_ref("unknown-ref")
        with self.assertRaises(ValueError):
            router.for_task(task, "unknown-role")


if __name__ == "__main__":
    unittest.main()

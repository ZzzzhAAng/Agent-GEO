"""用固定模型核对问集出题的每次尝试及费用清单。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agentgeo.entity_factory import question_generator_llm as legacy
from agentgeo.llm import ChatResponse
from agentgeo.llm.deepseek import build_deepseek_model, pricing_for
from agentgeo.llm.factory import read_api_key
from agentgeo.question_bank import model_generator as generation
from agentgeo.question_bank.artifacts import write_generation_artifacts
from tests.fixtures.entities import profile
from tests.fixtures.samples import questions


class GenerationAccountingTests(unittest.TestCase):
    def generate(self, *usages, model=generation.DEFAULT_MODEL, actual_model=None):
        responses = iter(
            ChatResponse(model=actual_model or model, usage=usage, content=(
                json.dumps(questions(), ensure_ascii=False) if i == len(usages) else "{}"
            ))
            for i, usage in enumerate(usages, 1)
        )

        class FakeModel:
            def invoke(self, request):
                return next(responses)

        result = generation.generate_question_set_with_llm(profile(), FakeModel())
        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "manifest.json"
            legacy.write_generation_artifacts(
                result, candidate_path=root / "questions.json", raw_path=root / "raw.json",
                manifest_path=manifest, model_name=model,
            )
            self.assertEqual(json.loads((root / "raw.json").read_text())["attempts"], list(result.attempts))
            return json.loads(manifest.read_text())

    def test_unknown_usage_is_not_zero(self):
        for usage in (None, {"total_tokens": 200}, {"prompt_tokens": 80}):
            with self.subTest(usage=usage):
                data = self.generate(usage)
                self.assertIsNone(data["estimated_cost_cny"])
                self.assertIsNone(data["total_output_tokens"])
                self.assertEqual(data["total_tokens"], (usage or {}).get("total_tokens"))
                self.assertEqual(data["cost_status"], "usage_incomplete")

    def test_retry_includes_invalid_attempt_and_preserves_missing_usage(self):
        usage = {"prompt_tokens": 100, "completion_tokens": 100}
        data = self.generate(usage, usage)
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(data["estimated_cost_cny"], "0.0072")
        self.assertEqual(data["total_tokens"], 400)
        self.assertEqual(data["cost_status"], "estimated")
        data = self.generate(None, usage)
        self.assertIsNone(data["total_input_tokens"])
        self.assertIsNone(data["estimated_cost_cny"])

    def test_confirmed_zero_and_unpriced_model(self):
        zero = self.generate({"prompt_tokens": 0, "completion_tokens": 0})
        self.assertEqual(zero["estimated_cost_cny"], "0")
        unknown = self.generate({"prompt_tokens": 80, "completion_tokens": 0}, model="other")
        self.assertEqual(unknown["total_input_tokens"], 80)
        self.assertIsNone(unknown["estimated_cost_cny"])
        self.assertEqual(unknown["cost_status"], "unpriced")

    def test_actual_model_change_does_not_use_requested_price(self):
        data = self.generate({"prompt_tokens": 100, "completion_tokens": 100}, actual_model="deepseek-flash")
        self.assertEqual(data["cost_status"], "model_mismatch")
        self.assertIsNone(data["estimated_cost_cny"])

    def test_legacy_helpers_use_the_same_profiles_and_writer(self):
        self.assertIs(legacy.write_generation_artifacts, write_generation_artifacts)
        self.assertIs(legacy.build_deepseek_model, build_deepseek_model)
        self.assertIs(legacy.read_api_key, read_api_key)
        self.assertIs(generation.write_generation_artifacts, write_generation_artifacts)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.key"
            path.write_text("\nsample-key\n")
            with self.assertRaises(ValueError):
                read_api_key(path)
            model = build_deepseek_model(read_api_key(path, 2))
        self.assertEqual(model._pricing, pricing_for(model.model))
        self.assertNotIn("sample-key", str(model.profile()))

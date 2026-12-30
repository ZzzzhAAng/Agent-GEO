"""配对消融调用真实工具和核验器，离线响应不经过网络。"""
import json
from pathlib import Path
from unittest.mock import patch
import unittest

from agentgeo.orchestration.tool_study import ToolStudy, _ReplayModel, run_study


EXAMPLE = Path(__file__).resolve().parents[2] / "docs/examples/tool-study.json"


class ToolStudyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.input = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.study = ToolStudy.model_validate(self.input)

    async def test_original_control_and_independent_arms_report_paired_counts_and_gate_failures(self):
        result = await run_study(self.study)
        arms = result["arms"]
        self.assertEqual(set(arms), {"original", "approved_fact_insertion", *self.study.tools})
        self.assertEqual(result["input_sha256"], self.study.fingerprint())
        self.assertEqual(arms["original"]["tool_calls"], 0)
        self.assertEqual(arms["approved_fact_insertion"]["verification"], "reject")
        correction = arms["fact_correction"]
        self.assertTrue(correction["eligible"] and correction["repeat_identical"])
        self.assertEqual(correction["tool_calls"], 2)
        self.assertEqual(correction["clusters"]["duration"]["error_elimination"]["rate"], 1)
        self.assertEqual(correction["clusters"]["duration"]["scope_accuracy"]["rate"], 1)
        self.assertEqual(correction["clusters"]["deployment"]["fact_retention"]["rate"], 1)
        self.assertIsNone(correction["clusters"]["deployment"]["error_elimination"]["rate"])
        self.assertEqual(correction["delta_pp"]["original"], 50)
        bluf = arms["bluf_optimization"]
        self.assertEqual(bluf["macro_holdout_accuracy"], 1)
        self.assertIn("cross_source_conflict", bluf["issues"])
        self.assertFalse(bluf["eligible"])
        self.assertEqual((bluf["tokens"], bluf["cost_cny"]), (200, "0.0002"))

    async def test_holdout_text_never_enters_the_editor_and_report_is_reproducible(self):
        prompts = []
        invoke = _ReplayModel.invoke

        def record(model, request, **kwargs):
            prompts.extend(m.content for m in request.messages)
            return invoke(model, request, **kwargs)

        with patch.object(_ReplayModel, "invoke", record):
            first = await run_study(self.study)
        self.assertEqual(len(prompts), 4)
        for question in self.study.plan.queries.hidden_validation_queries():
            self.assertFalse(any(question.text in prompt for prompt in prompts))
            self.assertNotIn(question.text, json.dumps(first, ensure_ascii=False))
        self.assertEqual(first, await run_study(self.study))

    async def test_non_target_rewrite_and_non_idempotent_replay_are_measured_separately(self):
        replies = self.input["replays"]["entity_injection"]["replies"]
        replies[0]["content"] = replies[0]["content"].replace("联系我们", "咨询销售")
        altered = ToolStudy.model_validate(self.input)
        self.assertNotEqual(altered.fingerprint(), self.study.fingerprint())
        row = (await run_study(altered))["arms"]["entity_injection"]
        self.assertTrue(row["non_target_changed"])
        self.assertFalse(row["repeat_identical"])
        self.assertFalse(row["eligible"])

    async def test_model_editor_cannot_add_links_on_another_tools_authority(self):
        for reply in self.input["replays"]["entity_injection"]["replies"]:
            reply["content"] += '<a href="https://docs.example.org/manual">手册</a>'
        row = (await run_study(ToolStudy.model_validate(self.input)))["arms"]["entity_injection"]
        self.assertIn("unapproved_link", row["issues"])
        self.assertFalse(row["eligible"])

    async def test_extra_questions_in_one_cluster_do_not_overweight_it(self):
        questions = self.input["plan"]["queries"]["queries"]
        questions.append({**questions[-1], "text": "甲产品怎样支持私有化部署？", "query_id": "h2"})
        report = await run_study(ToolStudy.model_validate(self.input))
        original = report["arms"]["original"]
        self.assertEqual(original["clusters"]["deployment"]["holdout_accuracy"]["denominator"], 2)
        self.assertEqual(original["macro_holdout_accuracy"], .5)
        self.assertEqual(report["arms"]["fact_correction"]["clusters"]["duration"]["delta_pp"]["original"], 100)

    def test_mismatched_sources_grants_budgets_and_hidden_labels_fail_before_execution(self):
        for mutation in (
            lambda x: x["source_order"].reverse(),
            lambda x: x["scope"]["task"].update(allowed_edit_tools=["fact_correction"]),
            lambda x: x["plan"]["budget"].update(max_tokens=110),
            lambda x: x.update(development_query_id="h0"),
            lambda x: x["plan"]["queries"]["queries"][-1].update(relevant_fact_ids=[]),
            lambda x: x["replays"].pop("bluf_optimization"),
            lambda x: x["tools"].append("fact_correction"),
        ):
            payload = self.study.model_dump(mode="json")
            mutation(payload)
            with self.assertRaises(ValueError):
                ToolStudy.model_validate(payload)

"""离线结构实验同时覆盖编辑约束、留出评分和企业入口隔离。"""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from agentgeo.core import sha256_text
from agentgeo.core.protocols import ENTITY_EDIT_TOOLS
from agentgeo.llm.replay import ReplayModel
from agentgeo.page.structure_study import StructureStudy, run_structure_study


EXAMPLE = Path(__file__).resolve().parents[2] / "docs/examples/structure-study.json"


class StructureStudyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.study = StructureStudy.model_validate_json(EXAMPLE.read_text(encoding="utf-8"))

    async def test_structural_pass_does_not_hide_detached_conditions_or_grant_enterprise_access(self):
        result = await run_structure_study(self.study)
        self.assertEqual(set(result["arms"]), {"original", "structure_optimization"})
        self.assertNotIn("structure_optimization", ENTITY_EDIT_TOOLS)
        self.assertEqual(result["assessment"], "regression")
        before, after = result["arms"]["original"], result["arms"]["structure_optimization"]
        self.assertEqual((before["model_calls"], before["macro_extraction_rate"]), (0, 1))
        self.assertEqual(after["verification"], "pass")
        self.assertTrue(after["repeat_identical"])
        self.assertEqual((after["tool_calls"], after["tokens"], after["cost_cny"]), (2, 320, "0.0002"))
        self.assertEqual(after["split_excerpt_query_ids"], ["h1", "h2"])
        self.assertEqual(after["regressed_query_ids"], ["h1", "h2"])
        self.assertEqual(after["clusters"]["deployment"]["extracted"], 0)
        self.assertEqual(after["clusters"]["export"]["extracted"], 1)
        self.assertAlmostEqual(after["delta_pp"], -100 / 3, places=5)

    async def test_editor_sees_only_development_and_repeats_on_its_own_candidate(self):
        prompts = []
        invoke = ReplayModel.invoke

        def record(model, request, **kwargs):
            prompts.append(request.messages[0].content)
            return invoke(model, request, **kwargs)

        with patch.object(ReplayModel, "invoke", record):
            report = await run_structure_study(self.study)
        self.assertEqual(report, await run_structure_study(self.study))
        self.assertEqual(report["input_sha256"], self.study.fingerprint())
        self.assertEqual(len(prompts), 2)
        self.assertIn(self.study.original.html, prompts[0])
        self.assertIn(self.study.replay.replies[0].content, prompts[1])
        self.assertIn(self.study.development.text, prompts[0])
        for probe in self.study.holdout:
            self.assertNotIn(probe.text, "".join(prompts) + json.dumps(report, ensure_ascii=False))

    async def test_preserving_qualifiers_in_lists_does_not_imply_gain(self):
        payload = self.study.model_dump(mode="json")
        for reply in payload["replay"]["replies"]:
            reply["content"] = (self.study.original.html
                                .replace("<p>标准版", "<ul><li>标准版")
                                .replace("。企业版：", "。</li><li>企业版：")
                                .replace("化部署。</p>", "化部署。</li></ul>"))
        report = await run_structure_study(StructureStudy.model_validate(payload))
        self.assertEqual(report["assessment"], "no_gain")
        self.assertNotEqual(report["input_sha256"], self.study.fingerprint())
        self.assertEqual(report["arms"]["structure_optimization"]["delta_pp"], 0)

    async def test_edits_outside_region_or_different_on_repeat_do_not_pass(self):
        for index, before, after, code in (
            (0, "<p>数据导出支持CSV格式。</p>", "<h2>数据导出支持CSV格式。</h2>", "non_target_changed"),
            (1, "试用期限</h2>", "<strong>试用期限</strong></h2>", "repeat_changed"),
        ):
            payload = self.study.model_dump(mode="json")
            reply = payload["replay"]["replies"][index]
            reply["content"] = reply["content"].replace(before, after)
            report = await run_structure_study(StructureStudy.model_validate(payload))
            row = report["arms"]["structure_optimization"]
            self.assertEqual(report["assessment"], "invalid_candidate")
            self.assertEqual((row["issue"], row["model_calls"]), (code, index + 1))

    async def test_tool_rejects_altered_link_before_scoring_and_still_records_cost(self):
        payload = self.study.model_dump(mode="json")
        reply = payload["replay"]["replies"][0]
        reply["content"] = reply["content"].replace("/docs", "/elsewhere")
        with self.assertLogs("agentgeo.tools.executor", level="ERROR"):
            report = await run_structure_study(StructureStudy.model_validate(payload))
        row = report["arms"]["structure_optimization"]
        self.assertEqual(report["assessment"], "invalid_candidate")
        self.assertEqual((row["issue"], row["cost_cny"]), ("invalid_structure", "0.0001"))
        self.assertNotIn("delta_pp", row)

    async def test_rejected_repeat_keeps_first_scores_but_invalidates_the_run(self):
        payload = self.study.model_dump(mode="json")
        second = payload["replay"]["replies"][1]
        second["content"] = second["content"].replace("30天", "90天")
        with self.assertLogs("agentgeo.tools.executor", level="ERROR"):
            report = await run_structure_study(StructureStudy.model_validate(payload))
        row = report["arms"]["structure_optimization"]
        self.assertEqual(report["assessment"], "invalid_candidate")
        self.assertEqual((row["issue"], row["model_calls"]), ("repeat_invalid_structure", 2))
        self.assertIs(row["repeat_identical"], False)
        self.assertEqual(row["content_sha256"], sha256_text(self.study.replay.replies[0].content))
        self.assertEqual(row["regressed_query_ids"], ["h1", "h2"])

    def test_hidden_parent_excludes_target_even_when_other_regions_are_visible(self):
        for attribute in ("hidden", 'aria-hidden="true"'):
            payload = self.study.model_dump(mode="json")
            html = f'<div {attribute}><p id="other">套餐说明</p></div>' + self.study.original.html
            payload["original"].update(html=html, content_sha256=sha256_text(html))
            payload["target_element_id"] = "other"
            with self.subTest(attribute=attribute), self.assertRaisesRegex(ValueError, "目标区域"):
                StructureStudy.model_validate(payload)

    def test_budget_holdout_and_frozen_source_checks_precede_editing(self):
        for change in (
            lambda x: x.update(target_element_id="missing"),
            lambda x: x["original"].update(html="其他版本"),
            lambda x: x["holdout"][0].update(expected_excerpt="所有版本都支持"),
            lambda x: x["holdout"][0].update(cluster_id=x["development"]["cluster_id"]),
            lambda x: x["holdout"][0].update(query_id=x["development"]["query_id"]),
            lambda x: x["holdout"][0].update(text=x["development"]["text"]),
            lambda x: x["budget"].update(max_model_calls=1),
            lambda x: x["budget"].update(max_tokens=319),
            lambda x: x["budget"].update(max_cost_cny="0.0001"),
        ):
            payload = self.study.model_dump(mode="json")
            change(payload)
            with self.assertRaises(ValueError):
                StructureStudy.model_validate(payload)

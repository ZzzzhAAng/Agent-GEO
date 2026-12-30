"""从干预到审批、发布与沙箱复测决策。"""
from __future__ import annotations

import json
import unittest

from agentgeo import agents, optimization, projects
from agentgeo.orchestration import EntityRunScope

from tests.fixtures.assets import SECRET, internal_asset, replace_text, with_assets
from tests.fixtures.entities import change
from tests.fixtures.models import Answerer, Extractor, Model
from tests.fixtures.projects import EndToEndFixture, scope_for
from tests.fixtures.samples import baseline, claim


class EntityOptimization(EndToEndFixture, unittest.IsolatedAsyncioTestCase):
    async def test_four_intents_to_one_public_edit_with_internal_material_present(self):
        i = self.intake()
        private = internal_asset(i.assets[0], permissions=dict(read=True, model_ids=["writer", "checker"]))
        page = change(i.assets[0], permissions=dict(read=True, model_ids=["writer", "checker"]))
        i = change(i, assets=[private, page], edit_tool="entity_injection", authorized_asset_ids=["product"],
                   allowed_actions=["edit_existing_asset", "observe"], sampling=change(i.sampling, extractor_model="fixed"))
        denial, other = claim(), claim("新竞品", negative=False)
        writer, checker = Model("writer"), Model("checker", '{"status":"pass","reasons":["正确"]}')
        self.reopen({agents.AgentType.DIAGNOSIS: Extractor(denial, other),
                     agents.AgentType.OPTIMIZATION: writer, agents.AgentType.VERIFICATION: checker})
        key, dev = self.begin(i, denial["quote"]+"。"+other["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
        self.assertEqual({s.intent.value for s in dev}, {"discovery", "selection", "comparison", "fact"})
        diagnoses = self.master.artifact(doc, "diagnoses")
        self.assertEqual(len(diagnoses), len(dev))
        for result in diagnoses:
            self.assertEqual([g["fact_ids"] for g in result["gaps"] if g["category"] == "fact_error"], [["f"]])
        execution = self.master.artifact(doc, "execution")
        self.assertEqual([p["asset_id"] for p in execution["patch_records"]], ["product"])
        self.assertEqual((len(writer.prompts), len(checker.prompts)), (1, 1))
        for raw in [*writer.prompts, *checker.prompts, doc.artifacts["review_patch"]]:
            self.assertIn("甲产品", raw)
            self.assertNotIn(SECRET, raw)
            self.assertNotIn(private.source_url, raw)
        self.reopen()
        self.master.review(key, actor="审核", approve=True, review_id=json.loads(doc.artifacts["review"])["review_id"])
        with self.assertRaises(projects.ReleaseError):
            self.master.publish(key, actor="发布")
        self.assertNotIn("release_id", self.service.load(key).artifacts)

    async def test_mixed_snapshot_through_five_agents_and_retest(self):
        page = self.task.snapshot.asset("product")
        private = internal_asset(page)
        old = replace_text(page, "<p>旧版本不应外发</p>").active_version
        page = change(page, versions=[old, page.active_version],
                      permissions=dict(read=True, model_ids=["checker", "fake", "judge"], publish=True))
        task = with_assets(self.task, page, private)
        record = task.snapshot.facts[0]
        internal = change(record, fact=change(record.fact, fact_id="internal-fact",
                                              value="保密事实Blue", visibility="internal"))
        task = change(task, snapshot=change(task.snapshot, facts=[record, internal]))
        checker = Model("checker", '{"status":"pass","reasons":["符合公开依据"]}')
        self.reopen({agents.AgentType.VERIFICATION: checker})
        key = self.start(scope_for(task))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
        outgoing = [*checker.prompts, doc.artifacts["review_patch"]]
        self.assertIn(SECRET, EntityRunScope.load(doc).task.snapshot.asset(private.asset_id).active_version.content)
        self.reopen()
        self.master.review(key, actor="审核", approve=True, review_id=json.loads(doc.artifacts["review"])["review_id"])
        self.master.publish(key, actor="发布")
        self.reopen()
        judged_arms = []

        class ProbeAnswerer(Answerer):
            async def answer(self, **kwargs):
                outgoing.append(kwargs["retrieval"].model_dump_json())
                return await super().answer(**kwargs)

        class ProbeJudge:
            model_id = "judge"

            async def judge(self, **kwargs):
                judged_arms.append(kwargs["arm"])
                outgoing.extend(kwargs[k].model_dump_json() for k in ("task", "snapshot", "retrieval"))
                return await optimization.RuleBasedRetestJudge(
                    target_aliases=["甲产品"], target_entity_id="a",
                ).judge(**kwargs)

        answerer = ProbeAnswerer()
        doc = await self.master.retest(key, answerer=answerer, judge=ProbeJudge())
        self.assertEqual(doc.task.state, "reported", doc.events[-1])
        self.assertEqual(set(answerer.questions), {"h0", "h1"})
        self.assertEqual(set(judged_arms), {"baseline", "candidate"})
        self.assertEqual(len(judged_arms), len(answerer.questions))
        self.assertEqual([e.details["agent"] for e in doc.events if "agent" in e.details],
                         ["diagnosis", "strategy_planning", "optimization", "verification", "decision"])
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "adopt")
        outgoing.append(doc.artifacts["decision_input"])
        for marker in (SECRET, private.source_url, "保密事实Blue", "旧版本不应外发"):
            self.assertNotIn(marker, "".join(outgoing))

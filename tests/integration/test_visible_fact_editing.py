"""事实补齐和纠错只改动可见正文，核对最终补丁与审核状态。"""
import unittest

from agentgeo import optimization
from tests.fixtures.assets import replace_text, with_assets
from tests.fixtures.projects import ProductFixture, scope_for
from tests.fixtures.samples import baseline


class VisibleFactEditing(ProductFixture, unittest.IsolatedAsyncioTestCase):
    async def test_fact_append_uses_the_visible_article_closing_tag(self):
        tail = "<div hidden><article>内部记录</article></div><!--</article>-->"
        html = "<article>\n<p>甲产品介绍。</p>\n</article>" + tail
        task = with_assets(self.task, replace_text(self.task.snapshot.asset("product"), html))
        doc = await self.master.prepare(self.start(scope_for(task)), answers=baseline())
        self.assertEqual(doc.task.state, "reviewing")
        result = optimization.EntityExecutionResult.model_validate(self.master.artifact(doc, "execution"))
        content = result.candidate_snapshot.asset("product").active_version.content
        self.assertIn("支持私有化部署", content)
        self.assertTrue(content.endswith("</article>" + tail))

    async def test_default_editor_does_not_submit_hidden_only_changes(self):
        html = ("<div hidden><p>甲产品不支持私有化部署。</p></div>"
                "<p>甲产品支持私有化部署。</p>")
        task = with_assets(self.task, replace_text(self.task.snapshot.asset("product"), html))
        doc = await self.master.prepare(self.start(scope_for(task)), answers=baseline())
        self.assertEqual(doc.task.state, "observing")
        self.assertFalse(self.master.artifact(doc, "execution")["patch_records"])
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_default_editor_changes_only_the_visible_denial(self):
        denial = "<p>甲产品不支持私有化部署。</p>"
        hidden = f'<!--{denial}--><section aria-hidden="true">{denial}</section>'
        task = with_assets(self.task, replace_text(self.task.snapshot.asset("product"), hidden + denial))
        doc = await self.master.prepare(self.start(scope_for(task)), answers=baseline())
        self.assertEqual(doc.task.state, "reviewing")
        result = optimization.EntityExecutionResult.model_validate(self.master.artifact(doc, "execution"))
        content = result.candidate_snapshot.asset("product").active_version.content
        self.assertEqual(content, hidden + denial.replace("不支持", "支持"))

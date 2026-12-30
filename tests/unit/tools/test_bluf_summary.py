"""实际经过注册表、线程执行器和输出解析，模型只返回固定摘要。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from bs4 import BeautifulSoup

from agentgeo.tools.executor import ToolExecutor
from agentgeo.tools.llm import use_llm_override


class BlufTests(unittest.IsolatedAsyncioTestCase):
    async def edit(self, html, answer):
        model = Mock()
        model.invoke.return_value = SimpleNamespace(content=answer)
        with use_llm_override(model):
            result = await ToolExecutor().execute_tool_async(
                "bluf_optimization", {"key_takeaway": "企业版支持私有化部署"}, html,
            )
        self.assertIn(html, model.invoke.call_args.args[0])
        return result

    async def test_document_summary_is_inside_article_and_idempotent(self):
        page = ('<!DOCTYPE html><html><head><title>产品</title></head><body><article>'
                '<h1>甲产品</h1><p><a href="/guide">手册</a></p></article></body></html>')
        reply = "<p><strong>企业版</strong>支持私有化部署</p>\n---MODIFICATION_SUMMARY---\n- 首条\n- 次条"
        updated, changes = await self.edit(page, reply)
        self.assertEqual(changes, ["首条", "次条"])
        self.assertTrue(updated.startswith("<!DOCTYPE html>"))
        doc = BeautifulSoup(updated, "html.parser")
        self.assertEqual(doc.select_one("body article h1 + .geo-summary-box").get_text(), "企业版支持私有化部署")
        self.assertEqual(doc.a["href"], "/guide")
        repeated, _ = await self.edit(updated, reply)
        self.assertEqual(repeated, updated)

    async def test_legacy_duplicates_are_replaced_without_losing_other_content(self):
        page = '<div class="geo-summary-box">原摘要</div>' * 2 + "<p>原稿</p>"
        updated, notes = await self.edit(page, "<strong>新摘要</strong>")
        self.assertEqual(notes, [])
        self.assertEqual(updated, '<div class="geo-summary-box"><strong>新摘要</strong></div><p>原稿</p>')

    async def test_empty_or_document_output_cannot_create_a_candidate(self):
        for answer in ("---MODIFICATION_SUMMARY---\n- 只有说明", "<p></p>", "<html><body>整页</body></html>"):
            with self.subTest(answer=answer), self.assertLogs("agentgeo.tools.executor", level="ERROR"), \
                    self.assertRaises(RuntimeError):
                await self.edit("<p>原稿</p>", answer)

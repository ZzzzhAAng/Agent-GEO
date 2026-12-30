"""语义优化只改变允许的标签。"""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from agentgeo.tools.llm import use_llm_override
from agentgeo.tools.StructureOptimization import optimize_structure


class StructureTests(unittest.TestCase):
    def test_structure_keeps_text_links_and_question_conditions(self):
        source = '<h1>产品说明</h1><p>支持吗？</p><p>仅企业版支持。</p><a href="/doc">手册</a>'
        good = source.replace("<p>支持吗？</p>", "<h2>支持吗？</h2>").replace("仅企业版", "<strong>仅企业版</strong>")
        model = Mock()
        with use_llm_override(model):
            model.invoke.return_value = SimpleNamespace(content=good)
            self.assertEqual(optimize_structure(source), good)
            for bad in (good.replace("仅企业版", "所有版本"), good.replace("h2", "h4"),
                        good.replace("/doc", "/other"), good.replace("支持吗？", "支持！")):
                model.invoke.return_value = SimpleNamespace(content=bad)
                with self.assertRaises(ValueError):
                    optimize_structure(source)

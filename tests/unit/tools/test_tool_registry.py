"""默认工具和显式选择的页面预处理相互隔离。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from agentgeo.core import ALLOWED_TOOLS
from agentgeo.tools.contracts import ContentToolInput
from agentgeo.tools.executor import BatchToolExecutor, ToolExecutor
from agentgeo.tools.llm import use_llm_override
from agentgeo.tools.registry import ToolRegistry, preprocessing_registry, registry


class ToolRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_executor_refuses_preprocessing_even_after_import(self):
        from agentgeo.tools import isolate_noise

        self.assertEqual(set(registry.tools), ALLOWED_TOOLS)
        self.assertEqual(set(preprocessing_registry.tools), {"noise_isolation"})
        with self.assertRaises(ValueError):
            await ToolExecutor().execute_tool_async("noise_isolation", {}, "正文")
        self.assertEqual(set(BatchToolExecutor().tools_map), ALLOWED_TOOLS)
        with self.assertRaises(TypeError):
            registry.tools["noise_isolation"] = isolate_noise

    async def test_all_builtin_schemas_match_actual_context_injection(self):
        args = {
            "entity_injection": {"missing_entities": "企业版"},
            "bluf_optimization": {"key_takeaway": "企业版"},
        }
        response = SimpleNamespace(content="<p>结果</p>\n---MODIFICATION_SUMMARY---\n- 说明")
        model = Mock()
        model.invoke.return_value = response
        with use_llm_override(model):
            for group in (registry, preprocessing_registry):
                executor = ToolExecutor(registry=group)
                for tool in executor.get_all_tools():
                    with self.subTest(tool=tool.name):
                        self.assertTrue(issubclass(tool.args_schema, ContentToolInput))
                        content, changes = await executor.execute_tool_async(
                            tool.name, args.get(tool.name, {}),
                            "<p>结果</p>" if tool.name == "structure_optimization" else "<p>原稿</p>",
                            core_idea="示例",
                        )
                        self.assertIn("结果", content)
                        self.assertEqual(changes, ["说明"])
        self.assertEqual(model.invoke.call_count, 4)

    async def test_extra_inputs_and_overridden_context_cannot_reach_a_model(self):
        model = Mock()
        with use_llm_override(model):
            for key in ContentToolInput.model_fields:
                with self.assertRaises(ValueError):
                    await ToolExecutor().execute_tool_async("structure_optimization", {key: "替换"}, "原稿")
            with self.assertLogs("agentgeo.tools.executor", level="ERROR"), self.assertRaises(RuntimeError):
                await ToolExecutor().execute_tool_async("structure_optimization", {"unexpected": "意外参数"}, "原稿")
        model.invoke.assert_not_called()

    def test_invalid_signature_is_rejected_at_registration(self):
        with self.assertRaises(TypeError):
            ToolRegistry().register(lambda target_content: target_content, ContentToolInput, "incomplete")

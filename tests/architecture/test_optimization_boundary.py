"""优化服务在没有业务 Agent 实现的进程内也能独立使用。"""
import subprocess
import sys
import unittest

from agentgeo import agents, core, optimization
from agentgeo.agents.adapters.patch_generator import ModelPatchGenerator
from agentgeo.agents.strategy_planning_agent import StrategyPlanningAgent
from agentgeo.optimization import candidate_access
from agentgeo.optimization.entity_executor import ModelPatchGenerator as LegacyGenerator
from agentgeo.optimization.verification import permission_checks
from agentgeo.optimization.verification.contracts import VerificationDecision
from agentgeo.optimization.verification.fact_checks import check_edit
from tests.fixtures.assets import make_version


class OptimizationBoundary(unittest.TestCase):
    def test_services_do_not_import_agents(self):
        subprocess.run([sys.executable, "-c", """
import sys
from agentgeo.optimization import EntityActionExecutor, EntityGroupVerifier
EntityActionExecutor()
EntityGroupVerifier()
assert 'agentgeo.agents' not in sys.modules
"""], check=True)

    def test_model_adapter_only_loaded_through_compatibility_name(self):
        self.assertIs(optimization.ModelPatchGenerator, ModelPatchGenerator)
        self.assertIs(LegacyGenerator, ModelPatchGenerator)
        self.assertIs(agents.StrategyPlanningAgent, StrategyPlanningAgent)
        self.assertIs(agents.VerificationDecision, VerificationDecision)

    def test_shared_rules_and_decision_keep_old_imports(self):
        from agentgeo.agents.contracts import VerificationDecision as AgentDecision
        from agentgeo.optimization.verification import VerificationDecision as GroupDecision

        self.assertIs(AgentDecision, core.VerificationDecision)
        self.assertIs(GroupDecision, core.VerificationDecision)
        self.assertIs(VerificationDecision, core.VerificationDecision)
        self.assertIs(permission_checks.model_inputs, candidate_access.model_inputs)
        self.assertIs(permission_checks.require_candidate_access, candidate_access.require_candidate_access)

    def test_sensitive_claims_can_be_checked_without_a_model(self):
        before = make_version()
        args = dict(original=before, fact_ids=(), approved_facts=())
        self.assertIsNone(check_edit(**args, candidate_html=before.html + "<p>说明</p>"))
        for term in ("免费试用", "全部版本"):
            result = check_edit(**args, candidate_html=before.html + f"<p>{term}</p>")
            self.assertEqual(result.status, "reject")
            self.assertIn(term, result.reasons[0])

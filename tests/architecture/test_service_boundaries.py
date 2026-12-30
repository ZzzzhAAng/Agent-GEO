"""正式判分和企业流程独立于迁移过渡入口与画像初筛。"""
import ast
import subprocess
import sys
import unittest
from pathlib import Path

from agentgeo import entity_factory, knowledge, question_bank
from agentgeo.entity_factory import evaluation_rules, question_generator_llm
from agentgeo.knowledge import access, contracts, permissions, profile
from agentgeo.measurement import claim_checks, fact_binding, metric_policy, paired, retrieval
from agentgeo.measurement.evidence import claim_checks as canonical_checks
from agentgeo.measurement.evidence import fact_binding as canonical_binding
from agentgeo.measurement.evidence.text import render_asset_text
from agentgeo.measurement.metrics import heuristics, policy
from agentgeo.measurement.metrics.paired import paired_comparison
from agentgeo.question_bank import validation


class ServiceBoundaries(unittest.TestCase):
    def test_enterprise_import_avoids_factory_heuristics_and_legacy_measurement(self):
        subprocess.run([sys.executable, "-c", """
import sys
from agentgeo.orchestration import EnterpriseMasterAgent
for name in (
    "entity_factory", "knowledge.contracts", "knowledge.access", "measurement.metric_policy",
    "measurement.metrics.heuristics", "measurement.visibility", "measurement.paired",
    "measurement.observation", "measurement.fact_binding", "measurement.claim_checks",
):
    assert "agentgeo." + name not in sys.modules, name
"""], check=True)

    def test_factory_only_forwards(self):
        for path in Path(entity_factory.__file__).parent.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            implementation = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            self.assertFalse(any(isinstance(n, implementation) for n in ast.walk(tree)), path)

    def test_compatibility_names_reference_canonical_contracts_and_rules(self):
        self.assertIs(entity_factory.EntityProfile, profile.EntityProfile)
        self.assertIs(entity_factory.QuestionSetCandidate, question_bank.QuestionSetCandidate)
        self.assertIs(question_generator_llm.validate_llm_queries, validation.validate_llm_queries)
        self.assertIs(evaluation_rules.evaluate_recommendation, heuristics.evaluate_recommendation)
        self.assertIs(contracts.EntityOptimizationTask, knowledge.EntityOptimizationTask)
        self.assertIs(contracts.AssetPermissions, permissions.AssetPermissions)
        self.assertIs(access.model_task_view, permissions.model_task_view)
        self.assertIs(fact_binding.bind_fact, canonical_binding.bind_fact)
        self.assertIs(claim_checks.check_target_claims, canonical_checks.check_target_claims)
        self.assertIs(retrieval.render_asset_text, render_asset_text)
        self.assertIs(metric_policy.METRICS, policy.METRICS)
        self.assertIs(paired.paired_comparison, paired_comparison)

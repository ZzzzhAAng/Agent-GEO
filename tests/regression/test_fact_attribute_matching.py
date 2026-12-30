"""通用属性比较按完整口径分组，计量单位、共享词和型号不能代替属性名。"""
import unittest

from agentgeo.knowledge import FactClaim, check_fact_conflicts
from agentgeo.measurement.metrics.heuristics import evaluate_factual_accuracy
from tests.fixtures.entities import change, profile


class FactAttributeMatching(unittest.TestCase):
    def findings(self, first, second):
        claims = [FactClaim(claim_id=str(i), attribute=key, value=value)
                  for i, (key, value) in enumerate((first, second))]
        return [f.kind for f in check_fact_conflicts(claims).findings]

    def test_related_attributes_keep_independent_values(self):
        for left, right in (("固定资产原值", "固定资产净值"), ("试用用户数", "付费用户数"),
                            ("应用场景数量", "测试场景数量"), ("用户数", "客户数")):
            with self.subTest(left=left, right=right):
                self.assertFalse(self.findings((left, "100"), (right, "60")))
        self.assertFalse(self.findings(("首次发布日期", "2021年"), ("最后更新日期", "2025年")))

    def test_formatting_differences_preserve_numeric_and_timeline_checks(self):
        self.assertEqual(self.findings(("Ａ 月销量", "100"), ("a月销量", "60")), ["numeric_conflict"])
        self.assertEqual(self.findings(("发布日期", "2021年"), ("发布 日期", "2025年")), ["timeline_conflict"])

    def test_numeric_accuracy_needs_the_complete_attribute_not_just_a_model_code(self):
        data = profile()
        item = change(data.facts[0], attribute="X7 容量", value="30升")
        data = change(data, facts=[item])
        for sentence, verdict in (("X7 重量为10公斤", "not_evaluated"), ("X8 容量为10升", "not_evaluated"),
                                  ("X7 容量为10升", "possible_conflict"), ("X7 容量为30升", "no_conflict")):
            with self.subTest(sentence=sentence):
                self.assertEqual(evaluate_factual_accuracy(sentence, data).verdict, verdict)

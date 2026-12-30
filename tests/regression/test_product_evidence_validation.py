"""产品接入时校验批准事实的证据、适用范围和数值口径。"""
import unittest
from datetime import timedelta

from tests.fixtures.assets import replace_text
from tests.fixtures.entities import EDITION, NOW, change, profile
from tests.fixtures.projects import ProductFixture


class ProductEvidenceValidation(ProductFixture, unittest.TestCase):
    def numeric_intake(self, first, second):
        data = profile()
        items = [
            change(data.facts[0], fact_id=key, attribute="服务期限", value=value)
            for key, (value, unit) in zip(("f", "g"), (first, second))
        ]
        intake = self.intake(change(data, facts=items))
        approvals = {}
        for item, (value, unit) in zip(items, (first, second)):
            text = value if not unit or value.endswith(unit) else value + unit
            approvals[item.fact_id] = change(intake.approvals["f"], unit=unit,
                                             evidence=dict(quote=text, locator="服务协议"))
        return change(intake, approvals=approvals)

    def test_conflicting_values_or_units_cannot_share_an_effective_scope(self):
        for first, second in (
            (("30", "天"), ("15", "天")),
            (("30天", None), ("15天", None)),
            (("30", "天"), ("15天", None)),
            (("30天", "天"), ("30 周", None)),
            (("0.01%", None), ("0.0101", "%")),
        ):
            with self.subTest(first=first, second=second), self.assertRaisesRegex(ValueError, "冲突"):
                self.numeric_intake(first, second).build()

    def test_equivalent_numbers_and_non_overlapping_terms_are_allowed(self):
        for first, second in (
            (("30", "天"), ("30.0", "天")),
            (("30天", None), ("30.00 天", None)),
            (("30", "天"), ("30天", "天")),
        ):
            with self.subTest(first=first, second=second):
                plan, scope = self.numeric_intake(first, second).build()
                scope.validate_plan(plan)
        intake = self.numeric_intake(("15天", None), ("30", "天"))
        previous = change(intake.approvals["f"], effective_to=NOW.date()-timedelta(days=1))
        current = change(intake.approvals["g"], effective_from=NOW.date())
        change(intake, approvals={"f": previous, "g": current}).snapshot()

    def test_proof_cannot_change_subject_or_drop_negation(self):
        i = self.intake()
        for text, quote in (("乙产品支持私有化部署", "乙产品支持私有化部署"),
                            ("甲产品不支持私有化部署", "甲产品不支持私有化部署"),
                            ("甲产品不支持私有化部署", "支持私有化部署"),
                            ("甲产品可能支持私有化部署", "甲产品可能支持私有化部署")):
            asset = replace_text(i.assets[0], text)
            evidence = dict(quote=quote, locator="第一行", asset_id=asset.asset_id, asset_version_id=asset.active_version_id)
            with self.subTest(text=text, quote=quote), self.assertRaisesRegex(ValueError, "证据"):
                change(i, assets=[asset], approvals={"f": change(i.approvals["f"], evidence=evidence)}).build()

    def test_proof_uses_visible_source_sentence(self):
        i = self.intake()
        quote = "甲产品支持私有化部署"
        def linked(html):
            asset = replace_text(i.assets[0], html)
            approval = change(i.approvals["f"], evidence=dict(
                quote=quote, locator="产品页", asset_id=asset.asset_id, asset_version_id=asset.active_version_id))
            return change(i, assets=[asset], approvals={"f": approval})
        linked("<p>乙产品介绍</p><p>"+quote+"</p>").build()
        for text in ("<script>"+quote+"</script>", "<p>"+quote+"？</p>"):
            with self.assertRaisesRegex(ValueError, "证据"):
                linked(text).build()

    def test_proof_scope_conflicts_and_units(self):
        i = change(self.intake(), versions=[EDITION])
        a = change(i.approvals["f"], applies_to_version="企业版", conditions=["年付"])
        for text in ("甲产品支持私有化部署", "甲产品标准版年付支持私有化部署", "甲产品企业版支持私有化部署"):
            with self.assertRaisesRegex(ValueError, "证据"):
                change(i, approvals={"f": change(a, evidence=dict(quote=text, locator="白皮书"))}).build()
        text = "甲产品企业版年付支持私有化部署"
        change(i, approvals={"f": change(a, evidence=dict(quote=text, locator="白皮书"))}).build()
        p = change(i.profile, facts=[change(i.profile.facts[0], attribute="服务期", value="30")])
        for text in ("甲产品服务期为30月", "甲产品服务期为130天", "甲产品服务期为30"):
            approval = change(i.approvals["f"], unit="天", evidence=dict(quote=text, locator="白皮书"))
            with self.assertRaisesRegex(ValueError, "证据"):
                change(i, profile=p, approvals={"f": approval}).snapshot()

    def test_approved_edition_does_not_authorize_additional_conditions(self):
        intake = change(self.intake(), versions=[EDITION])
        approval = change(intake.approvals["f"], applies_to_version="企业版")

        def snapshot(text):
            entry = change(approval, evidence=dict(quote=text, locator="产品手册"))
            return change(intake, approvals={"f": entry}).snapshot()

        snapshot("甲产品仅限企业版支持私有化部署")
        with self.assertRaisesRegex(ValueError, "证据"):
            snapshot("甲产品企业版支持私有化部署（仅限年付）")

    def test_inline_and_explicit_units_must_agree(self):
        with self.assertRaisesRegex(ValueError, "单位"):
            self.numeric_intake(("30天", "周"), ("30", "天")).snapshot()

    def test_overlapping_opposite_approvals_require_review(self):
        i = self.intake()
        p = change(i.profile, facts=[*i.profile.facts, change(i.profile.facts[0], fact_id="b", value="不支持私有化部署")])
        other = change(i.approvals["f"], evidence=dict(quote="甲产品不支持私有化部署", locator="文档"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            change(i, profile=p, approvals={**i.approvals, "b": other}).snapshot()
        old = change(other, effective_to=NOW.date()-timedelta(days=1))
        change(i, profile=p, approvals={"f": change(i.approvals["f"], effective_from=NOW.date()), "b": old}).snapshot()

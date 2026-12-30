"""纠错只修改已定位且基版一致的文本区间。"""
import unittest

from agentgeo.core import sha256_text
from agentgeo.tools.facts.correction import locate_correction
from tests.fixtures.entities import make_fact


class CorrectionTests(unittest.TestCase):
    def locate(self, content, **fields):
        return locate_correction(
            asset_id="guide", base_version_id="v1", content=content, subject="甲产品",
            expected_content_sha256=sha256_text(content), fact=make_fact(**fields),
        )

    def correct(self, html, **fields):
        return self.locate(html, **fields).apply(html, asset_id="guide", version_id="v1")

    def test_only_the_matched_text_changes(self):
        html = ("<article>\n<p class='info'>甲产品<strong>不支持</strong>私有化部署。</p>"
                "<p><a href='/guide'>手册</a></p><p>乙产品不支持私有化部署。</p></article>")
        updated = self.correct(html)
        self.assertEqual(updated, html.replace(">不支持<", ">支持<"))
        self.assertEqual(self.correct(updated), updated)
        self.assertEqual(self.correct("<p>甲产品支持私有化部署。</p>", value="不支持私有化部署"),
                         "<p>甲产品不支持私有化部署。</p>")

    def test_number_unit_and_edition_are_derived_from_approval(self):
        self.assertEqual(self.correct("甲产品服务期限为15周。", attribute="服务期限", value="30", unit="天"),
                         "甲产品服务期限为30天。")
        self.assertEqual(self.correct("<li>甲产品所有版本均支持私有化部署。</li>", conditions=["企业版"]),
                         "<li>甲产品企业版支持私有化部署。</li>")

    def test_embedded_units_match_the_approved_display_value(self):
        for value, unit in (("30天", None), ("30天", "天"), ("30", "天")):
            with self.subTest(value=value, unit=unit):
                self.assertEqual(self.correct("甲产品服务期限为15 工作日.", attribute="服务期限",
                                              value=value, unit=unit), "甲产品服务期限为30天.")
        with self.assertRaises(ValueError):
            self.correct("甲产品服务期限为15天。", attribute="服务期限", value="30天起，须签约")

    def test_duplicate_ambiguous_and_restricted_targets_are_refused(self):
        sentence = "<p>甲产品不支持私有化部署。</p>"
        for html in [sentence * 2, "<p>乙产品不支持私有化部署。</p>", "<script>" + sentence + "</script>",
                     "<p>甲产品可能不支持私有化部署。</p>", "<p>甲产品标准版不支持私有化部署。</p>"]:
            with self.subTest(html=html), self.assertRaises(ValueError):
                self.correct(html, conditions=["企业版"])
        with self.assertRaises(ValueError):
            self.correct(sentence, visibility="internal")

    def test_correction_cannot_be_replayed_on_another_asset_or_version(self):
        text = "甲产品不支持私有化部署。"
        result = self.locate(text)
        for asset, version, content in (("other", "v1", text), ("guide", "v2", text),
                                        ("guide", "v1", text + "补充")):
            with self.assertRaises(ValueError):
                result.apply(content, asset_id=asset, version_id=version)

    def test_hidden_ancestors_and_comments_never_supply_a_correction_target(self):
        denial = "<p>甲产品不支持私有化部署。</p>"
        for template in ('<div hidden><div>{}</div></div>', '<section aria-hidden="true">{}</section>',
                         '<div aria-hidden="TRUE">{}</div>', '<!--{}-->', '<template>{}</template>'):
            hidden = template.format(denial)
            with self.subTest(template=template):
                with self.assertRaisesRegex(ValueError, "唯一定位"):
                    self.correct(hidden)
                self.assertEqual(self.correct(hidden + denial), hidden + denial.replace("不支持", "支持"))

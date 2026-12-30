"""参数表使用实际批准事实构造行，不依赖模型返回值。"""
import unittest

from bs4 import BeautifulSoup

from agentgeo.tools.facts.table import update_fact_table
from tests.fixtures.entities import make_fact


class FactTableTests(unittest.TestCase):
    def test_exact_cells_are_escaped_and_missing_scope_stays_empty(self):
        fact = make_fact(fact_id='f"1', attribute="型号", value="<A&B>")
        page = '<article><h1>产品</h1><table><tr><td>原表</td></tr></table></article>'
        updated = update_fact_table(page, [("甲产品", fact)])
        doc = BeautifulSoup(updated, "html.parser")
        self.assertEqual(len(doc.select("article table")), 2)
        self.assertEqual(doc.table.get_text(), "原表")
        row = doc.select_one("table[data-agentgeo] tbody tr")
        self.assertEqual(row["data-fact-id"], fact.fact_id)
        self.assertEqual([td.text for td in row.find_all("td")], ["甲产品", "", "型号", "<A&B>", ""])
        self.assertNotIn("<A&B>", updated)

    def test_repeat_and_update_keep_one_row_per_fact_id(self):
        deployment = make_fact(applies_to_version="企业版", conditions=["年付", "中国大陆"])
        term = make_fact(fact_id="term", attribute="服务期限", value="30", unit="天")
        rows = [("甲产品", deployment), ("甲产品", term)]
        page = update_fact_table("<main>原说明</main>", rows)
        self.assertEqual(page, update_fact_table(page, list(reversed(rows))))
        modified = update_fact_table(page, [("甲产品", term.model_copy(update={"value": "60"}))])
        doc = BeautifulSoup(modified, "html.parser")
        self.assertEqual(len(doc.select("main table")), 1)
        self.assertEqual(len(doc.select("tr[data-fact-id]")), 2)
        self.assertIn("年付、中国大陆", doc.text)
        self.assertIn("60天", doc.text)
        self.assertNotIn("30天", doc.text)

    def test_hidden_container_cannot_receive_a_table(self):
        for attrs in ("hidden", 'aria-hidden="TRUE"'):
            with self.subTest(attrs=attrs), self.assertRaisesRegex(ValueError, "可见正文"):
                update_fact_table(f"<main {attrs}><p>原稿</p></main>", [("甲产品", make_fact())])

    def test_missing_duplicate_and_nonpublic_rows_are_refused(self):
        row = ("甲产品", make_fact())
        for rows in ([], [row, row], [("甲产品", make_fact(visibility="internal"))],
                     [("甲产品", make_fact(review_status="pending"))]):
            with self.assertRaises(ValueError):
                update_fact_table("<p>原稿</p>", rows)

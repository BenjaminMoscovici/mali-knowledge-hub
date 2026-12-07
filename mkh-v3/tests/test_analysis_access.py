import asyncio
import unittest

import httpx

from companion import Companion, CompanionError, budget_response
from knowledge import Evidence, Knowledge, KnowledgeError


class FlexibleAccess(unittest.TestCase):
    def setUp(self):
        base = dict(type="dataset", review="published", publisher="Fixture", url="https://example.org/a",
                    release="2024", period="2024", geography="National", description="Survey", topics=[],
                    table="observations", columns={"id":"TEXT","locator":"TEXT","people":"INTEGER"})
        def survey(key, values):
            return dict(base, id=key, title=key, records=[
                {"id":str(i),"locator":str(i),"people":v} for i,v in enumerate(values)])
        self.k = Knowledge(releases=[survey("survey-a",[10,None,0]),survey("survey-b",[30])])
        self.ledger = Evidence(self.k, False)

    def test_scoped_comparison_keeps_both_reproducible_operands(self):
        sql = "SELECT SUM(people) AS n, COUNT(people) AS measured FROM observations"
        a,b = [self.k.query([key],sql,self.ledger) for key in self.k.sources]
        combined = self.k.calculate_results([a["id"], b["id"]],
            "SELECT (x.n+y.n)*1.0/(x.measured+y.measured) AS pooled FROM result_1 x CROSS JOIN result_2 y", self.ledger)
        self.assertAlmostEqual(combined["data"]["rows"][0]["pooled"],40/3)
        self.assertEqual(combined["data"]["parent_results"]["result_2"]["data"],b["data"])
        self.assertFalse(Evidence(Knowledge(releases=[self.k.source("survey-a")]), False).allowed(combined))
        a["data"]["truncated"] = True
        with self.assertRaisesRegex(KnowledgeError,"truncated"):
            self.k.calculate_results([a["id"],b["id"]],"SELECT * FROM result_1",self.ledger)

    def test_section_offsets_pages_and_full_original(self):
        doc=dict(self.k.source("survey-a"),type="document",passages=[
            {"locator":f"section {i}","page":1+i//5,"text":f"Original {i}","kind":"source_passage"}
            for i in range(37)])
        k=Knowledge(releases=[doc])
        async def run():
            async with httpx.AsyncClient() as client:
                c=Companion(k,client,None);ledger=Evidence(k,False)
                page=await c.run_tool("list_sections",{"source_id":"survey-a","offset":32,"page":None},ledger)
                self.assertIsNone(page["next_offset"]);self.assertEqual(len(page["sections"]),5)
                hit=await c.run_tool("read_passage",{"source_id":"survey-a","locator":page["sections"][-1]["locator"],"offset":0},ledger)
                self.assertEqual(hit["data"]["text"],"Original 36")
                self.assertEqual(k.list_sections("survey-a",page=8)["matching_sections"],2)
                with self.assertRaises(KnowledgeError):
                    k.list_sections("survey-a",offset=-1)
        asyncio.run(run())

    def test_unpriced_receipt_or_tiny_allowance_stops_next_request(self):
        u={"input_tokens":10,"output_tokens":5,"cached_tokens":0}
        def body():return {"model":"gpt-6.2-sol","input":[],"max_output_tokens":400}
        with self.assertRaises(CompanionError):budget_response(body(),u,.00001)
        with self.assertRaises(CompanionError):budget_response(body(),{**u,"unpriced_call":True},1)

    def test_grouped_text_is_reproducible_and_unsupported_functions_are_explained(self):
        sql = "SELECT group_concat(id, ', ') AS matched FROM (SELECT id FROM observations WHERE people IS NOT NULL ORDER BY id)"
        result = self.k.query(["survey-a"], sql, self.ledger)
        self.assertEqual(result["data"]["rows"], [{"matched": "0, 2"}])
        self.assertEqual(result["data"]["sql"], sql)
        with self.assertRaisesRegex(KnowledgeError, r"SQL function hex is unavailable"):
            self.k.query(["survey-a"], "SELECT hex(id) FROM observations", self.ledger)

    def test_issued_passage_is_sent_once_and_reopen_can_restore_it(self):
        from companion import tool_output
        item = self.k.query(["survey-a"], "SELECT COUNT(*) AS n FROM observations", self.ledger)
        seen = set()
        first = tool_output(item, self.k, seen)
        self.assertEqual(first["data"]["rows"], [{"n": 3}])
        self.assertTrue(tool_output([item], self.k, seen)[0]["already_shown"])
        self.assertEqual(tool_output(item, self.k), first)

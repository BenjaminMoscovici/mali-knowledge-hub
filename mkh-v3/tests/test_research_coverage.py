import json
import unittest
from unittest.mock import patch

import httpx

from companion import Companion, MODES
from knowledge import Evidence, Knowledge


class ResearchCoverage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def report(key, texts):
            return dict(id=key, title=key, review="published", type="document", publisher="Fixture",
                        release="1", url="https://example.org/" + key, period="2024", geography="National",
                        description="Reservoir commissioning", topics=[],
                        passages=[dict(locator=f"report page {i}", page=i, text=text, kind="source_passage")
                                  for i, text in enumerate(texts, 1)])
        self.k = Knowledge(releases=[
            report("reservoir-a", ["Guard screens before pumping."] + ["Flow tolerance and calibration."] * 5),
            report("reservoir-b", ["The tolerance test excludes pressure readings during startup."]),
        ])

    async def test_issue_search_is_independent_diverse_and_pageable(self):
        async with httpx.AsyncClient() as client:
            c = Companion(self.k, client, None)
            ledger = Evidence(self.k, False)
            args = dict(queries=["tolerance", "guard screens"], source_id=None, kind="passage", offset=0)
            first, second = (await c.run_tool("search_issues", args, ledger))["issues"]
            self.assertEqual({hit["source_id"] for hit in first["hits"]}, {"reservoir-a", "reservoir-b"})
            self.assertIn("Guard screens", second["hits"][0]["data"]["text"])
            page2 = (await c.run_tool("search_issues", {**args, "offset": first["next_offset"]}, ledger))["issues"][0]
            self.assertFalse({hit["locator"] for hit in first["hits"] if hit["source_id"] == "reservoir-a"}
                             & {hit["locator"] for hit in page2["hits"]})

    async def test_a_valid_citation_does_not_close_an_uncovered_issue(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                events = await self._run(blocked)
                answer = events[-1]
                self.assertEqual(answer["partial"], blocked)
                self.assertTrue(any(step.get("evidence_ids") for step in answer["research_steps"]))
                if blocked:
                    self.assertIn("pressure", answer["research_warning"])
                else:
                    self.assertIn("Exclude startup pressure", answer["text"])
                    self.assertEqual(len(answer["evidence"]), 2)

    async def _run(self, blocked):
        prompt = "List complete commissioning conditions: startup controls and measurement exclusions."
        def message(value):
            return {"type":"message","content":[{"type":"output_text","text":json.dumps(value)}]}
        def lookup(call_id, query):
            return {"type":"function_call","name":"search_issues","call_id":call_id,
                    "arguments":json.dumps(dict(queries=[query],source_id=None,kind="passage",offset=0))}
        def model(request):
            body = json.loads(request.content)
            inputs = body["input"]
            if body["text"]["format"]["name"] == "research_coverage":
                self.assertNotIn("tools", body)
                audit = json.loads(inputs[0]["content"])
                self.assertEqual(audit["latest_request"], prompt)
                output = message({"gaps":[] if "Exclude startup pressure" in audit["draft"] else ["Check startup pressure exclusions."]})
            else:
                found = [i for i in inputs if i.get("type") == "function_call_output"]
                if not found:
                    output = lookup("screens","guard screens")
                elif len(found) == 1 and "Coverage review found" in inputs[-1].get("content", ""):
                    output = lookup("pressure","pressure startup")
                else:
                    hits = [json.loads(i["output"])["issues"][0]["hits"][0] for i in found]
                    answer = "Install guards. [[" + hits[0]["id"] + "]]"
                    if len(hits) > 1:
                        answer += " Exclude startup pressure. [[" + hits[1]["id"] + "]]"
                    output = message({"answer":answer,"requirement_changes":[]})
            return httpx.Response(200,json={"usage":{"input_tokens":800,"output_tokens":64},"output":[output]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            c = Companion(self.k, client, "fixture")
            options = {"tools": 2, "steps": 2 if blocked else 9}
            with patch.dict(MODES["deep"], options):
                return [event async for event in c.research(prompt, "deep", [], [], max_model_usd=1)]

import json
import unittest

import httpx

from companion import Companion
from knowledge import Evidence, Knowledge
from research_plan import PLAN_CONTEXT, missing_coverage, prepare_issues


class ResearchPlanning(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def release(key, title, passage):
            return {"id": key, "title": title, "description": "Fixture", "topics": [], "publisher": "Fixture",
                    "geography": "Study area", "period": "2023", "type": "document", "review": "published",
                    "url": "https://example.org/" + key, "release": "2023",
                    "passages": [{"locator": "p. 2", "page": 2, "text": passage, "kind": "source_passage"}]}
        self.k = Knowledge(releases=[
            release("controls-a", "Installation Guide", "Install a dust guard at every valve."),
            release("controls-b", "Service Handbook", "Inspect guards twice per calendar year."),
        ])

    async def test_native_plan_supplies_distinct_issues_before_the_first_draft(self):
        prompts = []
        def provider(request):
            body = json.loads(request.content)
            prompts.append(body)
            self.assertEqual(body["model"], "gpt-6.2-astra")
            if len(prompts) == 1:
                self.assertEqual(body["text"]["format"]["name"], "evidence_plan")
                value = {"issues": [
                    {"question": "Which guards are required?", "source_query": "Installation Guide",
                     "evidence_query": "install dust guard valve", "kind": "document"},
                    {"question": "How often are they inspected?", "source_query": "Service Handbook",
                     "evidence_query": "inspect guards twice calendar year", "kind": "document"},
                ]}
            elif len(prompts) == 2:
                self.assertEqual(body["text"]["format"]["name"], "companion_planned_turn")
                self.assertIn("query_data", {tool["name"] for tool in body["tools"]})
                self.assertNotIn("inspect_source", {tool["name"] for tool in body["tools"]})
                plan = next(input["content"] for input in body["input"] if input["content"].startswith(PLAN_CONTEXT))
                rows = json.loads(plan.removeprefix(PLAN_CONTEXT))
                self.assertEqual([x["source_leads"][0]["id"] for x in rows], ["controls-a", "controls-b"])
                install, inspect = [issue["passages"][0]["id"] for issue in rows]
                value = {"answer": f"Install a dust guard at every valve [[{install}]]. "
                                   f"Inspect guards twice per calendar year [[{inspect}]].",
                         "requirement_changes": [], "coverage": [
                            {"issue_id": 1, "status": "supported", "evidence_ids": [install], "gap": ""},
                            {"issue_id": 2, "status": "supported", "evidence_ids": [inspect], "gap": ""},
                        ]}
            else:
                self.assertEqual(body["text"]["format"]["name"], "research_coverage")
                self.assertEqual(body["reasoning"]["effort"], "high")
                review = json.loads(body["input"][0]["content"])
                self.assertEqual(len(review["plan"]), 2)
                self.assertEqual(sum(row["cited_in_draft"] for row in review["evidence"]), 2)
                value = {"gaps": []}
            return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 630, "output_tokens": 45},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            c = Companion(self.k, client, "offline")
            answer = [e async for e in c.research("Specify the valve safeguards and inspections.", "deep", [], [])][-1]
        self.assertFalse(answer["partial"])
        self.assertEqual(len(prompts), 3)
        self.assertEqual(answer["usage"]["open_plan_issues"], 0)

    async def test_review_can_repair_a_requirement_missing_from_the_plan(self):
        requests = []
        initial = "Install guards at every valve."
        remedy = "Inspect twice per year."
        question = "What safeguards are required, and how frequently must they be checked?"

        def provider(request):
            body = json.loads(request.content)
            requests.append(body)
            call = len(requests)
            shape = body["text"]["format"]["name"]
            if shape == "evidence_plan":
                result = {"issues": [{"question": "Which guards are required?", "source_query": "Installation Guide",
                                      "evidence_query": "install dust guard valve", "kind": "document"}]}
            elif shape == "research_coverage":
                review = json.loads(body["input"][0]["content"])
                self.assertEqual(review["latest_request"], question)
                self.assertEqual(len(review["plan"]), 1)
                result = {"gaps": [] if remedy in review["draft"] else ["Look up the inspection frequency."]}
            elif call == 4:
                self.assertTrue(any("Look up the inspection frequency." in i.get("content", "") for i in body["input"]))
                tool = {"type": "function_call", "name": "read_passage", "call_id": "read-inspection",
                        "arguments": json.dumps({"source_id": "controls-b", "locator": "p. 2", "offset": 0, "context": None})}
                return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 630, "output_tokens": 45},
                                                 "output": [tool]})
            else:
                plan = next(i["content"] for i in body["input"] if i.get("content", "").startswith(PLAN_CONTEXT))
                install = json.loads(plan.removeprefix(PLAN_CONTEXT))[0]["passages"][0]["id"]
                result = {"answer": f"{initial} [[{install}]]", "requirement_changes": [],
                          "coverage": [{"issue_id": 1, "status": "supported", "evidence_ids": [install], "gap": ""}]}
                if call == 5:
                    packed = body["input"][-1]["content"].split("available for searching. ", 1)[1]
                    inspection, = json.loads(packed)["evidence"]
                    result["answer"] += f" {remedy} [[{inspection['id']}]]"
            return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 630, "output_tokens": 45},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            c = Companion(self.k, client, "offline")
            answer = [e async for e in c.research(question, "deep", [], [])][-1]
        self.assertIn(remedy, answer["text"])
        self.assertEqual(len(answer["evidence"]), 2)
        self.assertFalse(answer["partial"])
        self.assertEqual(len(requests), 6)

    def test_prefetch_has_citable_provenance_and_unissued_ids_cannot_close_a_plan(self):
        ledger = Evidence(self.k, False)
        issues = [{"id": 1, "question": "Inspection", "source_query": "Service Handbook",
                   "evidence_query": "inspect calendar year", "kind": "document"}]
        packet, = prepare_issues(self.k, issues, ledger)
        hit = packet["passages"][0]
        self.assertIn(hit["id"], ledger.items)
        self.assertEqual(hit["source_id"], "controls-b")
        value = {"coverage": [{"issue_id": 1, "status": "supported",
                               "evidence_ids": ["E-0000000000000001"], "gap": ""}]}
        result = {"output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}]}
        self.assertEqual(missing_coverage(issues, result, list(ledger.items.values())), ["Inspection"])

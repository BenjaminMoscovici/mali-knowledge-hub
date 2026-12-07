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
            if len(prompts) == 1:
                self.assertEqual(body["text"]["format"]["name"], "evidence_plan")
                value = {"issues": [
                    {"question": "Which guards are required?", "source_query": "Installation Guide",
                     "evidence_query": "install dust guard valve", "kind": "document"},
                    {"question": "How often are they inspected?", "source_query": "Service Handbook",
                     "evidence_query": "inspect guards twice calendar year", "kind": "document"},
                ]}
            else:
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
            return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 630, "output_tokens": 45},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            c = Companion(self.k, client, "offline")
            answer = [e async for e in c.research("Specify the valve safeguards and inspections.", "deep", [], [])][-1]
        self.assertFalse(answer["partial"])
        self.assertEqual(len(prompts), 2)
        self.assertEqual(answer["usage"]["open_plan_issues"], 0)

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

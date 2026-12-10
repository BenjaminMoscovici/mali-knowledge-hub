import json
import os
import unittest
from unittest.mock import patch

import httpx

from companion import Companion, MODES, model_evidence
from knowledge import Evidence, Knowledge, KnowledgeError


@patch.dict(os.environ, {"MKH_EVIDENCE_PLANNING": "off", "MKH_DEEP_MODEL": "gpt-6.2-sol"})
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

    async def test_original_discovery_surfaces_its_published_queryable_derivative(self):
        original = self.k.source("reservoir-a")
        projection = {k: v for k, v in original.items() if k != "passages"}
        projection.update(id="survey-matrix", title="Survey matrix", description="Typed cells", type="dataset",
                          derived_from=[original["id"]], table="survey_rows",
                          columns={"id": "TEXT", "locator": "TEXT", "status": "TEXT"},
                          records=[{"id": "s1", "locator": "Row 1", "status": "in service"},
                                   {"id": "s2", "locator": "Row 2", "status": "pending"}])
        unpublished = {**projection, "id": "draft-matrix", "review": "draft"}
        knowledge = Knowledge(releases=[original, projection, unpublished])
        async with httpx.AsyncClient() as client:
            companion = Companion(knowledge, client, None)
            ledger = Evidence(knowledge, False)
            discovered = await companion.run_tool("discover_sources", {"query": original["id"], "kind": "document"}, ledger)
            self.assertEqual([source["id"] for source in discovered["sources"]], [original["id"]])
            lead, = discovered["derived_data_leads"]
            self.assertEqual((lead["id"], lead["table"], lead["derived_from_matches"]),
                             ("survey-matrix", "survey_rows", [original["id"]]))
            self.assertFalse(ledger.items)
            covered = await companion.run_tool("read_source_coverage", {"source_id": original["id"], "offset": 0}, ledger)
            self.assertEqual(covered["derived_data_leads"], [lead])
            inspected = await companion.run_tool("inspect_source", {"source_id": original["id"]}, ledger)
            self.assertEqual(inspected["derived_data_leads"], [lead])
            result = await companion.run_tool("query_data", {"source_ids": [lead["id"]],
                "sql": "SELECT COUNT(*) AS n FROM survey_rows WHERE status = 'in service'"}, ledger)
            self.assertEqual(result["data"]["rows"], [{"n": 1}])

    async def test_query_result_discloses_distinct_queryable_original(self):
        base = dict(title="Field records", review="published", type="dataset", publisher="Fixture", release="1",
                    period="2024", geography="National", description="Facility inspection log", topics=[],
                    url="https://example.org/log", table="sites", columns={"id": "TEXT", "locator": "TEXT"})
        rows = [{"id": str(i), "locator": f"Row {i}"} for i in range(3)]
        k = Knowledge(releases=[{**base, "id": "original-log", "records": rows},
                               {**base, "id": "derived-log", "records": rows[:1], "derived_from": ["original-log"]}])
        proof = k.query(["derived-log"], "SELECT COUNT(*) AS n FROM sites", Evidence(k, False))
        visible = model_evidence(proof, k)["data"]
        self.assertEqual(visible["rows"], [{"n": 1}])
        self.assertEqual(visible["original_data_leads"][0]["source_id"], "original-log")
        self.assertEqual(visible["original_data_leads"][0]["table"], "sites")

    async def test_marker_map_uses_verified_issued_coordinates(self):
        source = dict(id="station-log", title="Station log", review="published", type="dataset", publisher="Fixture",
                      release="1", period="2024", geography="National", description="Monitoring stations", topics=[],
                      url="https://example.org/stations", table="stations",
                      columns={"id": "TEXT", "locator": "TEXT", "name": "TEXT", "longitude": "REAL", "latitude": "REAL"},
                      records=[dict(id="a", locator="Row A", name="Canal crossing", longitude=1.2, latitude=2.3)])
        k = Knowledge(releases=[source])
        ledger = Evidence(k, False)
        item = k.query([source["id"]], "SELECT id, name, longitude, latitude FROM stations", ledger)
        output = k.present_points(item["id"], "Station locations", "name", "longitude", "latitude", ledger)
        self.assertEqual((output["representation"], output["point_count"]), ("points", 1))
        fabricated = k.query([source["id"]], "SELECT id,name,7 AS longitude,latitude FROM stations", ledger)
        with self.assertRaisesRegex(KnowledgeError, "original point record"):
            k.present_points(fabricated["id"], "Altered station locations", "name", "longitude", "latitude", ledger)
        renamed = k.query([source["id"]], "SELECT id,'Airport' AS name,longitude,latitude FROM stations", ledger)
        with self.assertRaisesRegex(KnowledgeError, "original point record"):
            k.present_points(renamed["id"], "Altered station label", "name", "longitude", "latitude", ledger)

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
            elif body.get("tools") and inputs[-1].get("content", "").startswith("Continue the original assignment"):
                packet = json.loads(inputs[-1]["content"].split("available for searching. ", 1)[1])
                self.assertIn("Check startup pressure", packet["recent_reviews"][-1])
                output = lookup("pressure", "pressure startup")
            elif not body.get("tools") and inputs[-1]["content"].startswith("Synthesize the original assignment"):
                packet = json.loads(inputs[-1]["content"].split("available for searching. ", 1)[1])
                by_text = {x["data"]["text"]: x["id"] for x in packet["evidence"]}
                answer = "Install guards. [[" + by_text["Guard screens before pumping."] + "]]"
                exclusion = by_text.get("The tolerance test excludes pressure readings during startup.")
                if exclusion:
                    answer += " Exclude startup pressure. [[" + exclusion + "]]"
                output = message({"answer": answer, "requirement_changes": []})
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

    async def test_cancelled_research_keeps_evidence_and_reserves_the_unbilled_call(self):
        import asyncio
        bodies = []

        async def provider(request):
            body = json.loads(request.content)
            bodies.append(body)
            if len(bodies) == 1:
                output = [{"type": "function_call", "name": "search_issues", "call_id": "initial",
                           "arguments": json.dumps({"queries": ["guard screens"], "source_id": None,
                                                    "kind": "passage", "offset": 0})}]
            elif len(bodies) == 2:
                await asyncio.sleep(10)
                self.fail("The research request ran past the reserved synthesis window.")
            else:
                self.assertNotIn("tools", body)
                evidence = json.loads(body["input"][-1]["content"].split("available for searching. ", 1)[1])["evidence"]
                output = [{"type": "message", "content": [{"type": "output_text",
                           "text": "Install guards. [[" + evidence[0]["id"] + "]]"}]}]
            return httpx.Response(200, json={"status": "completed", "output": output,
                                             "usage": {"input_tokens": 500, "output_tokens": 25}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            c = Companion(self.k, client, "offline")
            with patch.dict(MODES["deep"], {"seconds": .55, "synthesis_seconds": .35}):
                answer = [e async for e in c.research("Summarize startup evidence.", "deep", [], [],
                                                     max_model_usd=.19)][-1]
        self.assertEqual(len(bodies), 3)
        self.assertIn("Install guards", answer["text"])
        self.assertGreater(answer["usage"]["unsettled_max_usd"], 0)
        self.assertIsNone(answer["usage"]["estimated_model_usd"])
        self.assertEqual([x["stage"] for x in answer["usage"]["provider_calls"]], ["research", "synthesis"])

    async def test_synthesis_can_repair_a_quote_without_restarting_research(self):
        requests = []
        self.k.sources["reservoir-a"]["passages"][0]["text"] = "At startup, 20 guards were fitted."

        def provider(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                output = [{"type": "function_call", "name": "read_passage", "call_id": "read",
                           "arguments": json.dumps({"source_id": "reservoir-a", "locator": "report page 1",
                                                    "offset": 0, "context": None})}]
            else:
                self.assertNotIn("tools", body)
                pack = json.loads(body["input"][-1]["content"].split("available for searching. ", 1)[1])
                evidence = pack["evidence"][0]["id"]
                if len(requests) == 2:
                    answer = 'The report records “20 guards installed.”'
                else:
                    self.assertIn("numeric quotations", pack["recent_reviews"][-1])
                    answer = "The report records 20 fitted guards."
                output = [{"type": "message", "content": [{"type": "output_text",
                           "text": answer + " [[" + evidence + "]]"}]}]
            return httpx.Response(200, json={"status": "completed", "output": output,
                                             "usage": {"input_tokens": 320, "output_tokens": 25}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            c = Companion(self.k, client, "offline")
            with patch.dict(MODES["deep"], {"steps": 1}):
                answer = [e async for e in c.research("What was installed?", "deep", [], [],
                                                     max_model_usd=.19)][-1]
        self.assertIn("20 fitted guards", answer["text"])
        self.assertEqual(len(requests), 3)
        self.assertEqual(answer["usage"]["tool_calls"], 1)

    def test_issue_excerpt_keeps_a_match_near_the_end_of_a_long_section(self):
        from companion import review_evidence, tool_output
        from knowledge import Evidence

        source = self.k.source("reservoir-a")
        text = "General preface. " * 120 + "Measure inlet turbidity after calibration. " + "End matter. " * 40
        ledger = Evidence(self.k, False)
        item = ledger.add(source, "source_passage", "report page 1", {"text": text, "offset": 0, "page": 1})
        result = tool_output({"issues": [{"query": "inlet turbidity calibration", "hits": [item]}]}, self.k)
        preview = result["issues"][0]["hits"][0]["data"]
        self.assertIn("Measure inlet turbidity after calibration.", preview["text"])
        self.assertTrue(preview["text_is_preview"])
        self.assertEqual(preview["text"], text[preview["preview_offset"]:][:len(preview["text"])])
        self.assertEqual(ledger.items[item["id"]]["data"]["text"], text)
        cited = "Measure inlet turbidity after calibration. [[" + item["id"] + "]]"
        reviewed = review_evidence(item, self.k, cited)
        self.assertIn("Measure inlet turbidity after calibration.", reviewed["text"])
        self.assertEqual(reviewed["text"], text[reviewed["preview_offset"]:][:len(reviewed["text"])])

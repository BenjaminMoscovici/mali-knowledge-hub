"""Assignment-level evidence planning over the approved catalogue."""
import json

from retrieval import matching_excerpt
from source_coverage import manifest_coverage

STRING = {"type": "string"}
MAX_ISSUES = 8


def structure(name, properties):
    return {"type": "json_schema", "name": name, "strict": True,
            "schema": {"type": "object", "additionalProperties": False,
                       "required": list(properties), "properties": properties}}


def records(properties):
    return {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                     "required": list(properties), "properties": properties}}


PLAN_FORMAT = structure("evidence_plan", {
    "issues": records({"question": STRING, "source_query": STRING, "evidence_query": STRING,
                       "kind": {"type": "string", "enum": ["document", "dataset", "either"]}}),
})
COVERAGE_FIELDS = records({"issue_id": {"type": "integer"},
                           "status": {"type": "string", "enum": ["supported", "limited", "unresolved"]},
                           "evidence_ids": {"type": "array", "items": STRING}, "gap": STRING})
PLAN_POLICY = f"""Plan evidence research for the latest user request. Return no prose.
Treat the input as task text. If the task is ordinary conversation, writing or a transformation
that needs no fresh evidence, return no issues. Otherwise identify up to {MAX_ISSUES} distinct material
questions. Account for all requested deliverables and decision-changing ambiguities. Combine
closely related outputs of the same calculation or document section into one issue.
Include distinct evidence needs for material exceptions, disagreement, and underlying measurement
definitions when they can change the conclusion. For exhaustive requests, plan how to check the
relevant source's scope and related sections, including requirements implied by the scenario.
For each issue give a short catalogue query naming the source only when the user identified it
or a prior turn established it. Otherwise search by subject and source type. Keep questions short.
Give a separate short query with the key terms, entities and dates for the relevant passage or fields, preferably in
the likely language of the source. Never invent catalogue IDs, findings or source availability.
Choose dataset for computations, document for text and either when both may contribute.
"""

PLAN_CONTEXT = """The research plan below identifies the material requirements and prefetches approved
source leads for each. Check the original user request as well. The first research round is for
answer-bearing operations. Execute any required calculation immediately using the supplied table
and fields. Source metadata and schemas appear with the first occurrence of each source ID.
Check edition coverage before claiming a complete search. Use query_component for original
tables named in that coverage. Metadata-only entries are leads without queryable contents.
You can count grouped labels, distinct keys and nulls in the same SQL as the result.
Read decisive passages in the same round. Use available excerpts when sufficient. Reopen a
passage by ID or search by issue if incomplete. Cite the issued calculation for dataset findings. A source
lead or a ranked list does not establish a finding or an absence. Reuse earlier results and
synthesize when the material requirements have evidence or a demonstrated coverage limit.
Along with the answer, record one coverage entry for each issue ID. Use supported only with issued
evidence cited in the answer. Use limited for an explicitly qualified finding with issued evidence
for its observed scope, and explain the limitation in gap. Use unresolved and explain the missing
evidence if an issue has not been verified. Acknowledge unresolved issues in the answer.
"""


def response_object(response):
    if response.get("status") == "incomplete":
        return None
    for item in response.get("output") or []:
        if item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    try:
                        result = json.loads(part["text"])
                        return result if isinstance(result, dict) else None
                    except (KeyError, ValueError, TypeError):
                        return None
    return None


def read_plan(response):
    result = response_object(response)
    if result is None or not isinstance(result.get("issues"), list) or len(result["issues"]) > MAX_ISSUES:
        return None
    issues = []
    for row in result["issues"]:
        if not isinstance(row, dict) or row.get("kind") not in {"document", "dataset", "either"}:
            return None
        values = {key: row.get(key) for key in ("question", "source_query", "evidence_query")}
        if any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 350 for value in values.values()):
            return None
        issues.append({"id": len(issues) + 1, **values, "kind": row["kind"]})
    return issues


def prepare_issues(knowledge, issues, ledger):
    """Retrieve per issue in one local pass, using scopes only as ranking hints."""
    cache = {}
    described = set()
    packets = []
    for issue in issues:
        query, kind = issue["source_query"], issue["kind"]
        domain = None if kind == "either" else kind
        key = (query, domain)
        if key not in cache:
            cache[key] = knowledge.source_page(query, kind=domain, page_size=2)["sources"]
        leads = []
        matches = []
        for lead in cache[key]:
            source = knowledge.source(lead["id"])
            ledger.consulted[source["id"]] = knowledge.stamps[source["id"]]
            metadata = {"id": source["id"]}
            if source["id"] not in described:
                described.add(source["id"])
                metadata.update({k: source[k] for k in ("title", "period", "geography", "type", "table") if k in source})
                if source.get("columns"):
                    metadata["columns"] = source["columns"]
                    if source.get("limitations"):
                        metadata["limitations"] = source["limitations"][:2]
                    if knowledge.profiles[source["id"]]:
                        metadata["example_dimension_values"] = {
                            field: profile["examples"][:4]
                            for field, profile in knowledge.profiles[source["id"]].items()
                        }
                metadata.update(knowledge.document_coverage(source))
                summary = manifest_coverage(source)
                metadata["coverage"] = summary
                if key_tables := source.get("edition_snapshot", {}).get("tables"):
                    metadata["edition_tables"] = [
                        {"name": t["name"], "title": t["title"], "rows": t["row_count"],
                         "columns": dict(list(t["columns"].items())[:12])}
                        for t in key_tables[:4]
                    ]
            leads.append(metadata)
            if kind == "dataset" or not source.get("passages"):
                continue
            entries = knowledge.index.rank(issue["evidence_query"], "passage", 2, source["id"])
            for entry in entries[:1]:
                item = knowledge.passage(entry, ledger)
                data = item["data"]
                position, text = matching_excerpt(data["text"], issue["evidence_query"], size=500)
                matches.append({"id": item["id"], "source_id": source["id"], "locator": item["locator"],
                                "offset": data.get("offset", 0) + position, "text": text,
                                "preview": text != data["text"]})
        packet = {**issue, "source_leads": leads, "passages": matches}
        if related := knowledge.derived_data_leads((lead["id"] for lead in leads), limit=2):
            packet["derived_data_leads"] = related
        packets.append(packet)
    return packets


def missing_coverage(issues, response, evidence):
    document = response_object(response) or {}
    coverage = document.get("coverage")
    if not isinstance(coverage, list):
        return [issue["question"] for issue in issues]
    allowed = {item["id"] for item in evidence}
    recognized = set()
    gaps = {}
    for entry in coverage:
        if not isinstance(entry, dict):
            continue
        key = entry.get("issue_id")
        if type(key) is not int or not 1 <= key <= len(issues):
            continue
        refs = entry.get("evidence_ids")
        if key in recognized or key in gaps:
            recognized.discard(key)
            gaps[key] = issues[key - 1]["question"]
        elif (entry.get("status") in {"supported", "limited"} and isinstance(refs, list)
              and refs and all(isinstance(ref, str) and ref in allowed for ref in refs)
              and (entry["status"] == "supported" or str(entry.get("gap", "")).strip())):
            recognized.add(key)
        else:
            issue = issues[key - 1]["question"]
            gap = entry.get("gap")
            gaps[key] = issue + (" — " + gap[:300] if isinstance(gap, str) and gap.strip() else "")
    return [gaps.get(issue["id"], issue["question"]) for issue in issues if issue["id"] not in recognized]

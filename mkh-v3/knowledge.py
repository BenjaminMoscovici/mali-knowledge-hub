"""Published source discovery, evidence and bounded read-only analysis."""

from collections import Counter, defaultdict
from contextlib import closing
import gzip
import hashlib
import json
import re
import sqlite3
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from disk_tables import input_records, open_snapshot
from source_coverage import load_edition, manifest_coverage
from scope_review import validate_scope
from retrieval import SearchIndex, has_source_kind, normalize, point_fields

CANON = Path(__file__).resolve().parent / "canon"
SQL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
SOURCE_ID = re.compile(r"[a-z][a-z0-9-]{0,89}\Z")
EVIDENCE_REF = re.compile(r"\[\[(E-[a-f0-9]{16})\]\]")
SOURCE_TYPES = {"document", "dataset", "reference", "live", "metadata"}
SQL_TYPES = {"TEXT", "INTEGER", "REAL"}
PAGE_TABLE_FIELDS = {"pdf_page", "table_locator", "table_row", "table_column", "printed_value"}
SQL_FUNCTIONS = {
    "abs", "avg", "coalesce", "count", "date", "floor", "ifnull", "length", "like",
    "lower", "ltrim", "max", "min", "nullif", "replace", "round", "rtrim",
    "substr", "substring", "sum", "trim", "upper", "strftime", "julianday", "lag", "lead",
    "row_number", "rank", "dense_rank", "percent_rank", "sqrt", "power", "ceil", "total", "group_concat",
}
class KnowledgeError(ValueError):
    """A source or operation is unavailable within the published research boundary."""


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def https_url(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname) and not (parts.username or parts.password)
    except (TypeError, ValueError):
        return False


class Evidence:
    def __init__(self, knowledge, web_enabled, prior=()):
        self.knowledge = knowledge
        self.web_enabled = web_enabled
        self.consulted = {}
        self.artifacts = {}
        self.new_evidence = set()
        self.requested_figures = set()
        self.recalled_web = False
        self.items = {
            item["id"]: item for item in prior if self.allowed(item)
        }

    def allowed(self, item):
        if item.get("origin") == "public_web":
            return self.web_enabled and https_url(item.get("url"))
        source = self.knowledge.sources.get(item.get("source_id"))
        if not source or item.get("origin") != "canon" or not self.knowledge.current_release(source["id"], item.get("release")):
            return False
        if item.get("fingerprint") and not self.knowledge.current_release(source["id"], item["fingerprint"]):
            return False
        for input_release in item.get("data", {}).get("input_releases", []):
            current = self.knowledge.sources.get(input_release["source_id"])
            if (current is None or not self.knowledge.current_release(current["id"], input_release["release"]) or
                    (input_release.get("fingerprint") and not self.knowledge.current_release(current["id"], input_release["fingerprint"]))):
                return False
        return True

    def present(self, evidence_id, kind, title, label_field, value_field):
        if kind in {"chart", "map", "table"}:
            self.requested_figures.add(kind)
        item = self.items.get(evidence_id)
        rows = item["data"].get("rows") if item else None
        if not rows or kind not in {"table", "chart", "map"} or not title.strip():
            raise KnowledgeError("Choose issued evidence with result rows and a title for the exhibit.")
        if kind in {"chart", "map"}:
            if not all(label_field in r and value_field in r for r in rows):
                raise KnowledgeError("Choose label and value columns from these result rows.")
            if not any(type(row[value_field]) in {int, float} for row in rows):
                raise KnowledgeError("At least one observation must have a numeric value.")
            if any(value is not None and type(value) not in {int, float} for value in (r[value_field] for r in rows)):
                raise KnowledgeError("Choose a numeric value column.")
        result = {"kind": kind, "title": title[:160], "label_field": label_field, "value_field": value_field,
                  "evidence_id": evidence_id}
        if kind == "map":
            if item["data"].get("edition_table"):
                raise KnowledgeError("Use a published display-boundary table for a map.")
            inputs = [self.knowledge.source(r["source_id"]) for r in item["data"].get("input_releases", [])]
            boundaries_used = [s for s in inputs if s.get("map_key")]
            if len(boundaries_used) != 1:
                raise KnowledgeError("Include a published boundary release. Join through a registered geographic identifier before mapping another dataset.")
            source = boundaries_used[0]
            relationship = item["data"].get("relationship") or {}
            if len(inputs) > 1 and relationship.get("entity") not in source.get("entity_keys", {}):
                raise KnowledgeError("Mapping multiple inputs requires a registered geographic relationship to the boundary release.")
            boundaries = self.knowledge.boundaries(source["id"])
            code_column = source["map_key"]
            # A display label may be a place name or an SQL alias. Bind the geometry
            # using the release's data values; never infer cross-vintage place matches.
            candidates = [column for column in rows[0] if all(
                isinstance(r.get(column), str) and r[column] in boundaries for r in rows)]
            if code_column in candidates:
                field = code_column
            elif candidates and all([r[c] for r in rows] == [r[candidates[0]] for r in rows] for c in candidates):
                field = candidates[0]
            else:
                raise KnowledgeError("Include the release's boundary identifier in the result for every map row.")
            if len({r[field] for r in rows}) != len(rows):
                raise KnowledgeError("Return one observation for each displayed geographic identifier.")
            result.update(map_source=source["id"], map_field=field)
        identity = (evidence_id, kind, label_field, value_field)
        self.artifacts[identity] = result
        return result

    def add(self, source, kind, locator, data, *, url=None, related_sources=()):
        self.consulted[source["id"]] = self.knowledge.stamps[source["id"]]
        for release in data.get("input_releases", []):
            self.consulted[release["source_id"]] = self.knowledge.stamps[release["source_id"]]
        item = {
            "origin": "canon",
            "source_id": source["id"],
            "title": source["title"],
            "publisher": source["publisher"],
            "release": source["release"], "fingerprint": self.knowledge.stamps[source["id"]],
            "source_period": source["period"],
            "license": source.get("license"), "reuse_url": source.get("reuse_url"),
            "geography": source["geography"],
            "url": url or source["url"],
            "kind": kind,
            "locator": locator,
            "data": data,
            "related_sources": list(related_sources),
        }
        return self._register(item)

    def add_web(self, url, title):
        if not self.web_enabled or not https_url(url):
            raise KnowledgeError("Web evidence is unavailable.")
        return self._register({
            "origin": "public_web", "kind": "external_reference",
            "url": url, "title": title, "locator": "External web result",
            "data": {"retrieved_at": datetime.now(timezone.utc).isoformat()},
        })

    def _register(self, item):
        identifier = "E-" + hashlib.sha256(json_text(item).encode()).hexdigest()[:16]
        item["id"] = identifier
        self.new_evidence.add(identifier)
        self.items[identifier] = item
        return item

    def citations(self, text):
        return [
            self.items[citation]
            for citation in dict.fromkeys(EVIDENCE_REF.findall(text))
            if citation in self.items
        ]


class Knowledge:
    def __init__(self, directory=CANON, *, releases=None):
        self.sources = {}
        self.table_files = {}
        self.edition_tables = {}
        self.geometry_assets = {}
        self.directory = Path(directory)
        directory = Path(directory)
        if releases is None:
            releases = self.read_releases(directory)
        for source in releases:
            origin = source.get("id", "source")
            if source.get("review") != "published":
                continue
            if not SOURCE_ID.fullmatch(source["id"]) or source["id"] in self.sources:
                raise ValueError(f"Invalid published source ID in {origin}")
            if not https_url(source["url"]) or source["type"] not in SOURCE_TYPES:
                raise ValueError(f"Invalid published source metadata in {origin}")
            if source["type"] == "metadata" and any(source.get(field) for field in
                    ("table", "records", "passages", "document_snapshot", "edition_snapshot", "series")):
                raise ValueError("A metadata-only edition cannot publish content")
            if "edition_snapshot" in source:
                self.edition_tables[origin] = load_edition(directory, source)
            if source["type"] in {"dataset", "reference"}:
                self._validate_table(source, origin)
                if "table_snapshot" in source:
                    package = directory / "tables" / (origin + ".sqlite.gz")
                    if not package.is_file():
                        raise ValueError("Missing packaged table for " + origin)
                    self.table_files[origin] = open_snapshot(package, source["table_snapshot"]["sha256"])
            if any(key not in source.get("columns", {}) for key in source.get("search_fields", [])):
                raise ValueError(f"Unknown search field in {origin}")
            if any(field not in source.get("columns", {}) for field in source.get("comparison_fields", [])):
                raise ValueError(f"Unknown comparison field in {origin}")
            validate_scope(source.get("comparison_scope", {}))
            self.sources[source["id"]] = source
        self.stamps = {key: hashlib.sha256(json_text(s).encode()).hexdigest() for key, s in self.sources.items()}
        self.derived_tables = defaultdict(list)
        for key, source in self.sources.items():
            if not (source.get("table") or self.edition_tables.get(key)):
                continue
            for upstream in source.get("derived_from", []):
                if upstream != key and upstream in self.sources:
                    self.derived_tables[upstream].append(key)
        for key, source in list(self.sources.items()):
            if "document_snapshot" in source:
                from document_store import load_document
                full = load_document(directory, source)
                # Keep independently written factual extracts; omit a legacy transcription
                # already present on the same original page.
                page_text = defaultdict(list)
                for passage in full:
                    page_text[passage["page"]].append(passage["text"])
                normalized = {page:" ".join(normalize(" ".join(text)).split()) for page,text in page_text.items()}
                extra = [p for p in source.get("passages", [])
                         if " ".join(normalize(p["text"]).split()) not in normalized.get(p.get("page"), "")]
                self.sources[key] = {**source, "passages": [*full, *extra]}
        self.profiles = {}
        for key, source in self.sources.items():
            if key in self.table_files:
                self.profiles[key] = source["table_snapshot"]["dimension_values"]
                continue
            dims = {}
            for column in source.get("dimensions", []):
                if column not in source["columns"]:
                    raise ValueError(f"Unknown dimension {column} in {key}")
                counts = Counter(r.get(column) for r in source["records"] if r.get(column) is not None)
                dims[column] = {"distinct_count": len(counts), "examples": [v for v, _ in counts.most_common(20)]}
            self.profiles[key] = dims
        self.index = SearchIndex(self.sources, self.profiles)

    @staticmethod
    def read_releases(directory):
        for path in sorted([*directory.glob("*.json"), *directory.glob("*.json.gz")]):
            raw = path.read_bytes()
            yield json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)

    def current_release(self, source_id, version):
        source = self.sources.get(source_id)
        return bool(source and (version in (source["release"], self.stamps[source_id])
                                or version in source.get("compatible_releases", [])
                                or version in source.get("compatible_fingerprints", [])))

    @staticmethod
    def _validate_table(source, filename):
        columns = source["columns"]
        if not SQL_NAME.fullmatch(source["table"]) or not {"id", "locator"} <= columns.keys():
            raise ValueError(f"Invalid table metadata in {filename}")
        if not all(SQL_NAME.fullmatch(n) and t in SQL_TYPES for n, t in columns.items()):
            raise ValueError(f"Invalid table columns in {filename}")
        if "table_snapshot" in source:
            if any(source.get(field) for field in ("records", "entity_keys", "place_fields", "search_fields")) or source["type"] != "dataset":
                raise ValueError("Packaged tables support SQL and dimension discovery.")
            return
        identifiers = [row["id"] for row in source["records"]]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError(f"Duplicate record ID in {filename}")

    def source(self, source_id):
        if not isinstance(source_id, str) or source_id not in self.sources:
            raise KnowledgeError("The requested source is outside the published catalogue.")
        return self.sources[source_id]

    def derived_data_leads(self, source_ids, limit=4):
        """Follow published provenance from originals to their queryable representations."""
        upstream_by_key = {}
        for upstream in source_ids:
            for key in self.derived_tables.get(upstream, []):
                upstream_by_key.setdefault(key, []).append(upstream)
        leads = []
        for key, upstream in list(upstream_by_key.items())[:limit]:
            source = self.source(key)
            lead = {field: source[field] for field in ("id", "title", "description", "period", "table", "columns")
                    if field in source}
            lead["derived_from_matches"] = upstream
            if not source.get("table"):
                lead["edition_tables"] = list(self.edition_tables[key])[:4]
            leads.append(lead)
        return leads

    def original_data_leads(self, source_id):
        """List the queryable originals independently of a derived table's retained rows."""
        source = self.source(source_id)
        leads = []
        for key in dict.fromkeys(source.get("derived_from", [])):
            if key not in self.sources or key == source_id:
                continue
            original = self.sources[key]
            components = [{"table": name, "title": spec["title"], "rows": spec["row_count"]}
                          for name, (spec, _) in self.edition_tables.get(key, {}).items()]
            if original.get("table") or components:
                leads.append({"source_id": key, "title": original["title"], "period": original["period"],
                              "table": original.get("table"), "edition_tables": components[:6]})
        return leads[:4]

    def boundaries(self, source_id):
        from spatial import load_geometry

        source = self.source(source_id)
        if not source.get("map_key"):
            raise KnowledgeError("Choose a release with published display boundaries.")
        if "geometry_snapshot" not in source:
            return source["geometries"]
        if source_id not in self.geometry_assets:
            self.geometry_assets[source_id] = load_geometry(self.directory, source["geometry_snapshot"])
        return self.geometry_assets[source_id]

    @staticmethod
    def describes(source):
        return {k: v for k, v in source.items() if k not in
                {"passages", "records", "adapter", "join_group", "geometries", "table_snapshot", "edition_snapshot"}}

    def discover(self, query="", kind=None, limit=8, affinities=None):
        entries = self.index.find_sources(query, limit, kind, affinities)
        return [self.describes(entry["source"]) for entry in entries]

    @staticmethod
    def document_coverage(source):
        snapshot = source.get("document_snapshot")
        if snapshot:
            return {"document_coverage":"full text","sections":snapshot["sections"],"pdf_pages":snapshot.get("pages")}
        return {"document_coverage":"published passages"} if source.get("passages") else {}

    def discover_components(self, query, source_id, representation, offset):
        if source_id:
            self.source(source_id)
        if representation not in {"table", "points"} or type(offset) is not int or offset < 0:
            raise KnowledgeError("Choose table or points and a nonnegative component offset.")
        candidates = self.index.rank(query, "component", None, source_id)
        if representation == "points":
            # Coordinate fields are a structural match even when release titles use other terms.
            ranked = {(e["source"]["id"], e["payload"]["name"]): e for e in candidates}
            for entry in self.index.rank("", "component", None, source_id):
                ranked.setdefault((entry["source"]["id"], entry["payload"]["name"]), entry)
            candidates = [e for e in ranked.values() if point_fields(e["payload"]["columns"])]
        results = []
        for entry in candidates[offset:offset + 6]:
            source, spec = entry["source"], entry["payload"]
            item = {"source_id": source["id"], "source_title": source["title"], "period": source["period"],
                    "table": spec["name"], "title": spec["title"], "row_count": spec["row_count"],
                    "columns": spec["columns"]}
            if fields := point_fields(spec["columns"]):
                item["point_columns"] = fields
            if not results and representation == "table":
                uri = self.edition_tables[source["id"]][spec["name"]][1]
                item["text_profiles"] = self.component_text_profiles(spec, uri)
            results.append(item)
        return {"components": results, "matching_total": len(candidates),
                "next_offset": offset + len(results) if offset + len(results) < len(candidates) else None}

    @staticmethod
    def component_text_profiles(spec, uri):
        """Show repeated leading labels that can distinguish grains in published tables."""
        if spec["row_count"] > 25000:
            return {}
        fields = [name for name, kind in spec["columns"].items() if kind == "TEXT" and
                  name not in {"id", "locator"} and "json" not in name][:2]
        profiles = {}
        with closing(sqlite3.connect(uri, uri=True)) as db:
            deadline = time.monotonic() + .4
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 500)
            for name in fields:
                field = '"' + name.replace('"', '""') + '"'
                try:
                    rows = db.execute(f'''SELECT substr(value,1,instr(value||' ',' ')-1) AS prefix,
                        COUNT(*) AS frequency, MIN(value) AS example
                        FROM (SELECT substr(trim({field}),1,100) AS value FROM "{spec['name']}")
                        WHERE value <> '' GROUP BY prefix HAVING frequency > 1
                        ORDER BY frequency DESC, prefix LIMIT 6''').fetchall()
                except sqlite3.OperationalError as error:
                    if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                        raise
                    break
                if rows:
                    profiles[name] = [{"prefix": value, "rows": frequency, "example": example}
                                      for value, frequency, example in rows]
        return profiles

    def source_page(self, query="", kind=None, offset=0, page_size=24, affinities=None):
        if type(offset) is not int or offset < 0 or (kind is not None and kind not in SOURCE_TYPES):
            raise KnowledgeError("Use a nonnegative source offset and a registered source type.")
        if query.strip():
            ranked = self.index.find_sources(query, None, kind, affinities)
            matches = [entry["source"] for entry in ranked]
        else:
            matches = [self.sources[key] for key in sorted(self.sources)
                       if has_source_kind(self.sources[key], kind)]
        page = matches[offset:offset + page_size]
        fields = ("id", "title", "type", "publisher", "period", "geography", "description", "table", "entity_keys", "map_key")
        return {"catalogue_total": len(self.sources), "matching_total": len(matches), "offset": offset,
                "next_offset": offset + len(page) if offset + len(page) < len(matches) else None,
                "sources": [{**{k:s[k] for k in fields if k in s}, "operations":self.operations(s),
                             "coverage": manifest_coverage(s), **self.document_coverage(s)} for s in page]}

    @staticmethod
    def operations(source):
        operations = ["inspect_source", "read_source_coverage"]
        if source.get("edition_snapshot", {}).get("tables"):
            operations.append("query_component")
        if source.get("passages"):
            operations.extend(["search_documents", "list_sections", "read_passage"])
        if (any(p.get("page") for p in source.get("passages", [])) or any(
                PAGE_TABLE_FIELDS <= part["columns"].keys() for part in source.get("edition_snapshot", {}).get("tables", []))):
            operations.append("read_page")
        if "records" in source or "table_snapshot" in source:
            operations.append("query_data")
        if source.get("search_fields"):
            operations.append("search_records")
        if source.get("definitions"):
            operations.append("read_definition")
        if source.get("place_fields") or source["type"] == "reference":
            operations.append("resolve_geography")
        if source.get("entity_keys"):
            operations.append("link_records")
        if source.get("map_key"):
            operations.append("map_data")
        if source.get("geometry_snapshot", {}).get("role") == "analytical":
            operations.append("locate_points")
        if source.get("adapter") == "world_bank_wdi" and source.get("series"):
            operations.append("fetch_live")
        return operations

    def passage(self, entry, ledger):
        source = entry["source"]
        p, start, text = entry["payload"]
        page = p.get("page")
        url = source["url"] if not page else f"{source['url'].split('#')[0]}#page={page}"
        data = {"text": text, "page": page, "offset": start, "period": p.get("period", source["period"])}
        if start + len(text) < len(p["text"]):
            data["next_offset"] = start + len(text)
        if "path" in p:
            data.update({k:p[k] for k in ("path","method","previous_locator","next_locator") if k in p})
            if p.get("anchor"):
                url = source["url"].split("#")[0] + "#" + quote(p["anchor"], safe="")
        return ledger.add(source, p["kind"], p["locator"], data, url=url)

    def search_documents(self, query, source_id, ledger, limit=4, affinities=None):
        if source_id:
            self.source(source_id)
        entries = self.index.rank(query, "passage", limit, source_id, affinities=affinities)
        return [self.passage(e, ledger) for e in entries]

    def definition(self, source_id, key, ledger):
        src = self.source(source_id)
        value = src.get("definitions", {}).get(key)
        if value is None:
            raise KnowledgeError("Select a published definition key from inspect_source.")
        document = value if isinstance(value, dict) else {"definition": value}
        original = document.get("original")
        return ledger.add(src, "definition", "Published definition / " + key,
                          {"text": json_text(document), "key": key},
                          url=original if original and https_url(original) else src["url"])

    def list_sections(self, source_id, offset=0, page=None):
        source = self.source(source_id)
        sections = source.get("passages", [])
        if not sections or type(offset) is not int or offset < 0:
            raise KnowledgeError("Select a published text source and nonnegative section offset.")
        if page is not None:
            if type(page) is not int or page < 1:
                raise KnowledgeError("Use a positive physical page number or null.")
            sections = [section for section in sections if section.get("page") == page]
        batch = sections[offset:offset + 16]
        return {"source_id": source_id, **self.document_coverage(source), "matching_sections": len(sections),
                "next_offset": offset + len(batch) if offset + len(batch) < len(sections) else None,
                "sections": [{key: section[key] for key in ("locator", "page", "path") if key in section}
                             for section in batch]}

    def read_passage(self, source_id, locator, offset, ledger):
        source = self.source(source_id)
        passage = next((p for p in source.get("passages", []) if p["locator"] == locator), None)
        if not passage or type(offset) is not int or not 0 <= offset < len(passage["text"]):
            raise KnowledgeError("Choose a published passage locator and a valid character offset.")
        text = passage["text"][offset:offset + 3000]
        return self.passage({"source": source, "payload": (passage, offset, text)}, ledger)

    def page_tables(self, source_id, page, ledger):
        """Keep table-cell values together with the headings and totals on the same PDF page."""
        source = self.source(source_id)
        results = []
        for name, (spec, uri) in self.edition_tables.get(source_id, {}).items():
            if not PAGE_TABLE_FIELDS <= spec["columns"].keys():
                continue
            with closing(sqlite3.connect(uri, uri=True)) as db:
                cells = db.execute(f'SELECT table_locator,table_row,table_column,printed_value FROM "{name}" '
                                   'WHERE pdf_page = ? ORDER BY table_locator,table_row,table_column LIMIT 2001',
                                   (page,)).fetchall()
            if len(cells) > 2000:
                continue
            tables = defaultdict(dict)
            for locator, row, column, value in cells:
                record = tables[locator].setdefault(row, {"printed_row": row})
                record[f"Column {column}"] = value
            for locator, rows in list(tables.items())[:3 - len(results)]:
                indexes = list(rows)
                selected = list(dict.fromkeys([*indexes[:3], *indexes[-4:]]))
                columns = sorted({key for row in selected for key in rows[row] if key != "printed_row"},
                                 key=lambda key: int(key.split()[-1]))
                output = [{"printed_row": row, **{key: rows[row].get(key) for key in columns}} for row in selected]
                while output and len(json_text(output)) > 4500:
                    output.pop(len(output) // 2)
                if not output:
                    continue
                results.append(ledger.add(source, "table_extract", locator, {
                    "rows": output, "page": page, "edition_table": name, "row_count": len(rows),
                    "truncated": len(output) < len(rows),
                    "selection": "First and last published rows in printed column order. Query the edition component for other rows.",
                }, url=f"{source['url'].split('#')[0]}#page={page}"))
            if len(results) >= 3:
                break
        return results

    def search_records(self, query, source_id, ledger, affinities=None):
        if source_id:
            self.source(source_id)
        entries = self.index.rank(query, "record", 5, source_id, affinities=affinities)
        return [ledger.add(e["source"], "source_record", e["payload"]["locator"], e["payload"]) for e in entries]

    def geography(self, name, level, ledger):
        normalized = normalize(name).strip()
        if not normalized:
            raise KnowledgeError("Provide an administrative place name.")
        candidates = []
        for source in self.sources.values():
            fields = source.get("place_fields", ["place"] if source["type"] == "reference" else [])
            if not fields:
                continue
            for row in source["records"]:
                if (any(normalize(row.get(k, "")) == normalized for k in fields)
                        and (not level or normalize(level) == normalize(row.get("level", "")))):
                    candidates.append(ledger.add(source, "source_record", row["locator"], row))
        return candidates[:12]

    def inspect(self, source_id):
        source = self.source(source_id)
        detail = self.describes(source)
        detail["coverage"] = manifest_coverage(source, detail=True)
        if leads := self.derived_data_leads([source_id]):
            detail["derived_data_leads"] = leads
        if originals := self.original_data_leads(source_id):
            detail["original_data_leads"] = originals
        if source["type"] in {"dataset", "reference"}:
            snapshot = source.get("table_snapshot")
            detail["row_count"] = snapshot["row_count"] if snapshot else len(source["records"])
            detail["samples"] = snapshot["samples"] if snapshot else source["records"][:3]
            if self.profiles[source_id]:
                detail["dimension_values"] = self.profiles[source_id]
            detail["relationships"] = [
                {"entity": entity, "source": other["id"], "key": key, "other_key": other["entity_keys"][entity]}
                for entity, key in source.get("entity_keys", {}).items() for other in self.sources.values()
                if other["id"] != source_id and entity in other.get("entity_keys", {})
            ]
        if source.get("passages"):
            detail["pages"] = [
                {"page": p.get("page"), "locator": p["locator"], "characters": len(p["text"])} for p in (source["passages"][:16] if source.get("document_snapshot") else source["passages"])
            ]
        return detail

    def query(self, source_ids, sql, ledger, *, for_map=False):
        if not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 3:
            raise KnowledgeError("Select one to three published tables.")
        sources = [self.source(s) for s in dict.fromkeys(source_ids)]
        if any(s["type"] not in {"dataset", "reference"} for s in sources):
            raise KnowledgeError("SQL uses published structured datasets and reference tables.")
        if len(sources) > 1:
            raise KnowledgeError("Use link_records with a shared registered identifier to join releases.")
        return self._calculate(sources, sql, ledger, sources, for_map=for_map)

    def query_component(self, source_id, table, sql, ledger):
        source = self.source(source_id)
        component = self.edition_tables.get(source_id, {}).get(table)
        if not component:
            raise KnowledgeError("Select a published edition table listed in source coverage.")
        spec, uri = component
        return self._calculate([{"table": table, "columns": spec["columns"]}], sql, ledger, [source],
                               edition=(spec, uri))

    def link_records(self, left_id, right_id, entity, sql, ledger, *, for_map=False):
        left, right = self.source(left_id), self.source(right_id)
        lk, rk = [s.get("entity_keys", {}).get(entity) for s in [left, right]]
        if left_id == right_id or not lk or not rk or lk not in left["columns"] or rk not in right["columns"]:
            raise KnowledgeError("These two releases do not share that registered entity identifier.")
        index = defaultdict(list)
        for row in right["records"]:
            if row[rk] not in ("", None):
                index[row[rk]].append(row)
        left_counts = Counter(r[lk] for r in left["records"] if r[lk] not in ("", None))
        shared = left_counts.keys() & index.keys()
        if any(left_counts[key] > 1 and len(index[key]) > 1 for key in shared):
            raise KnowledgeError("Both sources repeat a shared identifier. A raw join would multiply observations. Aggregate each native table to the intended grain and compare the results separately.")
        pairs = []
        for lrow in left["records"]:
            for rrow in index.get(lrow[lk], ()):
                if len(pairs) >= 20000:
                    raise KnowledgeError("The published identity mapping exceeds the join budget.")
                pairs.append({**{"l_" + k: v for k, v in lrow.items()},
                              **{"r_" + k: v for k, v in rrow.items()}})
        columns = {alias + k: v for alias, source in (("l_", left), ("r_", right))
                   for k, v in source["columns"].items()}
        relation = {"entity": entity, "left": left_id, "left_key": lk, "right": right_id,
                    "right_key": rk, "method": "inner equality on the registered nonempty identifier",
                    "left_total_rows": len(left["records"]), "right_total_rows": len(right["records"]),
                    "matched_pairs": len(pairs), "matched_identifiers": len(shared),
                    "left_unmatched_rows": len(left["records"]) - sum(left_counts[key] for key in shared),
                    "right_unmatched_rows": len(right["records"]) - sum(len(index[key]) for key in shared),
                    "left_missing_keys": sum(r[lk] in (None, "") for r in left["records"]),
                    "right_missing_keys": sum(r[rk] in (None, "") for r in right["records"])}
        for side, release, column in (("left", left, lk), ("right", right, rk)):
            if relation[side + "_unmatched_rows"]:
                examples = []
                for row in release["records"]:
                    if row[column] not in shared:
                        examples.append({"id": row["id"], "identifier": row[column], "locator": row["locator"]})
                        if len(examples) == 4:
                            break
                relation[side + "_unmatched_examples"] = examples
        return self._calculate([{"table": "linked", "columns": columns, "records": pairs}], sql,
                               ledger, [left, right], relation=relation, for_map=for_map)

    def map_data(self, source_id, related_source_id, entity, sql, title, label_field, value_field, scale, ledger):
        ledger.requested_figures.add("map")
        self.boundaries(source_id)
        if scale not in {"linear", "log"}:
            raise KnowledgeError("Select a linear or logarithmic scale.")
        if related_source_id:
            item = self.link_records(source_id, related_source_id, entity, sql, ledger, for_map=True)
        else:
            item = self.query([source_id], sql, ledger, for_map=True)
        if scale == "log" and any(isinstance(v, (int, float)) and v < 0 for v in
                                  (row.get(value_field) for row in item["data"]["rows"])):
            raise KnowledgeError("Logarithmic maps require nonnegative values. Choose a linear scale.")
        figure = ledger.present(item["id"], "map", title, label_field, value_field)
        figure["scale"] = scale
        data = item["data"]
        return {"exhibit": figure, "mapped_rows": len(data["rows"]), "boundary_count": len(self.boundaries(source_id)),
                "evidence_id": item["id"], "sample": data["rows"][:4], "relationship": data.get("relationship"),
                "releases": [{key: version[key] for key in ("source_id", "release", "period")} for version in data["input_releases"]]}

    def locate_points(self, evidence_id, boundary_source_id, latitude_field, longitude_field, ledger):
        from spatial import locate_points

        item = ledger.items.get(evidence_id)
        if not item or not ledger.allowed(item) or item.get("kind") != "calculation":
            raise KnowledgeError("Select a current calculation over published records with coordinate columns.")
        data = item["data"]
        if not data.get("rows") or data.get("truncated") or len(data["rows"]) > 100:
            raise KnowledgeError("Filter to a complete bounded result with point coordinates first.")
        boundary = self.source(boundary_source_id)
        if boundary.get("geometry_snapshot", {}).get("role") != "analytical":
            raise KnowledgeError("Choose a boundary release with published analytical polygons for spatial assignment.")
        rows, counts = locate_points(self.boundaries(boundary_source_id), data["rows"], latitude_field, longitude_field)
        label = next(iter(boundary.get("place_fields", [])), None)
        if label:
            if "boundary_label" in data["rows"][0]:
                raise KnowledgeError("Omit the reserved boundary_label input alias.")
            names = {row[boundary["map_key"]]: row.get(label) for row in boundary.get("records", [])}
            for row in rows:
                row["boundary_label"] = names.get(row["boundary_id"])
        by_source = {record["source_id"]: record for record in data["input_releases"]}
        by_source[boundary_source_id] = {"source_id": boundary_source_id, "release": boundary["release"],
                                         "fingerprint": self.stamps[boundary_source_id], "period": boundary["period"],
                                         "url": boundary["url"]}
        return ledger.add(boundary, "calculation", "Point-in-polygon assignment against a published boundary release",
                          {"rows": rows, "input_releases": list(by_source.values()), "input_records": data.get("input_records", []),
                           "relationship": {"method": "WGS84 point covered by one original polygon; multiple or no hits remain unassigned",
                                            "parent_evidence_id": evidence_id, **counts}, "sql": data.get("sql"), "truncated": False},
                          related_sources=[key for key in by_source if key != boundary_source_id])

    def present_points(self, evidence_id, title, label_field, longitude_field, latitude_field, ledger):
        import math

        ledger.requested_figures.add("map")
        item = ledger.items.get(evidence_id)
        if not item or not ledger.allowed(item) or item.get("kind") != "calculation" or not title.strip():
            raise KnowledgeError("Choose a current query result over published point records and a title.")
        data = item["data"]
        rows = data.get("rows", [])
        if not rows or data.get("truncated") or len(data["input_releases"]) != 1 or len(rows) > 30:
            raise KnowledgeError("Use one complete, scoped point-source query with up to 30 rows. Keep missing locations separate.")
        fields = {"id", label_field, longitude_field, latitude_field}
        if not all(fields <= row.keys() and isinstance(row["id"], str) for row in rows):
            raise KnowledgeError("Return the original id, a label, and both original coordinate columns in each row.")
        source = self.source(data["input_releases"][0]["source_id"])
        pair = (longitude_field, latitude_field)
        if pair not in {("longitude", "latitude"), ("lon", "lat"), ("x_coord", "y_coord")}:
            raise KnowledgeError("Select original longitude/latitude, lon/lat or x_coord/y_coord columns, in that order.")
        published = self._published_point_values(source, data.get("edition_table"), (label_field, *pair),
                                                 [r["id"] for r in rows])
        seen = set()
        for row in rows:
            key = row["id"]
            if key in seen:
                raise KnowledgeError("Show each published point record at most once.")
            seen.add(key)
            label = row[label_field]
            lon, lat = row[longitude_field], row[latitude_field]
            if (not isinstance(label, str) or not label.strip() or
                    not all(type(v) in {int, float} and math.isfinite(v) for v in (lon, lat)) or
                    not -180 <= lon <= 180 or not -90 <= lat <= 90 or published.get(key) != (label, lon, lat)):
                raise KnowledgeError("Every displayed label and coordinate pair must match the original point record. Use a table for unresolved locations.")
        exhibit = {"kind": "map", "representation": "points", "title": title[:160], "label_field": label_field,
                   "longitude_field": longitude_field, "latitude_field": latitude_field,
                   "evidence_id": evidence_id, "point_count": len(rows)}
        ledger.artifacts[(evidence_id, "points", label_field)] = exhibit
        return exhibit

    def _published_point_values(self, source, edition_table, fields, row_ids):
        component = self.edition_tables.get(source["id"], {}).get(edition_table)
        spec, uri = component if component else (source, self.table_files.get(source["id"]))
        geographic_geometry = fields[1:] == ("x_coord", "y_coord")
        selected_fields = (*fields, "geometry_json") if geographic_geometry else fields
        if not set(selected_fields) <= spec.get("columns", {}).keys():
            raise KnowledgeError("The published source does not contain these original label and coordinate fields.")
        if uri:
            table = spec["name"] if component else source["table"]
            columns = ",".join('"' + f.replace('"', '""') + '"' for f in selected_fields)
            slots = ",".join("?" for _ in row_ids)
            with closing(sqlite3.connect(uri, uri=True)) as db:
                records = {key: tuple(values) for key, *values in db.execute(
                    f'SELECT id,{columns} FROM "{table}" WHERE id IN ({slots})', row_ids)}
        else:
            selected = set(row_ids)
            records = {r["id"]: tuple(r.get(f) for f in selected_fields)
                       for r in source.get("records", []) if r["id"] in selected}
        if not geographic_geometry:
            return records
        points = {}
        for key, (label, lon, lat, raw) in records.items():
            try:
                geometry = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                continue
            if not isinstance(geometry, dict) or geometry.get("type") != "Point":
                continue
            coords = geometry.get("coordinates")
            if (isinstance(coords, list) and len(coords) >= 2
                    and all(type(v) in {int, float} for v in (lon, lat, *coords[:2]))
                    and abs(coords[0] - lon) <= 1e-6 and abs(coords[1] - lat) <= 1e-6):
                points[key] = (label, lon, lat)
        return points

    def query_result(self, evidence_id, sql, ledger):
        return self.calculate_results([evidence_id], sql, ledger)

    def calculate_results(self, evidence_ids, sql, ledger):
        if not 1 <= len(evidence_ids) <= 3 or len(set(evidence_ids)) != len(evidence_ids):
            raise KnowledgeError("Choose one to three distinct issued result IDs.")
        parents, tables, sources = [], [], {}
        for index, key in enumerate(evidence_ids, 1):
            item = ledger.items.get(key)
            if not item or item["origin"] != "canon" or not ledger.allowed(item):
                raise KnowledgeError("Select a current calculation or live-series evidence ID.")
            data = item["data"]
            if not data.get("rows") or data.get("truncated"):
                raise KnowledgeError("This result is empty or truncated. Aggregate or filter the original source.")
            if data.get("parent_evidence") or data.get("parent_results"):
                raise KnowledgeError("Recalculate from the original evidence rows for a reproducible operation.")
            rows = data["rows"]
            names = list(rows[0])
            if not all(SQL_NAME.fullmatch(name) for name in names) or any(row.keys() != rows[0].keys() for row in rows):
                raise KnowledgeError("Use uniform rows with simple lowercase column aliases.")
            columns = {}
            for name in names:
                types = {type(row[name]) for row in rows if row[name] is not None}
                # BLOB affinity leaves values in their native SQLite storage class (including mixed text/numbers).
                columns[name] = "INTEGER" if types == {int} else "REAL" if types == {float} else "BLOB"
            alias = "prior_result" if len(evidence_ids) == 1 else f"result_{index}"
            tables.append({"table": alias, "columns": columns, "records": rows})
            parents.append(item)
            ids = [r["source_id"] for r in data.get("input_releases", [])] or [item["source_id"]]
            sources.update((sid, self.source(sid)) for sid in ids)
        return self._calculate(tables, sql, ledger, list(sources.values()), parents=parents)

    def _calculate(self, tables, sql, ledger, sources, parents=(), relation=None, edition=None, for_map=False):
        if not isinstance(sql, str) or not 1 <= len(sql) <= 4000:
            raise KnowledgeError("Provide a single SQL SELECT, up to 4,000 characters.")

        uri = edition[1] if edition else self.table_files.get(tables[0].get("id")) if len(tables) == 1 else None
        conn = sqlite3.connect(uri, uri=True) if uri else sqlite3.connect(":memory:")
        try:
            names = {table["table"] for table in tables}
            if len(names) != len(tables):
                raise KnowledgeError("The selected table names collide.")
            for source in ([] if uri else tables):
                table, columns = source["table"], source["columns"]
                definition = ", ".join(f'"{name}" {kind}' for name, kind in columns.items())
                conn.execute(f'CREATE TABLE "{table}" ({definition})')
                slots = ", ".join("?" for _ in columns)
                conn.executemany(f'INSERT INTO "{table}" VALUES ({slots})', (
                    tuple(row.get(key) for key in columns) for row in source["records"]
                ))
            conn.execute("PRAGMA query_only = ON")
            if uri:
                # Initialize the checked original schema before applying the output column limit.
                conn.execute(f'SELECT 1 FROM "{tables[0]["table"]}" LIMIT 0')
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
            conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 32)
            conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 32)
            conn.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 16)
            conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            # Allow packaged tables to scan on a throttled host while bounding quadratic joins.
            deadline = time.monotonic() + (1.5 if uri else .35)
            checkpoints = 0

            def exceeded():
                nonlocal checkpoints
                checkpoints += 1
                return checkpoints >= 8000 or time.monotonic() >= deadline

            conn.set_progress_handler(exceeded, 500)
            unsupported_function = None

            def authorize(action, first, second, database, context):
                nonlocal unsupported_function
                if action == sqlite3.SQLITE_SELECT:
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_READ and first in names and database in {"main", None}:
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_FUNCTION and second:
                    name = second.lower()
                    if name in SQL_FUNCTIONS:
                        return sqlite3.SQLITE_OK
                    if SQL_NAME.fullmatch(name):
                        unsupported_function = name
                return sqlite3.SQLITE_DENY

            conn.set_authorizer(authorize)
            cursor = conn.execute(sql)
            if not cursor.description:
                raise KnowledgeError("The query must return a result set.")
            columns = [column[0] for column in cursor.description]
            if len(columns) != len(set(columns)):
                raise KnowledgeError("Use distinct output column names.")
            row_limit = 2000 if for_map else 30
            raw_rows = cursor.fetchmany(row_limit + 1)
            if for_map and (len(raw_rows) > row_limit or len(columns) > 8):
                raise KnowledgeError("Map queries must return at most 2,000 rows and eight columns.")
            if any(isinstance(value, bytes) for row in raw_rows for value in row):
                raise KnowledgeError("Binary SQL results are outside the analytical result contract.")
            rows = [dict(zip(columns, row)) for row in raw_rows[:row_limit]]
            if len(json_text(rows)) > (180000 if for_map else 14000):
                raise KnowledgeError("The result is too large. Select fewer rows or columns.")
        except (sqlite3.Error, OverflowError, ValueError) as error:
            if isinstance(error, KnowledgeError):
                raise
            if unsupported_function:
                raise KnowledgeError(f"SQL function {unsupported_function} is unavailable. Use a supported SQLite "
                                     "aggregate or return the grouped values as separate rows.") from None
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise KnowledgeError("SQL exceeded its execution time. Filter or aggregate the input before comparing rows.") from None
            raise KnowledgeError("SQL was rejected or could not finish within its limits. Check the table, columns and SQL.") from None
        finally:
            conn.close()

        releases = [
            {"source_id": s["id"], "release": s["release"], "period": s["period"],
             "release_id": s.get("release_id"), "fingerprint": self.stamps[s["id"]], "table": s.get("table"), "record_count": len(s["records"]) if "records" in s else s.get("table_snapshot", {}).get("row_count"),
             "url": s["url"]}
            for s in sources
        ]
        row_ids = {row[key] for row in rows for key in ("id", "l_id", "r_id") if isinstance(row.get(key), str)}
        input_locations = [
            {"source_id": s["id"], "id": row["id"], "locator": row["locator"]}
            for s in sources for row in s.get("records", []) if row["id"] in row_ids
        ]
        for source in sources:
            if source["id"] in self.table_files:
                locations = input_records(self.table_files[source["id"]], source["table"], row_ids)
                input_locations.extend({"source_id": source["id"], "id": key, "locator": locator}
                                       for key, locator in locations)
        derivation = {"relationship": relation} if relation else {}
        if edition:
            spec, uri = edition
            release = releases[0]
            release.update(table=spec["name"], record_count=spec["row_count"], component_checksum=spec["sha256"])
            input_locations = [{"source_id": release["source_id"], "id": key, "locator": loc}
                               for key, loc in input_records(uri, spec["name"], row_ids)]
            derivation["edition_table"] = spec["name"]
        if parents:
            provenance = [{key: parent[key] for key in ("id", "source_id", "release", "locator", "url", "kind", "data")}
                          for parent in parents]
            if len(parents) == 1:
                derivation["parent_evidence"] = provenance[0]
            else:
                derivation["parent_results"] = {table["table"]: parent for table, parent in zip(tables, provenance)}
        return ledger.add(sources[0], "calculation", "Reproducible SQL over approved release snapshots", {
            "sql": sql, "input_releases": releases, "input_records": input_locations,
            "rows": rows, "truncated": len(raw_rows) > row_limit, **({"map_rows": len(rows)} if for_map else {}), **derivation,
        }, related_sources=[s["id"] for s in sources[1:]])

    async def live(self, source_id, series_code, start_year, end_year, ledger, client: httpx.AsyncClient):
        source = self.source(source_id)
        if source["type"] != "live" or source.get("adapter") != "world_bank_wdi":
            raise KnowledgeError("This source has no enabled live connector.")
        if series_code not in source["series"]:
            raise KnowledgeError("The indicator is outside this published connection's coverage.")
        if (type(start_year) is not int or type(end_year) is not int
                or not 1960 <= start_year <= end_year <= date.today().year + 1
                or end_year - start_year > 25):
            raise KnowledgeError("Specify an inclusive year range spanning at most 26 observations.")
        country = source["country_code"]
        series = source["series"][series_code]
        endpoint = f"https://api.worldbank.org/v2/country/{country}/indicator/{series_code}"
        try:
            response = await client.get(endpoint, params={
                "format": "json", "date": f"{start_year}:{end_year}", "per_page": 30,
            }, timeout=8.0, follow_redirects=False)
            response.raise_for_status()
            if len(response.content) > 100000:
                raise ValueError("Upstream body too large")
            metadata, values = response.json()
            if not isinstance(values, list) or not isinstance(metadata, dict):
                raise ValueError("Unexpected upstream response")
            rows = []
            for row in values:
                year = int(row["date"])
                if (row["countryiso3code"] != country or row["indicator"]["id"] != series_code
                        or not start_year <= year <= end_year):
                    raise ValueError("Upstream response outside requested scope")
                value = row["value"]
                if value is not None and type(value) not in {int, float}:
                    raise ValueError("Unexpected observation type")
                rows.append({"year": year, "value": value})
        except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError):
            raise KnowledgeError("The approved live API did not return usable observations for this request.") from None
        return ledger.add(source, "live_observations", f"WDI {country} · {series_code} · {start_year}–{end_year}", {
            "series": series_code, "label": series["label"], "unit": series["unit"], "rows": rows,
            "country": country, "provider_last_updated": metadata.get("lastupdated"),
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
        }, url=str(response.request.url))

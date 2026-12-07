"""Generate a compare-and-swap publication transaction for staged V3.1 editions."""

import argparse
import json
from pathlib import Path


def generate(staged, pointers):
    known = {row["source_id"]:row for row in json.loads(pointers.read_text())}
    rows = []
    for path in sorted(staged.glob("*.json")):
        m = json.loads(path.read_text())
        key = m["id"]
        if key not in known or key != path.stem or "edition_snapshot" not in m:
            raise ValueError(f"{path.name} is not a staged upgrade of an active edition")
        prior = known[key]
        rows.append({"source_id": key, "expected_version": prior["version_id"],
                     "expected_revision": prior["revision"], "manifest": m})
    if not rows:
        raise ValueError("No qualified edition upgrades")
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    delimiter = "$mkh_edition_input$"
    if delimiter in payload:
        raise ValueError("Payload contains the SQL delimiter")
    return f"""BEGIN;
CREATE TEMP TABLE mkh_edition_wave(
  source_id text PRIMARY KEY, expected_version uuid, expected_revision uuid, manifest jsonb
) ON COMMIT DROP;
INSERT INTO mkh_edition_wave
SELECT * FROM jsonb_to_recordset({delimiter}{payload}{delimiter}::jsonb)
  AS input(source_id text, expected_version uuid, expected_revision uuid, manifest jsonb);
DO $mkh_edition_guard$
BEGIN
  PERFORM p.source_id FROM public.mkh_v31_publications p
    JOIN mkh_edition_wave w USING (source_id) ORDER BY p.source_id FOR UPDATE OF p;
  IF EXISTS (
    SELECT 1 FROM mkh_edition_wave w
    LEFT JOIN public.mkh_v31_publications p USING (source_id)
    LEFT JOIN public.mkh_v31_source_versions previous ON previous.id = p.version_id
    WHERE p.status IS DISTINCT FROM 'published'
      OR (previous.manifest IS DISTINCT FROM w.manifest AND
          (p.version_id IS DISTINCT FROM w.expected_version OR p.revision IS DISTINCT FROM w.expected_revision
            OR previous.manifest->>'upstream_checksum' IS DISTINCT FROM w.manifest->>'upstream_checksum'))
  ) THEN RAISE EXCEPTION 'V3.1 publication pointers changed during qualification'; END IF;
  INSERT INTO public.mkh_v31_source_versions (source_id, release, manifest)
    SELECT source_id, manifest->>'release', manifest FROM mkh_edition_wave
    ON CONFLICT (source_id, release) DO NOTHING;
  IF EXISTS (
    SELECT 1 FROM mkh_edition_wave w JOIN public.mkh_v31_source_versions v
      ON v.source_id = w.source_id AND v.release = w.manifest->>'release'
    WHERE v.manifest IS DISTINCT FROM w.manifest
  ) THEN RAISE EXCEPTION 'V3.1 immutable release ID collision'; END IF;
  UPDATE public.mkh_v31_publications p SET version_id=v.id, revision=gen_random_uuid()
    FROM mkh_edition_wave w JOIN public.mkh_v31_source_versions v
      ON v.source_id=w.source_id AND v.release=w.manifest->>'release'
    WHERE p.source_id=w.source_id AND p.version_id IS DISTINCT FROM v.id;
END; $mkh_edition_guard$;
SELECT COUNT(*) AS verified_active_editions
  FROM mkh_edition_wave w JOIN public.mkh_v31_publications p USING (source_id)
  JOIN public.mkh_v31_source_versions v ON v.id=p.version_id
  WHERE p.status='published' AND v.manifest=w.manifest;
COMMIT;
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("staged", type=Path)
    parser.add_argument("pointers", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(generate(args.staged, args.pointers))

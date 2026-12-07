"""Qualify every active manifest against a local review inbox and stage eligible editions.

Each inbox directory is named by source ID and contains a receipt.json, the original named
by its original_filename, and terms bytes. Approval applies to the matched upstream edition
only. A prior active manifest is retained when the new original cannot be qualified.
"""
import argparse
import csv
import json
from pathlib import Path
import subprocess

from build_edition import build_edition


def run(manifests, inbox, canon, output):
    active = json.loads(manifests.read_text())
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Choose a fresh output directory for the qualification run")
    by_id = {s["id"]: s for s in active}
    if len(by_id) != len(active):
        raise ValueError("Duplicate current source ID")
    report = []
    for key, source in sorted(by_id.items()):
        review = inbox / key / "receipt.json"
        if not review.is_file():
            scope = "metadata_only" if source["type"] == "metadata" else "retained"
            report.append((key, source["release"], scope,
                           "No additional verified original and whole-work receipt were submitted"))
            continue
        try:
            receipt = json.loads(review.read_text())
            filename = receipt["original_filename"]
            if Path(filename).name != filename:
                raise ValueError("Invalid reviewed original name")
            result = build_edition(source, filename, (review.parent / filename).read_bytes(),
                                   receipt, (review.parent / "terms").read_bytes(), canon)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            report.append((key, source["release"], "retained", str(error)[:350]))
            continue
        (output / (key + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        bundle = result["edition_snapshot"]
        outcome = "partial" if bundle["gaps"] else "complete"
        report.append((key, result["release"], outcome, " | ".join(bundle["gaps"][:2])))
    with (output / "dispositions.csv").open("w", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["source_id", "release", "outcome", "reason"])
        writer.writerows(report)
    for outcome in ("complete", "partial", "retained", "metadata_only"):
        print(outcome, sum(row[2] == outcome for row in report), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifests", "inbox", "canon", "output"):
        parser.add_argument(name, type=Path)
    run(**vars(parser.parse_args()))

#!/usr/bin/env python3
"""Validate data/*.json against schema/higle/higle-day.schema.json (plus a few extra integrity checks).

Usage: python scripts/validate_data.py [--data-dir data] [--require-all]
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

from image_licenses import commons_title

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schema" / "higle" / "higle-day.schema.json"
LEAP_YEAR = 2024
MIN_FACTS = 3
MAX_EXTRACT_PARAGRAPHS = 3


def validate_enrichment(doc: dict) -> list[str]:
    errors = []
    for item in doc["items"]:
        extract = item.get("extract")
        if not extract:
            continue
        if item.get("popularity") is None:
            errors.append(f"{item['id']}: extract without popularity")
        if extract.strip() == item["summary"].strip():
            errors.append(f"{item['id']}: extract equals summary")
        paragraphs = extract.split("\n\n")
        if len(paragraphs) > MAX_EXTRACT_PARAGRAPHS or any(not p.strip() or "\n" in p for p in paragraphs):
            errors.append(f"{item['id']}: extract must be 1-{MAX_EXTRACT_PARAGRAPHS} paragraphs separated by a blank line")
        if extract.rstrip()[-1] not in ".!?\"'”’)":
            errors.append(f"{item['id']}: extract does not end with a complete sentence")
    return errors


def expected_keys() -> list[str]:
    return [
        f"{m:02d}-{d:02d}"
        for m in range(1, 13)
        for d in range(1, calendar.monthrange(LEAP_YEAR, m)[1] + 1)
    ]


def validate_facts(doc: dict) -> list[str]:
    errors = []
    facts = doc.get("did_you_know")
    if facts is None:
        return ["missing did_you_know (run: python scripts/pipeline.py --mode dyk)"]
    if len(facts) < MIN_FACTS:
        errors.append(f"did_you_know has {len(facts)} facts, expected {MIN_FACTS}-5")
    if len({f["id"] for f in facts}) != len(facts):
        errors.append("duplicate did_you_know ids")
    for fact in facts:
        if not fact["id"].startswith(f"dyk-{doc['date']}-"):
            errors.append(f"{fact['id']}: id does not match date {doc['date']}")
        if fact["image_url"] and (commons_title(fact["image_url"]) is None or not fact.get("image_credit")):
            errors.append(f"{fact['id']}: image_url must be a Commons file with image_credit")
        if not fact["image_url"] and fact.get("image_credit"):
            errors.append(f"{fact['id']}: image_credit without image_url")
    return errors


def validate_file(path: Path, validator: Draft202012Validator) -> list[str]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"not valid JSON: {exc}"]
    errors = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message[:160]}"
        for e in sorted(validator.iter_errors(doc), key=lambda e: list(map(str, e.absolute_path)))
    ]
    if errors:
        return errors
    if doc["date"] != path.stem:
        errors.append(f"date {doc['date']!r} does not match file name {path.name}")
    for key in ("license", "attribution", "sources", "modifications"):
        if not doc.get(key):
            errors.append(f"missing legal block {key!r} (run: python scripts/pipeline.py --mode annotate)")
    for item in doc["items"]:
        if item["image_url"] and (commons_title(item["image_url"]) is None or not item.get("image_credit")):
            errors.append(f"{item['id']}: image_url must be a Commons file with image_credit")
        if not item["image_url"] and item.get("image_credit"):
            errors.append(f"{item['id']}: image_credit without image_url")
        if not item["source_url"]:
            errors.append(f"{item['id']}: missing source_url")
    ids = [item["id"] for item in doc["items"]]
    if len(ids) != len(set(ids)):
        errors.append("duplicate item ids")
    errors.extend(validate_facts(doc))
    errors.extend(validate_enrichment(doc))
    if not doc["items"]:
        errors.append("items is empty")
    elif len(doc["items"]) >= 3 and sum(i["is_featured"] for i in doc["items"]) < 3:
        errors.append("fewer than 3 featured items")
    return errors


def validate_manifest(data_dir: Path, day_files: list[Path]) -> list[str]:
    path = data_dir / "manifest.json"
    if not path.exists():
        return ["manifest.json is missing"] if day_files else []
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"manifest.json: not valid JSON: {exc}"]
    errors = []
    for key in ("generated_at", "total_days", "schema_version", "days", "license", "attribution", "sources"):
        if key not in manifest:
            errors.append(f"manifest.json: missing {key!r}")
    if errors:
        return errors
    if manifest["total_days"] != len(day_files) or len(manifest["days"]) != len(day_files):
        errors.append(f"manifest.json: total_days={manifest['total_days']} but {len(day_files)} day files exist")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--require-all", action="store_true", help="fail unless all 366 day files exist")
    args = ap.parse_args(argv)

    validator = Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    files = sorted(args.data_dir.glob("[0-1][0-9]-[0-3][0-9].json"))
    failures = 0
    for path in files:
        for error in validate_file(path, validator):
            failures += 1
            print(f"FAIL {path.name}: {error}")
    for error in validate_manifest(args.data_dir, files):
        failures += 1
        print(f"FAIL {error}")
    if args.require_all:
        missing = sorted(set(expected_keys()) - {p.stem for p in files})
        if missing:
            failures += len(missing)
            print(f"FAIL missing {len(missing)} day files: {', '.join(missing)}")

    print(f"validated {len(files)} day files: {'OK' if not failures else f'{failures} problem(s)'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

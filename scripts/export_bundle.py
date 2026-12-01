#!/usr/bin/env python3
"""Zip data/*.json (day files + manifest) into a bundle for the app's assets/data/ folder.

Usage: python scripts/export_bundle.py [--data-dir data] [--output higle-offline-bundle.zip] [--top-extracts N]

--top-extracts N writes the trimmed offline variant: ``items[].extract`` is kept only for the N most popular items of
each day (everything else is unchanged), so the app's bundled copy stays small while the CDN serves the full files.
Without it every file is copied as is.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

from extracts import select_top

ROOT = Path(__file__).resolve().parent.parent


def trim_extracts(doc: dict[str, Any], keep: int) -> dict[str, Any]:
    """Copy of a day file with ``extract`` only on the ``keep`` most popular items."""
    kept = {item["id"] for item in select_top([i for i in doc.get("items", []) if i.get("extract")], keep)}
    trimmed = dict(doc)
    trimmed["items"] = [
        {k: v for k, v in item.items() if k != "extract" or item["id"] in kept} for item in doc.get("items", [])
    ]
    return trimmed


def trim_manifest(manifest: dict[str, Any], days: dict[str, dict[str, Any]]) -> dict[str, Any]:
    trimmed = dict(manifest)
    trimmed["days"] = {
        key: {**entry, "extract_count": sum(1 for i in days[key]["items"] if i.get("extract"))} if key in days else entry
        for key, entry in manifest.get("days", {}).items()
    }
    return trimmed


def dump(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--output", type=Path, default=ROOT / "higle-offline-bundle.zip")
    ap.add_argument("--top-extracts", type=int, default=None, metavar="N", help="keep extract only on the N most popular items per day")
    args = ap.parse_args(argv)

    files = sorted(args.data_dir.glob("*.json"))
    if not files:
        print(f"no JSON files in {args.data_dir}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(args.output, "w", zipfile.ZIP_DEFLATED) as bundle:
        if args.top_extracts is None:
            for path in files:
                bundle.write(path, arcname=path.name)
        else:
            days: dict[str, dict[str, Any]] = {}
            for path in files:
                if path.name != "manifest.json":
                    days[path.stem] = trim_extracts(json.loads(path.read_text(encoding="utf-8")), args.top_extracts)
                    bundle.writestr(path.name, dump(days[path.stem]))
            manifest = args.data_dir / "manifest.json"
            if manifest.exists():
                bundle.writestr("manifest.json", dump(trim_manifest(json.loads(manifest.read_text(encoding="utf-8")), days)))
    print(f"wrote {args.output} ({len(files)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Precompute function details/descriptions for the MySQL demo portal.

The portal must not call an LLM while a user opens a function.  This script
resolves source-located functions from retained MySQL incidents, extracts
their source excerpts locally, and batch-generates the missing AI descriptions
into ``results/function_descriptions.json``.  Missing entries simply fall back
to the source excerpt at request time.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from function_descriptions import (_load_cache, _now, _request_description,
                                   _save_cache, _source_hash, MODEL)
from function_locations import (describe_function, load_index, location_for_symbol,
                                source_root)


def collect_names(incident_root: Path):
    names = set()
    for path in sorted(incident_root.glob("*/anomaly/sysinsight_source_detection_result.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for row in (payload.get("source_compare") or {}).get("key_functions") or []:
            if isinstance(row, dict):
                name = row.get("Function")
            elif isinstance(row, (list, tuple)) and row:
                name = row[0]
            else:
                name = row
            if isinstance(name, str) and name:
                names.add(name)
    return sorted(names)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incidents", default="/root/new/monitoring/data/mysql_demo_service/incidents")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dbms", default="mysql")
    parser.add_argument("--source-root", default="")
    args = parser.parse_args()

    root = source_root(args.source_root, dbms=args.dbms)
    if root is None:
        raise SystemExit("MySQL source tree is not available")
    index = load_index(root, dbms=args.dbms)
    cache = _load_cache()
    functions = cache.setdefault("functions", {})
    names = collect_names(Path(args.incidents))
    if args.limit:
        names = names[:args.limit]

    jobs = []
    for name in names:
        location, _ = location_for_symbol(index, name)
        if not location:
            continue
        details = describe_function(name, index, root=root)
        if not details or details.get("description"):
            continue
        source_hash = _source_hash(name, details)
        cached = functions.get(name)
        if isinstance(cached, dict) and cached.get("sourceHash") == source_hash:
            continue
        jobs.append((name, details, source_hash))

    print("candidates={} pending={}".format(len(names), len(jobs)), flush=True)
    lock = threading.Lock()
    completed = 0

    def generate(job):
        name, details, source_hash = job
        return name, details, source_hash, _request_description(name, details)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(generate, job) for job in jobs]
        for future in concurrent.futures.as_completed(futures):
            try:
                name, details, source_hash, generated = future.result()
            except Exception as exc:
                print("FAILED", exc, flush=True)
                continue
            completed += 1
            if generated:
                with lock:
                    functions[name] = {
                        "zh": generated.get("zh"),
                        "en": generated.get("en"),
                        "model": generated.get("model") or MODEL,
                        "sourceHash": source_hash,
                        "generatedAt": _now(),
                    }
            if completed % 10 == 0:
                cache["schemaVersion"] = 1
                cache["model"] = MODEL
                _save_cache(cache)
                print("progress {}/{}".format(completed, len(jobs)), flush=True)
    cache["schemaVersion"] = 1
    cache["model"] = MODEL
    _save_cache(cache)
    print("DONE generated={} total_jobs={} cache_entries={}".format(
        completed, len(jobs), len(functions)), flush=True)


if __name__ == "__main__":
    main()

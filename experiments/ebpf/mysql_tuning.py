"""Map MySQL eBPF function snapshots to a bounded tuning plan.

The adapter is deliberately small: it ranks observed DBMS functions, requires
a diagnostic function-to-knob match, and returns a candidate only when the
observed evidence supports it.  It does not invent a value for a knob; the
caller supplies the candidate configuration, which is then applied by the
normal controlled configuration path.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping

from .mysql_catalog import LOW_LEVEL

KNOB_BY_FUNCTION = {
    "log_buffer_flush_to_disk": "innodb_redo_log_capacity",
    "log_write_up_to": "innodb_redo_log_capacity",
    "log_free_check_wait": "innodb_redo_log_capacity",
    "log_writer_wait_on_checkpoint": "innodb_redo_log_capacity",
    "log_files_wait_for_next_file_available": "innodb_redo_log_capacity",
    "buf_flush_do_batch": "innodb_redo_log_capacity",
}


def _interval(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return value.get("interval") or value.get("cumulative") or {}


def rank_functions(snapshot: Mapping[str, Any], limit: int = 8) -> List[Dict[str, Any]]:
    """Rank observed functions by interval work, excluding low-level helpers."""
    ranked = []
    for name, value in (snapshot.get("functions") or {}).items():
        if name in LOW_LEVEL or name not in KNOB_BY_FUNCTION:
            continue
        delta = _interval(value)
        calls = int(delta.get("calls") or 0)
        duration = int(delta.get("duration_ns") or 0)
        if calls <= 0 and duration <= 0:
            continue
        ranked.append({"function": name, "calls": calls, "duration_ns": duration,
                       "score": duration + calls * 1_000_000})
    ranked.sort(key=lambda item: (item["score"], item["function"]), reverse=True)
    return ranked[:limit]


def diagnose(snapshot: Mapping[str, Any], candidate: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    """Return a tuning plan only when a mapped DBMS function is observed."""
    ranked = rank_functions(snapshot)
    knobs = []
    for item in ranked:
        knob = KNOB_BY_FUNCTION[item["function"]]
        if knob not in knobs:
            knobs.append(knob)
    result: Dict[str, Any] = {
        "status": "insufficient_evidence" if not ranked else "completed",
        "hotFunctions": ranked,
        "matchedKnobs": knobs,
        "candidate": {},
        "accounting": "interval function work; low-level record-access helpers excluded",
    }
    if ranked and candidate:
        selected = {str(key): value for key, value in candidate.items()
                    if str(key) in knobs}
        if selected:
            result["candidate"] = selected
            result["status"] = "candidate_ready"
    return result


def load_snapshots(path: Path) -> List[Dict[str, Any]]:
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("type") == "function_snapshot":
            rows.append(record)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="Map a MySQL eBPF snapshot to a tuning plan")
    parser.add_argument("--input", required=True, help="events.jsonl from the MySQL collector")
    parser.add_argument("--candidate", default="", help="JSON object of candidate values")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    snapshots = load_snapshots(Path(args.input))
    if not snapshots:
        raise SystemExit("no function_snapshot records found")
    candidate = json.loads(args.candidate) if args.candidate else None
    plan = diagnose(snapshots[-1], candidate)
    Path(args.output).write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(plan, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

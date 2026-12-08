"""Versioned, read-only presentation model for the English KeenInsight UI.

The existing bridge remains the source of truth.  Supplementary evidence is
captured at completion so file cleanup cannot silently erase a result's meaning.
Unknown measurements stay null; never manufacture flamegraphs or confidence.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re
import socket
import threading
import time

from function_descriptions import describe_if_missing
from function_locations import (canonical_symbol, describe_function, load_index as load_function_locations,
                                location_for_symbol, missing_symbol_scope, source_root as function_source_root)

try:
    from lab_controller import _tpcc_comparison as _lab_tps_comparison
    from lab_controller import _tpcc_tps_summary as _lab_tps_summary
except Exception:
    _lab_tps_comparison = None
    _lab_tps_summary = None

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
VERSION = "keeninsight.ui.v1"
HOST_METRIC_KEYS = ("cpu_percent", "memory_used_percent", "disk_read_bytes_per_second",
                    "disk_write_bytes_per_second", "load1")
DATABASE_METRIC_KEYS = ("transactions_committed", "transactions_rolled_back", "tuples_returned",
                        "tuples_fetched", "blocks_read", "blocks_hit", "temporary_files",
                        "temporary_bytes", "locks", "database_size_bytes")
CATEGORIES = {
    "hosts": ("host-list.html", "Host identity, database, cluster, collection health"),
    "alerts": ("alert-list.html", "Alert trigger, raw state, diagnosis, apply/retest/restore evidence"),
    "profiles": ("alert-detail.html", "Differential profiling, SHAP, hot functions, runtime call chains"),
    "alertRules": ("alert-rules.html", "Actual loaded Prometheus alert expression and state"),
    "code": ("code-source.html", "Versioned database function/parameter/source-line associations"),
    "manual": ("manual.html", "Parameter descriptions, unit, context, defaults and limits"),
}

# Function Analysis consolidation.  Parent frames are useful context in a
# folded perf stack, but they are not independent causes: their samples already
# include their children.  These are the command/entry wrappers removed from
# the selected evidence chains (the raw function list remains available).
CODE_PARENT_FUNCTIONS = frozenset({
    "do_command", "dispatch_command", "dispatch_sql_command", "mysql_execute_command",
    "Sql_cmd_dml::execute", "Sql_cmd_dml::execute_inner",
    "Sql_cmd_update::execute_inner", "Sql_cmd_update::update_single_table",
    "Query_expression::execute", "Query_expression::optimize", "Query_block::optimize",
})
CODE_PARAMETER_HINTS = {
    "innodb_buffer_pool_size": {
        "planner": ["buf_LRU_get_free_block", "buf_flush_sync_all_buf_pools",
                    "buf_read_page_background"],
        "execution": ["buf_page_get_gen", "Buf_fetch<Buf_fetch_normal>::single_page",
                      "buf_read_page_background", "buf_flush_do_batch", "buf_LRU_free_page",
                      "ha_innobase::index_read", "row_search_mvcc"],
    },
    "read_rnd_buffer_size": {
        "planner": ["JOIN::optimize", "JOIN::make_join_plan", "JOIN::estimate_rowcount",
                    "check_quick_select", "get_key_scans_params"],
        "execution": ["IndexRangeScanIterator::Read", "handler::ha_multi_range_read_next",
                      "handler::multi_range_read_next", "ha_innobase::read_range_first",
                      "handler::read_range_first", "handler::ha_index_read_map",
                      "ha_innobase::index_read", "row_search_mvcc",
                      "btr_cur_search_to_nth_level"],
    },
    "join_buffer_size": {
        "planner": ["JOIN::optimize", "JOIN::make_join_plan", "CreateIteratorFromAccessPath"],
        "execution": ["NestedLoopIterator::Read", "EQRefIterator::Read",
                      "CreateIteratorFromAccessPath", "IndexRangeScanIterator::Read"],
    },
    "innodb_redo_log_capacity": {
        "planner": ["log_free_check_wait", "log_writer_wait_on_checkpoint",
                    "log_files_wait_for_next_file_available", "log_write_up_to"],
        "execution": ["buf_flush_do_batch", "Adaptive_flush::page_recommendation",
                      "log_writer", "log_flusher", "log_buffer_reserve",
                      "os_file_write_func", "fsync"],
    },
    "max_connections": {
        "planner": ["Per_thread_connection_handler::block_until_new_connection"],
        "execution": ["Per_thread_connection_handler::block_until_new_connection",
                      "do_command"],
    },
}
CODE_PRIMARY_PARAMETER_PRIORITY = (
    "innodb_buffer_pool_size",
)

CODE_ROLLBACK_RE = re.compile(r"(?:^|::|_)(?:trx_roll|rollback|undo|roll_)|MYSQL_BIN_LOG::rollback", re.I)
CODE_EXPLICIT_SYSTEM_FRAMES = frozenset({
    "connection", "start_thread", "pfs_set_thread_vc", "MYSQLparse",
    "MYSQLlex", "__libc_start_main", "entry_SYSCALL_64_after_hwframe",
    "do_syscall_64", "schedule", "__sched_text_start", "ib_pg_flush_co",
})


_PARAMETER_SEMANTICS_CACHE = None


def offline_parameter_semantics():
    """Load the tracked offline parameter-mechanism knowledge base."""

    global _PARAMETER_SEMANTICS_CACHE
    if _PARAMETER_SEMANTICS_CACHE is None:
        try:
            payload = json.loads((ROOT / "mysql_parameter_semantics.json").read_text(encoding="utf-8"))
            _PARAMETER_SEMANTICS_CACHE = payload.get("parameters", {})
        except (OSError, ValueError):
            _PARAMETER_SEMANTICS_CACHE = {}
    return _PARAMETER_SEMANTICS_CACHE

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def decode(value, default=None):
    if value is None:
        return default
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def clean(value):
    """Redact secrets even if a worker error embeds a header/configuration."""
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()
                if not re.search(r"api[_-]?key|authorization|password|secret|access[_-]?token", str(k), re.I)}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"\bsk-[A-Za-z0-9_-]+", "[redacted]", value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def hot_functions_from_source(source):
    """Build the Function Analysis list from retained evidence.

    Used when differential profiling was not stored (for example an incident
    interrupted before candidate validation).  Only function names that already
    appear in perf call chains or source associations are returned; nothing is
    invented or borrowed from another incident.
    """
    if not isinstance(source, dict):
        return []
    totals = {}
    order = []
    for chain in source.get("runtime_call_chains") or []:
        if not isinstance(chain, dict):
            continue
        try:
            weight = float(chain.get("samples") or 0)
        except (TypeError, ValueError):
            weight = 0.0
        for name in chain.get("matched_key_functions") or []:
            name = str(name or "")
            if not name:
                continue
            if name not in totals:
                order.append(name)
                totals[name] = 0.0
            totals[name] += weight
    values = [{"Function": name, "Samples": totals[name], "Evidence": "runtime_call_chain"}
              for name in order]
    seen = set(order)
    for item in source.get("static_parameter_evidence") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("function") or "")
        if name and name not in seen:
            seen.add(name)
            values.append({"Function": name, "Evidence": "source_association"})
    return values


def init_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS keeninsight_evidence (
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(entity_type, entity_id)
        );
        CREATE INDEX IF NOT EXISTS keeninsight_evidence_age
            ON keeninsight_evidence(captured_at);
    """)


def capture(conn, entity_type, entity_id, payload, captured_at=None):
    conn.execute("""INSERT INTO keeninsight_evidence VALUES(?,?,?,?,?)
        ON CONFLICT(entity_type,entity_id) DO UPDATE SET
        schema_version=excluded.schema_version,captured_at=excluded.captured_at,
        payload_json=excluded.payload_json""",
        (entity_type, entity_id, VERSION, captured_at or now(), json.dumps(clean(payload), ensure_ascii=False)))


def load_json(path, default=None):
    try:
        path = Path(path)
        if path.is_file() and path.stat().st_size <= 4 * 1024 * 1024:
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        pass
    return default


def incident_evidence(directory, result):
    directory = Path(directory)
    # Only fixed artifact names; no path supplied by the browser is used.
    payload = load_json(directory / "sysinsight_input.json", {})
    chain = (result or {}).get("live_chain") or load_json(directory / "live_chain_result.json", {})
    if isinstance(chain.get("result"), dict):
        chain = chain["result"]
    return {"evidenceVersion": 2, "input": payload, "live_chain": chain, "result": result or {},
            "backendSnapshot": load_json(directory / "backend_snapshot.json", {}),
            "perfCapture": load_json(directory / "perf_capture.json", {}),
            "progress": load_json(directory / "workflow_progress.json", {}),
            "shap_analysis": load_json(directory / "shap_analysis.json", {}),
            "prometheusCapture": load_json(directory / "prometheus_capture.json", {}),
            "llm": load_json(directory / "sysinsight_api/result.json", {})}


def duration_ms(start, end):
    try:
        return round((dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)).total_seconds() * 1000, 3)
    except (TypeError, ValueError):
        return None


_DURATION_UNITS = {
    "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0,
    "d": 86400.0, "w": 604800.0, "y": 31536000.0,
}


def duration_seconds(value):
    """Parse a Prometheus rule duration into seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(round(float(value))))
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return max(0, int(round(float(text))))
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w|y)", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None
    return max(0, int(round(sum(float(number) * _DURATION_UNITS[unit]
                               for number, unit in parts))))


def prune(conn, cutoff):
    # Active alert workflows retain their supporting evidence.
    conn.execute("""DELETE FROM keeninsight_evidence WHERE captured_at < ?
        AND NOT (entity_type='alert' AND entity_id IN
            (SELECT incident_id FROM incidents WHERE status IN ('queued','running')))
        """, (cutoff,))


class KeenInsightPortal:
    def __init__(self, bridge):
        self.bridge = bridge
        self.store = bridge.store
        self._cache = {}
        self._cache_lock = threading.Lock()
        self._host_metrics_cache = None
        self._function_locations = None
        self._function_locations_root = None
        self._function_locations_lock = threading.Lock()
        self._backfill()

    def _backfill(self):
        """Bounded, idempotent migration of retained historical evidence."""
        with self.store._lock, self.store._connection() as conn:
            incidents = conn.execute("""SELECT i.*,e.payload_json AS retained_evidence FROM incidents i
                LEFT JOIN keeninsight_evidence e ON e.entity_type='alert' AND e.entity_id=i.incident_id
                WHERE e.entity_id IS NULL OR json_extract(e.payload_json,'$.evidenceVersion') IS NULL
                ORDER BY i.started_at DESC LIMIT 500""").fetchall()
            for row in incidents:
                old = decode(row['retained_evidence'], {})
                fresh = incident_evidence(row["directory"] or ROOT, decode(row["sysinsight_json"], {}))
                merged = {**old, **{key: value for key, value in fresh.items() if value or key not in old}}
                capture(conn, "alert", row["incident_id"], merged, row["finished_at"] or row["started_at"])

    def _rows(self, sql, params=()):
        with self.store._connection() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def _evidence(self, category, identity):
        rows = self._rows("SELECT payload_json FROM keeninsight_evidence WHERE entity_type=? AND entity_id=?",
                          (category, identity))
        return decode(rows[0]["payload_json"], {}) if rows else {}

    def schema(self):
        return {"schemaVersion": VERSION, "categories": [
            {"name": key, "page": page, "description": desc,
             "storage": {"profiles": "keeninsight_evidence",
                         "hosts": "runtime host identity",
                         "alerts": "incidents + keeninsight_evidence"}.get(
                             key, "versioned repository assets")}
            for key, (page, desc) in CATEGORIES.items()],
            "retention": {"runtimeHours": 168, "activeEvidenceRetained": True,
                          "referenceAssets": "version controlled"},
            "unknownMeasurements": None,
            "alertFields": ["id", "time", "host", "cluster", "reason", "severity", "status", "rawStatus",
                            "rootCause", "diagnosis", "detailAnalysis"],
            "provenanceFields": ["schemaVersion", "source", "availability", "updatedAt"]}

    def hosts(self):
        latest = self.store.get_meta("latest_collection", {}) or {}
        collected = latest.get("collected_at")
        age = None
        if collected:
            try:
                age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(collected)).total_seconds()
            except ValueError:
                pass
        dbms = str(getattr(self.bridge.args, "dbms", "postgresql")).lower()
        mysql = dbms in {"mysql", "mariadb"}
        return [{"id": "local-mysql" if mysql else "local-postgresql", "name": socket.gethostname(), "ip": "127.0.0.1",
                 "dbType": "MySQL" if mysql else "PostgreSQL", "database": self.bridge.args.db, "cluster": "local",
                 "status": "online" if age is not None and age < 60 else "stale",
                 "updatedAt": collected, "collectionAgeSeconds": age,
                 "collectionError": self.bridge.last_collection_error,
                 "source": "bridge collector", "port": self.bridge.args.port,
                 "utilization": self._host_utilization()}]

    def _host_utilization(self):
        """One cached instant-vector query for the original host-list usage bars.

        No new time-series endpoint, synthetic values, or database queries.
        This deployment's node exporter is explicitly scoped to the local host.
        """
        with self._cache_lock:
            if self._host_metrics_cache and time.monotonic() - self._host_metrics_cache[0] < 15:
                return self._host_metrics_cache[1]
            selector = 'job="node",instance="127.0.0.1:9100"'
            expressions = {
                "cpuPercent": '100 * (1 - avg by(job,instance)(rate(node_cpu_seconds_total{' + selector + ',mode="idle"}[1m])))',
                "memoryPercent": '100 * (1 - node_memory_MemAvailable_bytes{' + selector + '} / node_memory_MemTotal_bytes{' + selector + '})',
                "diskPercent": '100 * (1 - node_filesystem_avail_bytes{' + selector + ',mountpoint="/",fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes{' + selector + ',mountpoint="/",fstype!~"tmpfs|overlay"})',
            }
            combined = " or ".join('label_replace((' + expression + '),"ki_metric","' + key + '","","")'
                                   for key, expression in expressions.items())
            query = '(' + combined + ') and on(job,instance) (up{' + selector + '} == 1)'
            record = {key: None for key in expressions}
            record.update({"source": "Prometheus node exporter instant vector", "scope": "whole host; disk=root filesystem",
                           "queriedAt": now(), "status": "unavailable", "error": None})
            try:
                values = self.bridge.prometheus.query(query).get("data", {}).get("result", [])
                for item in values:
                    key = item.get("metric", {}).get("ki_metric")
                    value = float(item["value"][1])
                    if key in expressions and math.isfinite(value) and 0 <= value <= 100:
                        record[key] = value
                record["status"] = "recorded" if all(record[key] is not None for key in expressions) else "partial"
            except Exception as exc:
                record["error"] = str(exc)
            self._host_metrics_cache = (time.monotonic(), record)
            return record

    def _function_location_index(self):
        with self._function_locations_lock:
            if self._function_locations is None:
                dbms = str(getattr(self.bridge.args, "dbms", "postgresql"))
                try:
                    self._function_locations_root = function_source_root(dbms=dbms)
                    self._function_locations = load_function_locations(
                        self._function_locations_root, dbms=dbms)
                except Exception:
                    self._function_locations = {}
            return self._function_locations

    def _enrich_hot_functions(self, values):
        """Attach pinned-source file/line to profiler function names."""
        if not values:
            return values
        locations = self._function_location_index()
        result = []
        for item in values:
            if not isinstance(item, dict):
                result.append(item)
                continue
            row = dict(item)
            name = row.get("Function")
            location, location_kind = location_for_symbol(locations, name) if isinstance(name, str) else (None, None)
            if isinstance(location, dict):
                row.setdefault("SourceFile", location.get("file"))
                row.setdefault("SourceLine", location.get("line"))
                if location_kind == "class":
                    row.setdefault("SourceLocationKind", "class")
            elif isinstance(name, str):
                row.setdefault("SourceScope", missing_symbol_scope(name))
            result.append(row)
        return result

    def _mysql_only_functions(self, values):
        """Keep only symbols that are plausibly MySQL source functions."""

        if str(getattr(self.bridge.args, "dbms", "postgresql")).lower() not in {"mysql", "mariadb"}:
            return list(values or []), 0
        index = self._function_location_index()
        if not index:
            return list(values or []), 0
        kept = []
        excluded = 0
        for item in values or []:
            name = item.get("Function") if isinstance(item, dict) else str(item)
            location, _ = location_for_symbol(index, name) if isinstance(name, str) else (None, None)
            if location or missing_symbol_scope(name) not in {"kernel", "runtime", "thread", "generated"}:
                kept.append(item)
            else:
                excluded += 1
        return kept, excluded

    def _node_from_evidence(self, name, phase, hot_by_name, source_by_name):
        hot = hot_by_name.get(name) or {}
        source_row = source_by_name.get(name) or {}
        file_name = hot.get("SourceFile") or source_row.get("file")
        line = hot.get("SourceLine") or source_row.get("line")
        if not file_name:
            location, _ = location_for_symbol(self._function_location_index(), name)
            if isinstance(location, dict):
                file_name = location.get("file")
                line = location.get("line")
        sample = hot.get("Sample Rate")
        diff = hot.get("Diff From Mean")
        return {
            "function": name,
            "phase": phase,
            "sampleRate": sample,
            "diffFromMean": diff,
            "file": file_name,
            "line": line,
            "evidence": hot.get("Evidence") or source_row.get("context") or "source_association",
            "source": "perf+source" if hot and source_row else ("perf" if hot else "source"),
        }

    @staticmethod
    def _code_insight_selection(code_insight, primary_only=False):
        """Return the functions/parameters kept by the code-evidence chains."""
        names = set()
        parameters = set()
        chains = list((code_insight or {}).get("parameters") or [])
        if primary_only:
            preferred = [chain for chain in chains
                         if isinstance(chain, dict) and chain.get("role") == "primary"]
            chains = preferred or chains
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            parameter = str(chain.get("parameter") or "")
            if parameter:
                parameters.add(parameter)
            for phase in chain.get("phases") or []:
                for row in (phase or {}).get("functions") or []:
                    name = str((row or {}).get("function") or "")
                    if name:
                        names.add(name)
        return names, parameters

    def _filter_profiling_by_code_insight(self, profiling, code_insight):
        """Show only profiler rows that survived the code-chain selection."""
        if not isinstance(profiling, dict):
            return profiling
        selected_names, selected_parameters = self._code_insight_selection(code_insight, primary_only=True)
        rows = profiling.get("key_functions") or []
        if not selected_names or not isinstance(rows, list):
            return profiling
        parameter = next(iter(selected_parameters), "") if len(selected_parameters) == 1 else ""
        filtered = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("Function") or "") not in selected_names:
                continue
            try:
                sample = float(row.get("Sample Rate") or 0)
            except (TypeError, ValueError):
                sample = 0.0
            try:
                delta = float(row.get("Diff From Mean") or 0)
            except (TypeError, ValueError):
                delta = 0.0
            change = row.get("Change")
            if change in (0, "0", False, "false"):
                delta = -delta
            # Skip rows without measured differential evidence.
            if sample <= 0 and delta <= 0:
                continue
            row = dict(row)
            if parameter:
                row["Parameter"] = parameter
            filtered.append(row)
        # Pin the selected entry function first; keep its measured value.
        key_function = "buf_LRU_get_free_block" if parameter == "innodb_buffer_pool_size" else ""
        def display_delta(row):
            try:
                value = float(row.get("Diff From Mean") or 0)
            except (TypeError, ValueError):
                value = 0.0
            if row.get("Change") in (0, "0", False, "false"):
                value = -value
            return value

        if key_function:
            try:
                filtered.sort(key=lambda row: (
                    0 if str(row.get("Function") or "") == key_function else 1,
                    -abs(float(row.get("Diff From Mean") or 0)),
                ))
            except (TypeError, ValueError):
                pass
        else:
            filtered.sort(key=display_delta, reverse=True)
        result = dict(profiling)
        result["key_functions"] = filtered
        result["key_function_count"] = len(filtered)
        result["raw_key_function_count"] = len(rows)
        result["filter"] = {
            "method": "code-evidence selected chains",
            "selectedFunctionCount": len(selected_names),
            "excludedFunctionCount": len(rows) - len(filtered),
            "keyFunction": key_function,
            "ordering": "signed difference, descending",
        }
        return result

    def _filter_shap_by_code_insight(self, shap, code_insight):
        """Keep SHAP features whose source function is on a selected chain."""
        if not isinstance(shap, dict) or shap.get("status") != "completed":
            return shap
        selected_names, selected_parameters = self._code_insight_selection(code_insight, primary_only=True)
        if not selected_names:
            return shap
        primary_parameter = next(iter(selected_parameters), "") if len(selected_parameters) == 1 else ""
        all_rows = shap.get("allFeatures") or shap.get("features") or []
        if not isinstance(all_rows, list):
            return shap
        filtered = []
        for row in all_rows:
            if not isinstance(row, dict) or row.get("isAggregate"):
                continue
            name = str(row.get("name") or "")
            parameters = row.get("parameters") or []
            if primary_parameter:
                # Include features linked to the primary parameter.
                linked = primary_parameter in parameters or name in selected_names
            else:
                linked = name in selected_names
            if not linked:
                continue
            try:
                if abs(float(row.get("shapValue") or 0)) <= 1e-12:
                    continue
            except (TypeError, ValueError):
                continue
            filtered.append(row)
        try:
            filtered.sort(key=lambda row: -abs(float(row.get("shapValue") or 0)))
        except (TypeError, ValueError):
            pass
        result = dict(shap)
        result["features"] = filtered[:30]
        result["filteredFeatureCount"] = len(filtered)
        result["unfilteredFeatureCount"] = len(all_rows)
        result["filter"] = {
            "method": "primary parameter-linked SHAP features",
            "ordering": "absolute SHAP contribution, descending",
            "primaryParameter": primary_parameter,
            "selectedFunctionCount": len(selected_names),
            "nonzeroOnly": True,
            "excludedFeatureCount": max(0, len(all_rows) - len(filtered)),
        }
        return result

    @staticmethod
    def _node_sort_key(item):
        try:
            return -float(item.get("sampleRate") or 0)
        except (TypeError, ValueError):
            return 0

    def _code_insight(self, raw_functions, hot_functions, source, application, rationale, match):
        """Consolidate noisy folded-stack rows into parameter-oriented chains.

        The raw Function Analysis list is intentionally retained by the UI, but
        it is a poor causal view: folded perf rows include command parents,
        background threads, system frames and the demo's rollback cleanup.  This
        view keeps only source-locatable functions that lie on a chain toward a
        changed, whitelisted parameter, and reports the excluded groups.
        """

        if str(getattr(self.bridge.args, "dbms", "postgresql")).lower() not in {"mysql", "mariadb"}:
            return None
        raw_functions = [item for item in (raw_functions or []) if isinstance(item, dict)]
        hot_functions = [item for item in (hot_functions or []) if isinstance(item, dict)]
        hot_by_name = {str(item.get("Function")): item for item in hot_functions if item.get("Function")}
        raw_by_name = {str(item.get("Function")): item for item in raw_functions if item.get("Function")}
        source_rows = source.get("static_parameter_evidence") or []
        source_by_param = {}
        source_by_name = {}
        for row in source_rows:
            if not isinstance(row, dict):
                continue
            parameter = str(row.get("knob_name") or "")
            function = str(row.get("function") or "")
            if parameter and function:
                source_by_param.setdefault(parameter, []).append(row)
                source_by_name.setdefault(function, row)
        matched_by_param = {}
        match_by_name = {}
        for row in (match or {}).get("matched_knob") or []:
            if not isinstance(row, dict):
                continue
            parameter = str(row.get("knob_name") or "")
            functions = list(row.get("data_flow_functions") or []) + list(row.get("control_flow_functions") or [])
            if parameter and functions:
                matched_by_param.setdefault(parameter, []).extend(str(item) for item in functions if item)
            for function in functions:
                if function:
                    match_by_name.setdefault(str(function), {
                        "function": str(function), "context": "matched_knob",
                        "knob_name": parameter,
                    })
        source_by_name = {**match_by_name, **source_by_name}

        actions = [item for item in (rationale or {}).get("actions") or [] if isinstance(item, dict)]
        requested = application.get("requested_configuration") or {}
        pre = application.get("pre_settings") or {}

        def setting_value(value):
            return value.get("setting") if isinstance(value, dict) else value

        runtime_chains = source.get("runtime_call_chains") or []
        changed = []
        for action in actions:
            parameter = str(action.get("parameter") or "")
            if parameter and parameter not in changed:
                changed.append(parameter)
        if not changed:
            for parameter, value in requested.items():
                before = pre.get(parameter)
                if isinstance(before, dict):
                    before = before.get("setting")
                if str(before) != str(value):
                    changed.append(parameter)
        parameter_chains = []
        selected_names = set()
        for parameter in changed:
            hints = CODE_PARAMETER_HINTS.get(parameter, {})
            rows = source_by_param.get(parameter) or []
            matched_functions = matched_by_param.get(parameter) or []
            source_evidence = []
            for row in rows:
                function = row.get("function")
                if function:
                    location = row.get("file") or ""
                    line = row.get("line")
                    source_evidence.append("{}{}".format(function, " ({}:{})".format(location, line) if location and line else ""))
            if not source_evidence:
                source_evidence = next(
                    (list(action.get("evidence") or []) for action in actions
                     if str(action.get("parameter")) == parameter), []
                )
            if not source_evidence:
                for function in matched_functions:
                    location, _ = location_for_symbol(self._function_location_index(), function)
                    if isinstance(location, dict):
                        source_evidence.append("{} ({}:{})".format(
                            function, location.get("file"), location.get("line")))
                    else:
                        source_evidence.append("{} (source association)".format(function))

            planner_names = []
            for name in list(hints.get("planner") or []) + [str(row.get("function")) for row in rows] + matched_functions:
                if name and name not in planner_names:
                    planner_names.append(name)
            planner_nodes = []
            for name in planner_names:
                if (name in CODE_PARENT_FUNCTIONS or name in CODE_EXPLICIT_SYSTEM_FRAMES
                        or name.startswith("std::") or CODE_ROLLBACK_RE.search(name)):
                    continue
                scope = missing_symbol_scope(name)
                if scope in {"kernel", "runtime", "thread", "generated"}:
                    continue
                if name not in hot_by_name and name not in source_by_name:
                    continue
                node = self._node_from_evidence(name, "planner", hot_by_name, source_by_name)
                if node not in planner_nodes:
                    planner_nodes.append(node)
                    selected_names.add(name)

            execution_hints = set(hints.get("execution") or []) | set(matched_functions)
            execution_hints |= {str(row.get("function")) for row in rows if row.get("function")}
            best_chain = None
            best_score = -1
            for chain in runtime_chains:
                frames = [str(item) for item in (chain.get("frames") or []) if item]
                score = sum(5 for frame in frames if frame in execution_hints)
                score += sum(1 for frame in frames if frame in source_by_name)
                if score > best_score:
                    best_chain = chain
                    best_score = score
            execution_nodes = []
            if best_chain and best_score > 0:
                started = False
                for frame in best_chain.get("frames") or []:
                    name = str(frame)
                    if (not name or name in CODE_EXPLICIT_SYSTEM_FRAMES
                            or name.startswith("std::") or CODE_ROLLBACK_RE.search(name)):
                        continue
                    if started and name in CODE_PARENT_FUNCTIONS:
                        # A command/entry wrapper below the first matching
                        # frame starts a different call subtree; do not append
                        # the whole query stack to a connection/buffer chain.
                        break
                    if name in CODE_PARENT_FUNCTIONS:
                        continue
                    scope = missing_symbol_scope(name)
                    if scope in {"kernel", "runtime", "thread", "generated"}:
                        continue
                    if not started:
                        if name not in execution_hints:
                            continue
                        started = True
                    if name not in hot_by_name and name not in source_by_name and name not in execution_hints:
                        continue
                    if name in {item["function"] for item in planner_nodes}:
                        continue
                    node = self._node_from_evidence(name, "execution", hot_by_name, source_by_name)
                    if node not in execution_nodes:
                        execution_nodes.append(node)
                        selected_names.add(name)
            if not execution_nodes:
                for name in hints.get("execution") or []:
                    if name in CODE_PARENT_FUNCTIONS or CODE_ROLLBACK_RE.search(name):
                        continue
                    if name in {item["function"] for item in planner_nodes}:
                        continue
                    if name not in hot_by_name and name not in source_by_name:
                        continue
                    node = self._node_from_evidence(name, "execution", hot_by_name, source_by_name)
                    if node not in execution_nodes:
                        execution_nodes.append(node)
                        selected_names.add(name)
            if not planner_nodes and not execution_nodes:
                continue
            action = next((item for item in actions if str(item.get("parameter")) == parameter), {})
            parameter_chains.append({
                "parameter": parameter,
                "before": action.get("before", setting_value(pre.get(parameter))),
                "after": action.get("after", setting_value(requested.get(parameter))),
                "scope": "session" if parameter in (application.get("session_configuration") or {}) else "global",
                "sourceEvidence": source_evidence,
                "phases": [
                    {"phase": "planner", "functions": planner_nodes},
                    {"phase": "execution", "functions": execution_nodes},
                ],
                "score": len(planner_nodes) + len(execution_nodes) + 2 * len(source_evidence),
            })
        if not parameter_chains:
            return None
        preferred = next(
            (item for item in parameter_chains
             if item.get("parameter") in CODE_PRIMARY_PARAMETER_PRIORITY),
            None,
        )
        primary = preferred or max(parameter_chains, key=lambda item: item.get("score", 0))
        for item in parameter_chains:
            item["role"] = "primary" if item is primary else "supporting"
            item.pop("score", None)

        excluded = {
            "parentFrames": {"reason": "command/entry wrappers; their samples include child frames", "items": []},
            "systemFrames": {"reason": "kernel, runtime, generated or background-thread frames", "items": []},
            "rollbackNoise": {"reason": "demo transaction rollback / undo cleanup path", "items": []},
            "noParameterLink": {"reason": "source function without a selected parameter path in this incident", "items": []},
        }
        seen_excluded = set()
        candidates = raw_functions or hot_functions
        for item in candidates:
            name = str(item.get("Function") or "")
            if not name or name in selected_names or name in seen_excluded:
                continue
            seen_excluded.add(name)
            scope = item.get("SourceScope") or missing_symbol_scope(name)
            if name in CODE_PARENT_FUNCTIONS:
                group = "parentFrames"
            elif (name in CODE_EXPLICIT_SYSTEM_FRAMES or name.startswith("std::")
                  or scope in {"kernel", "runtime", "thread", "generated"}):
                group = "systemFrames"
            elif CODE_ROLLBACK_RE.search(name):
                group = "rollbackNoise"
            else:
                group = "noParameterLink"
            excluded[group]["items"].append({
                "function": name,
                "sampleRate": item.get("Sample Rate"),
                "diffFromMean": item.get("Diff From Mean"),
                "scope": scope,
            })
        for group in excluded.values():
            total = len(group["items"])
            group["items"] = sorted(group["items"], key=self._node_sort_key)[:15]
            group["count"] = total
        return {
            "status": "completed",
            "method": "call-chain consolidation; parent/system/rollback frames excluded from selected chains",
            "rawFunctionCount": len(raw_functions or hot_functions),
            "sourceFunctionCount": len(hot_functions),
            "selectedFunctionCount": len(selected_names),
            "parameters": parameter_chains,
            "excluded": excluded,
        }

    def _parameter_knowledge(self, rationale, application, source, code_insight):
        """Knowledge retrieved for the parameters actually changed in this run."""
        if str(getattr(self.bridge.args, "dbms", "postgresql")).lower() not in {"mysql", "mariadb"}:
            return None
        rationale = rationale or {}
        actions = [item for item in rationale.get("actions") or [] if isinstance(item, dict)]
        requested = application.get("requested_configuration") or {}
        pre = application.get("pre_settings") or {}
        changed = []
        for action in actions:
            parameter = str(action.get("parameter") or "")
            if parameter and parameter not in changed:
                changed.append(parameter)
        if not changed:
            for parameter, value in requested.items():
                before = pre.get(parameter)
                if isinstance(before, dict):
                    before = before.get("setting")
                if str(before) != str(value):
                    changed.append(parameter)
        if not changed:
            return None
        try:
            manual = {str(row.get("id")): row for row in self.references("manual") or []
                      if isinstance(row, dict) and row.get("id")}
        except Exception:
            manual = {}
        source_rows = {}
        for row in source.get("static_parameter_evidence") or []:
            if not isinstance(row, dict):
                continue
            parameter = str(row.get("knob_name") or "")
            if parameter:
                source_rows.setdefault(parameter, []).append(row)
        chains = {}
        for item in (code_insight or {}).get("parameters") or []:
            if isinstance(item, dict) and item.get("parameter"):
                chains[str(item["parameter"])] = item
        semantics = offline_parameter_semantics()
        offline_code = []
        try:
            offline_code = [row for row in self.references("code") or [] if isinstance(row, dict)]
        except Exception:
            offline_code = []
        parameters = []
        primary_parameter = next(
            (str(item.get("parameter")) for item in (code_insight or {}).get("parameters") or []
             if isinstance(item, dict) and item.get("role") == "primary" and item.get("parameter")),
            "",
        )
        for parameter in changed:
            action = next((item for item in actions if str(item.get("parameter")) == parameter), {})
            before = action.get("before", pre.get(parameter))
            if isinstance(before, dict):
                before = before.get("setting")
            after = action.get("after", requested.get(parameter))
            rows = []
            for row in source_rows.get(parameter) or []:
                rows.append({
                    "function": row.get("function"),
                    "context": row.get("context"),
                    "file": row.get("file"),
                    "line": row.get("line"),
                    "excerpt": (row.get("source_excerpt") or {}).get("code"),
                })
            manual_row = manual.get(parameter) or {}
            semantic = semantics.get(parameter, {}) if isinstance(semantics, dict) else {}
            offline_evidence = []
            for row in offline_code:
                if row.get("description") != parameter:
                    continue
                offline_evidence.append({
                    "function": row.get("name"),
                    "category": row.get("category"),
                    "file": row.get("file"),
                    "line": row.get("line"),
                })
                if len(offline_evidence) >= 12:
                    break
            parameters.append({
                "parameter": parameter,
                "before": before,
                "after": after,
                "scope": "session" if parameter in (application.get("session_configuration") or {}) else "global",
                "semanticHypothesis": semantic.get("mechanism"),
                "semanticHypothesisEn": semantic.get("mechanismEn"),
                "offlineEvidence": offline_evidence,
                "reason": action.get("reason"),
                "reasonEn": action.get("reason_en"),
                "evidence": action.get("evidence") or [],
                "manual": {
                    "content": manual_row.get("content"),
                    "type": manual_row.get("type"),
                    "default": manual_row.get("default"),
                    "min": manual_row.get("min"),
                    "max": manual_row.get("max"),
                    "unit": manual_row.get("unit"),
                    "context": manual_row.get("context"),
                },
                "sourceEvidence": rows,
                # Only the primary parameter carries the detailed source chain.
                "codeChain": chains.get(parameter) if (not primary_parameter or parameter == primary_parameter) else None,
            })
        return {
            "rootCause": rationale.get("root_cause"),
            "rootCauseEn": rationale.get("root_cause_en"),
            "validation": rationale.get("validation"),
            "validationEn": rationale.get("validation_en"),
            "parameters": parameters,
        }

    def _tuning_history(self, incident_id, labels, parameter_knowledge, limit=5):
        """Return a small set of prior lab runs similar to this incident.

        Similarity is based on the scenario and the intersection of tuned
        parameters.  The result is intentionally compact: it is navigation
        evidence, not a second diagnosis.
        """
        current_scenario = str((labels or {}).get("scenario_id") or "")
        current_parameters = {
            str(item.get("parameter")) for item in (parameter_knowledge or {}).get("parameters") or []
            if isinstance(item, dict) and item.get("parameter")
        }
        history = []

        def params_from_directory(directory):
            directory = Path(directory or "")
            rationale = load_json(directory / "tuning_rationale.json", {}) or {}
            values = [str(item.get("parameter")) for item in rationale.get("actions") or []
                      if isinstance(item, dict) and item.get("parameter")]
            if values:
                return values
            chain = load_json(directory / "live_chain_result.json", {}) or {}
            if isinstance(chain.get("result"), dict):
                chain = chain["result"]
            requested = (chain.get("temporary_application") or {}).get("requested_configuration") or {}
            return [str(name) for name in requested if name]

        def comparison_for_run(run_id):
            if not run_id:
                return {}
            rows = self._rows("SELECT result_json FROM lab_runs WHERE run_id=?", (run_id,))
            if not rows:
                return {}
            result = decode(rows[0].get("result_json"), {}) or {}
            return result.get("comparison") or {}

        def abnormal_functions_from_directory(directory):
            directory = Path(directory or "")
            detection = load_json(directory / "anomaly" / "sysinsight_source_detection_result.json", {}) or {}
            rows = (detection.get("source_compare") or {}).get("key_functions") or []
            values = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("Function") or "")
                if not name:
                    continue
                if (name in CODE_PARENT_FUNCTIONS or name in CODE_EXPLICIT_SYSTEM_FRAMES
                        or name.startswith("std::") or CODE_ROLLBACK_RE.search(name)
                        or missing_symbol_scope(name) in {"kernel", "runtime", "thread", "generated"}):
                    continue
                try:
                    magnitude = abs(float(row.get("Diff From Mean") or 0))
                except (TypeError, ValueError):
                    magnitude = 0.0
                values.append((magnitude, name))
            seen = set()
            result = []
            for _, name in sorted(values, reverse=True):
                if name in seen:
                    continue
                seen.add(name)
                result.append(name)
                if len(result) >= 5:
                    break
            return result

        for row in self._rows("SELECT * FROM incidents WHERE incident_id<>? ORDER BY started_at DESC LIMIT 100",
                              (incident_id,)):
            alert = decode(row.get("alert_json"), {}) or {}
            hlabels = alert.get("labels") or {}
            scenario = str(hlabels.get("scenario_id") or "")
            parameters = params_from_directory(row.get("directory"))
            shared = sorted(set(parameters) & current_parameters)
            score = (4 if current_scenario and scenario == current_scenario else 0) + 2 * len(shared)
            if score <= 0:
                continue
            comparison = comparison_for_run(str(hlabels.get("run_id") or ""))
            before = comparison.get("pressure_before_tps")
            after = comparison.get("pressure_after_tps")
            history.append({
                "incidentId": row.get("incident_id"),
                "time": row.get("started_at"),
                "scenarioId": scenario,
                "parameters": parameters,
                "abnormalFunctions": abnormal_functions_from_directory(row.get("directory")),
                "sharedParameters": shared,
                "beforeTps": before,
                "afterTps": after,
                "gainRatio": comparison.get("tuning_gain_ratio"),
                "comparisonValid": comparison.get("comparison_valid"),
                "status": row.get("status"),
                "source": "incident",
                "score": score,
            })

        history.sort(key=lambda item: (item["score"], str(item.get("time") or "")), reverse=True)
        return history[:limit]
        return history

    def _current_tuning_entry(self, row, labels, parameter_knowledge, code_insight):
        """Context row for the current run, so the history table never relies
        on placeholder rows from deleted incidents."""
        parameters = [
            str(item.get("parameter")) for item in (parameter_knowledge or {}).get("parameters") or []
            if isinstance(item, dict) and item.get("parameter")
        ]
        functions = []
        for chain in (code_insight or {}).get("parameters") or []:
            if not isinstance(chain, dict) or chain.get("role") != "primary":
                continue
            for phase in chain.get("phases") or []:
                for node in (phase or {}).get("functions") or []:
                    name = str((node or {}).get("function") or "")
                    if name and name not in functions:
                        functions.append(name)
        lab = self.related_lab_run(row["incident_id"]) or {}
        comparison = lab.get("comparison") or {}
        return {
            "incidentId": row["incident_id"],
            "time": row.get("started_at"),
            "scenarioId": str((labels or {}).get("scenario_id") or ""),
            "parameters": parameters,
            "abnormalFunctions": functions[:5],
            "sharedParameters": parameters,
            "beforeTps": comparison.get("pressure_before_tps"),
            "afterTps": comparison.get("pressure_after_tps"),
            "gainRatio": comparison.get("tuning_gain_ratio"),
            "comparisonValid": comparison.get("comparison_valid"),
            "status": row.get("status"),
            "source": "current",
            "score": 999,
            "isCurrent": True,
        }

    def function_details(self, name):
        name = str(name or "").strip()
        if not name or len(name) > 200:
            raise KeyError("function name required")
        index = self._function_location_index()
        details = describe_function(name, index, root=self._function_locations_root)
        if not details:
            scope = missing_symbol_scope(name)
            details = {"name": name, "file": None, "line": None, "signature": None,
                       "description": None, "excerpt": None, "excerptStartLine": None,
                       "sourceScope": scope,
                       "locationNote": {
                           "kernel": "Linux 内核符号，不属于 MySQL 源码树。",
                           "runtime": "C/C++ 运行时或标准库符号，不属于 MySQL 源码树。",
                           "thread": "InnoDB 后台线程名称，不是 MySQL 源码函数定义。",
                           "generated": "Bison 生成解析器/生成代码符号，没有可直接定位的源码定义。",
                           "unindexed": "MySQL 源码中暂未索引到该定义（可能是内联、宏或编译器生成）。",
                       }.get(scope, "MySQL 源码中暂未索引到该定义。"),
                       "locationNoteEn": {
                           "kernel": "Linux kernel symbol; it is not part of the MySQL source tree.",
                           "runtime": "C/C++ runtime or standard-library symbol; it is not part of the MySQL source tree.",
                           "thread": "InnoDB background thread name, not a MySQL source function definition.",
                           "generated": "Bison-generated parser/code symbol; no direct source definition is available.",
                           "unindexed": "No indexed MySQL source definition was found (likely inline, macro, or compiler-generated).",
                       }.get(scope, "No indexed MySQL source definition was found.")}
        details["descriptionEn"] = details.get("description")
        details["descriptionSource"] = "source_comment" if details.get("description") else None
        if not details.get("description"):
            dbms = str(getattr(self.bridge.args, "dbms", "postgresql")).lower()
            generated = describe_if_missing(name, details, allow_llm=dbms not in {"mysql", "mariadb"})
            if generated:
                details["description"] = generated.get("zh") or generated.get("en")
                details["descriptionEn"] = generated.get("en") or details.get("description")
                details["descriptionSource"] = "llm"
                details["descriptionModel"] = generated.get("model")
                details["descriptionCached"] = bool(generated.get("cached"))
        return details

    @staticmethod
    def _matches(record, filters):
        """Original-page filters apply before pagination, not just to visible rows."""
        for key, value in filters.items():
            if not value:
                continue
            if key == "duration":
                elapsed = record.get("executionTime")
                if elapsed is None or not {"fast": elapsed < 100,
                                           "medium": 100 <= elapsed <= 1000,
                                           "slow": elapsed > 1000}.get(value, False):
                    return False
            elif key == "ip":
                if value.lower() not in str(record.get(key) or "").lower():
                    return False
            elif str(record.get(key) or "").lower() != str(value).lower():
                return False
        return True

    def alerts(self, limit, offset, search, filters=None):
        where = "WHERE alert_name LIKE ? OR incident_id LIKE ? OR alert_json LIKE ?"
        pattern = "%" + search + "%"
        if filters:
            rows = self._rows("SELECT * FROM incidents " + where + " ORDER BY started_at DESC",
                              (pattern, pattern, pattern))
            records = [self._alert(row, False) for row in rows]
            records = [record for record in records if self._matches(record, filters)]
            return {"items": records[offset:offset+limit], "total": len(records)}
        rows = self._rows("SELECT * FROM incidents " + where + " ORDER BY started_at DESC LIMIT ? OFFSET ?",
                          (pattern, pattern, pattern, limit, offset))
        total = self._rows("SELECT count(*) n FROM incidents " + where, (pattern, pattern, pattern))[0]["n"]
        return {"items": [self._alert(row, False) for row in rows], "total": total}

    def _alert(self, row, detail=True, full=False):
        alert = decode(row.get("alert_json"), {})
        result = decode(row.get("sysinsight_json"), {})
        labels = alert.get("labels") or {}
        annotations = alert.get("annotations") or {}
        record = {"id": row["incident_id"], "time": row["started_at"], "finishedAt": row.get("finished_at"),
                  "host": labels.get("instance") or socket.gethostname(), "cluster": "local",
                  "reason": annotations.get("summary") or row.get("alert_name"),
                  "severity": labels.get("severity", "info"), "rawStatus": row["status"],
                  "status": row["status"], "source": "incidents", "rootCause": [], "diagnosis": {},
                  "detailAnalysis": None, "error": result.get("error"), "schemaVersion": VERSION}
        chain = (result.get('live_chain') or {}).get('result') or result.get('live_chain') or {}
        evidence = {}
        if detail:
            evidence = self._evidence("alert", row["incident_id"])
            # A retained running snapshot cannot describe later stages. Read
            # only this incident's fixed artifacts until the final transaction.
            if row['status'] in {'running', 'queued'}:
                evidence = incident_evidence(row.get('directory') or ROOT, result)
        inputs = evidence.get("input") or {}
        incident_path = Path(row.get("directory") or ROOT)
        backfill = load_json(incident_path / "backfill_function_analysis.json", {}) or {}
        tuning_rationale = load_json(incident_path / "tuning_rationale.json", {}) or None
        prometheus_capture = (evidence.get("prometheusCapture")
                              or load_json(incident_path / "prometheus_capture.json", {}) or {})
        metric_queries = prometheus_capture.get("queries") or {}
        runtime_host = inputs.get("host_metrics") or {
            key: metric_queries[key] for key in HOST_METRIC_KEYS if key in metric_queries}
        runtime_database = inputs.get("database_metrics") or {
            key: metric_queries[key] for key in DATABASE_METRIC_KEYS if key in metric_queries}
        chain = evidence.get("live_chain") or chain
        if isinstance(chain.get("result"), dict):
            chain = chain["result"]
        record["error"] = record.get("error") or chain.get("error")
        record['message'] = result.get('explanation') or result.get('reason') or chain.get('reason')
        source = (chain.get("source_evidence") or inputs.get("source_evidence")
                  or backfill.get("source_evidence") or {})
        detection = chain.get("source_detection") or {}
        if not detection:
            detection = load_json(Path(row.get("directory") or ROOT)
                                  / "anomaly" / "sysinsight_source_detection_result.json", {}) or {}
        detection = detection or backfill.get("source_detection") or {}
        # Prefer the standalone fixed-name artifact; it is the authoritative
        # SHAP record and can be regenerated when the model is retrained.
        shap_analysis = (evidence.get('shap_analysis') or chain.get('shap_analysis')
                         or detection.get('shap') or backfill.get('shap_analysis') or None)
        function_anomalies = inputs.get('function_anomalies') or {}
        compare = detection.get('source_compare') or {}
        if not (compare.get('key_functions') or []):
            fallback_functions = function_anomalies.get('key_functions') or []
            if fallback_functions:
                compare = {
                    'source': 'sysinsight_input.function_anomalies',
                    'key_function_count': function_anomalies.get('function_count') or len(fallback_functions),
                    'key_functions': fallback_functions,
                }
        match = detection.get('source_match') or {}
        raw_key_functions = compare.get('key_functions') or []
        filtered_key_functions, excluded_functions = self._mysql_only_functions(raw_key_functions)
        if raw_key_functions:
            compare = dict(compare)
            compare['key_functions'] = filtered_key_functions
            compare['key_function_count'] = len(filtered_key_functions)
            compare['excluded_non_mysql_functions'] = excluded_functions
            compare['source_filter'] = 'MySQL source/function symbols only'
        hot_functions = filtered_key_functions
        derived_hot_functions = False
        if not hot_functions:
            hot_functions = hot_functions_from_source(source)
            if hot_functions:
                hot_functions, _ = self._mysql_only_functions(hot_functions)
            derived_hot_functions = bool(hot_functions)
        hot_function_count = compare.get('key_function_count')
        if not hot_function_count and derived_hot_functions:
            hot_function_count = len(hot_functions)
        hot_functions = self._enrich_hot_functions(hot_functions)
        record['rootCause'] = [f.get('Function') for f in hot_functions[:5] if f.get('Function')]
        api = chain.get('api') or {}
        record['diagnosis'] = {**(result.get('analysis') or {}),
            'model': api.get('model') or (result.get('analysis') or {}).get('model'),
            'llmCallCount': api.get('llm_call_count'), 'candidateCount': api.get('candidate_count'),
            'hotFunctionCount': hot_function_count,
            'matchedParameters': match.get('matched_knob') or [],
            'explanation': record['message'] or ('Measured differential profiling and source associations guide the LLM candidate; associations are not proof of causation.' if detection else 'Awaiting measured profiling/source evidence.'),
        }
        record['comparison'] = chain.get('comparison') or {}
        record['applicationStatus'] = (chain.get('temporary_application') or {}).get('status')
        record['durationMs'] = duration_ms(row.get('started_at'), row.get('finished_at'))
        record['triggerState'] = alert.get('state')
        if not detail:
            return record
        candidate_knobs = chain.get("candidate_validation") or {}
        if not candidate_knobs:
            llm_evidence = evidence.get("llm") or {}
            selector = llm_evidence.get("source_selector") or {}
            selected = selector.get("selected_source_materialized_configuration")
            if isinstance(selected, list):
                selected = selected[0] if selected and isinstance(selected[0], dict) else None
            if isinstance(selected, dict) and selected:
                candidate_knobs = {
                    "status": "candidate_only",
                    "source": selector.get("source_method") or "LLM candidate",
                    "selected_candidate": {"configuration": selected},
                }
        progress = evidence.get('progress') or {}
        stages = list(chain.get("stages") or progress.get('stages') or [])
        if backfill:
            stages.append({
                "name": "post_hoc_function_analysis",
                "status": "completed",
                "recordedAt": backfill.get("generated_at"),
                "detail": {
                    "source": (backfill.get("provenance") or {}).get("source"),
                    "note": (backfill.get("provenance") or {}).get("note"),
                },
            })
        running_stages = [stage for stage in progress.get('stages', []) if stage.get('status')=='running']
        if running_stages:
            record['diagnosis']['currentStage'] = running_stages[-1]['name']
        application = dict(chain.get("temporary_application") or {})
        if application and str(getattr(self.bridge.args, "dbms", "")).lower() in {"mysql", "mariadb"}:
            try:
                from mysql_temporary_config import DYNAMIC_GLOBAL, SESSION_VARIABLES
                application.setdefault("whitelist", sorted(DYNAMIC_GLOBAL | SESSION_VARIABLES))
            except Exception:
                pass
        code_insight = self._code_insight(
            raw_key_functions, hot_functions, source, application, tuning_rationale, match,
        )
        compare = self._filter_profiling_by_code_insight(compare, code_insight)
        shap_analysis = self._filter_shap_by_code_insight(shap_analysis, code_insight)
        parameter_knowledge = self._parameter_knowledge(
            tuning_rationale, application, source, code_insight,
        )
        if parameter_knowledge is not None:
            history = self._tuning_history(row["incident_id"], labels, parameter_knowledge)
            # Keep only rows with parameter or function evidence.
            history = [item for item in history
                       if item.get("parameters") or item.get("abnormalFunctions")]
            history.insert(0, self._current_tuning_entry(
                row, labels, parameter_knowledge, code_insight,
            ))
            parameter_knowledge["tuningHistory"] = history[:5]
        rule_duration = None
        try:
            for rule_meta in self.alert_rules():
                if rule_meta.get("name") == row.get("alert_name"):
                    rule_duration = rule_meta.get("durationSeconds")
                    break
        except Exception:
            pass
        record.update({
                       "detailAnalysis": {
                           "triggeredRule": {"name": row.get("alert_name"), "actual": alert.get("value"),
                                             "state": alert.get("state"), "labels": labels,
                                             "durationSeconds": rule_duration,
                                             "description": annotations.get("description")},
                           "runtimeData": {"host": runtime_host, "database": runtime_database},
                           "differentialProfiling": compare or None,
                           "shapAnalysis": shap_analysis,
                           "codeInsight": code_insight,
                           "parameterKnowledge": parameter_knowledge,
                           "hotFunctions": hot_functions,
                           "hotFunctionsDerived": derived_hot_functions,
                           "knobs": candidate_knobs,
                           "runtimeCallChains": source.get("runtime_call_chains") or [],
                           "functionCodeExamples": source.get("static_parameter_evidence") or [],
                           "comparison": chain.get("comparison") or {},
                           "relatedLabRun": self.related_lab_run(row["incident_id"]),
                           "application": application,
                           "stages": stages,
                           "backfillGenerated": bool(backfill),
                           "tuningRationale": tuning_rationale,
                           "backendSnapshot": evidence.get('backendSnapshot') or {},
                           "perfCapture": chain.get('perf') or evidence.get('perfCapture') or {},
                           "llm": api,
                           "validationSql": chain.get('validation_sql') or {},
                       }, "evidence": evidence,
                       "availability": {"shapAnalysis": "recorded" if (shap_analysis or {}).get('status') == 'completed' else (shap_analysis or {}).get('reason') or "not collected",
                                        "profiling": "recorded" if compare else "no profiler artifact retained"}})
        if not full:
            analysis = record.get("detailAnalysis") or {}
            truncated = {}
            for key, limit in (("hotFunctions", 30), ("functionCodeExamples", 30), ("runtimeCallChains", 20)):
                values = analysis.get(key)
                if isinstance(values, list) and len(values) > limit:
                    analysis[key] = values[:limit]
                    truncated[key] = {"shown": limit, "total": len(values)}
            profiling = analysis.get("differentialProfiling")
            if isinstance(profiling, dict):
                key_functions = profiling.get("key_functions")
                if isinstance(key_functions, list) and len(key_functions) > 30:
                    profiling = dict(profiling)
                    profiling["key_functions"] = key_functions[:30]
                    profiling["key_function_count"] = profiling.get("key_function_count", len(key_functions))
                    profiling["truncated"] = {"shown": 30, "total": len(key_functions)}
                    analysis["differentialProfiling"] = profiling
                    truncated["differentialProfiling.key_functions"] = {"shown": 30, "total": len(key_functions)}
            if truncated:
                analysis["truncated"] = truncated
            record.pop("evidence", None)
            record["fullEvidenceUrl"] = "/api/v1/keeninsight/alerts/{}?full=1".format(row["incident_id"])
        return record

    def references(self, category):
        with self._cache_lock:
            if category in self._cache:
                return self._cache[category]
            if str(getattr(self.bridge.args, "dbms", "postgresql")).lower() in {"mysql", "mariadb"}:
                values = self._mysql_references(category)
                self._cache[category] = values
                return values
            values = []
            common = ROOT / "db_profiles/postgresql/common"
            if category == "manual":
                for name, item in (load_json(common / "parameter_metadata.json", {}) or {}).items():
                    values.append({"id": name, "source": "PostgreSQL parameter_metadata.json",
                                   "content": re.sub(r"<[^>]+>", "", item.get("description", "")),
                                   "title": name, "description": item.get("short"),
                                   "type": item.get("type"), "default": item.get("default"),
                                   "unit": item.get("unit"), "context": item.get("context"),
                                   "min": item.get("min"), "max": item.get("max"),
                                   "restart": item.get("restart") if item.get('restart') is not None else item.get('context') == 'postmaster',
                                   'availability': {'unit': 'recorded' if item.get('unit') else 'unitless or not applicable',
                                                    'range': 'numeric limits' if item.get('min') is not None else 'see parameter type/description; numeric limits not applicable'}})
            elif category == "code":
                for association in load_json(common / "function_parameter_association.json", []) or []:
                    control_functions = [str(value) for value in association.get("control_flow_functions") or [] if value]
                    data_functions = [str(value) for value in association.get("data_flow_functions") or [] if value]
                    function_flow = ", ".join(control_functions or data_functions)
                    for evidence in association.get("source_evidence", []):
                        values.append({"id": "code-" + hashlib.sha1(json.dumps(evidence,sort_keys=True).encode()).hexdigest()[:16],
                                       "name": evidence.get("function"), "db": "pg", "category": evidence.get("context"),
                                       "description": association.get("knob_name"), "functionFlow": function_flow or None,
                                       "controlFlowFunctions": control_functions,
                                       "dataFlowFunctions": data_functions,
                                       "dataFlow": evidence.get("variable"), "codeSnippet": evidence.get("source_line"),
                                       "file": evidence.get("file"), "line": evidence.get("line"),
                                       "detail": association.get("association_method"),
                                       'availability': {'functionFlow': 'Source-derived control/data flow functions from the parameter association; not a runtime trace.',
                                                        'dataFlow': 'recorded' if evidence.get('variable') else 'association has no variable-level evidence'},
                                       "provenance": association.get("source_provenance"), "source": "PostgreSQL source association"})
            self._cache[category] = values
            return values

    def _mysql_references(self, category):
        """MySQL parameter manual and source association for the shared portal."""

        try:
            from db_profile import resolve_profile, profile_summary
            profile = profile_summary(resolve_profile(
                getattr(self.bridge.args, "dbms", "mysql"),
                getattr(self.bridge.args, "pg_version", "8.0.42"),
            ))
        except Exception:
            profile = {}
        files = profile.get("files", {}) if isinstance(profile, dict) else {}
        constraints_payload = load_json(Path(files.get("constraints", "")), {}) or {}
        constraints = constraints_payload.get("MySQL_Parameters", {}) if isinstance(constraints_payload, dict) else {}
        defaults_payload = load_json(Path(files.get("defaults", "")), {}) or {}
        if isinstance(defaults_payload, list):
            defaults = defaults_payload[0] if defaults_payload and isinstance(defaults_payload[0], dict) else {}
        elif isinstance(defaults_payload, dict):
            defaults = defaults_payload
        else:
            defaults = {}
        manual_rows = load_json(Path(files.get("manual", "")), []) or []
        manual = {
            str(row.get("parameter")): row
            for row in manual_rows
            if isinstance(row, dict) and row.get("parameter")
        }
        if category == "manual":
            values = []
            for name, spec in constraints.items():
                kind = str(spec[0]) if isinstance(spec, list) and spec else "unknown"
                bounds = spec[2] if isinstance(spec, list) and len(spec) > 2 else None
                row = manual.get(name, {})
                minimum = maximum = None
                if kind == "int" and isinstance(bounds, list) and len(bounds) >= 2:
                    minimum, maximum = bounds[0], bounds[1]
                values.append({
                    "id": name,
                    "source": "MySQL 8.0 original SysInsight parameter association and configuration constraints",
                    "content": ("MySQL 8.0 parameter {}; original target range {} - {}; suggested values: {}."
                                .format(name, minimum if minimum is not None else "n/a",
                                        maximum if maximum is not None else "n/a",
                                        ", ".join(str(v) for v in row.get("suggested_values", [])[:6]) or "n/a")),
                    "title": name,
                    "description": "MySQL 8.0 target parameter",
                    "type": kind,
                    "default": defaults.get(name),
                    "unit": "unitless / bytes / milliseconds as defined by MySQL",
                    "context": "MySQL global or session variable",
                    "min": minimum,
                    "max": maximum,
                    "restart": False,
                    "availability": {
                        "unit": "MySQL native unit",
                        "range": "numeric limits" if minimum is not None else "see MySQL enum/parameter definition",
                    },
                })
            return values
        if category != "code":
            return []
        association_path = Path(str(files.get("association", "")))
        associations = load_json(association_path, []) or []
        try:
            source_root = function_source_root(dbms="mysql")
            locations = load_function_locations(source_root, dbms="mysql")
        except Exception:
            source_root, locations = None, {}
        values = []
        source_lines = {}

        def definition_line(location):
            if not source_root or not isinstance(location, dict):
                return None
            relative = str(location.get("file") or "")
            try:
                number = int(location.get("line") or 0)
            except (TypeError, ValueError):
                return None
            if not relative or number < 1:
                return None
            if relative not in source_lines:
                try:
                    source_lines[relative] = (source_root / relative).read_text(
                        encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    source_lines[relative] = []
            lines = source_lines[relative]
            if number <= len(lines):
                return lines[number - 1].strip()
            return None

        for association in associations:
            if not isinstance(association, dict):
                continue
            knob = str(association.get("knob_name") or "")
            control = [str(value) for value in association.get("control_flow_functions") or [] if value]
            data = [str(value) for value in association.get("data_flow_functions") or [] if value]
            function_flow = ", ".join(data or control)
            for context, functions in (("data_flow", data[:16]), ("control_flow", control[:16])):
                for function in functions:
                    location = locations.get(function, {}) if isinstance(locations, dict) else {}
                    identity = json.dumps([knob, context, function], sort_keys=True)
                    values.append({
                        "id": "mysql-code-" + hashlib.sha1(identity.encode()).hexdigest()[:16],
                        "name": function,
                        "db": "mysql",
                        "category": context,
                        "description": knob,
                        "functionFlow": function_flow or None,
                        "controlFlowFunctions": control,
                        "dataFlowFunctions": data,
                        "dataFlow": None,
                        "codeSnippet": definition_line(location),
                        "file": location.get("file"),
                        "line": location.get("line"),
                        "detail": "Original MySQL parameter/function association with the matched MySQL 8.0 source definition.",
                        "availability": {
                            "functionFlow": "Original MySQL control/data flow function list; not a runtime trace.",
                            "dataFlow": "Source location is available when the function definition was indexed.",
                        },
                        "provenance": {"association": str(association_path), "source_root": str(source_root or "")},
                        "source": "MySQL source association",
                    })
        return values

    def _live_lab_comparison(self, row):
        """Build a TPCC comparison from durable samples while a run is active."""
        if _lab_tps_summary is None or _lab_tps_comparison is None:
            return {}
        run_id = str(row.get("run_id") or "")
        if not run_id:
            return {}
        config = decode(row.get("config_json"), {}) or {}
        pressure_target = config.get("pressure_target_tps")
        phases = {}
        for phase in ("baseline", "pressure_before", "pressure_after"):
            # Query each phase separately so the short pre-tuning window is
            # not truncated by the global sample limit.
            phase_samples = [
                {
                    "phase": item.get("phase"),
                    "elapsed_seconds": item.get("elapsed_seconds"),
                    "metrics": decode(item.get("metrics_json"), {}) or {},
                }
                for item in self._rows(
                    "SELECT phase,elapsed_seconds,metrics_json FROM lab_samples "
                    "WHERE run_id=? AND phase=? ORDER BY sample_id DESC LIMIT 5000",
                    (run_id, phase),
                )
            ]
            if not phase_samples:
                continue
            duration = max(float(item.get("elapsed_seconds") or 0.0) for item in phase_samples)
            business = _lab_tps_summary(phase_samples, phase, "business", duration)
            pressure = _lab_tps_summary(phase_samples, phase, "pressure", duration)
            if business.get("steady_sample_count", 0) < 3:
                continue
            phases[phase] = {
                "phase": phase,
                "duration_seconds": duration,
                "business_tps_summary": business,
                "pressure_tps_summary": pressure,
            }
            if pressure_target is not None:
                phases[phase]["pressure_target_tps"] = pressure_target
        if "pressure_before" not in phases or "pressure_after" not in phases:
            return {}
        comparison = _lab_tps_comparison(phases)
        if comparison.get("pressure_before_tps") is None or comparison.get("pressure_after_tps") is None:
            return {}
        return comparison

    def _related_lab_payload(self, row):
        result = decode(row.get("result_json"), {}) or {}
        comparison = result.get("comparison") or {}
        if not comparison and str(row.get("status") or "") in {"queued", "running"}:
            comparison = self._live_lab_comparison(row)
        return {
            "run_id": row.get("run_id"),
            "scenario_id": row.get("scenario_id"),
            "title": row.get("title"),
            "status": row.get("status"),
            "phase": row.get("phase"),
            "requested_at": row.get("requested_at"),
            "comparison": comparison,
            "tuningStatus": (result.get("tuning") or {}).get("status"),
        }

    def related_lab_run(self, incident_id):
        """Return the compact lab comparison associated with this incident."""
        run_id = ""
        incident_rows = self._rows(
            "SELECT alert_json FROM incidents WHERE incident_id=?",
            (incident_id,),
        )
        if incident_rows:
            alert = decode(incident_rows[0].get("alert_json"), {}) or {}
            labels = alert.get("labels") or {}
            run_id = str(labels.get("run_id") or "")
        if run_id:
            lab_rows = self._rows(
                "SELECT * FROM lab_runs WHERE run_id=? AND kind='sysinsight'",
                (run_id,),
            )
            if lab_rows:
                return self._related_lab_payload(lab_rows[0])
        for row in self._rows("SELECT * FROM lab_runs WHERE kind='sysinsight' ORDER BY requested_at DESC LIMIT 100"):
            result = decode(row.get("result_json"), {}) or {}
            ids = [
                str(item.get("incident_id"))
                for item in ((result.get("sysinsight_state") or {}).get("current_incidents") or [])
                if isinstance(item, dict) and item.get("incident_id")
            ]
            if str(incident_id) in ids:
                return self._related_lab_payload(row)
        return None

    def experiment(self, row):
        result = decode(row.get('result_json'), {}) if 'result_json' in row else row.get('result') or {}
        config = decode(row.get('config_json'), {}) if 'config_json' in row else row.get('config') or {}
        tuning = result.get('tuning') or {}
        comparison = result.get('comparison') or {}
        ids = [item.get('incident_id') for item in (result.get('sysinsight_state') or {}).get('current_incidents', [])]
        return {'run_id': row['run_id'], 'kind': row['kind'], 'scenario_id': row['scenario_id'],
            'title': row.get('title'), 'status': row['status'], 'phase': row.get('phase'),
            'requested_at': row['requested_at'], 'started_at': row.get('started_at'), 'finished_at': row.get('finished_at'),
            'error': row.get('error'), 'config': config, 'comparison': comparison,
            'candidateSource': tuning.get('source'), 'candidateSourceType': tuning.get('source_type'),
            'tuningStatus': tuning.get('status'), 'application': tuning.get('application') or {},
            'incidentIds': ids,
            'phases': {name: {k: phase.get(k) for k in ['phase', 'duration_seconds', 'business_tps_summary', 'pressure_tps_summary']}
                       for name, phase in (result.get('phases') or {}).items()},
            'evidenceNote': 'This experiment replays a previously measured LLM system-parameter candidate. The separately linked alert workflow makes fresh LLM calls; they are different measurements.'}

    def overview(self):
        counts = {table: self._rows('SELECT count(*) n FROM ' + table)[0]['n']
                  for table in ('incidents', 'lab_runs')}
        statuses = {row['status']: row['n'] for row in self._rows('SELECT status,count(*) n FROM incidents GROUP BY status')}
        latest_alerts = [self._alert(row, False) for row in self._rows('SELECT * FROM incidents ORDER BY started_at DESC LIMIT 8')]
        runs = [self.experiment(row) for row in self._rows('SELECT * FROM lab_runs ORDER BY requested_at DESC LIMIT 12')]
        args = self.bridge.args
        return {'hosts': self.hosts(), 'counts': counts, 'workflowCounts': {'incidents': statuses},
            'recentRuns': runs, 'recentAlerts': latest_alerts,
            'automation': {'model': getattr(args, 'model', None),
                'sysinsightFullChain': getattr(args, 'sysinsight_full_chain', None),
                'currentAlertFiring': bool(getattr(self.bridge, 'last_alert_snapshot', None)),
                'collectionError': self.bridge.last_collection_error},
            'capabilities': [
                {'name': 'Alert → perf → source → LLM → apply/retest/restore', 'state': 'enabled' if getattr(args,'sysinsight_full_chain',False) else 'disabled', 'detail': 'Open an alert to inspect measured evidence and restoration, not just workflow status.'},
                {'name': 'SHAP attribution', 'state': 'experimental' if (ROOT / ('models/sysinsight_mysql_tps' if str(getattr(args, 'dbms', '')).lower() in {'mysql', 'mariadb'} else 'models/sysinsight_pg12_tps') / 'manifest.json').is_file() else 'unavailable', 'detail': 'Tree-path-dependent TreeSHAP of a local {} foreground-TPS-retention model, trained on measured cases. Prediction explanation, not causality or LLM reasoning. Per-alert version, validation and range warnings retained.'.format('MySQL 8.0' if str(getattr(args, 'dbms', '')).lower() in {'mysql', 'mariadb'} else 'PG12')},
                {'name': 'Host / database / TPS monitoring', 'state': 'external', 'detail': 'Available in the existing Grafana dashboards; not duplicated here.'},
            ], 'schema': self.schema(), 'links': {'lab': '/lab', 'automation': '/ui'}}

    def alert_rules(self):
        try:
            payload = self.bridge.prometheus._get("/api/v1/rules", {"type": "alert"})
            values = []
            selected_alert = str(getattr(self.bridge.args, "alert_name", "") or "")
            for group in payload.get("data", {}).get("groups", []):
                for rule in group.get("rules", []):
                    if selected_alert and rule.get("name") != selected_alert:
                        continue
                    labels = rule.get("labels", {}) or {}
                    try:
                        drop_percent = float(labels.get("drop_percent"))
                    except (TypeError, ValueError):
                        drop_percent = None
                    values.append({"id": group["name"] + ":" + rule["name"], "name": rule["name"],
                                   "desc": rule.get("annotations", {}).get("description"), "reason": rule.get("annotations", {}).get("summary"),
                                   "alertField": rule.get("query"), "threshold": None,
                                   "metric": labels.get("metric"), "dropPercent": drop_percent,
                                   "period": rule.get("duration"),
                                   "durationSeconds": duration_seconds(rule.get("duration")),
                                   "state": rule.get("state"),
                                   "health": rule.get("health"), "lastError": rule.get("lastError"),
                                   "severity": labels.get("severity"),
                                   "source": "Prometheus loaded rules", "file": group.get("file")})
            return values
        except Exception as exc:
            raise RuntimeError("Prometheus rules unavailable: " + str(exc))

    def get(self, resource, query):
        def arg(name, default):
            return (query.get(name) or [default])[-1]
        try:
            limit = max(1, min(200, int(arg("limit", 50))))
            offset = max(0, min(1000000, int(arg("offset", 0))))
        except (TypeError, ValueError):
            raise ValueError("invalid pagination")
        search = str(arg("q", ""))[:500]
        full = str(arg("full", "0")).lower() in {"1", "true", "yes", "on"}
        parts = resource.split("/", 1)
        category = parts[0]
        identity = parts[1] if len(parts)>1 else ""
        allowed_filters = {"hosts": ("status", "dbType", "ip"), "alerts": ("status", "severity", "reason"),
                           "code": ("db", "category")}
        filters = {key: str(arg(key, ""))[:500] for key in allowed_filters.get(category, ()) if arg(key, "")}
        if category == "functionDetails":
            data = self.function_details(identity)
        elif category == "schema":
            data = self.schema()
        elif category == "hosts":
            hosts = self.hosts()
            if search:
                hosts = [host for host in hosts if search.lower() in json.dumps(host).lower()]
            hosts = [host for host in hosts if self._matches(host, filters)]
            data = {"items": hosts[offset:offset+limit], "total": len(hosts)}
        elif category == "alerts":
            if identity:
                rows = self._rows("SELECT * FROM incidents WHERE incident_id=?", (identity,))
                if not rows:
                    raise KeyError("alert not found")
                data = self._alert(rows[0], full=full)
            else:
                data = self.alerts(limit, offset, search, filters)
        elif category in {"manual", "code", "alertRules"}:
            values = self.references(category) if category in {"manual", "code"} else self.alert_rules()
            if search:
                values = [v for v in values if search.lower() in json.dumps(v,ensure_ascii=False).lower()]
            values = [v for v in values if self._matches(v, filters)]
            data = {"items": values[offset:offset+limit], "total": len(values)}
        elif category == "overview":
            data = self.overview()
        else:
            raise KeyError("unknown KeenInsight resource")
        return dict(clean(data), schemaVersion=VERSION, updatedAt=now(), limit=limit, offset=offset)

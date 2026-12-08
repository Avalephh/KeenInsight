"""Regression tests for the MySQL demo stack and its shared evidence contracts."""
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_locations import (canonical_symbol, describe_function, load_index,
                                missing_symbol_scope, source_root)
from keeninsight_portal import KeenInsightPortal
from mysql_lab_controller import MySQLLabController, _duration_seconds
from mysql_temporary_config import live_whitelist
from sysinsight_original_llm import restrict_promptlib_to_knobs
from sysinsight_shap import MYSQL_MODEL, explain, read_rates
from sysinsight_prometheus import default_queries, mysql_queries


ROOT = Path(__file__).resolve().parent


class MySQLLabConfigTests(unittest.TestCase):
    def setUp(self):
        self.controller = object.__new__(MySQLLabController)
        self.case = {"scenario_id": "tp_payment_hot", "title": "Payment hot", "clients": 3,
                     "pressure_target_tps": 900}

    def test_default_windows_cover_the_alert_hold(self):
        config = self.controller._config(self.case, {})
        self.assertEqual(config["baseline_seconds"], 60)
        self.assertEqual(config["pressure_seconds"], 240)
        self.assertEqual(config["pressure_before_seconds"], 150)
        self.assertEqual(config["pressure_after_seconds"], 90)
        self.assertEqual(config["dbms"], "mysql")

    def test_alert_rule_duration_drives_the_pressure_window(self):
        class Prometheus:
            def _get(self, path, params):
                return {"data": {"groups": [{"rules": [
                    {"name": "SysInsightMySQLDemoAnomaly", "duration": 60},
                ]}]}}
        self.controller.bridge = SimpleNamespace(
            prometheus=Prometheus(),
            args=SimpleNamespace(alert_name="SysInsightMySQLDemoAnomaly"),
        )
        config = self.controller._config(self.case, {})
        self.assertEqual(config["alert_rule_hold_seconds"], 60)
        self.assertEqual(config["alert_rule_tuning_window_seconds"], 90)
        self.assertEqual(config["pressure_before_seconds"], 90)
        self.assertEqual(config["pressure_after_seconds"], 90)
        continuous = self.controller._config(
            self.case, {"continuous_seconds": 120}, continuous_mode="pressure")
        self.assertEqual(continuous["auto_tune_seconds"], 90)
        self.assertEqual(continuous["pressure_before_seconds"], 90)

    def test_duration_parser_accepts_prometheus_values(self):
        self.assertEqual(_duration_seconds(120), 120)
        self.assertEqual(_duration_seconds("120s"), 120)
        self.assertEqual(_duration_seconds("2m"), 120)
        self.assertEqual(_duration_seconds("1m30s"), 90)
        self.assertIsNone(_duration_seconds("bad"))

    def test_pressure_continuous_mode_skips_baseline_and_auto_tunes(self):
        config = self.controller._config(
            self.case, {"continuous_seconds": 120, "auto_tune_seconds": 60},
            continuous_mode="pressure",
        )
        self.assertTrue(config["continuous"])
        self.assertTrue(config["skip_baseline"])
        self.assertEqual(config["auto_tune_seconds"], 150)
        self.assertEqual(config["pressure_before_seconds"], 150)
        self.assertEqual(config["pressure_after_seconds"], 120)


@unittest.skipUnless(source_root(dbms="mysql"), "MySQL source tree is not installed")
class MySQLWhitelistTests(unittest.TestCase):
    def test_llm_whitelist_contains_only_dynamic_lab_parameters(self):
        whitelist = live_whitelist()
        self.assertIn("innodb_buffer_pool_size", whitelist)
        self.assertIn("max_connections", whitelist)
        self.assertNotIn("innodb_log_file_size", whitelist)

    def test_prompt_knob_lists_are_filtered_to_whitelist(self):
        class Prompt:
            hyperparameters = ["innodb_buffer_pool_size", "innodb_log_file_size"]
            store_updateKnobs = [
                {"knob_name": "innodb_buffer_pool_size"},
                {"knob_name": "innodb_log_file_size"},
            ]
            store_csv_func_to_knob = {}
            replacements = {"variable": ["innodb_buffer_pool_size", "innodb_log_file_size"],
                            "uKnobs": [{"knob_name": "innodb_buffer_pool_size"},
                                       {"knob_name": "innodb_log_file_size"}],
                            "dataflow": [], "searchRule": [], "rulebase": []}
            config = {"innodb_buffer_pool_size": 1, "innodb_log_file_size": 1}
        prompt = Prompt()
        restrict_promptlib_to_knobs(prompt, {"innodb_buffer_pool_size"})
        self.assertEqual(prompt.hyperparameters, ["innodb_buffer_pool_size"])
        self.assertEqual(prompt.replacements["variable"], ["innodb_buffer_pool_size"])
        self.assertEqual([row["knob_name"] for row in prompt.replacements["uKnobs"]], ["innodb_buffer_pool_size"])
        self.assertEqual(prompt.store_updateKnobs, [{"knob_name": "innodb_buffer_pool_size"}])
        self.assertEqual(prompt.config, {"innodb_buffer_pool_size": 1})


class MySQLFunctionLocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = source_root(dbms="mysql")
        cls.index = load_index(cls.root, dbms="mysql") if cls.root else {}

    @unittest.skipUnless(source_root(dbms="mysql"), "MySQL source tree is not installed")
    def test_innodb_symbol_resolves_to_a_real_definition(self):
        details = describe_function("btr_cur_search_to_nth_level", self.index, root=self.root)
        self.assertIsNotNone(details)
        self.assertEqual(details["file"], "storage/innobase/btr/btr0cur.cc")
        self.assertEqual(details["line"], 619)
        self.assertIn("Searches an index tree", details["description"] or "")

    def test_mysql_index_is_available_for_portal_enrichment(self):
        self.assertGreater(len(self.index), 1000)

    def test_cpp_template_names_canonicalize_and_namespaced_methods_resolve(self):
        self.assertEqual(canonical_symbol("Buf_fetch<Buf_fetch_normal>::read_page"),
                         "Buf_fetch::read_page")
        details = describe_function("Adaptive_flush::page_recommendation", self.index, root=self.root)
        self.assertIsNotNone(details)
        self.assertEqual(details["file"], "storage/innobase/buf/buf0flu.cc")

    def test_system_symbols_are_classified_instead_of_reported_as_mysql_gaps(self):
        self.assertEqual(missing_symbol_scope("start_thread"), "runtime")
        self.assertEqual(missing_symbol_scope("MYSQLparse"), "generated")
        self.assertEqual(missing_symbol_scope("ib_log_writer"), "thread")
        self.assertEqual(missing_symbol_scope("do_syscall_64"), "kernel")


class MySQLSourceEvidenceTests(unittest.TestCase):
    def test_manual_and_code_pages_use_mysql_assets(self):
        portal = object.__new__(KeenInsightPortal)
        portal.bridge = SimpleNamespace(args=SimpleNamespace(dbms="mysql", pg_version="8.0.42"))
        portal._cache = {}
        portal._cache_lock = __import__("threading").RLock()
        manual = portal.references("manual")
        code = portal.references("code")
        self.assertGreater(len(manual), 10)
        self.assertTrue(any(row["title"] == "innodb_buffer_pool_size" for row in manual))
        self.assertGreater(len(code), 10)
        self.assertTrue(all(row["db"] == "mysql" for row in code))
        if source_root(dbms="mysql"):
            self.assertTrue(any(row.get("file") and row.get("line") for row in code))


class MySQLPrometheusQueryTests(unittest.TestCase):
    def test_mysql_queries_use_the_mysql_job_and_schema(self):
        queries = mysql_queries("keeninsight_tpcc")
        self.assertEqual(queries["active_sessions"],
                         'mysql_global_status_threads_running{job="mysql"}')
        self.assertIn('job="mysql"', queries["transactions_rolled_back"])
        self.assertIn('schema="keeninsight_tpcc"', queries["database_size_bytes"])
        self.assertIn('operation="read"', queries["tuples_returned"])
        self.assertEqual(default_queries("keeninsight_tpcc", "mysql"), queries)
        self.assertIn('job="postgres"', default_queries("keeninsight", "postgresql")["transactions_committed"])


class MySQLShapTests(unittest.TestCase):
    def test_mysql_counts_profile_is_accepted(self):
        profile = ROOT / "results" / "mysql_normal_profile.csv"
        if not profile.is_file():
            self.skipTest("MySQL normal profile is not available")
        rates = read_rates(profile)
        self.assertGreater(len(rates), 100)
        self.assertIn("do_command", rates)

    @unittest.skipUnless(
        (ROOT / "models" / "sysinsight_mysql_tps" / "manifest.json").is_file(), "MySQL SHAP model is not trained")
    def test_mysql_model_explains_a_measured_pressure_profile(self):
        profiles = sorted((ROOT / "results" / "mysql_shap_windows").glob("**/anomaly_counts_tpcc.txt"))
        if not profiles:
            self.skipTest("no collected MySQL pressure profile is available")
        result = explain(profiles[0], MYSQL_MODEL, {"workload": "tpcc", "phase": "pressure_before",
                                                     "scenario_id": "tp_payment_hot"})
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["featureCount"], 10)
        self.assertGreater(len(result["features"]), 0)
        self.assertIn("reliability", result)
        manifest = json.loads((MYSQL_MODEL / "manifest.json").read_text(encoding="utf-8"))
        self.assertLess(manifest["validation"]["maePercentagePoints"], 5.0)
        self.assertIn("JOIN::optimize", manifest["featureNames"])
        self.assertIn("JOIN::make_join_plan", manifest["featureNames"])
        self.assertIn("JOIN::estimate_rowcount", manifest["featureNames"])
        self.assertEqual(manifest.get("featureFilter"), "MySQL source/function symbols only")
        self.assertFalse(any(name.startswith("std::") for name in manifest["featureNames"]))


if __name__ == "__main__":
    unittest.main()


class MySQLEnvironmentMetadataTests(unittest.TestCase):
    def test_profile_alias_resolves_to_the_live_server_version(self):
        from db_profile import resolve_profile
        profile = resolve_profile("mysql", "8.0.36")
        self.assertEqual(profile.version, "8.0.42")
        self.assertIn("8.0.42", profile.kernel_info)
        self.assertIn("30.82 GiB", profile.hardware_info)

    def test_rationale_normalizes_legacy_environment_terms(self):
        from tuning_rationale import normalize_terms
        text = normalize_terms(
            "MySQL 8.0.36 on a 15 GiB PostgreSQL host",
            "mysql",
            {"hardware_info": "4 vCPUs and 30.82 GiB RAM"},
            {"version": "8.0.42"},
        )
        self.assertIn("MySQL 8.0.42", text)
        self.assertIn("30.82 GiB", text)
        self.assertNotIn("8.0.36", text)
        self.assertNotIn("15 GiB", text)
        self.assertNotIn("PostgreSQL", text)


class EnglishMirrorTests(unittest.TestCase):
    def test_english_mysql_ui_matches_the_chinese_layout(self):
        import re
        for chinese_name, english_name in (
            ("experiment_lab.html", "experiment_lab_en.html"),
            ("bridge_ui.html", "bridge_ui_en.html"),
        ):
            chinese = (ROOT / chinese_name).read_text(encoding="utf-8")
            english = (ROOT / english_name).read_text(encoding="utf-8")
            self.assertFalse(any("一" <= char <= "鿿" for char in english))
            chinese_css = re.findall(r"<style[^>]*>(.*?)</style>", chinese, re.S)[-1]
            english_css = re.findall(r"<style[^>]*>(.*?)</style>", english, re.S)[-1]
            self.assertEqual(chinese_css, english_css)

    def test_english_mysql_dashboards_exist(self):
        dashboards = ROOT.parent / "monitoring" / "dashboards"
        for name in ("sysinsight-mysql-experiment-lab-en.json",
                     "sysinsight-mysql-dream-automation-en.json"):
            payload = json.loads((dashboards / name).read_text(encoding="utf-8"))
            self.assertEqual(payload["uid"], name[:-5])
            self.assertFalse(any("一" <= char <= "鿿"
                                 for char in json.dumps(payload, ensure_ascii=False)))


class MySQLCodeInsightTests(unittest.TestCase):
    def test_consolidation_excludes_parent_system_and_rollback_frames(self):
        from types import SimpleNamespace
        portal = object.__new__(KeenInsightPortal)
        portal.bridge = SimpleNamespace(args=SimpleNamespace(dbms="mysql"))
        import threading
        portal._function_locations_lock = threading.RLock()
        portal._function_locations = {}
        portal._function_locations_root = None
        hot = [
            {"Function": "JOIN::optimize", "Sample Rate": 9.1, "Diff From Mean": 7.4,
             "SourceFile": "sql/sql_optimizer.cc", "SourceLine": 337},
            {"Function": "check_quick_select", "Sample Rate": 5.0, "Diff From Mean": 1.6,
             "SourceFile": "sql/range_optimizer/index_range_scan_plan.cc", "SourceLine": 568},
            {"Function": "IndexRangeScanIterator::Read", "Sample Rate": 4.7, "Diff From Mean": 1.0,
             "SourceFile": "sql/range_optimizer/index_range_scan.cc", "SourceLine": 359},
            {"Function": "handler::multi_range_read_next", "Sample Rate": 4.7, "Diff From Mean": 1.0,
             "SourceFile": "sql/handler.cc", "SourceLine": 6438},
            {"Function": "do_command", "Sample Rate": 78.0, "Diff From Mean": 9.0},
            {"Function": "start_thread", "Sample Rate": 78.0, "Diff From Mean": 9.0},
            {"Function": "trx_rollback_for_mysql", "Sample Rate": 6.6, "Diff From Mean": 3.8},
            {"Function": "row_ext_create_func", "Sample Rate": 7.5, "Diff From Mean": 4.7},
        ]
        source = {
            "static_parameter_evidence": [{
                "knob_name": "read_rnd_buffer_size", "function": "check_quick_select",
                "file": "sql/range_optimizer/index_range_scan_plan.cc", "line": 568,
                "context": "data_flow",
            }],
            "runtime_call_chains": [{
                "samples": 100,
                "frames": ["connection", "start_thread", "do_command",
                           "Sql_cmd_update::execute_inner", "IndexRangeScanIterator::Read",
                           "handler::multi_range_read_next", "handler::ha_index_read_map",
                           "ha_innobase::index_read", "row_search_mvcc"],
            }],
        }
        application = {
            "requested_configuration": {"read_rnd_buffer_size": 393344},
            "pre_settings": {"read_rnd_buffer_size": "262144"},
            "session_configuration": {"read_rnd_buffer_size": 393344},
        }
        rationale = {"actions": [{
            "parameter": "read_rnd_buffer_size", "before": "262144", "after": "393344",
            "evidence": ["check_quick_select (sql/range_optimizer/index_range_scan_plan.cc:568)"],
        }]}
        match = {"matched_knob": [{
            "knob_name": "read_rnd_buffer_size",
            "data_flow_functions": ["check_quick_select"],
            "control_flow_functions": [],
        }]}
        result = portal._code_insight(hot, hot, source, application, rationale, match)
        self.assertIsNotNone(result)
        self.assertEqual(result["parameters"][0]["parameter"], "read_rnd_buffer_size")
        names = {node["function"] for phase in result["parameters"][0]["phases"]
                 for node in phase["functions"]}
        self.assertIn("check_quick_select", names)
        self.assertIn("IndexRangeScanIterator::Read", names)
        self.assertNotIn("do_command", names)
        self.assertNotIn("start_thread", names)
        self.assertNotIn("trx_rollback_for_mysql", names)
        self.assertIn("do_command", [x["function"] for x in result["excluded"]["parentFrames"]["items"]])
        self.assertIn("trx_rollback_for_mysql", [x["function"] for x in result["excluded"]["rollbackNoise"]["items"]])

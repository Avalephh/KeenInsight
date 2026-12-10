import unittest

from experiments.ebpf.mysql_catalog import (
    LOW_LEVEL,
    MYSQL_PROBES,
    choose_probes,
    filter_low_level,
)
from experiments.ebpf.mysql_collector import parse_symbols, source


class MySQLProbeCatalogTests(unittest.TestCase):
    def test_diagnostic_profile_contains_paper_functions_and_kernel_io(self):
        names, label = choose_probes("diagnostic")
        self.assertEqual(label, "mysql_diagnostic")
        for required in (
            "vfs_write",
            "log_buffer_flush_to_disk",
            "log_write_up_to",
            "log_free_check_wait",
            "log_writer_wait_on_checkpoint",
            "log_files_wait_for_next_file_available",
            "buf_flush_do_batch",
            "lock_wait_suspend_thread",
        ):
            self.assertIn(required, names)

    def test_resident_profile_keeps_low_frequency_semantic_probes(self):
        names, _ = choose_probes("resident")
        self.assertEqual(names, [
            "vfs_write",
            "log_writer_wait_on_checkpoint",
            "log_files_wait_for_next_file_available",
        ])

    def test_boundary_profile_has_no_probes(self):
        self.assertEqual(choose_probes("boundary")[0], [])

    def test_low_level_record_access_is_filtered(self):
        self.assertTrue(set(LOW_LEVEL))
        filtered = filter_low_level(["log_free_check_wait", "row_search_mvcc"])
        self.assertEqual(filtered, ["log_free_check_wait"])
        with self.assertRaises(ValueError):
            filter_low_level(["not_a_probe"])

    def test_unknown_profile_is_rejected(self):
        with self.assertRaises(ValueError):
            choose_probes("unknown")

    def test_metrics_cover_every_catalog_entry(self):
        generated = source()
        for probe in MYSQL_PROBES:
            if probe.kind == "user":
                self.assertIn("enter_" + str(probe.id), generated)
                self.assertIn("leave_" + str(probe.id), generated)

    def test_nm_output_parser_keeps_function_addresses(self):
        parsed = parse_symbols(
            "0000000000012345 T log_free_check_wait\n"
            "0000000000012346 t static_helper\n"
            "0000000000012347 D data_not_code\n"
        )
        self.assertEqual(parsed["log_free_check_wait"], 0x12345)
        self.assertEqual(parsed["static_helper"], 0x12346)
        self.assertNotIn("data_not_code", parsed)


if __name__ == "__main__":
    unittest.main()

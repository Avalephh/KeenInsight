import unittest

from experiments.ebpf.mysql_tuning import diagnose, rank_functions


class MySQLTuningPlanTests(unittest.TestCase):
    def snapshot(self):
        return {"type": "function_snapshot", "functions": {
            "log_write_up_to": {"interval": {"calls": 300, "duration_ns": 900000000, "bytes": 0}},
            "buf_flush_do_batch": {"interval": {"calls": 4, "duration_ns": 200000000, "bytes": 20}},
            "lock_wait_suspend_thread": {"interval": {"calls": 10, "duration_ns": 1000000, "bytes": 0}},
        }}

    def test_ranked_functions_exclude_unmapped_and_low_level_noise(self):
        rows = rank_functions(self.snapshot())
        self.assertEqual([row["function"] for row in rows],
                         ["log_write_up_to", "buf_flush_do_batch"])

    def test_candidate_is_ready_only_for_mapped_function(self):
        plan = diagnose(self.snapshot(), {"innodb_redo_log_capacity": 1073741824,
                                           "max_connections": 500})
        self.assertEqual(plan["status"], "candidate_ready")
        self.assertEqual(plan["matchedKnobs"], ["innodb_redo_log_capacity"])
        self.assertEqual(plan["candidate"], {"innodb_redo_log_capacity": 1073741824})

    def test_no_hot_function_stays_insufficient(self):
        plan = diagnose({"functions": {}}, {"innodb_redo_log_capacity": 1})
        self.assertEqual(plan["status"], "insufficient_evidence")
        self.assertEqual(plan["candidate"], {})


if __name__ == "__main__":
    unittest.main()

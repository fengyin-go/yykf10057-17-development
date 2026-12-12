"""规则集换用办理的契约测试：不经过 HTTP，直接在隔离数据库上调用领域服务。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services import service_for
from app.store import store


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "workbench.db")})
        )
        store.__init__()
        self.svc = service_for("replacement")
        self.rule = service_for("rule")
        self.ruleset = service_for("ruleset")
        self.task = service_for("task")
        self.claim = service_for("claim")
        self.report = service_for("report")
        self.progress = service_for("progress")
        self._seed()

    def _seed(self):
        with store.edit_many("rule", "ruleset", "dataset", "task", "claim",
                             "report", "progress", "replacement") as modules:
            for module in modules:
                modules[module].clear()
            modules["rule"].extend([
                self._rule(1, "R1", "已确认"),
                self._rule(2, "R2", "已确认"),
                self._rule(5, "R5", "已确认"),
                self._rule(9, "R9", "草稿"),
            ])
            modules["ruleset"].extend([
                self._ruleset(7, "S7", "R1, R2"),
                self._ruleset(8, "S8", "R1, R2"),
            ])
            modules["dataset"].append({
                "id": 1, "status": "已确认", "pending": False, "abnormal": False,
                "数据集名称": "D1", "来源系统": "src", "行数估计": "10",
                "格式类型": "csv", "登记编号": "DATA-1", "负责人": "x",
                "生效版本": "1.0", "附注": "",
            })

    @staticmethod
    def _rule(rid, name, status):
        return {"id": rid, "status": status, "pending": status != "已确认",
                "abnormal": False, "规则名称": name, "校验类型": "not_null",
                "阈值参数": "1", "适用字段": "行数估计", "登记编号": f"RULE-{rid}",
                "负责人": "x", "生效版本": "1.0", "附注": ""}

    @staticmethod
    def _ruleset(rid, name, rules):
        return {"id": rid, "status": "已确认", "pending": False, "abnormal": False,
                "规则集名称": name, "包含规则": rules, "执行顺序": "sequential",
                "阻断策略": "fail-fast", "登记编号": f"RS-{rid}", "负责人": "x",
                "生效版本": "1.0", "附注": ""}

    def _start_inflight(self, ruleset_id):
        task, _ = self.task.create_entry({
            "数据集编号": str(ruleset_id), "规则集编号": str(ruleset_id),
            "提交时间": "2026-12-12 09:00:00"})
        self.task.run_action(task["id"], "提交任务")
        self.claim.acquire_lease(str(task["id"]), "node-1")
        self.progress.update_pipeline_progress(
            str(task["id"]), "claim_acquired", 2, 5)
        return task

    def _finish(self, task):
        self.report.generate_pipeline_report(
            str(task["id"]), [{"row_index": 1, "passed": True, "issues": []}])
        self.progress.update_pipeline_progress(str(task["id"]), "completed", 5, 5)

    def _state(self, entry):
        return {item["规则集"]: item for item in entry["items"]}

    def test_batch_submit_partial_effective_and_receipts(self):
        task = self._start_inflight(8)
        result = self.svc.submit_batch({
            "batch_ref": "B1",
            "items": [
                {"ruleset": "S7", "old_rule": "R1", "new_rule": "R5"},
                {"ruleset": "S8", "old_rule": "R1", "new_rule": "R5"},
            ],
        })
        entry = result["entry"]
        items = self._state(entry)
        self.assertTrue(items["S7"]["effective"])
        self.assertIn("RCPT-B1-7", items["S7"]["回执编号"])
        self.assertEqual(items["S8"]["state"], "waiting_validation")
        self.assertTrue(items["S8"]["在途任务"])
        self.assertIsNone(items["S8"]["回执编号"])
        self.assertEqual(entry["summary"]["effective"], 1)
        self.assertEqual(store.find("ruleset", 7)["包含规则"], "R5, R2")
        self.assertEqual(store.find("ruleset", 8)["包含规则"], "R1, R2")

        self._finish(task)
        refreshed = self.svc.refresh_batch("B1")["entry"]
        self.assertEqual(refreshed["status"], "已生效")
        self.assertEqual(self._state(refreshed)["S8"]["state"], "effective")
        self.assertEqual(store.find("ruleset", 8)["包含规则"], "R5, R2")

    def test_unconfirmed_rule_waits_without_half_switch(self):
        result = self.svc.submit_batch({
            "batch_ref": "B2",
            "items": [{"ruleset": "S7", "old_rule": "R1", "new_rule": "R9"}],
        })
        item = result["entry"]["items"][0]
        self.assertEqual(item["state"], "waiting_rules")
        self.assertIsNone(item["回执编号"])
        self.assertEqual(store.find("ruleset", 7)["包含规则"], "R1, R2")

    def test_duplicate_rule_in_candidate_is_rejected(self):
        result = self.svc.submit_batch({
            "batch_ref": "B3",
            "items": [{"ruleset": "S7", "old_rule": "R1", "new_rule": "R2"}],
        })
        item = result["entry"]["items"][0]
        self.assertEqual(item["state"], "rejected")
        self.assertFalse(item["checks"]["new_rule_not_duplicate"])

    def test_resubmit_keeps_effective_receipt(self):
        first = self.svc.submit_batch({
            "batch_ref": "B4",
            "items": [{"ruleset": "S7", "old_rule": "R1", "new_rule": "R5"}],
        })["entry"]
        receipt = self._state(first)["S7"]["回执编号"]
        again = self.svc.submit_batch({
            "batch_ref": "B4",
            "items": [
                {"ruleset": "S7", "old_rule": "R1", "new_rule": "R5"},
                {"ruleset": "S8", "old_rule": "R1", "new_rule": "R5"},
            ],
        })["entry"]
        items = [i for i in again["items"] if i["规则集"] == "S7" and i["effective"]]
        self.assertEqual(items[0]["回执编号"], receipt)
        self.assertTrue(self._state(again)["S8"]["effective"])
        self.assertEqual(store.find("ruleset", 8)["包含规则"], "R5, R2")

    def test_execution_view_only_uses_effective_orchestration(self):
        self._start_inflight(8)
        self.svc.submit_batch({
            "batch_ref": "B5",
            "items": [
                {"ruleset": "S7", "old_rule": "R1", "new_rule": "R5"},
                {"ruleset": "S8", "old_rule": "R1", "new_rule": "R5"},
            ],
        })
        waiting = self.svc.execution_view(8)
        self.assertTrue(waiting["waiting"])
        self.assertFalse(waiting["replacement_effective"])
        self.assertEqual(waiting["rules"], ["R1", "R2"])
        ready = self.svc.execution_view(7)
        self.assertTrue(ready["replacement_effective"])
        self.assertEqual(ready["rules"], ["R5", "R2"])
        self.assertIn("RCPT-B5-7", ready["replacement_receipt"])

    def test_execute_inflight_exclusion_does_not_block_own_round(self):
        self._start_inflight(8)
        self.svc.submit_batch({
            "batch_ref": "B6",
            "items": [{"ruleset": "S8", "old_rule": "R1", "new_rule": "R5"}],
        })
        task = self.task.list_entries(size=100)[0][-1]
        snapshot = self.svc.execution_view(8, exclude_task=task["id"])
        self.assertFalse(snapshot["waiting"])

    def test_unconfirmed_rule_after_rule_confirmed_switches_whole_set(self):
        self.svc.submit_batch({
            "batch_ref": "B7",
            "items": [{"ruleset": "S7", "old_rule": "R1", "new_rule": "R9"}],
        })
        with store.edit("rule"):
            for row in store.rows("rule"):
                if row.get("规则名称") == "R9":
                    row["status"] = "已确认"
        refreshed = self.svc.refresh_batch("B7")["entry"]
        self.assertTrue(refreshed["items"][0]["effective"])
        self.assertEqual(store.find("ruleset", 7)["包含规则"], "R9, R2")


if __name__ == "__main__":
    unittest.main()

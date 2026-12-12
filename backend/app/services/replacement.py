"""规则集换用领域服务：按调度清单批量办理“把编排中的旧规则换成已确认的新规则”。

办理规则：
- 一次可提交多条记录，逐条核对规则集、原规则是否在编排中、新规则是否已确认，
  并为每条记录给出独立的逐套替换结果；
- 逐套结果只有“已生效”和“等待”两类关键状态：没有在途校验且整套新编排
  可执行时立即生效并发放生效回执，否则说明在等哪一项（在途校验/规则确认）；
- 生效时在同一事务里改写整套 ``包含规则``，不会出现一半旧规则一半新规则；
- 重提同一批号只补齐未生效记录，已经生效的记录沿用原回执编号。
"""
from __future__ import annotations

import re
import time
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

EFFECTIVE = "已生效"
WAITING_VALIDATION = "等待在途校验"
WAITING_RULES = "等待规则确认"
REJECTED = "核对未通过"

_STATE_KEYS = {
    EFFECTIVE: "effective",
    WAITING_VALIDATION: "waiting_validation",
    WAITING_RULES: "waiting_rules",
    REJECTED: "rejected",
}

_RULE_SPLIT = re.compile(r"[,，;；、\n]")


def _split_rules(raw: Any) -> list[str]:
    return [part.strip() for part in _RULE_SPLIT.split(str(raw or "")) if part.strip()]


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _match(rows: list[dict[str, Any]], ref: Any, name_field: str) -> dict[str, Any] | None:
    """按 id、名称或登记编号定位一条记录；用于兼容清单里的编号或名称写法。"""
    text = str(ref or "").strip()
    if not text:
        return None
    for row in rows:
        if str(row.get("id")) == text:
            return row
        if str(row.get(name_field, "")) == text:
            return row
        if str(row.get("登记编号", "")) == text:
            return row
    return None


class ReplacementService(BaseModuleService):
    MODULE = "replacement"
    ENTITY = "规则集换用批次"
    OPERATION_TERM = "办理换用"
    LIST_FIELDS = ["批次编号", "操作人员", "提交时间", "状态说明", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["批次编号"]
    STATUS_ORDER = ["待办理", "办理中", "已生效", "无法办理"]
    ACTION_RULES = {"办理换用": "已生效", "撤回记录": "无法办理"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 查询辅助
    @staticmethod
    def _tasks_for_ruleset(ruleset: dict[str, Any]) -> list[dict[str, Any]]:
        refs = {
            str(ruleset.get("id")),
            str(ruleset.get("规则集名称", "")),
            str(ruleset.get("登记编号", "")),
        }
        return [
            row for row in store.rows("task")
            if str(row.get("规则集编号", "")) in refs
        ]

    @staticmethod
    def _inflight(ruleset: dict[str, Any], exclude_task: int | None = None) -> list[dict[str, Any]]:
        """在途校验：已经领取租约、但还没有报告或未到终态的校验任务。

        旧编排的校验没收尾前不能切换，否则同一份报表可能半套旧规则、半套新规则。
        执行端为自己刚提交的任务取编排时，用 exclude_task 排除该任务本身。
        """
        tasks = ReplacementService._tasks_for_ruleset(ruleset)
        claims = store.rows("claim")
        reports = store.rows("report")
        progress = store.rows("progress")
        quarantines = store.rows("quarantine")
        finished_stages = {"completed", "failed", "quarantined"}
        blocking: list[dict[str, Any]] = []
        for task in tasks:
            task_ref = str(task.get("id"))
            if exclude_task is not None and str(exclude_task) == task_ref:
                continue
            # 只要调用方为任务登记了有效租约，就说明这一轮校验已经被领取；
            # 是否收尾统一看报告、隔离和进度终态。
            claims_for_task = [
                c for c in claims if str(c.get("任务编号")) == task_ref
                and c.get("status") != "已撤回"
            ]
            if not claims_for_task:
                continue
            if any(str(r.get("任务编号")) == task_ref for r in reports):
                continue
            if any(str(q.get("任务编号")) == task_ref and
                   q.get("status") == "已确认" for q in quarantines):
                continue
            stage = next(
                (p.get("当前阶段") for p in progress
                 if str(p.get("任务编号")) == task_ref), None)
            if stage in finished_stages:
                continue
            blocking.append({
                "task_id": task.get("id"),
                "claim_id": claims_for_task[0].get("id"),
                "stage": stage or "claim_acquired",
                "reason": "在途校验尚未收尾",
            })
        return blocking

    @staticmethod
    def _orchestration_check(names: list[str]) -> tuple[bool, list[str], list[dict[str, Any]]]:
        """整套新编排是否可执行：每条规则都必须存在且已经确认。"""
        rules = store.rows("rule")
        errors: list[str] = []
        resolved: list[dict[str, Any]] = []
        if len(set(names)) != len(names):
            errors.append("新编排含重复规则，无法作为整份编排执行")
        for name in names:
            rule = _match(rules, name, "规则名称")
            if rule is None:
                errors.append(f"规则 {name} 不存在")
                continue
            if rule.get("status") != "已确认":
                errors.append(f"规则 {name} 尚未确认（当前状态：{rule.get('status')}）")
                continue
            resolved.append(rule)
        if not names:
            errors.append("新编排为空，无法执行")
        return (not errors and bool(names)), errors, resolved

    # ------------------------------------------------------------------ 核对
    def _check_item(self, raw: dict[str, Any], seq: int) -> dict[str, Any]:
        rulesets = store.rows("ruleset")
        rules = store.rows("rule")
        ref = raw.get("ruleset", raw.get("规则集", raw.get("规则集编号")))
        old_ref = raw.get("old_rule", raw.get("原规则", raw.get("from_rule")))
        new_ref = raw.get("new_rule", raw.get("新规则", raw.get("to_rule", raw.get("规则"))))
        dataset = raw.get("dataset_ref", raw.get("dataset", raw.get("数据集编号"))) or ""
        ruleset = _match(rulesets, ref, "规则集名称")
        old_rule = _match(rules, old_ref, "规则名称")
        new_rule = _match(rules, new_ref, "规则名称")

        errors: list[str] = []
        checks = {
            "ruleset_found": ruleset is not None,
            "old_rule_found": old_rule is not None,
            "old_rule_in_ruleset": False,
            "new_rule_found": new_rule is not None,
            "new_rule_confirmed": bool(new_rule and new_rule.get("status") == "已确认"),
            "new_rule_not_same": True,
            "new_rule_not_duplicate": True,
        }
        item: dict[str, Any] = {
            "序号": seq,
            "规则集": str(ruleset.get("规则集名称")) if ruleset else str(ref or ""),
            "规则集编号": str(ruleset.get("id")) if ruleset else None,
            "原规则": str(old_rule.get("规则名称")) if old_rule else str(old_ref or ""),
            "新规则": str(new_rule.get("规则名称")) if new_rule else str(new_ref or ""),
            "数据集编号": str(dataset),
            "状态": REJECTED,
            "回执编号": None,
            "生效时刻": None,
            "原编排": [],
            "新编排": [],
            "在途任务": [],
            "说明": "",
        }
        if ruleset is None:
            errors.append(f"规则集 {ref} 不存在")
        if old_rule is None:
            errors.append(f"原规则 {old_ref} 不存在")
        if new_rule is None:
            errors.append(f"新规则 {new_ref} 不存在")
        elif new_rule.get("status") != "已确认":
            errors.append(
                f"新规则 {new_rule.get('规则名称')} 未确认，不能换用"
                f"（当前状态：{new_rule.get('status')}）")
        if old_rule and new_rule and old_rule.get("id") == new_rule.get("id"):
            checks["new_rule_not_same"] = False
            errors.append("新规则与原规则相同")

        if ruleset is not None:
            current = _split_rules(ruleset.get("包含规则"))
            item["原编排"] = current
            if old_rule is not None and str(old_rule.get("规则名称")) not in current:
                errors.append(
                    f"原规则 {old_rule.get('规则名称')} 不在规则集 "
                    f"{ruleset.get('规则集名称')} 的编排中")
            else:
                checks["old_rule_in_ruleset"] = old_rule is not None
            if old_rule is not None and new_rule is not None:
                new_name = str(new_rule.get("规则名称"))
                others = [
                    name for name in current
                    if name != str(old_rule.get("规则名称"))
                ]
                if new_name in others:
                    checks["new_rule_not_duplicate"] = False
                    errors.append(f"新规则 {new_name} 已在编排中，换用会产生重复规则")
                candidate = [
                    new_name if name == str(old_rule.get("规则名称")) else name
                    for name in current
                ]
                item["新编排"] = candidate
                ready, orchestration_errors, _ = self._orchestration_check(candidate)
                checks["orchestration_ready"] = ready
                checks["orchestration_errors"] = orchestration_errors
            else:
                item["新编排"] = current

        checks["errors"] = errors
        checks["结构有效"] = bool(
            ruleset is not None and old_rule is not None and new_rule is not None
            and checks.get("old_rule_in_ruleset") and checks.get("new_rule_not_same")
            and checks.get("new_rule_not_duplicate"))
        item["核对"] = checks
        if errors and checks["结构有效"]:
            # 唯一还缺的是新规则确认，这类记录明确说明在等什么，确认后即可换用。
            item["状态"] = WAITING_RULES
            item["说明"] = "尚未切换，等待新规则确认：" + "；".join(errors)
        elif errors:
            item["状态"] = REJECTED
            item["说明"] = "；".join(errors)
        else:
            item["状态"] = WAITING_VALIDATION
            item["说明"] = "核对通过，正在核对在途校验"
        return item

    # ------------------------------------------------------------------ 生效判定
    def _refresh_locked(self, batch: dict[str, Any],
                        exclude_task: int | None = None) -> None:
        """在已有写事务中重算逐套结果；满足条件时改写整套编排并发放回执。"""
        rulesets = store.rows("ruleset")
        for item in batch.get("明细", []):
            if item.get("状态") == EFFECTIVE:
                continue
            ruleset = _match(rulesets, item.get("规则集编号"), "规则集名称")
            if item.get("状态") == REJECTED and not self._recheck_item(item):
                continue
            if ruleset is None:
                item["状态"] = REJECTED
                item["说明"] = f"规则集 {item.get('规则集')} 不存在"
                continue
            item["规则集编号"] = str(ruleset.get("id"))
            current = _split_rules(ruleset.get("包含规则"))
            item["原编排"] = current
            old_name = str(item.get("原规则", ""))
            new_name = str(item.get("新规则", ""))
            if old_name not in current:
                item["状态"] = REJECTED
                item["说明"] = f"原规则 {old_name} 已不在编排中，无法换用（可能已被其它批次替换）"
                continue
            candidate = [new_name if name == old_name else name for name in current]
            item["新编排"] = candidate
            ready, errors, _ = self._orchestration_check(candidate)
            if not ready:
                item["状态"] = WAITING_RULES
                item["说明"] = "整套新编排尚不可执行：" + "；".join(errors)
                continue
            blocking = self._inflight(ruleset, exclude_task=exclude_task)
            item["在途任务"] = blocking
            if blocking:
                item["状态"] = WAITING_VALIDATION
                item["说明"] = (
                    "尚未切换，等待在途校验办完：" + "、".join(
                        f"任务 {task['task_id']}（{task['stage']}）" for task in blocking)
                    + "；恢复继续办理仍按老批号 "
                    + str(batch.get("批次编号"))
                    + " 查询，收尾后自动生效")
                batch["等待原因"] = item["说明"]
                continue
            batch.pop("等待原因", None)

            # 整套新编排可执行且无在途校验：改写编排并发放生效回执。
            receipt = item.get("回执编号") or (
                f"RCPT-{batch.get('批次编号')}-{ruleset.get('id')}")
            item["回执编号"] = receipt
            item["生效时刻"] = _now()
            item["状态"] = EFFECTIVE
            item["说明"] = (
                f"整套新编排已可执行，{old_name} 已换用 {new_name}，"
                f"生效回执 {receipt}")
            ruleset["包含规则"] = ", ".join(candidate)
            ruleset["编排修订"] = int(ruleset.get("编排修订") or 0) + 1
            ruleset["替换批次"] = batch.get("批次编号")
            ruleset["替换前编排"] = ", ".join(current)
            batch.pop("等待原因", None)
        batch["状态说明"] = self._batch_message(batch)

    @staticmethod
    def _recheck_item(item: dict[str, Any]) -> bool:
        """重提时只接受仍然成立的核对结果；失效的记录改判为未通过。"""
        checks = item.get("核对") or {}
        return bool(checks.get("ruleset_found") and checks.get("old_rule_found")
                    and checks.get("old_rule_in_ruleset")
                    and checks.get("new_rule_confirmed")
                    and checks.get("new_rule_not_same")
                    and checks.get("new_rule_not_duplicate"))

    @staticmethod
    def _batch_message(batch: dict[str, Any]) -> str:
        items = batch.get("明细", [])
        effective = [i for i in items if i.get("状态") == EFFECTIVE]
        waiting = [i for i in items if i.get("状态") in (WAITING_VALIDATION, WAITING_RULES)]
        rejected = [i for i in items if i.get("状态") == REJECTED]
        if not items:
            return "空批次"
        if len(effective) == len(items):
            return "整批已生效"
        if effective:
            return (f"{len(effective)} 套已生效，{len(waiting)} 套等待，"
                    f"{len(rejected)} 套核对未通过")
        if waiting:
            return f"等待办理：{len(waiting)} 套未生效，{len(rejected)} 套核对未通过"
        return f"无法办理：{len(rejected)} 套核对未通过"

    # ------------------------------------------------------------------ 对外操作
    def submit_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        batch_ref = str(
            payload.get("batch_ref") or payload.get("批次编号")
            or payload.get("批次号") or payload.get("batch") or "").strip()
        if not batch_ref:
            batch_ref = f"REPL-{time.strftime('%Y%m%d%H%M%S')}-{int(time.time() * 1000) % 1000}"
        operator = str(payload.get("operator") or payload.get("操作人员") or "值班员")
        raw_items = payload.get("items") or payload.get("明细") or payload.get("records")
        if not isinstance(raw_items, list) or not raw_items:
            return {"ok": False, "message": "至少提交一条换用记录", "entry": None}

        with store.edit_many("replacement", "ruleset", "rule", "task", "claim",
                             "report", "progress") as modules:
            batches = modules["replacement"]
            batch = next(
                (b for b in batches if b.get("批次编号") == batch_ref), None)
            created = batch is None
            if batch is None:
                batch = {
                    "id": max((int(b.get("id", 0)) for b in batches), default=0) + 1,
                    "批次编号": batch_ref,
                    "提交时间": _now(),
                    "操作人员": operator,
                    "明细": [],
                    "状态": "办理中",
                    "pending": True,
                    "abnormal": False,
                    "登记编号": f"REPL-{batch_ref}",
                    "负责人": operator,
                    "生效版本": "",
                    "附注": "规则集调度清单换用",
                    "状态说明": "",
                }
                batches.append(batch)
            else:
                batch["操作人员"] = operator

            seen: dict[str, bool] = {}
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                item = self._check_item(raw, len(batch["明细"]) + 1)
                ruleset_id = item.get("规则集编号")
                key = str(ruleset_id or item.get("规则集"))
                duplicate = key in seen
                seen[key] = True
                if duplicate:
                    item["状态"] = REJECTED
                    item["说明"] = "同一批次重复提交同一规则集"
                    item["核对"]["errors"] = [item["说明"]]
                    item["核对"]["结构有效"] = False
                    batch["明细"].append(item)
                    continue
                existing = next(
                    (old for old in batch["明细"]
                     if str(old.get("规则集编号") or old.get("规则集")) == key), None)
                if existing is not None:
                    if existing.get("状态") == EFFECTIVE:
                        # 已生效组保持原回执，不因重提而改写；同批重复的规则集
                        # 让位给已经生效的那一条，不生成重复明细。
                        if duplicate:
                            batch["明细"].remove(batch["明细"][-1])
                            continue
                        if str(existing.get("原规则")) != item.get("原规则") or \
                                str(existing.get("新规则")) != item.get("新规则"):
                            existing["说明"] = "该组已生效，重提内容与原批次不一致，保持原回执"
                        continue
                    existing["核对"] = item["核对"]
                    existing["说明"] = item["说明"]
                    existing["原规则"] = item["原规则"]
                    existing["新规则"] = item["新规则"]
                    existing["原编排"] = item["原编排"]
                    existing["新编排"] = item["新编排"]
                    if item.get("数据集编号"):
                        existing["数据集编号"] = item["数据集编号"]
                    if item["状态"] == REJECTED:
                        existing["状态"] = REJECTED
                    continue
                batch["明细"].append(item)

            self._refresh_locked(batch)
            batch["状态"] = self._batch_status(batch)
            batch["pending"] = batch["状态"] != "已生效"
            batch["abnormal"] = any(
                i.get("状态") == REJECTED for i in batch["明细"])
            result = self.public_batch(batch)
            return {
                "ok": batch["状态"] != "无法办理",
                "message": (("批次已创建" if created else "批次已重提") + "：" +
                            str(batch.get("状态说明") or "")),
                "entry": result,
            }

    def refresh_batch(self, batch_ref: str) -> dict[str, Any]:
        """按同一批号复查并推进逐套结果；GET 语义幂等，可反复调用。"""
        with store.edit_many("replacement", "ruleset", "rule", "task", "claim",
                             "report", "progress") as modules:
            batch = next(
                (b for b in modules["replacement"]
                 if b.get("批次编号") == batch_ref), None)
            if batch is None:
                return {"ok": False, "message": f"换用批次 {batch_ref} 不存在",
                        "entry": None}
            self._refresh_locked(batch)
            batch["状态"] = self._batch_status(batch)
            batch["pending"] = batch["状态"] != "已生效"
            return {"ok": True, "message": batch.get("状态说明") or "",
                    "entry": self.public_batch(batch)}

    def refresh_ruleset(self, ruleset: dict[str, Any]) -> None:
        """执行端取编排前先推进相关批次；与查询并发时由同一写锁串行化。"""
        with store.edit_many("replacement", "ruleset", "rule", "task", "claim",
                             "report", "progress") as modules:
            batches = modules["replacement"]
            wanted = str(ruleset.get("id"))
            for batch in batches:
                if not any(str(i.get("规则集编号")) == wanted for i in batch.get("明细", [])):
                    continue
                self._refresh_locked(batch)
                batch["状态"] = self._batch_status(batch)
                batch["pending"] = batch["状态"] != "已生效"

    def execution_view(self, ruleset_id: int, exclude_task: int | None = None) -> dict[str, Any]:
        """给规则执行端取一份一致的整份编排快照。

        刷新批次、判定生效和读取编排都在同一个写事务里完成，所以执行端看到的
        “这套规则现在到底用哪一版”和按同一批号查询看到的逐套结果永远对得上。
        exclude_task 用于排除执行端自己刚提交、尚未收尾的本轮任务。
        """
        with store.edit_many("replacement", "ruleset", "rule", "task", "claim",
                             "report", "progress") as modules:
            batches = modules["replacement"]
            wanted = str(ruleset_id)
            relevant = [b for b in batches
                        if any(str(i.get("规则集编号")) == wanted
                               for i in b.get("明细", []))]
            for batch in relevant:
                self._refresh_locked(batch, exclude_task=exclude_task)
                batch["状态"] = self._batch_status(batch)
            batch = max(relevant, key=lambda b: int(b.get("id") or 0), default=None)
            ruleset = next(
                (r for r in modules["ruleset"] if str(r.get("id")) == wanted), None)
            if ruleset is None:
                return {"found": False, "ruleset_id": ruleset_id}
            names = _split_rules(ruleset.get("包含规则"))
            rules = modules["rule"]
            rule_ids = []
            for name in names:
                rule = _match(rules, name, "规则名称")
                if rule is not None:
                    rule_ids.append(int(rule.get("id", 0)))
            item = None
            if batch is not None:
                item = next(
                    (i for i in batch.get("明细", [])
                     if str(i.get("规则集编号")) == wanted), None)
            state = (item or {}).get("状态")
            # 老批次已经生效、新批次还在等待时，执行端仍然应该看到已生效的
            # 整份编排和它对应的回执；只有“还没有任何一套待生效”才算明确等待。
            effective_item = None
            for candidate_batch in relevant:
                for row in candidate_batch.get("明细", []):
                    if str(row.get("规则集编号")) != wanted:
                        continue
                    if row.get("状态") == EFFECTIVE:
                        effective_item = (candidate_batch, row)
            waiting = state in (WAITING_VALIDATION, WAITING_RULES) and effective_item is None
            waiting_reason = None
            if waiting:
                waiting_reason = (item or {}).get("说明")
            elif state in (WAITING_VALIDATION, WAITING_RULES):
                waiting_reason = "下一轮换用仍在等待：" + str((item or {}).get("说明") or "")
            receipt_source = (effective_item[1] if effective_item else (item or {}))
            # 只有整份编排里的每条规则都可用，执行端才拿到可用快照；
            # 否则附带当前老编排，并明确标记 waiting，调用方按原批号继续查询。
            executable = (
                not waiting
                and bool(names)
                and all(str(r.get("status")) == "已确认"
                        for r in (store.find("rule", rid) for rid in rule_ids))
            )
            snapshot = {
                "found": True,
                "ruleset_id": ruleset_id,
                "ruleset_name": ruleset.get("规则集名称"),
                "rules": names,
                "rule_ids": rule_ids,
                "executable": executable,
                "partially_replaced": False,
                "revision": int(ruleset.get("编排修订") or 0),
                "replacement_batch": (
                    effective_item[0].get("批次编号") if effective_item
                    else (batch.get("批次编号") if batch else None)),
                "replacement_receipt": receipt_source.get("回执编号"),
                "replacement_state": state,
                "replacement_effective": bool(effective_item),
                "pending_replacement_state": (
                    state if state in (WAITING_VALIDATION, WAITING_RULES) else None),
                "waiting": waiting,
                "waiting_reason": waiting_reason,
                "waiting_for": (item or {}).get("在途任务") if waiting else [],
                "ruleset": dict(ruleset),
            }
            return snapshot

    @staticmethod
    def _batch_status(batch: dict[str, Any]) -> str:
        items = batch.get("明细", [])
        effective = [i for i in items if i.get("状态") == EFFECTIVE]
        if items and len(effective) == len(items):
            return "已生效"
        if not items:
            return "无法办理"
        if any(i.get("状态") in (WAITING_VALIDATION, WAITING_RULES) for i in items):
            return "办理中"
        return "无法办理"

    def public_batch(self, batch: dict[str, Any]) -> dict[str, Any]:
        items = batch.get("明细", [])
        results = [self.public_item(item) for item in items]
        effective = [r for r in results if r["effective"]]
        waiting = [r for r in results if r["state"] in ("waiting_validation", "waiting_rules")]
        rejected = [r for r in results if r["state"] == "rejected"]
        summary = {
            "total": len(results),
            "effective": len(effective),
            "waiting": len(waiting),
            "rejected": len(rejected),
            "已生效": len(effective),
            "等待": len(waiting),
            "核对未通过": len(rejected),
        }
        return {
            "批次编号": batch.get("批次编号"),
            "batch_ref": batch.get("批次编号"),
            "状态": batch.get("状态"),
            "status": self._batch_status(batch),
            "状态说明": batch.get("状态说明"),
            "message": batch.get("状态说明"),
            "提交时间": batch.get("提交时间"),
            "submitted_at": batch.get("提交时间"),
            "操作人员": batch.get("操作人员"),
            "operator": batch.get("操作人员"),
            "等待原因": batch.get("等待原因"),
            "waiting_reason": batch.get("等待原因"),
            "revision": int(batch.get("revision") or 0),
            "items": results,
            "results": results,
            "逐套替换结果": results,
            "effective": effective,
            "waiting": waiting,
            "rejected": rejected,
            "summary": summary,
        }

    @staticmethod
    def public_item(item: dict[str, Any]) -> dict[str, Any]:
        state = item.get("状态") or REJECTED
        checks = item.get("核对") or {}
        return {
            "seq": item.get("序号"),
            "序号": item.get("序号"),
            "ruleset": item.get("规则集"),
            "规则集": item.get("规则集"),
            "ruleset_id": item.get("规则集编号"),
            "规则集编号": item.get("规则集编号"),
            "old_rule": item.get("原规则"),
            "原规则": item.get("原规则"),
            "new_rule": item.get("新规则"),
            "新规则": item.get("新规则"),
            "dataset_ref": item.get("数据集编号"),
            "state": _STATE_KEYS.get(state, "rejected"),
            "状态": state,
            "effective": state == EFFECTIVE,
            "已生效": state == EFFECTIVE,
            "receipt": item.get("回执编号"),
            "receipt_id": item.get("回执编号"),
            "回执编号": item.get("回执编号"),
            "effective_at": item.get("生效时刻"),
            "生效时刻": item.get("生效时刻"),
            "message": item.get("说明"),
            "说明": item.get("说明"),
            "checks": checks,
            "核对": checks,
            "waiting_for": item.get("在途任务") or [],
            "在途任务": item.get("在途任务") or [],
            "orchestration": {
                "before": item.get("原编排") or [],
                "after": item.get("新编排") or [],
                "before_names": ", ".join(item.get("原编排") or []),
                "after_names": ", ".join(item.get("新编排") or []),
            },
            "原编排": item.get("原编排") or [],
            "新编排": item.get("新编排") or [],
        }

    def list_batches(self, size: int = 50) -> list[dict[str, Any]]:
        rows = list(store.rows(self.MODULE))[::-1]
        return [self.public_batch(row) for row in rows[:size]]

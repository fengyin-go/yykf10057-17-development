"""规则集换用端点：按调度清单批量办理、按批号复查、给执行端取整份生效编排。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/replacements", tags=["规则集换用"])


class ReplacementItem(BaseModel):
    ruleset: str | None = None
    ruleset_id: int | str | None = None
    old_rule: str | None = None
    new_rule: str | None = None
    dataset_ref: str | None = None


class ReplacementBatch(BaseModel):
    batch_ref: str | None = None
    operator: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)


def _service():
    service = service_for("replacement")
    if service is None:
        raise HTTPException(500, "规则集换用服务未注册")
    return service


@router.post("/batches", response_model=ActionResult)
def submit_batch(payload: ReplacementBatch) -> ActionResult:
    """一次提交多条换用记录；逐条核对规则集、原规则和新规则，返回逐套替换结果。

    每条记录可以只按规则集写 ``old_rule``/``new_rule``：新规则必须已经确认，
    原规则必须在该规则集的编排里。某一套未生效不会阻断同批其它套生效。
    """
    body = payload.model_dump(exclude_none=True)
    if not body.get("items"):
        return ActionResult(ok=False, message="至少提交一条换用记录")
    result = _service().submit_batch(body)
    return ActionResult(**result)


@router.get("/batches", response_model=ActionResult)
def list_batches(size: int = 50) -> ActionResult:
    """列出换用批次及逐套替换结果。"""
    batches = _service().list_batches(size=size)
    return ActionResult(ok=True, message=f"{len(batches)} 个换用批次", entry={"items": batches})


@router.get("/batches/{batch_ref}", response_model=ActionResult)
def query_batch(batch_ref: str) -> ActionResult:
    """按批号复查逐套替换结果。

    查询本身是幂等的，并在同一事务里重算在途校验：校验收尾之后，调用方立刻用
    同一批号再查，就能看到该套是否已经生效；同理重提原批次也走这里。
    """
    result = _service().refresh_batch(batch_ref)
    if result.get("entry") is None:
        raise HTTPException(404, result.get("message"))
    return ActionResult(**result)


@router.post("/batches/{batch_ref}/retry", response_model=ActionResult)
def retry_batch(batch_ref: str, payload: ReplacementBatch | None = Body(default=None)):
    """重提原替换批次：未生效的套重新核对，已生效的套保持原回执编号。"""
    service = _service()
    body: dict[str, Any] = {"batch_ref": batch_ref}
    if payload is not None:
        supplied = payload.model_dump(exclude_none=True)
        body.update({key: value for key, value in supplied.items() if key != "batch_ref"})
    if not body.get("items"):
        result = service.refresh_batch(batch_ref)
    else:
        result = service.submit_batch(body)
    if result.get("entry") is None:
        raise HTTPException(404, result.get("message"))
    return ActionResult(**result)


@router.get("/rulesets/{ruleset_id}/effective", response_model=ActionResult)
def effective_orchestration(ruleset_id: int) -> ActionResult:
    """规则执行端取编排：只返回逐套替换结果中已经生效的整份编排。

    校验未收尾时明确返回等待（``waiting`` 与 ``waiting_reason``），并附上当前
    仍在使用的老编排；调用方按原批号继续查询即可，不要拿半套编排执行。
    """
    snapshot = _service().execution_view(ruleset_id)
    if not snapshot.get("found"):
        return ActionResult(ok=False, message=f"规则集 {ruleset_id} 不存在")
    message = (
        "该套尚未切换：" + str(snapshot.get("waiting_reason"))
        if snapshot.get("waiting")
        else "当前整份编排"
        if snapshot.get("executable")
        else "当前老编排；新编排尚未构成可执行的整份"
    )
    return ActionResult(ok=True, message=message, entry=snapshot)

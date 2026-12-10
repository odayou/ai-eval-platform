"""自动多轮编排：分析、改写、复测、门禁、下一轮全自动。

人工保留的边界：发布、回滚。门禁通过后立即停机等待人工确认；
token / 调用次数预算耗尽时立即停机，绝不自循环烧钱。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.database import SessionLocal

logger = logging.getLogger(__name__)

_RUNNING: set[int] = set()
_MAX_WAIT_SECONDS = 900


def is_running(campaign_id: int) -> bool:
    return campaign_id in _RUNNING


def start_auto_loop(campaign_id: int, session_factory: Any = None) -> bool:
    """启动后台编排线程。已在运行时返回 False，避免重复烧钱。"""
    if campaign_id in _RUNNING:
        return False
    _RUNNING.add(campaign_id)
    factory = session_factory or SessionLocal
    thread = threading.Thread(
        target=lambda: asyncio.run(_run_auto_loop(campaign_id, factory)),
        name=f"optimization-auto-loop-{campaign_id}",
        daemon=True,
    )
    thread.start()
    return True


def _audit_stop(db: Session, campaign: Any, action: str, reason: str) -> None:
    from app.api.optimization import _audit

    _audit(
        db,
        action,
        "optimization_campaign",
        campaign.id,
        {"auto_loop": True},
        result_ref=reason,
        idempotency_key=f"auto_loop:{campaign.id}:{action}:{campaign.current_iteration}",
    )
    db.commit()


def _budget_exhausted(campaign: Any) -> bool:
    budget = int(getattr(campaign, "thinker_token_budget", 200000) or 200000)
    used = int(getattr(campaign, "thinker_token_count", 0) or 0)
    calls = int(getattr(campaign, "thinker_call_count", 0) or 0)
    policy = getattr(campaign, "gate_policy", None)
    per_iteration = (
        int(getattr(policy, "max_thinker_calls_per_iteration", 3) or 3)
        if policy is not None
        else 3
    )
    max_calls = max(1, int(getattr(campaign, "max_iterations", 5) or 5) * per_iteration)
    return used >= budget or calls >= max_calls


def _mark_budget_exhausted(db: Session, campaign: Any, reason: str) -> None:
    campaign.status = "BUDGET_EXHAUSTED"
    campaign.auto_loop_enabled = False
    _audit_stop(db, campaign, "auto_loop.budget_exhausted", reason)


async def _wait_for_eval(db: Session, task_id: Optional[int]) -> bool:
    if task_id is None:
        return False
    for _ in range(_MAX_WAIT_SECONDS):
        db.expire_all()
        from app.models.evaluation import EvalTask

        task = db.query(EvalTask).filter(EvalTask.id == task_id).first()
        if task is None or task.status in {"completed", "failed", "cancelled"}:
            return True
        await asyncio.sleep(1)
    return False


async def _advance_iteration(db: Session, campaign: Any, iteration: Any) -> str:
    """推进一轮。返回 continue / stop / wait。"""
    from app.api.optimization import decide_iteration, refresh_iteration
    from app.models.optimization import OptimizationIteration
    from app.schemas.optimization import DecideRequest

    # 按 dev → validation → holdout 顺序等待当前阶段尚未结束的评测任务。
    # validation 是新增复核层；漏等它会在它仍运行时反复 refresh 造成忙循环。
    from app.models.evaluation import EvalTask

    task_id = None
    for candidate_id in (
        iteration.eval_task_id,
        getattr(iteration, "validation_eval_task_id", None),
        iteration.holdout_eval_task_id,
    ):
        if not candidate_id:
            continue
        task = db.query(EvalTask).filter(EvalTask.id == candidate_id).first()
        if task is not None and task.status not in {"completed", "failed", "cancelled"}:
            task_id = candidate_id
    if task_id is None:
        # validation / holdout baseline 仍在异步跑：等它，避免 refresh 空转忙循环。
        snapshot = campaign.split_snapshot or {}
        for key in ("validation", "holdout"):
            baseline_info = snapshot.get(key) or {}
            baseline_id = baseline_info.get("eval_task_id") or (
                getattr(campaign, f"{key}_baseline_eval_id", None)
            )
            if not baseline_id:
                continue
            baseline = db.query(EvalTask).filter(EvalTask.id == int(baseline_id)).first()
            if baseline is not None and baseline.status not in {"completed", "failed", "cancelled"}:
                task_id = baseline.id
                break
    if task_id is None:
        # 各阶段任务都已结束：给 refresh 一次推进机会，下一轮再推进后续阶段。
        task_id = iteration.eval_task_id
    if not await _wait_for_eval(db, task_id):
        campaign.auto_loop_enabled = False
        _audit_stop(db, campaign, "auto_loop.eval_timeout", "评测超时，自动循环停机")
        return "stop"

    try:
        refresh_iteration(campaign.id, iteration.id, db)
    except HTTPException as exc:
        campaign.auto_loop_enabled = False
        campaign.status = "REJECTED"
        _audit_stop(db, campaign, "auto_loop.eval_error", str(exc.detail))
        return "stop"

    db.expire_all()
    current = (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.id == iteration.id)
        .first()
    )
    if current is None:
        return "stop"

    # holdout 刚启动：回到外层继续等待，不在这里做判定。
    if current.status == "EVAL_RUNNING":
        return "continue"

    if current.status == "GATE_PASSED":
        if not current.decision:
            decide_iteration(
                campaign.id, current.id, DecideRequest(action="gate"), db
            )
        db.expire_all()
        campaign.auto_loop_enabled = False
        _audit_stop(
            db,
            campaign,
            "auto_loop.gate_passed",
            "门禁通过，自动循环停止，等待人工发布",
        )
        return "stop"

    if current.status in {"GATE_FAILED", "DISCARDED"}:
        if not current.decision:
            decide_iteration(
                campaign.id,
                current.id,
                DecideRequest(action="reject"),
                db,
            )
        db.expire_all()
        if _budget_exhausted(campaign):
            _mark_budget_exhausted(
                db,
                campaign,
                f"第 {current.iteration_no} 轮后预算耗尽，停止自动迭代",
            )
            return "stop"
        return "continue"

    return "stop"


async def _run_auto_loop(campaign_id: int, session_factory: Any = None) -> None:
    from app.api.optimization import _create_iteration
    from app.core.thinker import ThinkerBudgetExceeded
    from app.models.optimization import OptimizationCampaign, OptimizationIteration
    from app.schemas.optimization import IterateRequest

    db = (session_factory or SessionLocal)()
    try:
        while True:
            db.expire_all()
            campaign = (
                db.query(OptimizationCampaign)
                .filter(OptimizationCampaign.id == campaign_id)
                .first()
            )
            if (
                campaign is None
                or not campaign.auto_loop_enabled
                or campaign.status in {"PUBLISHED", "BUDGET_EXHAUSTED"}
            ):
                break

            active = (
                db.query(OptimizationIteration)
                .filter(
                    OptimizationIteration.campaign_id == campaign_id,
                    OptimizationIteration.status == "EVAL_RUNNING",
                )
                .first()
            )
            if active is not None:
                outcome = await _advance_iteration(db, campaign, active)
                if outcome == "stop":
                    break
                if outcome == "wait":
                    await asyncio.sleep(1)
                continue

            if campaign.current_iteration >= campaign.max_iterations:
                campaign.auto_loop_enabled = False
                _audit_stop(
                    db,
                    campaign,
                    "auto_loop.max_iterations",
                    f"已达最大迭代次数 {campaign.max_iterations}",
                )
                break

            if _budget_exhausted(campaign):
                _mark_budget_exhausted(db, campaign, "开轮前预算已耗尽")
                break

            try:
                await _create_iteration(
                    campaign_id, IterateRequest(use_thinker=True), db
                )
            except ThinkerBudgetExceeded as exc:
                db.expire_all()
                _mark_budget_exhausted(db, campaign, str(exc))
                break
            except HTTPException as exc:
                campaign.auto_loop_enabled = False
                _audit_stop(db, campaign, "auto_loop.iteration_error", str(exc.detail))
                break
            except Exception as exc:  # noqa: BLE001 - 后台线程必须吞掉异常并记录
                logger.exception("auto loop iteration failed: %s", exc)
                campaign.auto_loop_enabled = False
                _audit_stop(db, campaign, "auto_loop.iteration_error", str(exc))
                break
    finally:
        _RUNNING.discard(campaign_id)
        db.close()

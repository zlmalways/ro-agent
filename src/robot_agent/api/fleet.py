"""Authenticated, one-way fleet updates for the browser."""
import asyncio
import json
from dataclasses import asdict
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from robot_agent.api.resources import web_context
from robot_agent.domain.models import DependencyUnavailable
from robot_agent.domain.robot_report import RobotReportError

router = APIRouter()


async def fleet_view(resources, service, context, selected, binding_ids=None):
    """Read all bindings for the initial view, or just the bindings that changed."""
    async with resources.store.read_snapshot(context, fleet=True) as tx:
        details = await resources.fleet_details(tx, context, binding_ids)
        occupied = await tx.occupied_bindings(context.customer_id, [d.robot.binding_id for d in details])
        choice = next((d for d in details if d.robot.binding_id == selected), None)
        if choice is None and details and (binding_ids is None or selected is None):
            choice = details[0]
        detail = None
        if choice:
            binding_id = choice.robot.binding_id
            detail = asdict(choice)
            detail["workflows"] = await tx.list_robot_workflows(context.customer_id, binding_id)
            try:
                detail["availability"] = await service.workflow_availability_in(tx, context, binding_id)
            except RobotReportError:
                detail["availability"] = {"available": False, "reason": "机器人上报资料有误。", "pending": None}
    robots, deadlines = {}, {}
    for item in details:
        key = item.robot.binding_id
        summary = asdict(item.robot)
        summary["occupied"] = key in occupied
        summary["busy"] = item.snapshot.readiness.get("busy") if item.snapshot else None
        robots[key] = summary
        if item.snapshot and item.snapshot.valid_until:
            deadlines[key] = item.snapshot.valid_until
    return robots, detail, deadlines


def visible_detail(detail):
    # Receipt times renew server-side expiry without changing anything on screen.
    if detail is None:
        return None
    visible = {key: value for key, value in detail.items() if key != "last_report"}
    if detail["snapshot"]:
        visible["snapshot"] = {k: v for k, v in detail["snapshot"].items()
                               if k not in {"snapshot_id", "captured_at", "valid_until", "readiness_evidence"}}
    return visible


@router.get("/api/robot-agent/fleet/stream")
async def stream_fleet(request: Request, selected: str | None = None):
    context = await web_context(request)
    resources = request.app.state.resources
    service = request.app.state.service
    if resources is None or service is None:
        raise DependencyUnavailable("ROBOT_BINDING_UNAVAILABLE")
    patches = request.headers.get("X-Fleet-Updates") == "per-robot"

    async def frames():
        rows, deadlines = {}, {}
        selection = selected
        last_detail = detail_key = None
        initial = True
        loop = asyncio.get_running_loop()
        heartbeat = loop.time() + 15
        feed = resources.store.fleet_updates
        with feed.subscribe(context.customer_id) as subscription:
            while not feed.closed:
                dirty = subscription.take_changes()
                now = datetime.now(timezone.utc)
                dirty.update(key for key, deadline in deadlines.items() if deadline <= now)
                if initial or dirty:
                    try:
                        if await web_context(request) != context:
                            return
                    except HTTPException:
                        return
                    updates, detail, expiry = await fleet_view(
                        resources, service, context, selection, None if initial else dirty)
                    removed = sorted(dirty - updates.keys()) if not initial else []
                    for key in dirty:
                        deadlines.pop(key, None)
                    deadlines.update(expiry)
                    changes = [row for key, row in updates.items() if rows.get(key) != row]
                    rows.update(updates)
                    for key in removed:
                        rows.pop(key, None)
                    if selection in removed:
                        rows.clear()
                        deadlines.clear()
                        selection = None
                        initial = True
                        continue
                    frame = {}
                    if initial or changes or removed:
                        frame = {"updates": changes, "removed": removed}
                    if detail is not None or initial:
                        selection = detail["robot"]["binding_id"] if detail else None
                        new_key = visible_detail(detail)
                        if initial or new_key != detail_key:
                            frame["detail"] = detail
                        last_detail, detail_key = detail, new_key
                    if frame:
                        if initial or not patches:
                            frame = {"robots": [rows[k] for k in sorted(rows)], "detail": last_detail}
                        yield json.dumps(jsonable_encoder(frame), ensure_ascii=False, separators=(",", ":")) + "\n"
                        heartbeat = loop.time() + 15
                    initial = False

                remaining = heartbeat - loop.time()
                if remaining <= 0:
                    yield "\n"
                    heartbeat = loop.time() + 15
                    remaining = 15
                if deadlines:
                    remaining = min(remaining, (min(deadlines.values()) - datetime.now(timezone.utc)).total_seconds())
                if remaining > 0:
                    try:
                        await asyncio.wait_for(subscription.ready.wait(), remaining)
                    except asyncio.TimeoutError:
                        pass

    return StreamingResponse(frames(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

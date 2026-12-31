"""Application factory; production wiring is kept separate from task rules."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
import sys
import asyncpg

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.api.resources import router as resources_router, web_context
from robot_agent.api.robot_ws import router as robot_router
from robot_agent.api.tasks import router as tasks_router
from robot_agent.api.fleet import router as fleet_router
from robot_agent.api.voice import router as voice_router
from robot_agent.domain.models import DependencyUnavailable, PreflightBlocked
from robot_agent.domain.errors import MESSAGES, make_error
from robot_agent.adapters.postgres import is_storage_connection_error


def create_app(*, service=None, identity=None, resources=None, inputs=None):
    if all(value is None for value in (service, identity, resources, inputs)):
        import json
        import os
        configured_file = os.environ.get("RO_AGENT_CONFIG_FILE")
        if configured_file:
            from robot_agent.deployment import build_app
            return build_app(json.loads(Path(configured_file).read_text(encoding="utf-8")))
    app = FastAPI(title="Robot Agent", version="0.1.0")
    app.state.service = service
    app.state.identity = identity or ConfiguredIdentity(users={}, robots={})
    app.state.resources = resources
    app.state.inputs = inputs
    app.include_router(tasks_router)
    app.include_router(resources_router)
    app.include_router(fleet_router)
    app.include_router(robot_router)
    app.include_router(voice_router)
    client_dir = Path(__file__).resolve().parents[2] / "client"
    if not client_dir.is_dir():
        client_dir = Path(sys.prefix) / "share/ro-agent/client"
    app.mount("/client", StaticFiles(directory=client_dir), name="client")

    @app.get("/", include_in_schema=False)
    async def client_index():
        return FileResponse(client_dir / "index.html")

    @app.exception_handler(DependencyUnavailable)
    @app.exception_handler(PreflightBlocked)
    async def dependency_error(request: Request, exc):
        error = make_error(exc)
        return JSONResponse(status_code=503, content={"detail": error["code"], "error": error})

    @app.exception_handler(asyncpg.PostgresError)
    @app.exception_handler(asyncpg.InterfaceError)
    @app.exception_handler(asyncpg.InternalClientError)
    @app.exception_handler(OSError)
    async def persistence_error(request: Request, exc):
        if isinstance(exc, PermissionError):
            return JSONResponse(status_code=403, content={"detail": str(exc) or "FORBIDDEN"})
        runtime = getattr(request.app.state, "runtime", None)
        code = ("DATABASE_UNAVAILABLE"
                if getattr(runtime, "error", "") == "DATABASE_UNAVAILABLE"
                or is_storage_connection_error(exc)
                else "PERSISTENCE_UNCONFIRMED")
        error = make_error(code, source="runtime", phase="persistence")
        return JSONResponse(status_code=503, content={"detail": error["code"], "error": error})

    @app.get("/api/robot-agent/session")
    async def session_identity(request: Request):
        context = await web_context(request)
        return {"actor_id": context.actor_id}

    @app.get("/health")
    async def health():
        ready = app.state.service is not None
        ready = ready and getattr(getattr(app.state.service, "store", None), "write_available", True)
        runtime = getattr(app.state, "runtime", None)
        if runtime is not None:
            ready = ready and not runtime.error and runtime.loop_task is not None and not runtime.loop_task.done()
        status = {"configured": ready,
                  "execution_enabled": getattr(app.state, "execution_enabled", False) and ready}
        if runtime is not None and runtime.error == "DATABASE_UNAVAILABLE":
            status["error"] = {
                "code": "DATABASE_UNAVAILABLE", "message": MESSAGES["DATABASE_UNAVAILABLE"],
                "probe_attempt": runtime.db_probe_count,
                "probe_limit": runtime.db_probe_attempts,
                "probe_exhausted": runtime.db_probe_exhausted,
            }
        return JSONResponse(status_code=200 if ready else 503,
                            content=status)

    return app

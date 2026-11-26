"""FastAPI service: approval queue, health, briefing, metrics."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from cos_agent import __version__
from cos_agent.service import ChiefOfStaff
from cos_agent.store import InvalidTransition


class ApproveBody(BaseModel):
    draft: str | None = None


class EditBody(BaseModel):
    draft: str


class RejectBody(BaseModel):
    reason: str = ""


def create_app(cos: ChiefOfStaff | None = None) -> FastAPI:
    app = FastAPI(title="Chief-of-Staff Agent", version=__version__)
    state: dict[str, ChiefOfStaff] = {}

    def svc() -> ChiefOfStaff:
        if "cos" not in state:
            state["cos"] = cos or ChiefOfStaff()
        return state["cos"]

    def auth(authorization: str | None = Header(default=None)) -> None:
        tok = svc().settings.api_token
        if tok and authorization != f"Bearer {tok}":
            raise HTTPException(401, "invalid or missing bearer token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        s = svc()
        return {"status": "ok", "version": __version__, "llm": s.llm.describe(), "queue": s.store.stats()}

    @app.post("/run", dependencies=[Depends(auth)])
    def run() -> dict[str, Any]:
        return svc().run_once()

    @app.get("/tasks", dependencies=[Depends(auth)])
    def tasks(state: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return svc().store.list(state, limit)

    @app.get("/tasks/{task_id}", dependencies=[Depends(auth)])
    def task(task_id: str) -> dict[str, Any]:
        t = svc().store.get(task_id)
        if not t:
            raise HTTPException(404, "task not found")
        return {**t, "audit": svc().store.audit(task_id)}

    def _guard(fn, *a, **kw):  # noqa: ANN001, ANN202
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, "task not found") from e
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/tasks/{task_id}/approve", dependencies=[Depends(auth)])
    def approve(task_id: str, body: ApproveBody | None = None) -> dict[str, Any]:
        return _guard(svc().approve, task_id, draft=body.draft if body else None, actor="api")

    @app.post("/tasks/{task_id}/edit", dependencies=[Depends(auth)])
    def edit(task_id: str, body: EditBody) -> dict[str, Any]:
        return _guard(svc().edit, task_id, body.draft, actor="api")

    @app.post("/tasks/{task_id}/reject", dependencies=[Depends(auth)])
    def reject(task_id: str, body: RejectBody | None = None) -> dict[str, Any]:
        return _guard(svc().reject, task_id, actor="api", reason=body.reason if body else "")

    @app.get("/briefing", dependencies=[Depends(auth)])
    def briefing() -> dict[str, str]:
        return {"markdown": svc().briefing()}

    @app.get("/metrics", dependencies=[Depends(auth)])
    def metrics() -> dict[str, Any]:
        return svc().metrics()

    return app


app = create_app()

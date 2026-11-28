"""HTTP boundary: actor identity comes only from the authenticated server session."""

import hmac
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from app.workshop import ENGINE_FUELS


COOKIE = "mechanic_session"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class NewCase(Input):
    vehicle_id: str = Field(min_length=1, max_length=40)
    mileage: int = Field(ge=0, le=10_000_000, strict=True)
    complaint: str = Field(default="", max_length=4000)
    assigned_to: int | None = None


class Identity(Input):
    status: Literal["confirmed", "discrepancy", "unknown"]
    note: str = Field(default="", max_length=2000)
    engine_model: str | None = Field(default=None, min_length=1, max_length=120)


class Inspection(Input):
    status: Literal["confirmed", "skipped"]
    items: list[str] = Field(default_factory=list, max_length=60)


class Acoustic(Input):
    session_id: str | None = Field(default=None, min_length=1, max_length=80)


class Note(Input):
    kind: Literal["observation", "diagnostic", "repair", "parts_request", "comment"]
    body: str = Field(min_length=1, max_length=6000)
    performer_id: int | None = None
    helper_ids: list[int] = Field(default_factory=list, max_length=10)


class Stage(Input):
    stage: Literal["reception", "diagnostics", "repair", "waiting_parts", "completed"]
    result: str = Field(default="", max_length=6000)
    outcome: Literal["repaired", "unrepaired"] = "repaired"
    verification: str = Field(default="", max_length=4000)
    acknowledge_unrepaired: bool = False


class FindingDecision(Input):
    action: Literal["resolved", "refuted"]
    result: str = Field(min_length=1, max_length=4000)
    verification: str = Field(default="", max_length=4000)


class Availability(Input):
    availability: Literal["unknown", "in_stock", "missing", "not_required"]
    part_name: str = Field(default="", max_length=500)
    quantity: int = Field(default=1, ge=1, le=100)
    submit: bool = False


class RequestResult(Input):
    status: Literal["available", "ordered", "received", "cancelled"]
    result: str = Field(min_length=1, max_length=4000)
    eta: str = Field(default="", max_length=240)


class Observation(Input):
    text: str = Field(min_length=1, max_length=4000)
    component: str = Field(default="", max_length=300)


class DiagnosticReview(Input):
    action: Literal["include", "reviewed", "not_applicable"]
    review: str = Field(default="", max_length=4000)


class PreparedWork(Input):
    title: str = Field(min_length=1, max_length=700)
    steps: list[dict] = Field(min_length=1, max_length=20)
    materials: list[dict] = Field(default_factory=list, max_length=24)


class RepairAction(Input):
    action: Literal["approve", "start", "finish"]
    result: str = Field(min_length=1, max_length=4000)
    verification: str = Field(default="", max_length=4000)


class MaterialStock(Input):
    availability: Literal["unknown", "in_stock", "missing", "received"]


class SupplySubmit(Input):
    confirmed: bool


class WorkItem(Input):
    title: str = Field(min_length=1, max_length=700)
    component: str = Field(default="", max_length=200)
    current_step: str = Field(default="", max_length=1000)
    expected_result: str = Field(default="", max_length=1000)
    severity: Literal["routine", "critical"] = "routine"


class WorkAction(Input):
    action: Literal["approve", "done", "cancel"]
    result: str = Field(min_length=1, max_length=4000)


class Review(Input):
    decision: Literal["resume", "resolved", "false_report"]
    note: str = Field(min_length=1, max_length=4000)


class Comment(Input):
    text: str = Field(min_length=1, max_length=4000)


def install_workshop(app: FastAPI, get_store, secure_cookie: bool):
    @app.middleware("http")
    async def workshop_auth(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/"):
            origin = request.headers.get("origin")
            if request.method not in ("GET", "HEAD", "OPTIONS") and origin and urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse(status_code=403, content={"detail": "Запрос с другого сайта отклонён"})
            if path not in ("/api/auth/login", "/api/auth/me", "/api/health"):
                try:
                    actor = await run_in_threadpool(get_store().authenticate, request.cookies.get(COOKIE, ""))
                except HTTPException as exc:
                    # A second HTTP 401 would invalidate the browser's outer
                    # Basic Auth cache. The proxy owns 401; app authorization
                    # failures use 403 with an explicit machine-readable code.
                    return JSONResponse(status_code=403, content={"detail": exc.detail, "code": "MASTER_AUTH_REQUIRED"}, headers={"Cache-Control": "no-store"})
                request.state.actor = actor
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), actor["csrf_token"]):
                        return JSONResponse(status_code=403, content={"detail": "Профиль входа изменился. Обновите страницу перед продолжением", "code": "CSRF_INVALID"})
                    if actor["role"] == "parts" and not (path.startswith("/api/parts-requests/") or path == "/api/auth/logout"):
                        return JSONResponse(status_code=403, content={"detail": "Профиль комплектовщика предназначен для ответов по поставкам; ремонт ведёт механик", "code": "ROLE_NOT_ALLOWED"})
        response = await call_next(request)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/auth/login")
    def login(body: Login, request: Request, response: Response):
        try:
            raw, actor = get_store().login(body.login.strip(), body.password, request.client.host if request.client else "local")
        except HTTPException as exc:
            if exc.status_code == 401:
                return JSONResponse(status_code=403, content={"detail": exc.detail, "code": "INVALID_MASTER_CREDENTIALS"})
            raise
        response.set_cookie(COOKIE, raw, max_age=12*60*60, secure=secure_cookie, httponly=True, samesite="strict", path="/")
        return actor

    @app.get("/api/auth/me")
    def me(request: Request):
        try:
            actor = get_store().authenticate(request.cookies.get(COOKIE, ""))
        except HTTPException as exc:
            if exc.status_code == 401:
                return {"authenticated": False}
            raise
        return {**actor, "authenticated": True}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        get_store().logout(request.state.actor)
        response.delete_cookie(COOKIE, path="/", secure=secure_cookie, httponly=True, samesite="strict")
        return {"status": "logged_out"}

    @app.get("/api/auth/activity")
    def activity(request: Request):
        return get_store().activity(request.state.actor)

    @app.get("/api/masters")
    def masters():
        return get_store().masters()

    @app.get("/api/engines")
    def engines():
        return [{"model": model, "fuel": fuel} for model, fuel in ENGINE_FUELS.items()]

    @app.get("/api/vehicle/{vehicle_id}/passport")
    def passport(vehicle_id: str):
        return get_store().passport(vehicle_id)

    @app.get("/api/cases")
    def cases(vehicle_id: str | None = None):
        return get_store().cases(vehicle_id)

    @app.post("/api/cases", status_code=201)
    def new_case(body: NewCase, request: Request):
        return get_store().create_case(request.state.actor, **body.model_dump())

    @app.get("/api/cases/{case_id}")
    def case(case_id: str):
        return get_store().case(case_id)

    def exclusive(case_id, operation):
        lock = get_store().agent_lock(case_id)
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Агент обрабатывает запрос по обращению. Повторите действие после ответа")
        try:
            return operation()
        finally:
            lock.release()

    @app.post("/api/cases/{case_id}/continue")
    def continue_case(case_id: str, request: Request):
        return exclusive(case_id, lambda: get_store().continue_case(case_id, request.state.actor))

    @app.post("/api/cases/{case_id}/reopen")
    def reopen(case_id: str, body: Comment, request: Request):
        return exclusive(case_id, lambda: get_store().reopen(case_id, request.state.actor, body.text))

    @app.post("/api/cases/{case_id}/identity")
    def identity(case_id: str, body: Identity, request: Request):
        return exclusive(case_id, lambda: get_store().identity(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/notes", status_code=201)
    def note(case_id: str, body: Note, request: Request):
        return exclusive(case_id, lambda: get_store().note(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/inspection")
    def inspection(case_id: str, body: Inspection, request: Request):
        if any(len(item) > 1000 for item in body.items) or sum(map(len, body.items)) > 12000:
            raise HTTPException(422, "Осмотр — не более 12 000 символов; один пункт — не более 1000")
        return exclusive(case_id, lambda: get_store().inspection(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/acoustic")
    def acoustic(case_id: str, body: Acoustic, request: Request):
        return exclusive(case_id, lambda: get_store().acoustic(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/stage")
    def stage(case_id: str, body: Stage, request: Request):
        return exclusive(case_id, lambda: get_store().stage(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/plan")
    def propose(case_id: str, body: WorkItem, request: Request):
        return exclusive(case_id, lambda: get_store().control.propose(case_id, request.state.actor, [body.model_dump()]))

    @app.post("/api/cases/{case_id}/plan/{work_id}")
    def work_action(case_id: str, work_id: int, body: WorkAction, request: Request):
        return exclusive(case_id, lambda: get_store().control.update_task(case_id, request.state.actor, work_id, **body.model_dump()))

    @app.post("/api/cases/{case_id}/incidents/{incident_id}/review")
    def review_incident(case_id: str, incident_id: int, body: Review, request: Request):
        return exclusive(case_id, lambda: get_store().control.review(case_id, request.state.actor, incident_id, **body.model_dump()))

    @app.post("/api/cases/{case_id}/incidents/{incident_id}/comments")
    def incident_comment(case_id: str, incident_id: int, body: Comment, request: Request):
        return exclusive(case_id, lambda: get_store().control.comment(case_id, request.state.actor, incident_id, body.text))

    @app.post("/api/cases/{case_id}/incidents/{incident_id}/photos")
    async def incident_photo(case_id: str, incident_id: int, request: Request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 5*1024*1024:
                raise HTTPException(413, "Фото — не более 5 МБ")
        return await run_in_threadpool(lambda: exclusive(case_id, lambda: get_store().control.save_photo(case_id, request.state.actor, incident_id, bytes(data), request.headers.get("content-type", ""))))

    @app.get("/api/cases/{case_id}/photos/{photo_id}")
    def photo(case_id: str, photo_id: str):
        path, mime = get_store().control.photo(case_id, photo_id)
        return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/api/supervisor/notices")
    def notices(request: Request):
        return get_store().control.notices(request.state.actor)

    @app.post("/api/supervisor/notices/{notice_id}")
    def acknowledge(notice_id: int, body: Comment, request: Request):
        get_store().control.acknowledge(request.state.actor, notice_id, body.text)
        return {"status": "reviewed"}

    @app.post("/api/cases/{case_id}/findings/{finding_id}")
    def finding_decision(case_id: str, finding_id: int, body: FindingDecision, request: Request):
        return exclusive(case_id, lambda: get_store().findings.disposition(case_id, request.state.actor, finding_id, **body.model_dump()))

    @app.post("/api/cases/{case_id}/findings/{finding_id}/parts")
    def finding_parts(case_id: str, finding_id: int, body: Availability, request: Request):
        return exclusive(case_id, lambda: get_store().findings.availability(case_id, request.state.actor, finding_id, **body.model_dump()))

    @app.get("/api/parts-requests")
    def parts_requests(request: Request):
        return get_store().findings.requests(request.state.actor)

    @app.post("/api/parts-requests/{request_id}")
    def parts_result(request_id: int, body: RequestResult, request: Request):
        return get_store().findings.request_result(request.state.actor, request_id, **body.model_dump())

    @app.post("/api/cases/{case_id}/observations")
    def observation(case_id: str, body: Observation, request: Request):
        return exclusive(case_id, lambda: get_store().flow.add_observation(case_id, request.state.actor, **body.model_dump()))

    @app.post("/api/cases/{case_id}/diagnostics/{session_id}")
    def diagnostic_review(case_id: str, session_id: str, body: DiagnosticReview, request: Request):
        def run():
            get_store().flow.diagnostic(case_id, request.state.actor, session_id, **body.model_dump())
            return get_store().case(case_id)
        return exclusive(case_id, run)

    @app.post("/api/cases/{case_id}/repair/{work_id}/prepare")
    def prepare_repair(case_id: str, work_id: int, body: PreparedWork, request: Request):
        return exclusive(case_id, lambda: get_store().flow.prepare(case_id, request.state.actor, work_id, **body.model_dump()))

    @app.post("/api/cases/{case_id}/repair/{work_id}/action")
    def repair_action(case_id: str, work_id: int, body: RepairAction, request: Request):
        return exclusive(case_id, lambda: get_store().flow.action(case_id, request.state.actor, work_id, **body.model_dump()))

    @app.post("/api/cases/{case_id}/materials/{material_id}")
    def material_stock(case_id: str, material_id: int, body: MaterialStock, request: Request):
        return exclusive(case_id, lambda: get_store().flow.stock(case_id, request.state.actor, material_id, **body.model_dump()))

    @app.get("/api/cases/{case_id}/repair/{work_id}/supply-draft")
    def supply_draft(case_id: str, work_id: int, request: Request):
        return get_store().flow.request(case_id, request.state.actor, work_id)

    @app.post("/api/cases/{case_id}/repair/{work_id}/supply")
    def supply_submit(case_id: str, work_id: int, body: SupplySubmit, request: Request):
        if not body.confirmed:
            raise HTTPException(409, "Механик должен отдельно подтвердить отправку")
        return exclusive(case_id, lambda: get_store().flow.request(case_id, request.state.actor, work_id, True))

    @app.post("/api/cases/{case_id}/pause-work")
    def pause_work(case_id: str, body: Comment, request: Request):
        return exclusive(case_id, lambda: get_store().flow.pause(case_id, request.state.actor, body.text))

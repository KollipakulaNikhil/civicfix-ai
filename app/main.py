"""FastAPI application: REST API + static frontend. All AI/provider credentials stay in this process."""
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import actions, auth, budget, config, db, media, pipeline
from .llm import gateway
from .llm.registry import all_models

STATIC = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_app):
    db.init_db()
    auth.seed_demo_users()
    yield


app = FastAPI(title="CivicFix AI", version="1.0", lifespan=lifespan)


# ---------------------------------------------------------------- models
class RegisterIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=100)


class LoginIn(BaseModel):
    email: str
    password: str


class ClarifyIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class StatusIn(BaseModel):
    status: str
    category: str | None = None
    note: str = ""


class BudgetIn(BaseModel):
    scope: str = Field(pattern=r"^(project|user:\d+)$")
    limit_usd: float = Field(ge=0, le=1000)


# ---------------------------------------------------------------- public
@app.get("/api/health")
def health():
    return {"status": "ok", "mode": config.MODE, "models": [m.id for m in all_models()]}


@app.get("/api/models")
def list_models(user=Depends(auth.current_user)):
    return {"mode": config.MODE, "models": [
        {"id": m.id, "vendor": m.vendor, "tier": m.tier, "quality": m.quality, "latency_ms": m.latency_ms,
         "free": m.free, "open_weight": m.open_weight, "vision": m.vision} for m in all_models()]}


@app.post("/api/auth/register")
def register(body: RegisterIn):
    if db.q1("SELECT 1 AS x FROM users WHERE email=?", (body.email.lower(),)):
        raise HTTPException(409, "Email already registered")
    uid = auth.create_user(body.name, body.email, body.password, "citizen")
    db.audit("user_registered", actor=body.email, detail={"id": uid})
    return {"token": auth.make_token(uid), "user": {"id": uid, "name": body.name, "email": body.email.lower(), "role": "citizen"}}


@app.post("/api/auth/login")
def login(body: LoginIn):
    u = db.q1("SELECT * FROM users WHERE email=?", (body.email.lower(),))
    if not u or not u["active"] or not auth.verify_password(body.password, u["password_hash"]):
        db.audit("login_failed", actor=body.email, validation="rejected")
        raise HTTPException(401, "Invalid email or password")
    return {"token": auth.make_token(u["id"]),
            "user": {k: u[k] for k in ("id", "name", "email", "role", "department")}}


@app.get("/api/me")
def me(user=Depends(auth.current_user)):
    return {"user": user, "budget": budget.status(user["id"])}


# ---------------------------------------------------------------- complaints
def _parse_test_options(user: dict, raw: str | None) -> dict:
    """Fault-injection controls are honoured for admins only."""
    if not raw:
        return {}
    if user["role"] != "admin":
        db.audit("authz_denied", actor=user["email"], validation="rule_failed", detail={"reason": "test controls by non-admin"})
        raise HTTPException(403, "Test controls are restricted to admins")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(422, "test_options must be valid JSON")


@app.post("/api/complaints")
async def submit_complaint(
    text: str = Form(""),
    transcript: str = Form(""),
    image_caption: str = Form(""),
    idempotency_key: str = Form(""),
    test_options: str = Form(""),
    model: str = Form(""),
    image: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
    user=Depends(auth.current_user),
):
    if user["role"] == "officer":
        raise HTTPException(403, "Officers cannot file citizen complaints; use a citizen account")
    test = _parse_test_options(user, test_options)
    if model:
        if model not in {m.id for m in all_models()}:
            raise HTTPException(422, "Unknown model")
        test = {**test, "no_cache": True, "strict_model": True, "force_models": {**(test.get("force_models") or {}), "extract": model}}
    img_path = aud_path = None
    try:
        if image and image.filename:
            img_path = media.save_upload(await image.read(), image.filename, media.ALLOWED_IMAGE)
            media.validate_image(img_path)
        if audio and audio.filename:
            aud_path = media.save_upload(await audio.read(), audio.filename, media.ALLOWED_AUDIO)
    except Exception as e:
        raise HTTPException(422, f"Invalid upload: {e}")
    if len(text) > 500_000:
        raise HTTPException(413, "Text too large")
    # pipeline.submit blocks on LLM calls: run it in a worker thread so the event loop (and Render's health check) stays free
    result = await run_in_threadpool(pipeline.submit, user, text=text, transcript=transcript, image_path=img_path,
                                     image_caption=image_caption, audio_path=aud_path,
                                     idempotency_key=idempotency_key or None, test=test)
    return JSONResponse(result, status_code=result.pop("http_status", 200))


class RetryIn(BaseModel):
    model: str


@app.post("/api/complaints/{cid}/retry")
def retry_with_model(cid: int, body: RetryIn, user=Depends(auth.current_user)):
    if body.model not in {m.id for m in all_models()}:
        raise HTTPException(422, "Unknown model")
    result = pipeline.submit(user, existing_id=cid, retry_model=body.model)
    return JSONResponse(result, status_code=result.pop("http_status", 200))


@app.post("/api/complaints/{cid}/clarify")
def clarify(cid: int, body: ClarifyIn, user=Depends(auth.current_user)):
    result = pipeline.submit(user, text=body.text, existing_id=cid)
    return JSONResponse(result, status_code=result.pop("http_status", 200))


def _owned_or_staff(user: dict, cid: int) -> dict:
    row = db.q1("SELECT * FROM complaints WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "Ticket not found")
    if user["role"] == "citizen" and row["user_id"] != user["id"]:
        db.audit("authz_denied", complaint_id=cid, actor=user["email"], validation="rule_failed",
                 detail={"reason": "citizen accessed another citizen's ticket"})
        raise HTTPException(403, "You can only view your own complaints")
    return row


@app.get("/api/complaints")
def my_complaints(user=Depends(auth.current_user)):
    rows = db.q("SELECT * FROM complaints WHERE user_id=? ORDER BY id DESC LIMIT 100", (user["id"],))
    return {"complaints": [pipeline.complaint_view(r) for r in rows]}


@app.get("/api/complaints/{cid}")
def complaint_detail(cid: int, user=Depends(auth.current_user)):
    row = _owned_or_staff(user, cid)
    out = {"complaint": pipeline.complaint_view(row), "extraction": pipeline._jload(row["extraction_json"]),
           "verification": pipeline._jload(row["verification_json"]), "rules": pipeline._jload(row["rules_json"])}
    if user["role"] != "citizen":
        out["raw_text"] = row["raw_text"]
    runs = db.q("SELECT * FROM workflow_runs WHERE complaint_id=? ORDER BY id", (cid,))
    for r in runs:
        r["stages"] = db.q("SELECT seq,stage,status,model_id,validation,detail,duration_ms FROM workflow_stages WHERE run_id=? ORDER BY seq", (r["id"],))
        for s in r["stages"]:
            s["detail"] = pipeline._jload(s["detail"])
    out["runs"] = runs
    return out


# ---------------------------------------------------------------- officer
@app.get("/api/officer/queue")
def officer_queue(status: str = "", user=Depends(auth.require_roles("officer", "admin"))):
    sql, params = "SELECT * FROM complaints WHERE duplicate_of IS NULL AND status NOT IN ('PROCESSING','MERGED')", []
    if user["role"] == "officer":
        sql += " AND (department=? OR department IS NULL)"
        params.append(user["department"])
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY CASE priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, priority_score DESC, id DESC LIMIT 200"
    return {"tickets": [pipeline.complaint_view(r) for r in db.q(sql, tuple(params))]}


def _act(fn, *a, **kw):
    try:
        return pipeline.complaint_view(fn(*a, **kw))
    except actions.ActionError as e:
        raise HTTPException(e.code, e.message)


@app.post("/api/officer/tickets/{cid}/status")
def set_status(cid: int, body: StatusIn, user=Depends(auth.require_roles("officer", "admin"))):
    return {"complaint": _act(actions.change_status, user, cid, body.status, category=body.category, note=body.note)}


@app.post("/api/officer/tickets/{cid}/ack-escalation")
def ack(cid: int, user=Depends(auth.require_roles("officer", "admin"))):
    return {"complaint": _act(actions.ack_escalation, user, cid)}


# ---------------------------------------------------------------- admin / observability
@app.get("/api/admin/models")
def admin_models(user=Depends(auth.require_roles("admin"))):
    return {"mode": config.MODE, "breaker": gateway.breaker.snapshot(), "models": [
        {"id": m.id, "vendor": m.vendor, "model": m.model_name, "tier": m.tier, "quality": m.quality,
         "latency_ms": m.latency_ms, "context_tokens": m.context_tokens, "in_per_m": m.in_per_m, "out_per_m": m.out_per_m,
         "open_weight": m.open_weight, "vision": m.vision, "params": m.params} for m in all_models()]}


@app.get("/api/admin/usage")
def admin_usage(user=Depends(auth.require_roles("admin"))):
    by_model = db.q("SELECT model_id, COUNT(*) calls, SUM(status='error') errors, SUM(input_tokens) in_tok, "
                    "SUM(output_tokens) out_tok, ROUND(SUM(cost_usd),6) cost FROM llm_calls GROUP BY model_id")
    return {"by_model": by_model, "budget": budget.status(user["id"]),
            "cache": db.q1("SELECT COUNT(*) AS entries, COALESCE(SUM(hits),0) AS hits FROM llm_cache"),
            "totals": db.q1("SELECT COUNT(*) AS complaints FROM complaints")}


@app.get("/api/admin/audit")
def admin_audit(limit: int = 100, complaint_id: int | None = None, user=Depends(auth.require_roles("admin"))):
    limit = max(1, min(limit, 500))
    if complaint_id:
        rows = db.q("SELECT * FROM audit_log WHERE complaint_id=? ORDER BY id DESC LIMIT ?", (complaint_id, limit))
    else:
        rows = db.q("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
    return {"audit": rows}


@app.get("/api/admin/users")
def admin_users(user=Depends(auth.require_roles("admin"))):
    return {"users": db.q("SELECT id,name,email,role,department FROM users ORDER BY id")}


@app.put("/api/admin/budget")
def admin_budget(body: BudgetIn, user=Depends(auth.require_roles("admin"))):
    budget.set_limit(body.scope, body.limit_usd)
    db.audit("budget_changed", actor=user["email"], validation="authorized", detail=body.model_dump())
    return {"ok": True, "budget": budget.status(user["id"])}


@app.post("/api/admin/evaluation/run")
def run_evaluation(user=Depends(auth.require_roles("admin"))):
    """Runs the 10 mandatory evaluation tasks in an isolated temporary DB (subprocess) and returns the report."""
    proc = subprocess.run([sys.executable, "-m", "app.evaluation", "--json"], capture_output=True, text=True,
                          cwd=str(Path(__file__).resolve().parent.parent), timeout=280)
    if proc.returncode not in (0, 1):
        raise HTTPException(500, f"Evaluation crashed: {proc.stderr[-400:]}")
    db.audit("evaluation_run", actor=user["email"], detail={"exit": proc.returncode})
    return json.loads(proc.stdout)


@app.get("/api/admin/evaluation/latest")
def latest_evaluation(user=Depends(auth.require_roles("admin"))):
    p = config.DATA_DIR / "evaluation_results.json"
    if not p.exists():
        raise HTTPException(404, "No evaluation has been run yet")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- frontend
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")

"""End-to-end API tests (sim mode): frontend-facing contract, auth, workflow, multimodal input."""
import io
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent


def test_health(client):
    r = client.get("/api/health").json()
    assert r["status"] == "ok" and len(r["models"]) >= 3     # >= 3 model integrations


def test_frontend_served(client):
    assert "CivicFix" in client.get("/").text


def test_register_login_and_auth_required(client):
    assert client.get("/api/complaints").status_code == 401
    r = client.post("/api/auth/register", json={"name": "Test User", "email": "t1@example.com", "password": "Passw0rd!x"})
    assert r.status_code == 200
    assert client.post("/api/auth/register", json={"name": "Test User", "email": "t1@example.com", "password": "Passw0rd!x"}).status_code == 409
    assert client.post("/api/auth/login", json={"email": "t1@example.com", "password": "wrong-pass"}).status_code == 401


def test_full_flow_create_and_officer_resolve(client, citizen, officer):
    r = client.post("/api/complaints", headers=citizen, data={
        "text": "Deep pothole on Test Road near Alpha Hospital, two scooters fell and a child was injured."})
    assert r.status_code == 200, r.text
    d = r.json()
    c = d["complaint"]
    assert d["saved"] and d["pipeline_ok"]
    assert c["category"] == "pothole" and c["department"] == "Roads & Infrastructure"
    assert c["status"] == "OPEN" and c["priority"] in ("P1", "P2")
    stages = [s["stage"] for s in d["stages"]]
    for s in ("preprocess", "model_selection", "extract", "grounding_check", "verification", "business_rules", "persist"):
        assert s in stages
    assert d["verification"]["outcome"] in ("AGREE", "MAJORITY")
    # citizen can read, officer can resolve, citizen cannot
    assert client.get(f"/api/complaints/{c['id']}", headers=citizen).status_code == 200
    assert client.post(f"/api/officer/tickets/{c['id']}/status", json={"status": "RESOLVED"}, headers=citizen).status_code == 403
    if c["needs_officer_ack"]:
        assert client.post(f"/api/officer/tickets/{c['id']}/ack-escalation", headers=officer).status_code == 200
    ok = client.post(f"/api/officer/tickets/{c['id']}/status", json={"status": "RESOLVED"}, headers=officer)
    assert ok.status_code == 200 and ok.json()["complaint"]["status"] == "RESOLVED"
    assert client.post(f"/api/officer/tickets/{c['id']}/status", json={"status": "RESOLVED"}, headers=officer).status_code == 409


def test_idempotency_prevents_double_submit(client, citizen):
    data = {"text": "Streetlight flickering on Beta Avenue near the post office for two weeks.", "idempotency_key": "k-1"}
    a = client.post("/api/complaints", headers=citizen, data=data).json()
    b = client.post("/api/complaints", headers=citizen, data=data).json()
    assert a["complaint"]["id"] == b["complaint"]["id"] and b.get("idempotent_replay")


def test_image_complaint_is_analysed_and_limits_are_honest(client, citizen):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 80, 80)).save(buf, "PNG")
    r = client.post("/api/complaints", headers=citizen, data={"text": "", "image_caption": "garbage pile on Gamma Road near the school"},
                    files={"image": ("photo.png", buf.getvalue(), "image/png")})
    d = r.json()
    assert r.status_code == 200 and d["complaint"]["category"] == "garbage"
    assert any(s["stage"] == "preprocess" and "image_analysis" in (s["detail"]["media"] or {}) for s in d["stages"])


def test_voice_transcript_complaint(client, citizen):
    d = client.post("/api/complaints", headers=citizen, data={
        "transcript": "water pipe is leaking badly on Delta Street near the temple"}).json()
    assert d["complaint"]["category"] == "water_leakage"


def test_bad_uploads_rejected(client, citizen):
    r = client.post("/api/complaints", headers=citizen, data={"text": "x"}, files={"image": ("a.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 422
    r = client.post("/api/complaints", headers=citizen, data={"text": "x"}, files={"image": ("a.png", b"not-an-image", "image/png")})
    assert r.status_code == 422


def test_admin_endpoints_need_admin(client, citizen, admin):
    assert client.get("/api/admin/usage", headers=citizen).status_code == 403
    u = client.get("/api/admin/usage", headers=admin).json()
    assert u["by_model"] and u["budget"]["project_limit_usd"] > 0


def test_ten_mandatory_evaluation_tasks_pass():
    p = subprocess.run([sys.executable, "-m", "app.evaluation", "--json"], capture_output=True, text=True, cwd=str(ROOT), timeout=280)
    rep = json.loads(p.stdout)
    failed = [(r["no"], [c["check"] for c in r["checks"] if not c["pass"]]) for r in rep["results"] if r["result"] != "PASS"]
    assert rep["mandatory_passed"] == 10, failed

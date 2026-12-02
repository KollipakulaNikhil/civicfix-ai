"""Authentication (PBKDF2 password hashing + HMAC-signed bearer tokens) and role authorization."""
import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import Depends, Header, HTTPException

from . import config, db

ITERATIONS = 200_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), ITERATIONS)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(user_id: int) -> str:
    payload = _b64(json.dumps({"uid": user_id, "exp": int(time.time()) + config.TOKEN_TTL_SECONDS}).encode())
    sig = _b64(hmac.new(config.SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def parse_token(token: str) -> int | None:
    try:
        payload, sig = token.split(".")
        expect = _b64(hmac.new(config.SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expect):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time():
            return None
        return int(data["uid"])
    except Exception:
        return None


def current_user(authorization: str = Header(default="")) -> dict:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    uid = parse_token(authorization[7:].strip())
    user = db.q1("SELECT id,name,email,role,department,active FROM users WHERE id=?", (uid,)) if uid else None
    if not user or not user["active"]:
        raise HTTPException(401, "Invalid or expired token")
    return user


def require_roles(*roles: str):
    def dep(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            db.audit("authz_denied", actor=user["email"], detail={"required": roles, "role": user["role"]})
            raise HTTPException(403, f"Requires role: {', '.join(roles)}")
        return user
    return dep


def create_user(name: str, email: str, password: str, role="citizen", department=None) -> int:
    return db.x(
        "INSERT INTO users(name,email,password_hash,role,department,created_at) VALUES(?,?,?,?,?,?)",
        (name, email.lower(), hash_password(password), role, department, db.now()),
    )


def seed_demo_users() -> None:
    if not config.SEED_DEMO or db.q1("SELECT 1 AS x FROM users LIMIT 1"):
        return
    create_user("Admin", "admin@civicfix.local", "Admin@123", "admin")
    for dept in config.DEPARTMENTS:
        slug = dept.split()[0].lower().strip("&,")
        create_user(f"{dept} Officer", f"{slug}@civicfix.local", "Officer@123", "officer", dept)
    create_user("Demo Citizen", "citizen@civicfix.local", "Citizen@123", "citizen")

import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="civicfix_test_")
os.environ["CIVICFIX_DB"] = str(Path(_tmp) / "test.db")
os.environ["CIVICFIX_DATA_DIR"] = _tmp
os.environ["CIVICFIX_MODE"] = "sim"
os.environ["CIVICFIX_BACKOFF_BASE"] = "0.01"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def login(client, email, password):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="session")
def citizen(client):
    return login(client, "citizen@civicfix.local", "Citizen@123")


@pytest.fixture(scope="session")
def admin(client):
    return login(client, "admin@civicfix.local", "Admin@123")


@pytest.fixture(scope="session")
def officer(client):
    return login(client, "roads@civicfix.local", "Officer@123")

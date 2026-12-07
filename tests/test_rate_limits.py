from app.config import get_settings
from tests.conftest import onboard_doctor


def _create(client):
    return client.post("/doctors/applications", json={})


def test_application_create_limited_per_ip(client):
    limit = int(get_settings().rate_limit_applications.split("/")[0])
    for _ in range(limit):
        assert _create(client).status_code == 201
    r = _create(client)
    assert r.status_code == 429
    assert r.json() == {"detail": "Too many requests. Please wait a minute and try again."}


def test_application_submit_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_applications", "2/minute")
    r = _create(client)
    app_id, token = r.json()["id"], r.json()["resume_token"]
    url, headers = f"/doctors/applications/{app_id}/submit", {"X-Application-Token": token}
    assert client.post(url, headers=headers).status_code == 422  # incomplete, but counted
    assert client.post(url, headers=headers).status_code == 422
    assert client.post(url, headers=headers).status_code == 429


def test_login_limited_per_ip(client, db):
    d = onboard_doctor(client, db)
    limit = int(get_settings().rate_limit_login.split("/")[0])
    body = {"username": d["username"], "password": "Maple2891secure"}
    for _ in range(limit):
        assert client.post("/auth/doctor/login", json=body).status_code == 200
    assert client.post("/auth/doctor/login", json=body).status_code == 429


def test_forgot_password_limited_per_ip(client):
    limit = int(get_settings().rate_limit_forgot_password.split("/")[0])
    for _ in range(limit):
        assert client.post("/auth/doctor/forgot-password", json={"email": "a@example.com"}).status_code == 202
    assert client.post("/auth/doctor/forgot-password", json={"email": "b@example.com"}).status_code == 429


def test_limits_are_configurable_and_separate_per_endpoint(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_applications", "1/minute")
    assert _create(client).status_code == 201
    assert _create(client).status_code == 429
    # Other endpoints keep their own counters
    assert client.post("/auth/doctor/forgot-password", json={"email": "a@example.com"}).status_code == 202


def test_limits_are_per_ip(client, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setattr(get_settings(), "rate_limit_applications", "1/minute")
    assert _create(client).status_code == 201
    assert _create(client).status_code == 429
    other = TestClient(app, client=("203.0.113.9", 50000))
    assert _create(other).status_code == 201


def test_booking_limited_per_ip(client, db, monkeypatch):
    from tests.conftest import MEMBER, PATIENT, first_free_slot

    monkeypatch.setattr(get_settings(), "rate_limit_booking", "2/minute")
    d = onboard_doctor(client, db)
    body = {"doctor_id": d["doctor_id"], "start_at": first_free_slot(client, d["doctor_id"]), "mode": "video",
            "patient": PATIENT, "consent": True}
    assert client.post("/appointments", headers=MEMBER, json=body).status_code == 201
    assert client.post("/appointments", headers=MEMBER, json=body).status_code == 409  # slot held, but counted
    assert client.post("/appointments", headers=MEMBER, json=body).status_code == 429


def test_otp_request_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_otp", "2/minute")
    for i in range(2):
        assert client.post("/auth/member/otp/request", json={"email": f"m{i}@example.com"}).status_code == 202
    assert client.post("/auth/member/otp/request", json={"email": "m9@example.com"}).status_code == 429


def test_production_requires_shared_rate_limit_store():
    from app.config import Settings

    assert any("RATE_LIMIT_STORAGE_URI" in p for p in Settings(env="production").production_problems())

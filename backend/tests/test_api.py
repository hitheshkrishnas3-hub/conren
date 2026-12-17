import copy
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import auth  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402


def _matches_filter(doc: dict, filt: dict) -> bool:
    for key, expected in filt.items():
        actual = doc.get(key)
        if isinstance(expected, dict):
            if "$in" in expected:
                if actual not in expected["$in"]:
                    return False
            elif "$regex" in expected:
                flags = re.IGNORECASE if "i" in expected.get("$options", "") else 0
                if not isinstance(actual, str) or re.search(expected["$regex"], actual, flags) is None:
                    return False
            else:
                if actual != expected:
                    return False
        else:
            if actual != expected:
                return False
    return True


class FakeCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs

    def sort(self, field: str, direction: int):
        reverse = direction < 0
        self._docs.sort(key=lambda d: d.get(field, 0), reverse=reverse)
        return self

    def limit(self, count: int):
        self._docs = self._docs[:count]
        return self

    async def to_list(self, length: int = 100):
        return [copy.deepcopy(doc) for doc in self._docs[:length]]


class FakeCollection:
    def __init__(self):
        self._docs: list[dict] = []

    async def find_one(self, filt: dict):
        for doc in self._docs:
            if _matches_filter(doc, filt):
                return copy.deepcopy(doc)
        return None

    def find(self, filt: dict | None = None):
        filt = filt or {}
        matched = [copy.deepcopy(doc) for doc in self._docs if _matches_filter(doc, filt)]
        return FakeCursor(matched)

    async def insert_one(self, doc: dict):
        stored = copy.deepcopy(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def update_one(self, filt: dict, update: dict):
        for doc in self._docs:
            if _matches_filter(doc, filt):
                modified = 0
                if "$set" in update:
                    for k, v in update["$set"].items():
                        if doc.get(k) != v:
                            doc[k] = copy.deepcopy(v)
                            modified = 1
                if "$unset" in update:
                    for k in update["$unset"]:
                        if k in doc:
                            doc.pop(k)
                            modified = 1
                return SimpleNamespace(matched_count=1, modified_count=modified)
        return SimpleNamespace(matched_count=0, modified_count=0)


class FakeDatabase:
    def __init__(self):
        self.users = FakeCollection()
        self.machines = FakeCollection()
        self.bookings = FakeCollection()
        self.notifications = FakeCollection()
        self.reviews = FakeCollection()


@pytest.fixture
def client(monkeypatch):
    fake_db = FakeDatabase()

    async def noop_init_db():
        return None

    monkeypatch.setattr(database, "db", fake_db)
    monkeypatch.setattr(main, "init_db", noop_init_db)
    monkeypatch.setattr(auth, "ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "super-secret-admin")

    with TestClient(main.app) as test_client:
        yield test_client


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _signup_user(client: TestClient, name: str, email: str, role: str, password: str = "pass1234"):
    return client.post(
        "/api/auth/signup",
        json={"name": name, "email": email, "password": password, "role": role},
    )


def _admin_token(client: TestClient) -> str:
    res = client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "super-secret-admin"},
    )
    assert res.status_code == 200
    return res.json()["token"]


def _setup_approved_owner_and_machine(client: TestClient, price_per_hour: int = 500):
    owner_res = _signup_user(client, "Ravi", "ravi@owner.com", "OWNER")
    assert owner_res.status_code == 200
    owner = owner_res.json()["user"]
    owner_token = owner_res.json()["token"]

    admin_tok = _admin_token(client)
    approve_res = client.patch(
        f"/api/admin/approve-owner/{owner['id']}",
        headers=_auth_header(admin_tok),
    )
    assert approve_res.status_code == 200
    assert approve_res.json()["success"] is True

    machine_res = client.post(
        "/api/machines",
        json={
            "owner_id": owner["id"],
            "name": "CAT 320 Excavator",
            "category": "Excavator",
            "location": "Bengaluru",
            "price_per_hour": price_per_hour,
            "description": "Heavy earthmover",
        },
        headers=_auth_header(owner_token),
    )
    assert machine_res.status_code == 200
    machine_id = machine_res.json()["id"]
    return owner, owner_token, machine_id


def test_signup_and_login_flow(client: TestClient):
    signup = _signup_user(client, "Asha", "asha@renter.com", "RENTER", "secret99")
    assert signup.status_code == 200
    body = signup.json()
    assert body["user"]["role"] == "RENTER"
    assert body["user"]["is_approved"] == 1
    assert "password_hash" not in body["user"]
    assert "password" not in body["user"]

    bad_login = client.post("/api/auth/login", json={"email": "asha@renter.com", "password": "wrong"})
    assert bad_login.status_code == 401

    good_login = client.post("/api/auth/login", json={"email": "asha@renter.com", "password": "secret99"})
    assert good_login.status_code == 200
    assert good_login.json()["token"]


def test_signup_rejects_invalid_and_admin_roles(client: TestClient):
    admin_res = _signup_user(client, "BadAdmin", "bad@admin.com", "ADMIN")
    assert admin_res.status_code == 403

    invalid_role_res = _signup_user(client, "Unknown", "bad@role.com", "SUPERUSER")
    assert invalid_role_res.status_code == 400


def test_owner_approval_and_machine_inventory_updates(client: TestClient):
    owner_res = _signup_user(client, "Vikram", "vikram@owner.com", "OWNER")
    assert owner_res.status_code == 200
    owner_id = owner_res.json()["user"]["id"]
    owner_token = owner_res.json()["token"]
    assert owner_res.json()["user"]["is_approved"] == 0

    unapproved = client.post(
        "/api/machines",
        json={
            "owner_id": owner_id,
            "name": "JCB 3DX",
            "category": "Backhoe",
            "location": "Kochi",
            "price_per_hour": 600,
        },
        headers=_auth_header(owner_token),
    )
    assert unapproved.status_code == 403

    admin_tok = _admin_token(client)
    pending = client.get("/api/admin/pending-owners", headers=_auth_header(admin_tok))
    assert pending.status_code == 200
    assert len(pending.json()) == 1

    approve = client.patch(f"/api/admin/approve-owner/{owner_id}", headers=_auth_header(admin_tok))
    assert approve.status_code == 200
    assert approve.json() == {"success": True}

    created = client.post(
        "/api/machines",
        json={
            "owner_id": owner_id,
            "name": "JCB 3DX",
            "category": "Backhoe",
            "location": "Kochi",
            "price_per_hour": 600,
        },
        headers=_auth_header(owner_token),
    )
    assert created.status_code == 200
    machine_id = created.json()["id"]

    inventory = client.get("/api/machines", params={"category": "Backhoe", "location": "koch"})
    assert inventory.status_code == 200
    items = inventory.json()
    assert len(items) == 1
    assert items[0]["id"] == machine_id
    assert items[0]["name"] == "JCB 3DX"


def test_create_machine_invalid_price_and_owner_mismatch(client: TestClient):
    owner, owner_token, _ = _setup_approved_owner_and_machine(client)

    bad_price = client.post(
        "/api/machines",
        json={
            "owner_id": owner["id"],
            "name": "Crane",
            "category": "Crane",
            "location": "Pune",
            "price_per_hour": 0,
        },
        headers=_auth_header(owner_token),
    )
    assert bad_price.status_code == 400

    wrong_owner = client.post(
        "/api/machines",
        json={
            "owner_id": str(ObjectId()),
            "name": "Crane",
            "category": "Crane",
            "location": "Pune",
            "price_per_hour": 700,
        },
        headers=_auth_header(owner_token),
    )
    assert wrong_owner.status_code == 403


def test_create_booking_succeeds_and_computes_server_total(client: TestClient):
    _, _, machine_id = _setup_approved_owner_and_machine(client, price_per_hour=500)
    renter_res = _signup_user(client, "Meera", "meera@renter.com", "RENTER")
    renter_id = renter_res.json()["user"]["id"]
    renter_token = renter_res.json()["token"]

    start = (datetime.now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=3)

    booking_res = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": start.isoformat(timespec="minutes"),
            "end_date": end.isoformat(timespec="minutes"),
            "total_cost": 1,
        },
        headers=_auth_header(renter_token),
    )
    assert booking_res.status_code == 200
    assert booking_res.json()["total_cost"] == 1500

    list_res = client.get(f"/api/bookings/renter/{renter_id}", headers=_auth_header(renter_token))
    assert list_res.status_code == 200
    bookings = list_res.json()
    assert len(bookings) == 1
    assert bookings[0]["status"] == "PENDING"
    assert bookings[0]["total_cost"] == 1500
    assert bookings[0]["machine_name"] == "CAT 320 Excavator"


def test_create_booking_invalid_requests_return_errors(client: TestClient):
    _, _, machine_id = _setup_approved_owner_and_machine(client)
    renter_res = _signup_user(client, "Kiran", "kiran@renter.com", "RENTER")
    renter_id = renter_res.json()["user"]["id"]
    renter_token = renter_res.json()["token"]

    missing_machine = client.post(
        "/api/bookings",
        json={
            "machine_id": str(ObjectId()),
            "renter_id": renter_id,
            "start_date": "2026-12-20T10:00",
            "end_date": "2026-12-20T12:00",
        },
        headers=_auth_header(renter_token),
    )
    assert missing_machine.status_code == 404

    invalid_range = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": "2026-12-20T12:00",
            "end_date": "2026-12-20T10:00",
        },
        headers=_auth_header(renter_token),
    )
    assert invalid_range.status_code == 400

    mixed_tz = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": "2026-12-20T10:00:00Z",
            "end_date": "2026-12-20T12:00",
        },
        headers=_auth_header(renter_token),
    )
    assert mixed_tz.status_code == 200
    assert mixed_tz.json()["total_cost"] == 1000


def test_booking_payment_completion_and_extra_cost_flow(client: TestClient):
    owner, owner_token, machine_id = _setup_approved_owner_and_machine(client, price_per_hour=500)
    renter_res = _signup_user(client, "Arjun", "arjun@renter.com", "RENTER")
    renter_id = renter_res.json()["user"]["id"]
    renter_token = renter_res.json()["token"]

    booking_res = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": "2026-12-20T10:00:00Z",
            "end_date": "2026-12-20T13:00:00Z",
        },
        headers=_auth_header(renter_token),
    )
    assert booking_res.status_code == 200
    booking_id = booking_res.json()["id"]

    wrong_pay = client.post(
        f"/api/bookings/{booking_id}/pay",
        json={"type": "INITIAL", "amount": 500},
        headers=_auth_header(renter_token),
    )
    assert wrong_pay.status_code == 400

    init_pay = client.post(
        f"/api/bookings/{booking_id}/pay",
        json={"type": "INITIAL", "amount": 750},
        headers=_auth_header(renter_token),
    )
    assert init_pay.status_code == 200

    confirm = client.patch(
        f"/api/bookings/{booking_id}",
        json={"status": "CONFIRMED"},
        headers=_auth_header(owner_token),
    )
    assert confirm.status_code == 200

    complete = client.patch(
        f"/api/bookings/{booking_id}",
        json={"status": "COMPLETED", "actual_end_date": "2026-12-20T15:00"},
        headers=_auth_header(owner_token),
    )
    assert complete.status_code == 200

    renter_bookings = client.get(f"/api/bookings/renter/{renter_id}", headers=_auth_header(renter_token)).json()
    assert renter_bookings[0]["extra_cost"] == 1000

    final_pay = client.post(
        f"/api/bookings/{booking_id}/pay",
        json={"type": "FINAL", "amount": 1750},
        headers=_auth_header(renter_token),
    )
    assert final_pay.status_code == 200

    notifs = client.get(f"/api/notifications/{owner['id']}", headers=_auth_header(owner_token))
    assert notifs.status_code == 200
    assert len(notifs.json()) == 2


def test_booking_invalid_status_transitions_return_error(client: TestClient):
    _, owner_token, machine_id = _setup_approved_owner_and_machine(client)
    renter_res = _signup_user(client, "Diya", "diya@renter.com", "RENTER")
    renter_id = renter_res.json()["user"]["id"]
    renter_token = renter_res.json()["token"]

    booking_res = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": "2026-12-22T10:00",
            "end_date": "2026-12-22T12:00",
        },
        headers=_auth_header(renter_token),
    )
    booking_id = booking_res.json()["id"]

    complete_pending = client.patch(
        f"/api/bookings/{booking_id}",
        json={"status": "COMPLETED", "actual_end_date": "2026-12-22T12:00"},
        headers=_auth_header(owner_token),
    )
    assert complete_pending.status_code == 400

    cancel = client.patch(
        f"/api/bookings/{booking_id}",
        json={"status": "CANCELLED"},
        headers=_auth_header(owner_token),
    )
    assert cancel.status_code == 200

    reopen = client.patch(
        f"/api/bookings/{booking_id}",
        json={"status": "CONFIRMED"},
        headers=_auth_header(owner_token),
    )
    assert reopen.status_code == 400


def test_cancel_booking_enforces_eight_hour_window(client: TestClient):
    owner, owner_token, machine_id = _setup_approved_owner_and_machine(client)
    renter_res = _signup_user(client, "Nikhil", "nikhil@renter.com", "RENTER")
    renter_id = renter_res.json()["user"]["id"]
    renter_token = renter_res.json()["token"]

    soon_start = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="minutes")
    soon_end = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat(timespec="minutes")
    soon_booking = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": soon_start,
            "end_date": soon_end,
        },
        headers=_auth_header(renter_token),
    )
    soon_id = soon_booking.json()["id"]
    too_late = client.post(f"/api/bookings/{soon_id}/cancel", headers=_auth_header(renter_token))
    assert too_late.status_code == 400

    later_start = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(timespec="minutes")
    later_end = (datetime.now(timezone.utc) + timedelta(hours=26)).isoformat(timespec="minutes")
    later_booking = client.post(
        "/api/bookings",
        json={
            "machine_id": machine_id,
            "renter_id": renter_id,
            "start_date": later_start,
            "end_date": later_end,
        },
        headers=_auth_header(renter_token),
    )
    later_id = later_booking.json()["id"]
    cancelled = client.post(f"/api/bookings/{later_id}/cancel", headers=_auth_header(renter_token))
    assert cancelled.status_code == 200
    assert cancelled.json()["success"] is True

    notifs = client.get(f"/api/notifications/{owner['id']}", headers=_auth_header(owner_token)).json()
    assert len(notifs) == 1
    assert "Cancelled" in notifs[0]["message"]

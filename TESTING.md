# Testing & Bug Fixes Report (`ConRen`)

This document explains the automated Pytest suite added for the ConRen FastAPI backend, how the tests work, what bugs were discovered when running them, and what changes were made to fix them.

---

## How to Run the Tests

From the `backend/` folder:

```powershell
.\venv\Scripts\pytest.exe -v
```

*(Requires `pytest` and `httpx` installed in `backend/venv`.)*

---

## How the Test Suite Works

All 9 tests live in `backend/tests/test_api.py` and use FastAPI's `TestClient` against the real `app` in `backend/main.py` and `backend/auth.py`.

To keep tests fast, deterministic, and isolated from a live MongoDB database, the `client` fixture:
1. Replaces `database.db` with an in-memory `FakeDatabase` (`FakeCollection` and `FakeCursor` supporting `find_one`, `find` with `$in` / `$regex` / `sort` / `limit`, `insert_one`, and `update_one` with `$set` / `$unset`, returning deep copies so in-place `serialize_doc` calls do not mutate stored records).
2. Replaces `main.init_db` with an async no-op so app startup does not attempt a network connection to MongoDB.
3. Configures deterministic test admin credentials (`admin@example.com`) via `monkeypatch`.

*(Note: During initial test setup, `admin@test.local` produced `422 Unprocessable Entity` because Pydantic's `EmailStr` / `email-validator` rejects reserved `.local` domains, so the test fixture uses `admin@example.com`.)*

---

## What Was Tested (9 Tests)

| # | Test Function | What It Verifies | Status Before Fixes | Status After Fixes |
|---|---|---|---|---|
| 1 | `test_signup_and_login_flow` | Renter signup (`is_approved == 1`), `password`/`password_hash` omitted from response, invalid login returns `401`, valid login returns bearer token. | PASSED | PASSED |
| 2 | `test_signup_rejects_invalid_and_admin_roles` | Rejects `"ADMIN"` signup (`403`) and unsupported role names such as `"SUPERUSER"` (`400`). | FAILED | PASSED |
| 3 | `test_owner_approval_and_machine_inventory_updates` | Unapproved owner blocked from adding machines (`403`), admin lists pending owners and approves owner, owner adds machine, `GET /api/machines` reflects inventory and filters by `category` and `location`. | PASSED | PASSED |
| 4 | `test_create_machine_invalid_price_and_owner_mismatch` | Rejects `price_per_hour <= 0` (`400`) and mismatched `owner_id` (`403`). | PASSED | PASSED |
| 5 | `test_create_booking_succeeds_and_computes_server_total` | Creates a 3-hour booking, ignores tampered client `total_cost`, computes server-side `total_cost` (`1500`), sets `status = "PENDING"`, and lists it under renter bookings. | PASSED | PASSED |
| 6 | `test_create_booking_invalid_requests_return_errors` | Missing machine returns `404`, `end_date <= start_date` returns `400`, and mixed timezone-aware + naive timestamps work cleanly instead of crashing. | FAILED | PASSED |
| 7 | `test_booking_payment_completion_and_extra_cost_flow` | Rejects wrong `INITIAL` amount (`400`), processes 50% `INITIAL` payment (`750`), confirms booking, marks `COMPLETED` with late naive `actual_end_date` against UTC `end_date`, computes `extra_cost` (`1000`), processes `FINAL` payment (`1750`), and creates 2 owner notifications. | FAILED | PASSED |
| 8 | `test_booking_invalid_status_transitions_return_error` | Blocks completing a `PENDING` booking directly (`400`) and blocks updating an already `CANCELLED` booking (`400`). | FAILED | PASSED |
| 9 | `test_cancel_booking_enforces_eight_hour_window` | Rejects cancellation within 8 hours of start time (`400`), allows cancellation 24 hours out (`200`), and notifies the owner. | PASSED | PASSED |

---

## What Was Wrong & What Was Changed

Running the suite against the original backend produced **4 failed, 5 passed**. Below are the 3 underlying bugs and the fixes applied.

### 1. Signup Accepted Invalid Roles (`backend/auth.py`)
- **What was wrong:** `signup` (`backend/auth.py`, lines 156–162) checked `if user.role == "ADMIN":` (returning `403`), and then fell through to `is_approved = 1 if user.role == "RENTER" else 0`. Any arbitrary role string (such as `"SUPERUSER"`) was accepted (`200 OK`), stored in `users`, and granted a signed token.
- **Test failure:** `test_signup_rejects_invalid_and_admin_roles` failed with `assert 200 == 400`.
- **Fix applied:** Added an explicit allowlist check in `backend/auth.py`:
  ```python
  if user.role not in {"RENTER", "OWNER"}:
      raise HTTPException(status_code=400, detail="Role must be RENTER or OWNER")
  ```

### 2. Crash on Mixed Naive & Timezone-Aware Datetimes (`backend/main.py`)
- **What was wrong:** `parse_datetime_value` turns trailing `Z` into `+00:00` (a **timezone-aware** `datetime`), while HTML `datetime-local` inputs and `datetime.now().isoformat(timespec="minutes")` produce **timezone-naive** strings. Comparing one aware `datetime` with one naive `datetime` in `compute_booking_hours` (`end_dt <= start_dt`) or `update_booking` (`actual_end > scheduled_end`) raised:
  ```text
  TypeError: can't compare offset-naive and offset-aware datetimes
  ```
  causing an unhandled `500 Internal Server Error`.
- **Test failures:** `test_create_booking_invalid_requests_return_errors` and `test_booking_payment_completion_and_extra_cost_flow` both failed with `TypeError`.
- **Fix applied:** Extracted `align_datetimes(first, second)` in `backend/main.py` and used it in both `compute_booking_hours` and `update_booking`:
  ```python
  def align_datetimes(first: datetime, second: datetime) -> tuple[datetime, datetime]:
      """Align timezone awareness when comparing naive and aware datetimes."""
      if first.tzinfo is not None and second.tzinfo is None:
          return first, second.replace(tzinfo=first.tzinfo)
      if first.tzinfo is None and second.tzinfo is not None:
          return first.replace(tzinfo=second.tzinfo), second
      return first, second
  ```

### 3. Invalid Booking Status Transitions Were Allowed (`backend/main.py`)
- **What was wrong:** `PATCH /api/bookings/{booking_id}` (`update_booking`) only validated that the requested `update.status` was in `{"CONFIRMED", "CANCELLED", "COMPLETED"}`, without checking the booking's current `status`. Owners could mark a `PENDING` booking directly as `COMPLETED` or reopen an already `CANCELLED` or `COMPLETED` booking.
- **Test failure:** `test_booking_invalid_status_transitions_return_error` failed with `assert 200 == 400`.
- **Fix applied:** Added state-transition guards in `update_booking`:
  ```python
  if booking["status"] in {"CANCELLED", "COMPLETED"}:
      raise HTTPException(status_code=400, detail=f"Cannot update a {booking['status'].lower()} booking")
  if update.status == "COMPLETED" and booking["status"] != "CONFIRMED":
      raise HTTPException(status_code=400, detail="Only CONFIRMED bookings can be completed")
  ```

---

## Final Verification

After applying all fixes, running `.\venv\Scripts\pytest.exe -v` in `backend/` produced:

```text
9 passed, 3 warnings in 5.10s
```

"""Read-only /admin login, metrics, filters, and phone masking."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from app import clock
from app.admin.limiter import login_limiter
from app.admin.passwords import hash_password, verify_password
from app.admin.session import cookie_secure, issue_csrf, issue_session, read_csrf, read_session
from app.db import Base
from app.enums import CallType, CallbackStatus, Outcome, RequestStatus, ScenarioType
from app.main import app
from app.models import BackgroundJob, CallTransaction, ServiceRequest, Target
from app.phone import mask_phone
from tests.test_config import _settings

PASSWORD = "correct-horse-battery"
WRONG_PASSWORD = "wrong-password-attempt"
SESSION_SECRET = "test-admin-session-secret-value"
STORED_HASH = hash_password(PASSWORD, iterations=100_000)

CUSTOMER_FOOD = "+15555550123"
CUSTOMER_SUPPORT = "+15555550124"
CUSTOMER_APPOINTMENT = "+15555550125"
CUSTOMER_RESERVATION = "+15555550128"
CUSTOMER_AVAILABILITY = "+15555550127"
CUSTOMER_INCOMPLETE = "+15555550129"
TARGET_FOOD = "+15555550100"
QUESTION_PHONE = "+15555550444"
FAILURE_PHONE = "+15555550666"
ERROR_PHONE = "+15555550777"
FORMATTED_PHONE = "(555) 555-0199"
TRANSCRIPT = "FULL TRANSCRIPT alpha-bravo-secret-speech"
CALL_TRANSCRIPT = "FULL CALL ERROR TRANSCRIPT beta-gamma-secret-speech"
API_TOKEN = "sk-ant-admin-test-secret"
CALL_SID = "CA_ADMIN_SID_DO_NOT_LEAK"
RAW_PHONES = (
    CUSTOMER_FOOD,
    CUSTOMER_SUPPORT,
    CUSTOMER_APPOINTMENT,
    CUSTOMER_RESERVATION,
    CUSTOMER_AVAILABILITY,
    CUSTOMER_INCOMPLETE,
    TARGET_FOOD,
    QUESTION_PHONE,
    FAILURE_PHONE,
    ERROR_PHONE,
    FORMATTED_PHONE,
)


@pytest.fixture
def admin_client():
    original = app.state.settings
    app.state.settings = original.model_copy(
        update={
            "admin_password_hash": SecretStr(STORED_HASH),
            "admin_session_secret": SecretStr(SESSION_SECRET),
            "admin_session_ttl_seconds": 3600,
            "admin_login_max_failures": 3,
            "admin_login_window_seconds": 900,
            "outbound_worker_enabled": False,
        }
    )
    login_limiter.reset()
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    try:
        with TestClient(app, base_url="https://speakease.example.com") as client:
            yield client
    finally:
        app.state.settings = original
        login_limiter.reset()
        Base.metadata.drop_all(app.state.engine)


@pytest.fixture
def bare_client():
    original = app.state.settings
    app.state.settings = original.model_copy(
        update={
            "admin_password_hash": None,
            "admin_session_secret": None,
            "outbound_worker_enabled": False,
        }
    )
    login_limiter.reset()
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    try:
        with TestClient(app, base_url="https://speakease.example.com") as client:
            yield client
    finally:
        app.state.settings = original
        login_limiter.reset()
        Base.metadata.drop_all(app.state.engine)


def test_verify_password_fails_closed() -> None:
    assert verify_password("secret", None) is False
    assert verify_password("", STORED_HASH) is False
    assert verify_password(PASSWORD, STORED_HASH) is True
    assert verify_password(WRONG_PASSWORD, STORED_HASH) is False
    assert verify_password(PASSWORD, "pbkdf2_sha256$1000$aaaa$bbbb") is False


def test_session_token_expires_and_csrf_is_not_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clock, "utcnow", lambda: start)
    token, csrf_token = issue_session("s" * 16, ttl_seconds=60)
    claims = read_session(token, "s" * 16)
    assert claims is not None
    assert claims.csrf_token == csrf_token
    csrf_cookie, form_token = issue_csrf("s" * 16, ttl_seconds=60)
    assert read_csrf(csrf_cookie, "s" * 16) == form_token
    assert read_session(csrf_cookie, "s" * 16) is None
    monkeypatch.setattr(clock, "utcnow", lambda: start + timedelta(seconds=61))
    assert read_session(token, "s" * 16) is None
    assert read_session(token[:-1] + ("a" if token[-1] != "a" else "b"), "s" * 16) is None


def test_cookie_secure_follows_origin_and_production() -> None:
    local = _settings(app_env="local", public_base_url="http://localhost:8000")
    assert cookie_secure(local) is False
    hosted = _settings(app_env="test", public_base_url="https://speakease.example.com")
    assert cookie_secure(hosted) is True
    production = _settings(app_env="production", public_base_url="https://speakease.example.com")
    assert cookie_secure(production) is True


@pytest.mark.parametrize(
    "path",
    ["/admin", "/admin/", "/admin/requests", "/admin/settings", "/admin/logout"],
)
def test_unauthenticated_routes_redirect_to_login(bare_client: TestClient, path: str) -> None:
    response = bare_client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    assert _session_headers(response) == []
    assert "+1555" not in response.text


def test_unauthenticated_post_is_redirected(bare_client: TestClient) -> None:
    response = bare_client.post("/admin/logout", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    unknown = bare_client.post("/admin/requests/1/complete", follow_redirects=False)
    assert unknown.status_code == 303
    assert unknown.headers["location"] == "/admin/login"


def test_unconfigured_login_is_denied(bare_client: TestClient) -> None:
    response = _login(bare_client, PASSWORD)
    assert response.status_code == 401
    assert "Invalid credentials." in response.text
    assert PASSWORD not in response.text
    assert _session_headers(response) == []
    page = bare_client.get("/admin", follow_redirects=False)
    assert page.status_code == 303


def test_login_fails_when_only_one_secret_is_set(admin_client: TestClient) -> None:
    current = app.state.settings
    app.state.settings = current.model_copy(update={"admin_session_secret": None})
    missing_secret = _login(admin_client, PASSWORD)
    assert missing_secret.status_code == 401
    assert _session_headers(missing_secret) == []

    login_limiter.reset()
    app.state.settings = current.model_copy(update={"admin_password_hash": None})
    missing_hash = _login(admin_client, PASSWORD)
    assert missing_hash.status_code == 401
    assert _session_headers(missing_hash) == []


def test_invalid_password_is_rejected(admin_client: TestClient) -> None:
    response = _login(admin_client, WRONG_PASSWORD)
    assert response.status_code == 401
    assert "Invalid credentials." in response.text
    assert WRONG_PASSWORD not in response.text
    assert PASSWORD not in response.text
    assert STORED_HASH not in response.text
    assert _session_headers(response) == []


def test_valid_login_sets_httponly_session_cookie(admin_client: TestClient) -> None:
    response = _login(admin_client, PASSWORD)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin"
    header = _session_headers(response)[0]
    lowered = header.lower()
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert "secure" in lowered
    assert "path=/admin" in lowered
    assert _cookie_value(header)
    page = admin_client.get("/admin")
    assert page.status_code == 200
    assert "Read-only" in page.text
    assert _cookie_value(header) not in page.text
    assert page.headers["cache-control"] == "no-store"
    again = admin_client.get("/admin/login", follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/admin"


def test_local_http_cookie_is_not_marked_secure(admin_client: TestClient) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"app_env": "local", "public_base_url": "http://localhost:8000"}
    )
    response = _login(admin_client, PASSWORD)
    assert response.status_code == 303
    assert "secure" not in _session_headers(response)[0].lower()


def test_logout_clears_the_session(admin_client: TestClient) -> None:
    assert _login(admin_client, PASSWORD).status_code == 303
    page = admin_client.get("/admin")
    token = _csrf(page.text)
    response = admin_client.post("/admin/logout", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    cleared = _session_headers(response)[0].lower()
    assert "max-age=0" in cleared
    again = admin_client.get("/admin", follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/admin/login"


def test_login_and_logout_require_csrf(admin_client: TestClient) -> None:
    missing = admin_client.post("/admin/login", data={"password": PASSWORD}, follow_redirects=False)
    assert missing.status_code == 403
    assert _session_headers(missing) == []
    assert _login(admin_client, PASSWORD).status_code == 303
    rejected = admin_client.post("/admin/logout", data={"csrf_token": "not-the-token"}, follow_redirects=False)
    assert rejected.status_code == 403
    assert admin_client.get("/admin", follow_redirects=False).status_code == 200


def test_repeated_invalid_logins_are_rate_limited(admin_client: TestClient) -> None:
    assert _login(admin_client, WRONG_PASSWORD).status_code == 401
    assert _login(admin_client, WRONG_PASSWORD).status_code == 401
    blocked = _login(admin_client, WRONG_PASSWORD)
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"]
    assert "Too many attempts." in blocked.text
    assert WRONG_PASSWORD not in blocked.text
    still = _login(admin_client, PASSWORD)
    assert still.status_code == 429
    assert _session_headers(still) == []


def _login_as(client: TestClient, password: str, forwarded_for: str):
    page = client.get("/admin/login", headers={"X-Forwarded-For": forwarded_for})
    token = _csrf(page.text)
    return client.post(
        "/admin/login",
        data={"password": password, "csrf_token": token},
        headers={"X-Forwarded-For": forwarded_for},
        follow_redirects=False,
    )


def test_rate_limit_ignores_forwarded_for_until_hops_are_configured(admin_client: TestClient) -> None:
    assert app.state.settings.trusted_proxy_hops == 0
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.9").status_code == 401
    blocked = _login_as(admin_client, WRONG_PASSWORD, "198.51.100.10")
    assert blocked.status_code == 429


def test_rate_limit_uses_the_rightmost_trusted_hop(admin_client: TestClient) -> None:
    app.state.settings = app.state.settings.model_copy(update={"trusted_proxy_hops": 1})
    login_limiter.reset()
    assert _login_as(admin_client, WRONG_PASSWORD, "198.51.100.10, 203.0.113.8").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8").status_code == 429
    assert _login_as(admin_client, PASSWORD, "1.2.3.4, 203.0.113.8").status_code == 429
    other = _login_as(admin_client, PASSWORD, "203.0.113.8, 203.0.113.9")
    assert other.status_code == 303
    assert _session_headers(other)


def test_rate_limit_falls_back_when_the_chain_is_short_or_invalid(admin_client: TestClient) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"trusted_proxy_hops": 2, "admin_login_max_failures": 2}
    )
    login_limiter.reset()
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "not-an-ip").status_code == 429
    login_limiter.reset()
    app.state.settings = app.state.settings.model_copy(update={"trusted_proxy_hops": 2, "admin_login_max_failures": 3})
    assert _login_as(admin_client, WRONG_PASSWORD, "198.51.100.4, 203.0.113.8, 10.0.0.8").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8, 10.0.0.9").status_code == 401
    assert _login_as(admin_client, WRONG_PASSWORD, "203.0.113.8, 10.0.0.7").status_code == 429
    assert _login_as(admin_client, PASSWORD, "1.1.1.1, 203.0.113.8, 10.1.1.1").status_code == 429


def test_rate_limit_window_expires(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clock, "utcnow", lambda: start)
    assert _login(admin_client, WRONG_PASSWORD).status_code == 401
    assert _login(admin_client, WRONG_PASSWORD).status_code == 401
    assert _login(admin_client, WRONG_PASSWORD).status_code == 429
    monkeypatch.setattr(clock, "utcnow", lambda: start + timedelta(seconds=901))
    assert _login(admin_client, PASSWORD).status_code == 303


def test_expired_session_is_rejected(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    app.state.settings = app.state.settings.model_copy(update={"admin_session_ttl_seconds": 60})
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clock, "utcnow", lambda: start)
    assert _login(admin_client, PASSWORD).status_code == 303
    monkeypatch.setattr(clock, "utcnow", lambda: start + timedelta(seconds=120))
    page = admin_client.get("/admin", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"


def test_tampered_session_cookie_is_rejected(admin_client: TestClient) -> None:
    assert _login(admin_client, PASSWORD).status_code == 303
    token = admin_client.cookies.get("speakease_admin_session")
    assert token
    flipped = token[:-1] + ("a" if token[-1] != "a" else "b")
    admin_client.cookies.set("speakease_admin_session", flipped, domain="speakease.example.com", path="/admin")
    page = admin_client.get("/admin", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"


def test_metrics_filters_detail_and_masking(admin_client: TestClient) -> None:
    ids = _seed_requests()
    assert _login(admin_client, PASSWORD).status_code == 303
    page = admin_client.get("/admin")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    html = page.text
    assert _metric(html, "total") == 6
    assert _metric(html, "confirmed") == 1
    assert _metric(html, "unsuccessful") == 1
    assert _metric(html, "uncertain") == 1
    assert _metric(html, "pending") == 2
    assert _metric(html, "incomplete") == 1
    assert _scenario(html, "FOOD_ORDER", "total") == 1
    assert _scenario(html, "FOOD_ORDER", "confirmed") == 1
    assert _scenario(html, "SUPPORT_INQUIRY", "pending") == 1
    assert _scenario(html, "APPOINTMENT_BOOKING", "unsuccessful") == 1
    assert _scenario(html, "RESTAURANT_RESERVATION", "uncertain") == 1
    assert _scenario(html, "ITEM_AVAILABILITY", "pending") == 1
    assert _scenario(html, "UNSPECIFIED", "total") == 1
    for scenario in ScenarioType:
        assert f'data-scenario="{scenario.value}"' in html
    positions = [html.index(request_id) for request_id in ids["newest_first"]]
    assert positions == sorted(positions)

    food = _block(html, ids["food"])
    assert 'data-call-type="CUSTOMER_INBOUND"' in food
    assert 'data-call-type="TARGET_OUTBOUND"' in food
    assert 'data-call-type="CUSTOMER_CALLBACK"' in food
    assert "No call recorded" not in food
    assert "2026-03-01 15:00 UTC" in food
    assert "busy" in food
    assert 'data-duration="42"' in food
    assert "42s" in food
    assert "18.50" in food
    assert mask_phone(CUSTOMER_FOOD) in food
    assert mask_phone(TARGET_FOOD) in food
    assert "Fictional Pizza Counter" in food
    assert "2 large Pepperoni for Riley Example" in html

    _assert_masked(html)

    ranged = admin_client.get("/admin", params={"from_date": "2026-03-01", "to_date": "2026-03-31"})
    assert ranged.status_code == 200
    assert _metric(ranged.text, "total") == 4
    assert ids["appointment"] not in ranged.text
    assert ids["availability"] not in ranged.text
    assert 'name="from_date" value="2026-03-01"' in ranged.text
    assert 'name="to_date" value="2026-03-31"' in ranged.text

    by_id = admin_client.get("/admin", params={"request_id": ids["food"]})
    assert _metric(by_id.text, "total") == 1
    assert ids["food"] in by_id.text
    assert ids["support"] not in by_id.text
    assert f'name="request_id" value="{ids["food"]}"' in by_id.text

    by_scenario = admin_client.get("/admin", params={"scenario_type": "SUPPORT_INQUIRY"})
    assert _metric(by_scenario.text, "total") == 1
    assert _metric(by_scenario.text, "pending") == 1
    assert 'value="SUPPORT_INQUIRY" selected' in by_scenario.text
    assert _scenario(by_scenario.text, "FOOD_ORDER", "total") == 0

    by_status = admin_client.get("/admin", params={"status": "COMPLETED"})
    assert _metric(by_status.text, "total") == 3
    assert 'value="COMPLETED" selected' in by_status.text
    calling = admin_client.get("/admin", params={"status": "CALLING_TARGET"})
    assert _metric(calling.text, "total") == 1
    assert _metric(calling.text, "pending") == 1

    by_outcome = admin_client.get("/admin", params={"outcome": "UNSUCCESSFUL"})
    assert _metric(by_outcome.text, "total") == 1
    assert ids["appointment"] in by_outcome.text
    assert 'value="UNSUCCESSFUL" selected' in by_outcome.text
    empty = admin_client.get("/admin", params={"scenario_type": "FOOD_ORDER", "outcome": "UNSUCCESSFUL"})
    assert _metric(empty.text, "total") == 0
    assert "No requests match these filters." in empty.text

    json_like = admin_client.get("/admin", headers={"accept": "application/json"})
    assert json_like.headers["content-type"].startswith("text/html")
    _assert_masked(json_like.text)


def test_invalid_filters_match_nothing_and_are_escaped(admin_client: TestClient) -> None:
    _seed_requests()
    assert _login(admin_client, PASSWORD).status_code == 303
    page = admin_client.get("/admin", params={"scenario_type": "<script>alert(1)</script>", "request_id": "nope"})
    assert page.status_code == 200
    assert _metric(page.text, "total") == 0
    assert "Scenario filter is not one of the five scenarios." in page.text
    assert "Request ID must be a UUID." in page.text
    assert "<script>" not in page.text
    assert "&lt;script&gt;" in page.text
    dates = admin_client.get("/admin", params={"from_date": "2026-13-40", "to_date": "2026-01-01"})
    assert "From date must be YYYY-MM-DD." in dates.text
    assert _metric(dates.text, "total") == 0


def test_dashboard_does_not_mutate_rows(admin_client: TestClient) -> None:
    _seed_requests()
    assert _login(admin_client, PASSWORD).status_code == 303
    before = _snapshot()
    assert admin_client.get("/admin").status_code == 200
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = admin_client.request(method, "/admin", follow_redirects=False)
        assert response.status_code == 405
    missing = admin_client.post("/admin/requests/1/complete", follow_redirects=False)
    assert missing.status_code == 404
    assert _snapshot() == before


def test_empty_dashboard_lists_every_scenario(admin_client: TestClient) -> None:
    assert _login(admin_client, PASSWORD).status_code == 303
    page = admin_client.get("/admin")
    assert _metric(page.text, "total") == 0
    assert "No requests match these filters." in page.text
    for scenario in ScenarioType:
        assert _scenario(page.text, scenario.value, "total") == 0


def test_admin_routes_are_omitted_from_openapi(admin_client: TestClient) -> None:
    schema = admin_client.get("/openapi.json")
    assert schema.status_code == 200
    assert "/admin" not in schema.text


def test_health_stays_public(bare_client: TestClient) -> None:
    response = bare_client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def _login(client: TestClient, password: str):
    page = client.get("/admin/login")
    assert page.status_code == 200
    token = _csrf(page.text)
    return client.post(
        "/admin/login",
        data={"password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]*)"', html)
    assert match is not None
    return match.group(1)


def _set_cookies(response) -> list[str]:
    return list(response.headers.get_list("set-cookie"))


def _session_headers(response) -> list[str]:
    return [value for value in _set_cookies(response) if value.lower().startswith("speakease_admin_session=")]


def _cookie_value(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


def _metric(html: str, name: str) -> int:
    match = re.search(rf'data-metric="{name}"[^>]*>.*?<strong>(\d+)</strong>', html, re.S)
    assert match is not None, name
    return int(match.group(1))


def _scenario(html: str, name: str, field: str) -> int:
    match = re.search(rf'<tr data-scenario="{name}"([^>]*)>', html)
    assert match is not None, name
    found = re.search(rf'data-{field}="(\d+)"', match.group(1))
    assert found is not None, field
    return int(found.group(1))


def _block(html: str, request_id: str) -> str:
    match = re.search(rf'<details class="request" data-request-id="{request_id}".*?</details>', html, re.S)
    assert match is not None
    return match.group(0)


def _assert_masked(html: str) -> None:
    for number in RAW_PHONES:
        assert number not in html
    assert mask_phone(CUSTOMER_FOOD) in html
    assert mask_phone(CUSTOMER_SUPPORT) in html
    assert mask_phone(TARGET_FOOD) in html
    assert mask_phone(QUESTION_PHONE) in html
    assert mask_phone(FAILURE_PHONE) in html
    assert mask_phone(FORMATTED_PHONE) in html
    for secret in (PASSWORD, WRONG_PASSWORD, SESSION_SECRET, STORED_HASH, API_TOKEN, CALL_SID, TRANSCRIPT, CALL_TRANSCRIPT):
        assert secret not in html
    assert "test-auth-token" not in html
    assert "sk-ant-test" not in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def _seed_requests() -> dict[str, str]:
    food_target = _target("Fictional Pizza Counter", ScenarioType.FOOD_ORDER, TARGET_FOOD)
    food = _request(
        phone=CUSTOMER_FOOD,
        scenario=ScenarioType.FOOD_ORDER,
        status=RequestStatus.COMPLETED,
        outcome=Outcome.CONFIRMED,
        outcome_details={
            "confirmed_total": "18.50",
            "eta_minutes": 25,
            "transcript": TRANSCRIPT,
            "api_token": API_TOKEN,
        },
        callback=CallbackStatus.SENT,
        created_at=datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc),
        target_id=food_target,
        payload={
            "menu_item_id": "pepperoni",
            "size": "LARGE",
            "quantity": 2,
            "customer_name": "Riley Example",
        },
        calls=[
            _call(
                "CA-in",
                CallType.CUSTOMER_INBOUND,
                "completed",
                15,
                datetime(2026, 3, 1, 15, 0, tzinfo=timezone.utc),
            ),
            _call(
                CALL_SID,
                CallType.TARGET_OUTBOUND,
                "busy",
                20,
                datetime(2026, 3, 1, 15, 2, tzinfo=timezone.utc),
                error_message=f"{CALL_TRANSCRIPT} {ERROR_PHONE}",
            ),
            _call(
                "CA-back",
                CallType.CUSTOMER_CALLBACK,
                "completed",
                7,
                datetime(2026, 3, 1, 15, 4, tzinfo=timezone.utc),
            ),
        ],
    )
    support = _request(
        phone=CUSTOMER_SUPPORT,
        scenario=ScenarioType.SUPPORT_INQUIRY,
        status=RequestStatus.IN_PROGRESS,
        callback=CallbackStatus.PENDING,
        created_at=datetime(2026, 3, 15, 8, 0, tzinfo=timezone.utc),
        payload={
            "customer_name": "Jordan Example",
            "question": f"Where is order {QUESTION_PHONE} today please",
            "reference_id": "AB12",
        },
    )
    incomplete = _request(
        phone=CUSTOMER_INCOMPLETE,
        scenario=None,
        status=RequestStatus.INCOMPLETE,
        callback=CallbackStatus.SKIPPED,
        created_at=datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc),
        failure_reason=f"Desk note <script>alert(1)</script> for {FAILURE_PHONE} and {FORMATTED_PHONE}",
    )
    reservation = _request(
        phone=CUSTOMER_RESERVATION,
        scenario=ScenarioType.RESTAURANT_RESERVATION,
        status=RequestStatus.COMPLETED,
        outcome=Outcome.UNCERTAIN,
        outcome_details={"reason": "The line dropped before a clear yes"},
        callback=CallbackStatus.PENDING,
        created_at=datetime(2026, 3, 31, 23, 30, tzinfo=timezone.utc),
        payload={"guest_name": "Avery Example", "party_size": 2},
    )
    appointment = _request(
        phone=CUSTOMER_APPOINTMENT,
        scenario=ScenarioType.APPOINTMENT_BOOKING,
        status=RequestStatus.COMPLETED,
        outcome=Outcome.UNSUCCESSFUL,
        outcome_details={"reason": "No slot inside the window"},
        callback=CallbackStatus.FAILED,
        created_at=datetime(2026, 4, 2, 9, 0, tzinfo=timezone.utc),
        payload={"patient_name": "Casey Example", "consultation_type": "GENERAL_CHECKUP"},
    )
    availability = _request(
        phone=CUSTOMER_AVAILABILITY,
        scenario=ScenarioType.ITEM_AVAILABILITY,
        status=RequestStatus.CALLING_TARGET,
        callback=CallbackStatus.PENDING,
        created_at=datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc),
        payload={"item_name": "Sparkling water", "quantity": 1},
    )
    return {
        "food": food,
        "support": support,
        "incomplete": incomplete,
        "reservation": reservation,
        "appointment": appointment,
        "availability": availability,
        "newest_first": [appointment, reservation, support, incomplete, food, availability],
    }


def _target(name: str, scenario: ScenarioType, phone: str) -> uuid.UUID:
    with app.state.session_factory() as db:
        row = Target(
            target_name=name,
            target_type=scenario,
            phone_number=phone,
            is_test_target=True,
            is_active=True,
        )
        db.add(row)
        db.commit()
        return row.target_id


def _request(
    *,
    phone: str,
    scenario: ScenarioType | None,
    status: RequestStatus,
    created_at: datetime,
    callback: CallbackStatus,
    outcome: Outcome | None = None,
    outcome_details: dict | None = None,
    target_id: uuid.UUID | None = None,
    payload: dict | None = None,
    failure_reason: str | None = None,
    calls: list[dict] | None = None,
) -> str:
    with app.state.session_factory() as db:
        values: dict[str, object] = {
            "customer_phone": phone,
            "scenario_type": scenario,
            "request_status": status,
            "callback_status": callback,
            "created_at": created_at,
            "completed_at": created_at if status == RequestStatus.COMPLETED else None,
        }
        if outcome is not None:
            values["outcome"] = outcome
        if outcome_details is not None:
            values["outcome_details"] = outcome_details
        if payload is not None:
            values["request_payload"] = payload
        if failure_reason is not None:
            values["failure_reason"] = failure_reason
        if target_id is not None:
            values["target_id"] = target_id
        row = ServiceRequest(**values)
        db.add(row)
        db.flush()
        for call in calls or []:
            db.add(CallTransaction(request_id=row.request_id, **call))
        db.commit()
        return str(row.request_id)


def _call(
    sid: str,
    call_type: CallType,
    status: str,
    duration: int,
    started: datetime,
    error_message: str | None = None,
) -> dict:
    return {
        "twilio_call_sid": sid,
        "call_type": call_type,
        "call_status": status,
        "started_at": started,
        "ended_at": started + timedelta(seconds=duration),
        "duration_seconds": duration,
        "error_message": error_message,
        "created_at": started,
    }


def _snapshot() -> tuple:
    with app.state.session_factory() as db:
        requests = tuple(
            (
                str(row.request_id),
                row.request_status.value,
                None if row.outcome is None else row.outcome.value,
                row.customer_phone,
                row.callback_status.value,
                row.failure_reason,
                row.outcome_details,
                row.request_payload,
            )
            for row in db.scalars(select(ServiceRequest).order_by(ServiceRequest.created_at)).all()
        )
        calls = db.scalar(select(func.count()).select_from(CallTransaction))
        jobs = db.scalar(select(func.count()).select_from(BackgroundJob))
        targets = db.scalar(select(func.count()).select_from(Target))
    return requests, calls, jobs, targets

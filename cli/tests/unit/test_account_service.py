from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

import pytest

from features.account.api.routes import _browser_callback_page
from features.account.service import AccountService, AccountServiceError
from shared.cli.rdst_cli import RdstCLI


CONTEXT = {
    "login_id": "login-1",
    "state": "state-1",
    "auth_url": "https://example.supabase.co/auth/v1",
    "publishable_key": "publishable",
    "callback_url": "https://keyservice.example/account-auth/callback",
    "expires_in": 600,
}


def test_start_login_keeps_pickup_key_in_rdst(monkeypatch):
    service = AccountService()
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_post(path: str, body: dict[str, object]):
        calls.append((path, body))
        return CONTEXT

    monkeypatch.setattr(service, "_post", fake_post)
    monkeypatch.setattr("features.account.service.secrets.token_urlsafe", lambda _: "pickup")

    result = service.start_login("http://127.0.0.1:9000/account-login")

    assert result == {**CONTEXT, "hosted": False}
    assert calls == [
        (
            "/account-auth/start",
            {
                "pickup_key_hash": hashlib.sha256(b"pickup").hexdigest(),
                "return_url": "http://127.0.0.1:9000/account-login",
            },
        )
    ]
    assert service._logins["login-1"]["pickup_key"] == "pickup"
    assert "pickup_key" not in result


def test_keyservice_error_preserves_rate_limit_status(monkeypatch):
    response = MagicMock()
    response.status_code = 429
    response.json.return_value = {
        "code": "rate_limited",
        "detail": "Too many sign-in attempts from this address. Try again later.",
    }
    monkeypatch.setattr(
        "features.account.service.requests.post", lambda *args, **kwargs: response
    )

    with pytest.raises(AccountServiceError) as raised:
        AccountService._post("/account-auth/start", {})

    assert raised.value.status_code == 429
    assert "Too many sign-in attempts" in str(raised.value)


def test_an_unreachable_keyservice_reads_as_a_connection_problem(monkeypatch):
    import requests

    def refuse(*_args, **_kwargs):
        raise requests.ConnectionError(
            "HTTPSConnectionPool(host='keyservice'): Max retries exceeded (Errno 111)")

    monkeypatch.setattr("features.account.service.requests.post", refuse)

    with pytest.raises(AccountServiceError) as raised:
        AccountService._post("/account-auth/start", {})

    assert str(raised.value) == (
        "Couldn't reach Readyset sign-in. Check your connection and try again.")


@pytest.mark.parametrize("enabled", [True, False])
def test_complete_login_parks_then_picks_up_and_saves_session(monkeypatch, enabled):
    monkeypatch.setattr("shared.telemetry.telemetry.is_enabled", lambda: enabled)
    service = AccountService()
    service._logins["login-1"] = {
        **CONTEXT,
        "pickup_key": "pickup",
        "created_at": 0.0,
        "status_state": "running",
        "detail": "Waiting",
    }
    monkeypatch.setattr("features.account.service.time.monotonic", lambda: 1.0)
    calls: list[tuple[str, dict[str, object]]] = []
    saved: list[tuple[dict[str, object], dict[str, object]]] = []

    def fake_post(path: str, body: dict[str, object]):
        calls.append((path, body))
        if path == "/account-auth/complete":
            return {"status": "ready"}
        return {
            "status": "ready",
            "tokens": {"access_token": "access", "refresh_token": "refresh"},
            "account": {"user_id": "user-1", "email": "person@example.com"},
        }

    monkeypatch.setattr(service, "_post", fake_post)
    monkeypatch.setattr(
        "features.account.service.account_session.save_session",
        lambda tokens, account: saved.append((tokens, account)),
    )

    result = service.complete_login(
        "login-1", "state-1", "access", "refresh", 3600
    )

    assert calls == [
        (
            "/account-auth/complete",
            {
                "login_id": "login-1",
                "state": "state-1",
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "analytics_disabled": not enabled,
                # A source checkout is a dev build, so Readyset's own.
                "internal_user": True,
            },
        ),
        (
            "/account-auth/result",
            {"login_id": "login-1", "pickup_key": "pickup"},
        ),
        (
            "/account-auth/ack",
            {"login_id": "login-1", "pickup_key": "pickup"},
        ),
    ]
    assert saved == [
        (
            {"access_token": "access", "refresh_token": "refresh"},
            {"user_id": "user-1", "email": "person@example.com"},
        )
    ]
    assert result == {"state": "success", "detail": "Signed in to Readyset"}


def test_complete_login_rejects_mismatched_state(monkeypatch):
    service = AccountService()
    service._logins["login-1"] = {
        **CONTEXT,
        "pickup_key": "pickup",
        "created_at": 0.0,
        "status_state": "running",
        "detail": "Waiting",
    }
    monkeypatch.setattr("features.account.service.time.monotonic", lambda: 1.0)

    with pytest.raises(AccountServiceError, match="state does not match"):
        service.complete_login("login-1", "wrong", "access", "refresh", 3600)


def test_browser_callback_is_captured_for_the_initiating_login(monkeypatch):
    service = AccountService()
    service._logins["login-1"] = {
        **CONTEXT,
        "pickup_key": "pickup",
        "created_at": 0.0,
        "status_state": "running",
        "detail": "Waiting",
        "browser_callback": {"state": "pending"},
    }
    monkeypatch.setattr("features.account.service.time.monotonic", lambda: 1.0)

    assert service.browser_callback_status("login-1") == {"state": "pending"}

    result = service.record_browser_callback("login-1", code="oauth-code")

    assert result == {
        "state": "ready",
        "code": "oauth-code",
        "error": None,
        "error_description": None,
    }
    assert service.browser_callback_status("login-1") == result


def test_browser_callback_rejects_an_empty_result(monkeypatch):
    service = AccountService()
    service._logins["login-1"] = {
        **CONTEXT,
        "pickup_key": "pickup",
        "created_at": 0.0,
        "status_state": "running",
        "detail": "Waiting",
    }
    monkeypatch.setattr("features.account.service.time.monotonic", lambda: 1.0)

    with pytest.raises(AccountServiceError, match="neither an authorization code"):
        service.record_browser_callback("login-1")


def test_browser_callback_page_is_branded_and_actionable():
    page = _browser_callback_page("signed_in")

    assert "Readyset" in page
    assert "You're signed in" in page
    assert "Return to the app and close this tab" in page
    assert "radial-gradient" in page


def test_browser_callback_page_claims_sign_in_only_once_signed_in():
    in_app = _browser_callback_page("in_app")
    failed = _browser_callback_page("failed", "Link <expired>")

    assert "You're signed in" not in in_app
    assert "Return to RDST to finish signing in" in in_app
    assert "You're signed in" not in failed
    assert "Link &lt;expired&gt;. Return to RDST to try again." in failed


def _pending_login(service: AccountService, monkeypatch) -> None:
    service._logins["login-1"] = {
        **CONTEXT,
        "pickup_key": "pickup",
        "created_at": 0.0,
        "status_state": "running",
        "detail": "Waiting",
        "browser_callback": {"state": "pending"},
    }
    monkeypatch.setattr("features.account.service.time.monotonic", lambda: 1.0)


def test_browser_callback_finishes_sign_in_without_the_app(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)
    service.set_code_verifier("login-1", "state-1", "verifier-1")
    exchanged: list[tuple[str, dict[str, object], dict[str, str]]] = []

    def fake_token(url, *, params, json, headers, timeout):
        exchanged.append((url, {**params, **json}, headers))
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "access_token": "access", "refresh_token": "refresh", "expires_in": 1800}
        return response

    completed: list[tuple[object, ...]] = []

    def fake_complete(*args):
        completed.append(args)
        return {"state": "success", "detail": "Signed in to Readyset"}

    monkeypatch.setattr("features.account.service.requests.post", fake_token)
    monkeypatch.setattr(service, "complete_login", fake_complete)

    # The code stays with RDST, so the app can't race it to a second exchange.
    assert service.record_browser_callback("login-1", code="oauth-code") == {
        "state": "completing"}
    result = service.finish_browser_login("login-1")

    assert exchanged == [(
        "https://example.supabase.co/auth/v1/token",
        {"grant_type": "pkce", "auth_code": "oauth-code", "code_verifier": "verifier-1"},
        {"apikey": "publishable", "Authorization": "Bearer publishable",
         "Accept": "application/json"},
    )]
    assert completed == [("login-1", "state-1", "access", "refresh", 1800)]
    assert result == {"state": "success", "detail": "Signed in to Readyset"}
    assert service.browser_callback_status("login-1") == {"state": "success"}


def test_browser_callback_reports_a_failed_exchange(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)
    service.set_code_verifier("login-1", "state-1", "verifier-1")
    response = MagicMock(status_code=400)
    response.json.return_value = {"error": "invalid_grant"}
    monkeypatch.setattr(
        "features.account.service.requests.post", lambda *args, **kwargs: response)

    service.record_browser_callback("login-1", code="used-code")
    result = service.finish_browser_login("login-1")

    assert result["state"] == "failed"
    assert "expired or was already used" in result["detail"]
    assert service.browser_callback_status("login-1")["state"] == "failed"


def test_browser_callback_without_a_verifier_is_left_to_the_app(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)

    service.record_browser_callback("login-1", code="oauth-code")

    assert service.finish_browser_login("login-1") is None
    assert service.browser_callback_status("login-1")["code"] == "oauth-code"


def test_code_verifier_needs_the_sign_in_state(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)

    with pytest.raises(AccountServiceError, match="state does not match"):
        service.set_code_verifier("login-1", "wrong", "verifier-1")


def test_account_status_prints_only_the_identity(monkeypatch):
    calls: list[bool] = []

    def fake_status(include_quota: bool = True):
        calls.append(include_quota)
        return {
            "signed_in": True,
            "email": "person@example.com",
            "model": "z-ai/glm-5.3-flash",
            "quota": {
                "remaining_microusd": 250_000,
                "limit_microusd": 250_000,
            },
        }

    monkeypatch.setattr(
        "features.account.service.account_service.status", fake_status
    )

    result = RdstCLI(client=MagicMock()).account("status")

    assert calls == [False]
    assert result.ok is True
    assert result.message == "Signed in as person@example.com."


def test_hosted_start_sends_the_server_address_instead_of_a_return_url(monkeypatch):
    service = AccountService()
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_post(path: str, body: dict[str, object]):
        calls.append((path, body))
        return CONTEXT

    monkeypatch.setattr(service, "_post", fake_post)
    monkeypatch.setattr("features.account.service.secrets.token_urlsafe", lambda _: "pickup")

    result = service.start_login("https://rdst.homelab.lan/account-login", hosted=True)

    assert result["hosted"] is True
    assert calls == [("/account-auth/start", {
        "pickup_key_hash": hashlib.sha256(b"pickup").hexdigest(),
        "hosted": True,
        "client_url": "https://rdst.homelab.lan/account-login",
    })]


def _hosted_keyservice(service: AccountService, monkeypatch, *, code="allowed-code"):
    """Keyservice that parks an allowed code once, then the session after /complete."""
    seen: list[str] = []
    state = {"completed": False, "code": code}

    def fake_post(path: str, body: dict[str, object]):
        seen.append(path)
        if path == "/account-auth/result":
            if state["completed"]:
                return {"status": "ready", "tokens": {"access_token": "a"},
                        "account": {"user_id": "u", "email": "e@example.com"}}
            if state["code"]:
                parked, state["code"] = state["code"], ""
                return {"status": "code", "code": parked}
            return {"status": "pending"}
        if path == "/account-auth/complete":
            state["completed"] = True
            return {"status": "ready"}
        return {"status": "acknowledged"}

    def fake_token(url, *, params, json, headers, timeout):
        assert json == {"auth_code": "allowed-code", "code_verifier": "verifier-1"}
        response = MagicMock(status_code=200)
        response.json.return_value = {"access_token": "access", "refresh_token": "refresh"}
        return response

    monkeypatch.setattr(service, "_post", fake_post)
    monkeypatch.setattr("features.account.service.requests.post", fake_token)
    monkeypatch.setattr("features.account.service.account_session.save_session",
                        lambda tokens, account: None)
    monkeypatch.setattr("features.account.service.time.sleep", lambda _: None)
    return seen


def test_a_parked_hosted_code_is_finished_here_with_the_verifier(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)
    service._logins["login-1"]["hosted"] = True
    service.set_code_verifier("login-1", "state-1", "verifier-1")
    seen = _hosted_keyservice(service, monkeypatch)

    result = service.login_status("login-1")

    assert result == {"state": "success", "detail": "Signed in to Readyset"}
    assert "/account-auth/complete" in seen and seen[-1] == "/account-auth/ack"
    assert service.browser_callback_status("login-1") == {"state": "success"}


def test_a_parked_code_without_a_verifier_fails_instead_of_hanging(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)
    _hosted_keyservice(service, monkeypatch)

    result = service.login_status("login-1")

    assert result["state"] == "failed"


def test_watching_a_hosted_login_signs_in_with_nobody_polling(monkeypatch):
    import threading

    service = AccountService()
    _pending_login(service, monkeypatch)
    service._logins["login-1"]["hosted"] = True
    service.set_code_verifier("login-1", "state-1", "verifier-1")
    _hosted_keyservice(service, monkeypatch)
    done = threading.Event()

    service.watch_hosted_login("login-1", on_success=done.set)

    assert done.wait(5)
    assert service.login_status("login-1")["state"] == "success"


def test_only_hosted_logins_are_watched(monkeypatch):
    service = AccountService()
    _pending_login(service, monkeypatch)
    started: list[object] = []
    monkeypatch.setattr("features.account.service.threading.Thread",
                        lambda **kw: started.append(kw) or MagicMock())

    service.watch_hosted_login("login-1")

    assert started == []

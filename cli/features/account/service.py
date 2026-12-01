"""Keyservice-brokered Readyset account sign-in and quota status."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from typing import Any, Callable

import requests

from shared import account_session
from shared.keyservice import keyservice_url
from shared.llm_manager.key_resolution import HOSTED_MODEL

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15
LOGIN_TTL_SECONDS = 600
HOSTED_POLL_SECONDS = 2.0


class AccountServiceError(RuntimeError):
    """Readyset account sign-in could not be completed."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AccountService:
    def __init__(self) -> None:
        self._logins: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._completed_event = threading.Event()

    @staticmethod
    def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = requests.post(
                keyservice_url(path),
                json=body,
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            logger.debug("Readyset sign-in request failed", exc_info=True)
            raise AccountServiceError(
                "Couldn't reach Readyset sign-in. Check your connection and try again."
            ) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise AccountServiceError("Readyset sign-in returned invalid JSON") from exc
        if response.status_code != 200:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise AccountServiceError(
                str(detail or f"Sign-in returned HTTP {response.status_code}"),
                status_code=response.status_code,
            )
        if not isinstance(payload, dict):
            raise AccountServiceError("Readyset sign-in returned an invalid response")
        return payload

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [
            login_id
            for login_id, login in self._logins.items()
            if now - float(login["created_at"]) > LOGIN_TTL_SECONDS
        ]
        for login_id in stale:
            self._logins.pop(login_id, None)

    def start_login(self, return_url: str, hosted: bool = False) -> dict[str, Any]:
        """Start a Keyservice sign-in that returns the browser to ``return_url``.

        ``hosted`` is for a server opened at a hostname: the browser finishes on
        Keyservice's pages instead, and this process collects the result itself.
        """
        pickup_key = secrets.token_urlsafe(32)
        body: dict[str, Any] = {
            "pickup_key_hash": hashlib.sha256(pickup_key.encode("ascii")).hexdigest(),
        }
        if hosted:
            body.update(hosted=True, client_url=return_url)
        else:
            body["return_url"] = return_url
        result = self._post("/account-auth/start", body)
        public = {
            "login_id": str(result.get("login_id") or ""),
            "state": str(result.get("state") or ""),
            "auth_url": str(result.get("auth_url") or ""),
            "publishable_key": str(result.get("publishable_key") or ""),
            "callback_url": str(result.get("callback_url") or ""),
            "expires_in": int(result.get("expires_in") or LOGIN_TTL_SECONDS),
            "hosted": hosted,
        }
        if not all(public[key] for key in (
            "login_id", "state", "auth_url", "publishable_key", "callback_url"
        )):
            raise AccountServiceError("Readyset sign-in returned incomplete OAuth context")
        with self._lock:
            self._prune()
            self._logins[public["login_id"]] = {
                **public,
                "pickup_key": pickup_key,
                "created_at": time.monotonic(),
                "status_state": "running",
                "detail": "Waiting for browser sign-in",
                "browser_callback": {"state": "pending"},
            }
        return public

    def login_context(self, login_id: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            return {
                key: login[key]
                for key in (
                    "login_id", "state", "auth_url", "publishable_key",
                    "callback_url", "expires_in", "hosted"
                )
            }

    def record_browser_callback(
        self,
        login_id: str,
        *,
        code: str = "",
        error: str = "",
        error_description: str = "",
    ) -> dict[str, Any]:
        """Capture a browser OAuth result for the initiating desktop process."""
        if not code and not error:
            raise AccountServiceError(
                "Readyset sign-in returned neither an authorization code nor an error"
            )
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            if code and login.get("code_verifier"):
                # RDST finishes this sign-in itself; the code stays here, out of the app's reach.
                login["code"] = code
                callback: dict[str, Any] = {"state": "completing"}
            else:
                callback = {
                    "state": "ready" if code else "failed",
                    "code": code or None,
                    "error": error or None,
                    "error_description": error_description or None,
                }
            login["browser_callback"] = callback
            return dict(callback)

    def set_code_verifier(self, login_id: str, state: str, code_verifier: str) -> None:
        """Keep the PKCE verifier so the browser callback can finish sign-in without the app."""
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            if not hmac.compare_digest(str(login["state"]), state):
                raise AccountServiceError("Readyset sign-in state does not match")
            login["code_verifier"] = code_verifier

    def _exchange_code(self, login: dict[str, Any], code: str) -> dict[str, Any]:
        key = str(login["publishable_key"])
        try:
            response = requests.post(
                f"{str(login['auth_url']).rstrip('/')}/token",
                params={"grant_type": "pkce"},
                json={"auth_code": code, "code_verifier": login["code_verifier"]},
                headers={"apikey": key, "Authorization": f"Bearer {key}",
                         "Accept": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise AccountServiceError(
                "Couldn't reach Readyset sign-in. Check your connection and try again."
            ) from exc
        try:
            session = response.json()
        except ValueError:
            session = None
        if (response.status_code != 200 or not isinstance(session, dict)
                or not session.get("access_token") or not session.get("refresh_token")):
            raise AccountServiceError(
                "This sign-in link has expired or was already used. Send a new link from RDST."
            )
        return session

    def finish_browser_login(self, login_id: str) -> dict[str, str] | None:
        """Finish a sign-in whose browser callback arrived, or None when the app finishes it.

        Exchanges the authorization code with the stored verifier and saves the session, so
        the sign-in completes whatever state the app is in.
        """
        with self._lock:
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            code = login.pop("code", None)
            if not code:
                return None
            login_state = str(login["state"])
        try:
            session = self._exchange_code(login, code)
            result = self.complete_login(
                login_id, login_state, str(session["access_token"]),
                str(session["refresh_token"]), int(session.get("expires_in") or 3600),
            )
            for delay in (0.5, 1.0, 2.0, 4.0):
                if result["state"] != "running":
                    break
                time.sleep(delay)
                result = self.login_status(login_id)
        except KeyError:
            result = {"state": "failed", "detail": "This sign-in expired. Start again."}
        except AccountServiceError as exc:
            result = {"state": "failed", "detail": str(exc)}
        if result["state"] == "running":
            result = {"state": "failed", "detail": "Readyset sign-in didn't finish. Try again."}
        with self._lock:
            login["browser_callback"] = (
                {"state": "success"} if result["state"] == "success" else
                {"state": "failed", "error": result["detail"]})
        return {"state": result["state"], "detail": result["detail"]}

    def browser_callback_status(self, login_id: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            return dict(login.get("browser_callback") or {"state": "pending"})

    def complete_login(
        self,
        login_id: str,
        state: str,
        access_token: str,
        refresh_token: str,
        expires_in: int,
    ) -> dict[str, str]:
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            if not hmac.compare_digest(str(login["state"]), state):
                raise AccountServiceError("Readyset sign-in state does not match")
        try:
            from shared.telemetry import telemetry

            analytics_disabled = not telemetry.is_enabled()
        except Exception:
            analytics_disabled = True
        body: dict[str, Any] = {
            "login_id": login_id,
            "state": state,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": expires_in,
            "analytics_disabled": analytics_disabled,
        }
        try:
            from shared import product_telemetry

            # The account's own address isn't known here yet; the Key Service checks it.
            body["internal_user"] = product_telemetry.internal_user("")
        except Exception:
            pass
        self._post("/account-auth/complete", body)
        return self.login_status(login_id)

    def login_status(self, login_id: str) -> dict[str, Any]:
        result = self._collect_result(login_id)
        if result.pop("finish", False):
            # A hosted sign-in was allowed: finish it here with this process's verifier.
            return self.finish_browser_login(login_id) or result
        return result

    def watch_hosted_login(
        self, login_id: str, on_success: Callable[[], None] | None = None
    ) -> None:
        """Collect a hosted sign-in in the background, whatever the browser does meanwhile.

        The person approves on Keyservice's page, often from the tab that left RDST, so
        nothing on this server is guaranteed to ask for the result.
        """
        with self._lock:
            login = self._logins.get(login_id)
            if login is None or not login.get("hosted") or login.get("watching"):
                return
            login["watching"] = True
            deadline = float(login["created_at"]) + LOGIN_TTL_SECONDS

        def watch() -> None:
            while time.monotonic() < deadline:
                try:
                    result = self.login_status(login_id)
                except KeyError:
                    return
                if result["state"] != "running":
                    if result["state"] == "success" and on_success is not None:
                        on_success()
                    return
                time.sleep(HOSTED_POLL_SECONDS)

        threading.Thread(target=watch, name=f"account-login-{login_id[:8]}",
                         daemon=True).start()

    def _collect_result(self, login_id: str) -> dict[str, Any]:
        # Serialize result pickup so the browser callback and CLI poller cannot
        # race to consume the same one-time Keyservice response.
        with self._lock:
            self._prune()
            login = self._logins.get(login_id)
            if login is None:
                raise KeyError(login_id)
            if login["status_state"] != "running":
                return {
                    "state": login["status_state"],
                    "detail": login["detail"],
                }
            try:
                result = self._post(
                    "/account-auth/result",
                    {"login_id": login_id, "pickup_key": login["pickup_key"]},
                )
            except AccountServiceError as exc:
                # Result pickup is deliberately replayable until acknowledged.
                # A transport or Keyservice failure must not turn a recoverable
                # login into a permanent local failure.
                return {"state": "running", "detail": str(exc)}
            else:
                broker_status = str(result.get("status") or "")
                if broker_status == "pending":
                    return {
                        "state": "running",
                        "detail": "Waiting for browser sign-in",
                    }
                if broker_status == "ready":
                    try:
                        account_session.save_session(
                            result.get("tokens") or {}, result.get("account") or {}
                        )
                    except account_session.AccountSessionError as exc:
                        return {"state": "running", "detail": str(exc)}
                    else:
                        try:
                            self._post(
                                "/account-auth/ack",
                                {"login_id": login_id, "pickup_key": login["pickup_key"]},
                            )
                        except AccountServiceError:
                            # Local storage already succeeded. The parked copy
                            # expires shortly and remains protected by the
                            # high-entropy pickup key in the meantime.
                            pass
                        state, detail = "success", "Signed in to Readyset"
                        self._completed_event.set()
                elif broker_status == "code" and result.get("code"):
                    if not login.get("code_verifier"):
                        state, detail = "failed", "This sign-in can't finish here. Start again."
                    else:
                        login["code"] = str(result["code"])
                        return {"state": "running", "detail": "Finishing sign-in",
                                "finish": True}
                elif broker_status == "expired":
                    state, detail = "failed", "This sign-in expired. Start again."
                else:
                    state = "failed"
                    detail = str(result.get("detail") or "Readyset sign-in failed")
            login.update(status_state=state, detail=detail)
            return {"state": state, "detail": detail}

    def prepare_browser_login(self) -> None:
        self._completed_event.clear()

    def wait_for_browser_login(self, timeout: float) -> bool:
        return self._completed_event.wait(timeout)

    def status(self, include_quota: bool = True) -> dict[str, Any]:
        try:
            token = account_session.access_token()
        except account_session.AccountSessionError as exc:
            return {"signed_in": False, "detail": str(exc)}
        if not token:
            return {"signed_in": False, "detail": "Not signed in to Readyset"}
        metadata = account_session.account_metadata()
        if not metadata.get("analytics_account_id"):
            try:
                identity_response = requests.get(
                    keyservice_url("/account-auth/user"),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                if identity_response.status_code == 200:
                    identity = identity_response.json()
                    if isinstance(identity, dict):
                        account_session.save_account_metadata(identity)
                        metadata = account_session.account_metadata()
            except Exception:
                pass
        result: dict[str, Any] = {
            "signed_in": True,
            "user_id": metadata.get("user_id"),
            "email": metadata.get("email"),
            "analytics_account_id": metadata.get("analytics_account_id"),
        }
        if not include_quota:
            return result
        result["model"] = HOSTED_MODEL
        try:
            response = requests.get(
                keyservice_url("/v1/inference/status"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 401:
                token = account_session.access_token(force_refresh=True)
                if token:
                    response = requests.get(
                        keyservice_url("/v1/inference/status"),
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/json",
                        },
                        timeout=REQUEST_TIMEOUT_SECONDS,
                    )
            if response.status_code == 200:
                payload = response.json()
                result["quota"] = payload.get("quota")
                result["model"] = payload.get("model") or result["model"]
            else:
                result["detail"] = "Could not load hosted inference quota"
        except (requests.RequestException, ValueError, account_session.AccountSessionError):
            result["detail"] = "Could not load hosted inference quota"
        return result

    def logout(self) -> None:
        account_session.clear_session()


account_service = AccountService()

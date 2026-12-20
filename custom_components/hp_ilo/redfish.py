"""Minimal iLO Redfish client that keeps one login session.

iLO writes every login and logout to its event log. RIBCL (python-hpilo) logs
in for every request, so polling it fills the log within hours. A Redfish
session is logged once and then reused until iLO rejects it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

SERVICE_ROOT = "/redfish/v1/"
SESSIONS = "/redfish/v1/SessionService/Sessions/"


class IloRedfishError(Exception):
    """A Redfish request failed. `status` is the HTTP status, if there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class IloRedfishAuthError(IloRedfishError):
    """iLO rejected the credentials."""


class IloRedfishConnectionError(IloRedfishError):
    """iLO could not be reached."""


async def async_redfish_available(
    session: aiohttp.ClientSession, host: str, port: int, timeout: float
) -> bool:
    """Return True if the iLO offers a Redfish session service.

    The service root needs no login, so this check adds nothing to the event
    log. iLO 3 and iLO 4 before firmware 2.00 have no Redfish (an HTTP 4xx).
    """
    try:
        url = URL.build(scheme="https", host=host, port=port, path=SERVICE_ROOT)
    except ValueError as err:
        raise IloRedfishConnectionError(f"Invalid host {host!r}: {err}") from err
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            if 400 <= resp.status < 500:
                return False
            if resp.status >= 500:
                raise IloRedfishError(
                    f"GET {SERVICE_ROOT}: HTTP {resp.status}", resp.status
                )
            try:
                root = await resp.json(content_type=None)
            except ValueError:
                return False
    except (aiohttp.ClientError, TimeoutError) as err:
        raise IloRedfishConnectionError(f"Cannot reach {host}: {err}") from err
    return isinstance(root, dict) and "SessionService" in root


class IloRedfishClient:
    """Redfish client for one iLO, reusing a single session token."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        username: str,
        password: str,
        timeout: float,
    ) -> None:
        self._session = session
        self._base = URL.build(scheme="https", host=host, port=port)
        self._username = username
        self._password = password
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._token: str | None = None
        self._session_path: str | None = None
        self._login_lock = asyncio.Lock()
        self._closed = False
        self.logins = 0

    async def _async_send(
        self, method: str, path: str, body: Any = None, token: str | None = None
    ) -> tuple[int, Any, Any]:
        """Send one request; return (status, headers, decoded JSON or None)."""
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["X-Auth-Token"] = token
        try:
            async with self._session.request(
                method,
                self._base.join(URL(path)),
                json=body,
                headers=headers,
                timeout=self._timeout,
            ) as resp:
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    data = None
                return resp.status, resp.headers, data
        except (aiohttp.ClientError, TimeoutError) as err:
            raise IloRedfishConnectionError(f"{method} {path}: {err}") from err

    async def _async_login(self, stale_token: str | None) -> None:
        """Create a session, unless another caller already replaced stale_token."""
        async with self._login_lock:
            if self._closed:
                raise IloRedfishError("The client was logged out")
            if self._token is not None and self._token != stale_token:
                return
            self._token = None
            status, headers, _ = await self._async_send(
                "POST",
                SESSIONS,
                {"UserName": self._username, "Password": self._password},
            )
            if status in (401, 403):
                raise IloRedfishAuthError("iLO rejected the credentials", status)
            if status >= 400:
                raise IloRedfishError(f"Login failed: HTTP {status}", status)
            token = headers.get("X-Auth-Token")
            if not token:
                raise IloRedfishError("Login returned no session token")
            # iLO returns the session URL as an absolute URL; keep only the path.
            location = headers.get("Location")
            self._session_path = URL(location).path if location else None
            self._token = token
            self.logins += 1
            _LOGGER.debug("Created iLO Redfish session (login %d)", self.logins)

    async def _async_request(self, method: str, path: str, body: Any = None) -> Any:
        if self._token is None:
            await self._async_login(None)
        token = self._token
        status, _, data = await self._async_send(method, path, body, token)
        if status == 401:
            _LOGGER.debug("iLO rejected the session token, logging in again")
            await self._async_login(token)
            status, _, data = await self._async_send(method, path, body, self._token)
        if status >= 400:
            raise IloRedfishError(f"{method} {path}: HTTP {status}", status)
        return data

    async def async_get(self, path: str) -> dict[str, Any]:
        """GET a resource."""
        data = await self._async_request("GET", path)
        if not isinstance(data, dict):
            raise IloRedfishError(f"GET {path}: response is not a JSON object")
        return data

    async def async_get_members(self, path: str) -> list[dict[str, Any]]:
        """GET all members of a collection.

        Asks for an expanded collection first: iLO 4 returns the members as
        "Items", iLO 5 as expanded "Members". Otherwise fetches each member.
        """
        collection = await self.async_get(f"{path}?$expand=.")
        if isinstance(collection.get("Items"), list):
            return collection["Items"]
        members = collection.get("Members") or []
        if all(isinstance(m, dict) and ("Id" in m or "Name" in m) for m in members):
            return members
        return [
            await self.async_get(m["@odata.id"])
            for m in members
            if isinstance(m, dict) and "@odata.id" in m
        ]

    async def async_post(self, path: str, body: dict[str, Any]) -> None:
        """POST an action."""
        await self._async_request("POST", path, body)

    async def async_logout(self) -> None:
        """Delete the session (best effort). The client cannot log in again."""
        async with self._login_lock:
            self._closed = True
            token, path = self._token, self._session_path
            self._token = None
            self._session_path = None
        if token is None or path is None:
            return
        try:
            await self._async_send("DELETE", path, token=token)
        except IloRedfishError as err:
            _LOGGER.debug("Could not delete the iLO session: %s", err)

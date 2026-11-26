"""Password hashing, login check and CSRF protection."""

from __future__ import annotations

import hmac
import secrets
import sqlite3
from collections.abc import MutableMapping
from typing import Annotated, Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request
from starlette.datastructures import FormData

from ..db import kv_get, kv_set
from ..i18n import t
from ..settings import Settings

PASSWORD_KEY = "auth_password_hash"
MIN_PASSWORD_LENGTH = 8
CSRF_HEADER = "X-CSRF"

_hasher = PasswordHasher()


def hash_password(p: str) -> str:
    return _hasher.hash(p)


def verify_password(hash: str, p: str) -> bool:
    try:
        return _hasher.verify(hash, p)
    except (VerificationError, InvalidHashError):
        return False


def store_password(conn: sqlite3.Connection, p: str) -> None:
    kv_set(conn, PASSWORD_KEY, hash_password(p))


def password_is_set(conn: sqlite3.Connection, settings: Settings) -> bool:
    return settings.has("auth_password") or kv_get(conn, PASSWORD_KEY) is not None


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def check_login(conn: sqlite3.Connection, settings: Settings, user: str, password: str) -> bool:
    user_ok = _same(user, str(settings.get("auth_username") or ""))
    if settings.has("auth_password"):
        password_ok = _same(password, str(settings.get("auth_password")))
    else:
        stored = kv_get(conn, PASSWORD_KEY)
        password_ok = stored is not None and verify_password(stored, password)
    return user_ok and password_ok


def csrf_token(session: MutableMapping[str, Any]) -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(16)
    return session["csrf"]


def _check_csrf(request: Request, sent: object) -> None:
    expected = request.session.get("csrf")
    if not isinstance(sent, str) or not expected or not _same(sent, expected):
        raise HTTPException(status_code=400, detail=t("error.csrf"))


async def csrf_form(request: Request) -> FormData:
    """Dependency for every POST form: returns the form once its CSRF token matched."""
    form = await request.form()
    _check_csrf(request, form.get("csrf"))
    return form


def csrf_header(request: Request) -> None:
    """Dependency for htmx GETs with side effects: token sent in the X-CSRF header."""
    _check_csrf(request, request.headers.get(CSRF_HEADER))


CsrfForm = Annotated[FormData, Depends(csrf_form)]

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.auth import (
    Actor,
    AuthInvalidCredentialsError,
    AuthSetupAlreadyCompletedError,
    AuthValidationError,
    authenticate_user,
    change_user_password,
    clear_session_cookie,
    create_session,
    extract_client_ip,
    get_auth_user,
    get_current_actor,
    resolve_session_actor,
    revoke_session_by_raw_token,
    set_session_cookie,
    setup_initial_user,
    verify_same_origin,
)
from app.config import settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SetupRequest(BaseModel):
    username: str
    password: str
    confirm_password: str | None = None
    setup_token: str | None = None


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str | None = None


@router.get("/status")
async def auth_status(request: Request, response: Response) -> dict[str, Any]:
    """Return current authentication state and whether first-run setup is needed."""
    pool = request.app.state.db.require_pool()
    user = await get_auth_user(pool)
    if user is None:
        return {
            "authenticated": False,
            "needs_setup": True,
            "username": None,
            "setup_token_required": bool((settings.oss_setup_token or "").strip()),
        }

    actor = await resolve_session_actor(request, response)
    if actor is None:
        return {
            "authenticated": False,
            "needs_setup": False,
            "username": None,
        }

    return {
        "authenticated": True,
        "needs_setup": False,
        "username": actor.subject,
    }


@router.post("/setup")
async def auth_setup(
    body: SetupRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Create the single account after first deployment and sign in immediately."""
    verify_same_origin(request)

    if not settings.oss_allow_web_setup:
        raise HTTPException(
            status_code=403,
            detail="Веб-настройка отключена. Создайте учётную запись через CLI (python -m app.auth_cli set-user).",
        )

    limiter = request.app.state.login_rate_limiter
    client_ip = extract_client_ip(request)
    retry_after = limiter.check(client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много неудачных попыток. Повторите через {retry_after} с.",
            headers={"Retry-After": str(retry_after)},
        )

    expected_token = (settings.oss_setup_token or "").strip()
    if expected_token:
        provided_token = (request.headers.get("X-Setup-Token") or body.setup_token or "").strip()
        if not provided_token or not hmac.compare_digest(
            provided_token.encode("utf-8"), expected_token.encode("utf-8")
        ):
            limiter.record_failure(client_ip)
            raise HTTPException(
                status_code=403,
                detail="Требуется корректный bootstrap-токен первичной настройки.",
            )

    if body.confirm_password is not None and body.password != body.confirm_password:
        raise HTTPException(status_code=400, detail="Пароль и подтверждение пароля не совпадают.")

    pool = request.app.state.db.require_pool()
    try:
        user = await setup_initial_user(pool, username=body.username, password=body.password)
    except AuthValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AuthSetupAlreadyCompletedError as exc:
        limiter.record_failure(client_ip)
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    limiter.reset(client_ip)

    raw_token, _ = await create_session(
        pool,
        int(user["id"]),
        ip_address=extract_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    set_session_cookie(response, request, raw_token)
    return {
        "authenticated": True,
        "needs_setup": False,
        "username": user["username"],
    }


@router.post("/login")
async def auth_login(
    body: LoginRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Authenticate with the single username/password and issue an HttpOnly session cookie."""
    verify_same_origin(request)
    limiter = request.app.state.login_rate_limiter
    client_ip = extract_client_ip(request)
    retry_after = limiter.check(client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много неудачных попыток входа. Повторите через {retry_after} с.",
            headers={"Retry-After": str(retry_after)},
        )

    pool = request.app.state.db.require_pool()
    user_record = await get_auth_user(pool)
    if user_record is None:
        raise HTTPException(
            status_code=409,
            detail="Учётная запись ещё не создана. Выполните первичную настройку.",
        )

    try:
        user = await authenticate_user(pool, username=body.username, password=body.password)
    except AuthInvalidCredentialsError as exc:
        limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    limiter.reset(client_ip)
    raw_token, _ = await create_session(
        pool,
        int(user["id"]),
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent"),
    )
    set_session_cookie(response, request, raw_token)
    return {
        "authenticated": True,
        "needs_setup": False,
        "username": user["username"],
    }


@router.post("/logout")
async def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    """Revoke the current session and clear the session cookie."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()
    raw_token = request.cookies.get(settings.oss_session_cookie_name)
    await revoke_session_by_raw_token(pool, raw_token)
    clear_session_cookie(response, request)
    return {"authenticated": False}


@router.post("/change-password")
async def auth_change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Change the single user's password, revoke other sessions, and rotate the current session."""
    verify_same_origin(request)
    pw_limiter = getattr(
        request.app.state,
        "password_change_rate_limiter",
        request.app.state.login_rate_limiter,
    )
    client_ip = extract_client_ip(request)
    retry_after = pw_limiter.check(client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много неудачных попыток смены пароля. Повторите через {retry_after} с.",
            headers={"Retry-After": str(retry_after)},
        )

    if body.confirm_password is not None and body.new_password != body.confirm_password:
        raise HTTPException(status_code=400, detail="Новый пароль и подтверждение не совпадают.")

    pool = request.app.state.db.require_pool()
    try:
        username, raw_token, _ = await change_user_password(
            pool,
            current_password=body.current_password,
            new_password=body.new_password,
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent"),
        )
    except AuthInvalidCredentialsError as exc:
        pw_limiter.record_failure(client_ip)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AuthValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    pw_limiter.reset(client_ip)
    set_session_cookie(response, request, raw_token)
    return {"status": "ok", "username": username}

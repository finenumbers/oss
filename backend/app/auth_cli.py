from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from datetime import datetime, timezone

from app.auth import (
    AuthValidationError,
    get_auth_user,
    revoke_all_sessions,
    upsert_single_user,
)
from app.config import settings
from app.db import Database


def _prompt_username(default_username: str | None = None) -> str:
    default = default_username or "admin"
    entered = input(f"Логин [{default}]: ").strip()
    return entered or default


def _prompt_password() -> str:
    pw1 = getpass.getpass("Пароль (мин. 8 символов): ")
    pw2 = getpass.getpass("Повторите пароль: ")
    if pw1 != pw2:
        raise AuthValidationError("Пароль и подтверждение не совпадают.")
    return pw1


async def _cmd_set_user(args: argparse.Namespace) -> int:
    db = Database(settings.database_url)
    await db.connect()
    try:
        pool = db.require_pool()
        existing = await get_auth_user(pool)

        username = args.username
        if not username:
            username = _prompt_username(existing["username"] if existing else "admin")

        if args.password_stdin:
            password = sys.stdin.read().rstrip("\r\n")
        elif args.password is not None:
            password = args.password
        else:
            password = _prompt_password()

        user, created = await upsert_single_user(pool, username=username, password=password)
        verb = "создана" if created else "обновлена"
        print(
            f"Учётная запись '{user['username']}' {verb}. "
            "Все предыдущие активные сессии отозваны."
        )
        return 0
    except AuthValidationError as exc:
        print(f"Ошибка валидации: {exc}", file=sys.stderr)
        return 2
    finally:
        await db.close()


async def _cmd_status() -> int:
    db = Database(settings.database_url)
    await db.connect()
    try:
        pool = db.require_pool()
        user = await get_auth_user(pool)
        if user is None:
            print("Статус авторизации: учётная запись ещё не создана (ожидается первичная настройка).")
            return 0
        now = datetime.now(timezone.utc)
        async with pool.acquire() as conn:
            active_sessions = await conn.fetchval(
                "SELECT COUNT(*) FROM core.auth_sessions WHERE expires_at > $1",
                now,
            )
        print(f"Логин: {user['username']}")
        print(f"Обновлён: {user['updated_at'].isoformat()}")
        print(f"Активных сессий: {int(active_sessions or 0)}")
        return 0
    finally:
        await db.close()


async def _cmd_revoke_sessions() -> int:
    db = Database(settings.database_url)
    await db.connect()
    try:
        count = await revoke_all_sessions(db.require_pool())
        print(f"Отозвано активных сессий: {count}")
        return 0
    finally:
        await db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.auth_cli",
        description="Управление единой учётной записью Finenumbers OSS Platform",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_set = sub.add_parser(
        "set-user",
        help="Создать учётную запись после деплоя или сменить логин/пароль существующей",
    )
    p_set.add_argument("--username", help="Логин пользователя (если не указан — будет запрошен)")
    pw_group = p_set.add_mutually_exclusive_group()
    pw_group.add_argument("--password", help="Пароль (лучше использовать интерактивный ввод или --password-stdin)")
    pw_group.add_argument("--password-stdin", action="store_true", help="Прочитать пароль из stdin")

    sub.add_parser("status", help="Показать статус учётной записи и число активных сессий")
    sub.add_parser("revoke-sessions", help="Принудительно завершить все активные веб-сессии")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "set-user":
        return asyncio.run(_cmd_set_user(args))
    if args.command == "status":
        return asyncio.run(_cmd_status())
    if args.command == "revoke-sessions":
        return asyncio.run(_cmd_revoke_sessions())
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

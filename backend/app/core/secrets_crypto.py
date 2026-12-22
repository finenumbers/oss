from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from functools import lru_cache

import asyncpg
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

logger = logging.getLogger("oss.secrets_crypto")

SECRET_ENC_PREFIX = "enc:v1:"


class SecretEncryptionConfigError(RuntimeError):
    """Raised when OSS_SETTINGS_ENCRYPTION_KEY is malformed."""


class SecretDecryptionError(RuntimeError):
    """Raised when an encrypted secret in DB cannot be decrypted."""


def generate_encryption_key() -> str:
    """Generate a new URL-safe base64 Fernet symmetric key (32 bytes)."""
    return Fernet.generate_key().decode("ascii")


def is_encryption_enabled() -> bool:
    return bool((settings.oss_settings_encryption_key or "").strip())


def is_encrypted_value(value: str) -> bool:
    return value.startswith(SECRET_ENC_PREFIX)


@lru_cache(maxsize=8)
def _build_fernet(raw_key: str) -> Fernet:
    try:
        return Fernet(raw_key.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise SecretEncryptionConfigError(
            "Некорректный формат OSS_SETTINGS_ENCRYPTION_KEY. "
            "Сгенерируйте ключ командой: python -m app.core.secrets_crypto generate-key"
        ) from exc


def _require_fernet() -> Fernet:
    raw_key = (settings.oss_settings_encryption_key or "").strip()
    if not raw_key:
        raise SecretDecryptionError(
            "Обнаружен зашифрованный секрет (enc:v1:...) в БД, но OSS_SETTINGS_ENCRYPTION_KEY не задан."
        )
    return _build_fernet(raw_key)


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret value using enc:v1:... when OSS_SETTINGS_ENCRYPTION_KEY is configured.

    Always encrypts plaintext (even if the user's literal password starts with `enc:v1:`) so
    there is no prefix collision on round-trip decryption. When OSS_SETTINGS_ENCRYPTION_KEY is
    unset (opt-in plaintext mode), returns plaintext unchanged.
    """
    if not plaintext:
        return ""
    if not is_encryption_enabled():
        return plaintext
    token = _require_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{SECRET_ENC_PREFIX}{token}"


def decrypt_secret(stored_value: str) -> str:
    """Decrypt enc:v1:... values while transparently reading legacy plaintext rows."""
    if not stored_value:
        return ""
    if not is_encrypted_value(stored_value):
        return stored_value
    token = stored_value[len(SECRET_ENC_PREFIX) :]
    try:
        return _require_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretDecryptionError(
            "Не удалось расшифровать секрет из БД — проверьте соответствие OSS_SETTINGS_ENCRYPTION_KEY."
        ) from exc


async def migrate_plaintext_secrets_in_db(
    pool: asyncpg.Pool,
    *,
    group_id: str | None = None,
) -> int:
    """Idempotently encrypt any plaintext is_secret=TRUE rows in core.block_group_settings.

    Safe to call at startup in both backend and worker:
    - When OSS_SETTINGS_ENCRYPTION_KEY is unset, logs a warning and leaves existing rows untouched.
    - When configured, acquires row locks (FOR UPDATE) inside a single transaction and encrypts
      only rows not yet carrying the enc:v1: prefix.
    """
    if not is_encryption_enabled():
        logger.warning(
            "OSS_SETTINGS_ENCRYPTION_KEY is not set; secret values in core.block_group_settings "
            "remain stored as plaintext (opt-in mode). Generate a key via "
            "'python -m app.core.secrets_crypto generate-key' for encryption at rest."
        )
        return 0

    # Fail fast if configured key is malformed before touching DB
    fernet = _require_fernet()
    migrated = 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            if group_id is not None:
                rows = await conn.fetch(
                    """
                    SELECT group_id, setting_key, value
                    FROM core.block_group_settings
                    WHERE group_id = $1
                      AND is_secret = TRUE
                      AND value <> ''
                      AND value NOT LIKE 'enc:v1:%'
                    ORDER BY group_id, setting_key
                    FOR UPDATE
                    """,
                    group_id,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT group_id, setting_key, value
                    FROM core.block_group_settings
                    WHERE is_secret = TRUE
                      AND value <> ''
                      AND value NOT LIKE 'enc:v1:%'
                    ORDER BY group_id, setting_key
                    FOR UPDATE
                    """
                )
            for row in rows:
                encrypted = f"{SECRET_ENC_PREFIX}{fernet.encrypt(str(row['value']).encode('utf-8')).decode('ascii')}"
                await conn.execute(
                    """
                    UPDATE core.block_group_settings
                    SET value = $1
                    WHERE group_id = $2 AND setting_key = $3
                    """,
                    encrypted,
                    row["group_id"],
                    row["setting_key"],
                )
                migrated += 1

    if migrated > 0:
        logger.info("Encrypted %d plaintext secret setting(s) in core.block_group_settings", migrated)
    return migrated


async def _cmd_migrate() -> int:
    from app.db import Database

    if not is_encryption_enabled():
        print(
            "Ошибка: задайте переменную окружения OSS_SETTINGS_ENCRYPTION_KEY перед миграцией.",
            file=sys.stderr,
        )
        return 2
    db = Database(settings.database_url)
    await db.connect()
    try:
        count = await migrate_plaintext_secrets_in_db(db.require_pool())
        print(f"Готово: зашифровано секретных параметров — {count}.")
        return 0
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.core.secrets_crypto",
        description="Управление ключом шифрования секретов Finenumbers OSS Platform",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("generate-key", help="Сгенерировать новый ключ OSS_SETTINGS_ENCRYPTION_KEY")
    sub.add_parser("migrate", help="Зашифровать открытые is_secret=TRUE значения в БД")

    args = parser.parse_args(argv)
    if args.command == "generate-key":
        key = generate_encryption_key()
        print(f"OSS_SETTINGS_ENCRYPTION_KEY={key}")
        print(
            "# ВАЖНО: сохраните резервную копию этого ключа в надёжном месте — "
            "без него зашифрованные секреты в БД нельзя будет расшифровать.",
            file=sys.stderr,
        )
        return 0
    if args.command == "migrate":
        return asyncio.run(_cmd_migrate())
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

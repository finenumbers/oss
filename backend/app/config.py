from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    database_url: str = "postgresql://oss:oss_dev_password@db:5432/finenumbers_oss"
    oss_log_level: str = "INFO"
    oss_default_page_size: int = 100
    oss_max_page_size: int = 1000
    oss_facet_page_size: int = 50
    oss_sse_heartbeat_seconds: float = 20.0
    oss_sse_max_connections: int = 200
    oss_worker_poll_interval: float = 2.0
    oss_worker_max_concurrent_commands: int = 4
    oss_sync_commands_retention_days: int = 30
    oss_db_command_timeout: float = 30.0
    oss_stats_cache_ttl_seconds: float = 15.0
    oss_stats_cache_max_entries: int = 512
    oss_xlsx_export_max_rows: int = 500_000
    oss_xlsx_export_timeout_seconds: float = 300.0
    oss_xlsx_export_max_concurrency: int = 2
    oss_session_cookie_name: str = "oss_session"
    oss_session_ttl_days: int = 7
    oss_session_refresh_after_seconds: int = 3600
    oss_cookie_secure: str = "auto"
    oss_auth_min_password_length: int = 8
    oss_trusted_proxies: str = "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
    oss_setup_token: str = ""
    oss_allow_web_setup: bool = True
    oss_scrypt_max_concurrency: int = 4
    oss_settings_encryption_key: str = ""
    oss_ftp_bind_host: str = "0.0.0.0"
    oss_ftp_port: int = 2233
    oss_ftp_pasv_min: int = 30000
    oss_ftp_pasv_max: int = 30019
    oss_ftp_public_host: str = ""
    oss_ftp_internal_host: str = "ftp"
    oss_ftp_spool_dir: str = "/var/lib/oss/cdr_spool"
    oss_ftp_max_file_bytes: int = 209_715_200
    oss_syslog_bind_host: str = "0.0.0.0"
    oss_syslog_port: int = 5514
    oss_syslog_internal_host: str = "syslog"
    oss_syslog_health_port: int = 8091
    oss_syslog_archive_dir: str = "/var/lib/oss/syslog_archive"
    oss_syslog_recv_buffer_bytes: int = 33_554_432


settings = Settings()

"""Typed settings (prefix SCRAPER0_), from the environment and `.env` at the repo root.

Secrets are SecretStr and never logged. Everything a tenant or the platform admin can change at
runtime (AI providers, keys, budgets, sources) lives in the database, not here.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]

JobMode = Literal["thread", "inline", "cloud_tasks"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCRAPER0_", env_file=REPO_ROOT / ".env", env_file_encoding="utf-8",
                                      env_ignore_empty=True, extra="ignore")

    env: Literal["local", "staging", "production", "test"] = "local"
    host: str = "127.0.0.1"
    port: int = 5001
    log_format: Literal["json", "console"] = "json"
    log_level: str = "INFO"

    # --- database: the hashtaglocal Postgres instance, own `scraper0` database. Hard cap on connections.
    database_url: str = f"sqlite:///{REPO_ROOT}/data/scraper0.db"
    db_pool_size: int = Field(2, ge=1, le=10)
    db_max_overflow: int = Field(1, ge=0, le=10)
    auto_migrate: bool = True

    # --- crypto: Fernet key encrypting AI keys / portal credentials at rest. Required outside local/test.
    secret_key: SecretStr | None = None
    # Set only during a rotation: the key being retired. Still decrypts; never encrypts. On startup every stored
    # value is re-encrypted under secret_key (services/key_rotation.py), then this can be removed.
    secret_key_previous: SecretStr | None = None

    # --- dashboard sessions
    session_days: int = 14
    cookie_secure: bool = False
    frontend_url: str = "http://localhost:3000"
    cors_origins: list[str] = ["http://localhost:3000"]

    # --- sign-in: "Sign in with Google" via Zer0 (OIDC authorization code + PKCE; spec/api.md "Sign-in").
    # The only way to sign in. All four are required outside local/test: the API refuses to start without them.
    zer0_issuer: str | None = None                   # e.g. https://zer0.smalltech.in
    zer0_client_id: str | None = None                # scraper0
    zer0_client_secret: SecretStr | None = None      # Secret Manager scraper0-zer0-client-secret
    zer0_tenant: str | None = None                   # the Zer0 tenant whose people use this scraper0, e.g. smalltech
    # Auto-join: a person who signs in for the first time with the Zer0 role `editor` becomes a `member` of this
    # scraper0 tenant (by slug), when their email is in zer0_auto_join_domain (if set). Unset = nobody auto-joins.
    zer0_auto_join_tenant: str | None = None         # e.g. smalltech
    zer0_auto_join_domain: str | None = None         # e.g. smalltech.in

    # --- MCP server for Zer0 (POST /mcp, api/mcp.py; SMA-128). Bearer token(s), comma-separated; unset = MCP off (401).
    mcp_token: SecretStr | None = None               # Secret Manager scraper0-mcp-token (= Zer0's zer0-mcp-token-scraper0)
    # The dashboard's public base URL: every link scraper0 gives out (MCP `url`s). Unset = frontend_url.
    public_url: str | None = None                    # e.g. https://scraper0.smalltech.in
    version: str | None = None                       # the deployed commit (short SHA), set by the deploy; /health

    # --- bootstrap (first boot only; then managed in the dashboard)
    bootstrap_router0_api_key: SecretStr | None = None   # seeds a shared router0 provider on an empty install
    bootstrap_router0_model: str = "claude-haiku-5-5"

    # --- AI: every LLM call goes through router0, smallTech's OpenAI-compatible gateway (core/llm.py)
    router0_base_url: str = "https://api.router0.smalltech.in/v1"
    # scraper0's own router0 token (Secret Manager scraper0-<stage>-router0-api-key). When set it is the source of truth:
    # every start writes it into every router0 AI-provider row whose stored key differs (bootstrap.sync_router0_key).
    # Rotate by adding a secret version and redeploying.
    router0_api_key: SecretStr | None = None

    # --- jobs: thread (local worker), inline (run inside the submitting request), cloud_tasks (Cloud Run)
    job_mode: JobMode = "thread"
    job_workers: int = Field(2, ge=1, le=8)
    internal_token: SecretStr | None = None          # shared secret for /internal/* (Cloud Tasks / Scheduler)
    recipe_export_dir: str | None = None             # when set, locking a version writes its recipe file here
    public_base_url: str = "http://127.0.0.1:5001"   # where Cloud Tasks calls back
    cloud_tasks_queue: str | None = None             # projects/<p>/locations/<l>/queues/<q>
    cloud_tasks_service_account: str | None = None

    # --- local runners (spec/local-runner.md): browser jobs on a person's own machine
    runner_online_window_s: int = Field(45, ge=1)    # a paired runner is online when seen within this window
    runner_claim_timeout_s: int = Field(20, ge=1)    # a queued local job not claimed within this time fails
    runner_lost_s: int = Field(60, ge=1)             # a running local job with no heartbeat for this long fails
    runner_pairing_ttl_s: int = Field(600, ge=1)     # lifetime of a pairing code

    # --- crawling
    min_host_interval_s: float = 1.0
    respect_robots: bool = True
    # auto = render pages that are JavaScript shells in headless Chromium (and read the JSON APIs they call)
    render_js: Literal["auto", "never"] = "auto"

    # --- connectors
    browser_headless: bool = True

    # --- BBMP complaint attachments (downloaded from media_url)
    max_upload_mb: int = 40
    # Safety caps for one run of a recipe plan (core/plans.py). Paging normally ends at the API's reported total.
    plan_max_requests: int = Field(300, ge=1, le=5000)
    plan_max_pages: int = Field(200, ge=1, le=2000)
    plan_max_items: int = Field(5000, ge=1, le=100000)

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def app_url(self) -> str:
        return (self.public_url or self.frontend_url).rstrip("/")

    @property
    def mcp_tokens(self) -> list[str]:
        raw = self.mcp_token.get_secret_value() if self.mcp_token else ""
        return [t.strip() for t in raw.split(",") if t.strip()]

    @property
    def zer0_enabled(self) -> bool:
        secret = self.zer0_client_secret.get_secret_value() if self.zer0_client_secret else ""
        return bool(self.zer0_issuer and self.zer0_client_id and secret and self.zer0_tenant)

    def missing_zer0(self) -> list[str]:
        secret = self.zer0_client_secret.get_secret_value() if self.zer0_client_secret else ""
        values = {"SCRAPER0_ZER0_ISSUER": self.zer0_issuer, "SCRAPER0_ZER0_CLIENT_ID": self.zer0_client_id,
                  "SCRAPER0_ZER0_CLIENT_SECRET": secret, "SCRAPER0_ZER0_TENANT": self.zer0_tenant}
        return [k for k, v in values.items() if not v]


@lru_cache
def get_settings() -> Settings:
    return Settings()

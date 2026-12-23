import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal, Self

from dotenv import load_dotenv
from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

_CONFIG_DIR = Path(__file__).parent

# Populate os.environ so ${VAR} placeholders in backend_config.toml can be resolved.
# override=False: real environment variables take precedence.
# No-op if .env_secret does not exist (e.g. in Docker where vars come from env_file:).
load_dotenv(_CONFIG_DIR / ".env.secret", override=False)


class Settings(BaseSettings):
    """Application settings — infrastructure only. Backend configs live in backend_config.toml.

    Priority (highest to lowest):
      1. Environment variables
      2. .env_secret file
      3. server_config.toml  (default: src/markgate/config/server_config.toml)
      4. Field defaults
    """

    # Listeners (serve.py, the image's entry point)
    listen_host: str = "0.0.0.0"
    """Address of the API listener: every route, but /admin/* when admin_listen_port is set."""
    listen_port: int = Field(default=8080, ge=1, le=65535)
    admin_listen_host: str = "0.0.0.0"
    """Address of the admin listener (when admin_listen_port is set)."""
    admin_listen_port: int = Field(default=0, ge=0, le=65535)
    """Serve /admin/* on a listener of its own, on this port, and nowhere else. 0 = on the API
    listener, with the other routes. Needs `python serve.py`: `uvicorn main:app` listens on a
    single address (it refuses to start when this is set)."""

    # Logging
    log_level: str = "INFO"
    log_file: str | None = None
    log_max_bytes: int = 10 * 1024 * 1024  # 10 MB
    log_backup_count: int = 5

    # S3 Cache Storage. Settings with a standard AWS name keep it (same environment variable as
    # every AWS tool, e.g. AWS_ACCESS_KEY_ID); unset (None), they aren't passed to botocore,
    # which then resolves them as usual: AWS_* environment variables, ~/.aws files, IAM role.
    aws_endpoint_url_s3: str | None = None
    """S3 endpoint URL, e.g. http://garage:3900. None = botocore's (AWS_ENDPOINT_URL, AWS)."""
    aws_access_key_id: str | None = None  # Secret — set in .env_secret
    aws_secret_access_key: str | None = None  # Secret — set in .env_secret
    aws_default_region: str | None = None
    """Region (Garage: its `s3_region`, e.g. "garage"). None = botocore's."""
    aws_request_checksum_calculation: (
        Literal["when_supported", "when_required"] | None
    ) = None
    """when_supported (botocore's default): a CRC32 on every upload — sent as an aws-chunked
    trailer over HTTPS, which S3-compatible stores that predate it may reject, or worse store
    as is (the startup check refuses to start then). when_required: a checksum only where S3
    requires one."""
    aws_response_checksum_validation: (
        Literal["when_supported", "when_required"] | None
    ) = None
    """when_supported (botocore's default): check the checksums S3 returns. when_required:
    only where required."""
    s3_content_md5: bool = False
    """Add a Content-MD5 like the S3 SDKs before 2025: on the operations S3 requires a
    checksum for (DeleteObjects: the retention purge) and on uploads sent without checksum
    (aws_request_checksum_calculation = when_required). For S3-compatible stores that predate
    the flexible checksums and want an MD5 there (e.g. Scality 8.x); not for S3 Express
    directory buckets (no MD5). False = botocore unchanged."""
    s3_bucket: str = "markgate-cache"

    # Redis (Distributed Locks)
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_socket_timeout: float = 5.0  # shouldn't be edited

    # Processing timeouts
    redis_lock_timeout: int = (
        300  # Initial lock TTL (s). Auto-extended during upstream calls.
    )
    redis_blocking_timeout: int = (
        9999999  # Max wait on a locked hash before returning 504
    )
    upstream_timeout: float = (
        9999999  # Max wait for upstream backend (should ≈ REDIS_BLOCKING_TIMEOUT)
    )
    upstream_connect_timeout: float = 10
    """Max wait to open the connection to the backend (s): a host that drops the connection
    attempts instead of refusing them fails fast (504, not archived) rather than hanging."""

    # Failed request archiving
    failed_requests_s3_prefix: str = "failed_requests"
    failed_requests_local_dir: str | None = "/tmp/markgate_failed"

    # Cache
    s3_cache_enabled: bool = True
    s3_image_concurrency: int = 16
    """Images of one document uploaded to / downloaded from S3 in parallel."""
    s3_max_pool_connections: int = 64
    """HTTP connections the S3 client keeps, shared by all requests (botocore default: 10)."""

    # Client disconnects
    cancel_upstream_on_client_disconnect: bool = True
    """Cancel the backend call of a request whose client is gone, unless another request waits
    for the same processing (it then goes on, and its result is cached for them). False = the
    processing always goes to the end."""

    # Cache retention (see retention/). Accesses are always tracked and flushed daily into the
    # index (_retention/index.sqlite). These two drive the daily job only: an admin / CLI purge
    # says itself whether it is a dry run.
    retention_enabled: bool = False
    """The daily job also purges what hasn't been requested for the periods below."""
    retention_dry_run: bool = False
    """The daily purge only reports what it would delete."""
    retention_doc_days: int = Field(default=30, ge=0)
    """A processing (content.md, metadata, its own images) not requested for this long is purged.
    0: every one requested before the purge (the whole cache, every day)."""
    retention_image_days: int = Field(default=60, ge=0)
    """Content-named images not requested for this long are purged — never those a processing
    still in the cache references. 0: all those."""
    retention_failed_days: int = Field(default=30, ge=0)
    """failed_requests/ archives older than this are purged. 0: all of them."""
    retention_tombstone_days: int = 365
    """How long a purged processing is remembered (to count its re-processing as a regret)."""
    retention_run_hour_utc: int = 3
    """The daily job runs at the first check from this hour on (UTC)."""
    retention_check_interval_s: int = 3600
    """How often each instance checks whether the daily job is due."""
    retention_max_deletions_per_run: int = 10_000
    """Circuit breaker: a purge stops after deleting this many processings + image folders."""
    retention_max_purge_fraction: float = 0.5
    """Circuit breaker: no purge at all when more than this share of the indexed processings (or
    image folders) would go — what a clock jump or a wrong setting looks like. Not for a kind
    whose period is 0 days: that asks for all of them."""
    retention_max_clock_skew_s: int = 300
    """No purge when the Redis and S3 clocks differ by more than this."""
    retention_concurrency: int = 8
    """Processings / image folders purged in parallel."""

    # Admin routes
    admin_routes_enabled: bool = True
    """Serve /admin/* (retention sync / purge / rebuild / runs / stats). False = the routes don't
    exist (404, absent from the OpenAPI); the daily job and the CLI (python -m retention) are
    unaffected."""
    client_api_key_admin: str = ""  # Secret — set in .env_secret
    """Bearer token for /admin/* routes. Empty = they always reject (fail closed)."""

    # Error reporting
    verbose_errors: bool = False
    """When True, dependency error details (upstream body, Redis/S3 messages) are forwarded to the client. Disable in production."""

    # WebUI
    enable_ui: bool = True
    """Serve the static WebUI (webui/) on /ui."""

    # Markdown header
    markdown_header: bool = True
    """Prefix returned Markdown with a `<!-- markgate: source_sha256=… extraction_engine=… -->`
    line (see doc_header.py) when it references content-named images, so a client holding only
    the Markdown (an open-webui tool, an LLM) can fetch them with POST /images. Never stored in
    the S3 cache."""

    # Config paths
    backend_config_path: str = "backend_config.toml"
    """Path to backend_config.toml. Relative to CWD or absolute."""

    # Auto backend selection (optional — see auto_routes.py / routing.py)
    auto_route_enabled: bool = False
    """Registers /auto/process, /md/auto/process and /auto/process/download when true. Off by
    default — the feature and its routes don't exist at all unless explicitly turned on."""

    auto_selector_path: str | None = None
    """Filesystem path to the .py file implementing `select(ctx) -> BackendSelection`. Required
    (and loaded, fail-fast, at startup) when auto_route_enabled is true."""

    client_api_key_auto: str = ""  # Secret — set in .env_secret
    """Bearer token for /auto/* routes. Independent of any single backend's authorized_api_key,
    since the backend isn't known until after the file has been inspected. Empty = /auto/* routes
    always reject (fail closed)."""

    client_api_key_images: str = ""  # Secret — set in .env_secret
    """Bearer token for POST /images. Images are looked up by document hash, not through a
    Version, so no backend key applies. Empty = POST /images always rejects (fail closed)."""

    max_upload_size_bytes: int | None = None
    """Reject uploads over this size with 413 before running any auto-selection logic. None = no
    limit. Enforced only on /auto/*, to stop a selector from doing work on an oversized file
    before a backend is even chosen."""

    model_config = SettingsConfigDict(
        env_file=_CONFIG_DIR / ".env.secret",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator(
        "aws_endpoint_url_s3",
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_default_region",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """AWS_DEFAULT_REGION= (empty) in an env file means unset. Not for the checksum modes:
        botocore reads AWS_REQUEST_CHECKSUM_CALCULATION itself when the setting is unset, and
        fails on an empty one — refused here instead, with the accepted values."""
        return None if value == "" else value

    @model_validator(mode="after")
    def _distinct_ports(self) -> Self:
        if self.admin_listen_port and self.admin_listen_port == self.listen_port:
            raise ValueError(
                "admin_listen_port must differ from listen_port: requests are told apart by "
                "the port they arrive on (listeners.py)"
            )
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(
                settings_cls, toml_file=_CONFIG_DIR / "server_config.toml"
            ),
        )


settings = Settings()


def setup_logging() -> None:
    """Configure the "markgate" logger's handlers/formatter from `settings`. Every module gets
    its own `logging.getLogger("markgate")` — same name, same singleton logger instance — so
    calling this once (from main.py, at app startup) is enough to route all of them. Mirrors
    foil-serve's settings.py::setup_logging()."""
    logger = logging.getLogger("markgate")
    logger.setLevel(settings.log_level)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    if settings.log_file:
        file_handler = RotatingFileHandler(
            settings.log_file,
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

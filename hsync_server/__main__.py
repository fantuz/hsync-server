"""
Entry point for running hsync_server as a module.

Usage:
    python -m hsync_server [options]

This module allows the package to be run directly using Python's -m flag.
"""

import atexit
import ipaddress
import json
import os
import ssl
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer
import uvicorn
from cryptography import x509
from hsync_common.endpoint import parse_host_port
from hsync_common.runtime import ColorMode, runtime_summary
from pydantic import ValidationError

from hsync_server.config import (
    get_allow_plaintext,
    get_host,
    get_log_level,
    get_port,
    get_reload,
    get_settings,
    get_ssl_cert_dir,
    get_ssl_certfile,
    get_ssl_enabled,
    get_ssl_keyfile,
    get_workers,
    load_env_file,
)
from hsync_server.constants import ACCOUNT_ID_LEN, HSYNC_VERSION, SYSTEM_CONFIG_FILE
from hsync_server.logger import VALID_LOG_LEVELS, setup_logging
from hsync_server.ssl_utils import get_ssl_config
from hsync_server.state_maintenance import close_shared_state

# Warn when the served TLS certificate is within this many days of expiry.
_CERT_EXPIRY_WARN_DAYS = 30

# =============================================================================
# CLI Application
# =============================================================================

app = typer.Typer(
    name="hsync-server",
    help="HSYNC Server - HTTP-based file synchronization server",
    add_completion=False,
    rich_markup_mode="rich",  # Enable rich formatting for grouped options
)


def _version_callback(value: bool) -> None:
    """Show version and exit."""
    if value:
        print(f"hsync-server {HSYNC_VERSION}")
        raise typer.Exit


def _validate_log_level(value: str | None) -> str | None:
    """Validate log level against valid options."""
    if value is not None and value not in VALID_LOG_LEVELS:
        raise typer.BadParameter(
            f"Invalid log level '{value}'. Must be one of: {', '.join(VALID_LOG_LEVELS)}"
        )
    return value


def _fail(message: str) -> NoReturn:
    """Print an ``Error: <message>`` line to stderr and exit with status 1.

    Single CLI error path: every command reports failures with the same prefix
    and exit code instead of repeating the echo+Exit pair.
    """
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1) from None


def _exit_account_not_found() -> NoReturn:
    """Emit the canonical "account not found" CLI error and exit with code 1."""
    _fail("account not found")


def _require_valid_bucket(bucket: str) -> None:
    """Reject a malformed bucket name before any path or DB use.

    ``bucket_create``/``bucket_delete`` validate through the provisioning
    layer; the membership commands operate directly on the store and the
    filesystem, so they validate here too.
    """
    from hsync_common.path_validation import is_valid_bucket_name

    if not is_valid_bucket_name(bucket):
        _fail(f"invalid bucket name: {bucket!r}")


def _resolve_bucket_root(bucket: str | None) -> Path:
    """Validate the optional *bucket* and return the existing buckets root.

    Shared by the maintenance commands, which all checked the root (and the
    per-bucket subdirectory when one is named) before touching the store.
    """
    from hsync_server.config import get_buckets_path

    if bucket is not None:
        _require_valid_bucket(bucket)
    root = Path(get_buckets_path())
    if not root.is_dir():
        _fail(f"buckets root does not exist: {root}")
    if bucket is not None and not (root / bucket).is_dir():
        _fail(f"bucket does not exist: {bucket}")
    return root


def _is_loopback_host(host: str) -> bool:
    """True when *host* binds loopback only (``localhost``, ``127.0.0.0/8``, ``::1``).

    A wildcard or routable address is not loopback: anything served there is
    reachable from the network. A hostname is treated as non-loopback because it
    can resolve anywhere.
    """
    candidate = host.strip().strip("[]")
    if candidate.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _resolve_bind_host_port(host: str | None, port: int | None) -> tuple[str, int | None]:
    """Resolve the bind address/port from ``--host``/``--port``.

    ``--host`` may carry a port (``HOST[:PORT]``); that port and ``--port`` are
    mutually exclusive. Without ``--host`` the configured ``HSYNC_HOST`` wins
    (loopback by default, so nothing is reachable from the network unless the
    operator says so). ``port`` may be ``None`` so the env/default fallback is
    applied later by the caller.
    """
    bind_host = get_host()
    bind_port = port
    if host is not None:
        try:
            hp = parse_host_port(host)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        bind_host = hp.host
        if hp.port is not None:
            if port is not None:
                raise typer.BadParameter(
                    "specify the port either in --host HOST:PORT or with --port, not both"
                )
            bind_port = hp.port
    return bind_host, bind_port


def _load_system_env_file() -> Path | None:
    """Load the conffile shipped by the .deb/.rpm, if this is a frozen build.

    systemd injects the same file as ``EnvironmentFile`` for the service; loading
    it here too makes ``hsync-server`` and ``hsync-server admin …`` resolve the
    packaged data paths identically. A source checkout never reads it, so a
    developer machine that also has the package installed keeps its own
    ``HSYNC_*`` values. Variables already in the environment win (dotenv does not
    override them), so an exported value or CLI flag still takes precedence.

    Returns:
        The loaded path, or ``None`` when no conffile was applied.

    Raises:
        PermissionError: The conffile exists but the caller cannot read it (it
            is root-only). Falling back to the built-in defaults would act on a
            different, usually empty, data tree.
    """
    if not getattr(sys, "frozen", False):
        return None
    path = Path(SYSTEM_CONFIG_FILE)
    try:
        path.stat()
    except FileNotFoundError:
        return None
    load_env_file(str(path))
    return path


# The packaged conffile always sets these. Their presence in the environment
# means systemd already read the root-only file as root and injected it through
# ``EnvironmentFile=``: the frozen daemon (running as ``_hsync-server``) already
# has the configuration, so its own failed read is redundant, not an error.
_PACKAGED_CONFIG_ENV_KEYS = ("HSYNC_BUCKETS", "HSYNC_STATE_DIR")


def _config_injected_by_systemd() -> bool:
    """True when the conffile's settings are already present in the environment."""
    return any(key in os.environ for key in _PACKAGED_CONFIG_ENV_KEYS)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    # -------------------------------------------------------------------------
    # Server options
    # -------------------------------------------------------------------------
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help=(
                "Bind address, optionally with a port (HOST[:PORT], e.g. "
                "0.0.0.0:9753 or [::1]:9753). Default: 127.0.0.1 (loopback)."
            ),
            metavar="HOST[:PORT]",
            rich_help_panel="Server",
        ),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option(
            "-p",
            "--port",
            help=(
                "Server port (default: 9753). Mutually exclusive with a port in --host HOST:PORT."
            ),
            metavar="PORT",
            rich_help_panel="Server",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option(
            "--log-level",
            help="Log level: debug, info, warning, error (default: info).",
            metavar="LEVEL",
            callback=_validate_log_level,
            rich_help_panel="Server",
        ),
    ] = None,
    color: Annotated[
        ColorMode,
        typer.Option(
            "--color",
            help="Colorize log output: auto (only on a terminal), always, never.",
            rich_help_panel="Server",
        ),
    ] = ColorMode.AUTO,
    # -------------------------------------------------------------------------
    # SSL/TLS options
    # -------------------------------------------------------------------------
    ssl_enabled: Annotated[
        bool,
        typer.Option(
            "--ssl",
            help="Enable HTTPS/WSS. Auto-generates certificates if not provided.",
            rich_help_panel="SSL/TLS",
        ),
    ] = False,
    ssl_certfile: Annotated[
        str | None,
        typer.Option(
            "--ssl-cert",
            help="Path to SSL certificate file (PEM format).",
            metavar="FILE",
            rich_help_panel="SSL/TLS",
        ),
    ] = None,
    ssl_keyfile: Annotated[
        str | None,
        typer.Option(
            "--ssl-key",
            help="Path to SSL private key file (PEM format).",
            metavar="FILE",
            rich_help_panel="SSL/TLS",
        ),
    ] = None,
    ssl_cert_dir: Annotated[
        str | None,
        typer.Option(
            "--ssl-cert-dir",
            help="Directory for auto-generated certificates (default: ./certs).",
            metavar="DIR",
            rich_help_panel="SSL/TLS",
        ),
    ] = None,
    # -------------------------------------------------------------------------
    # General options
    # -------------------------------------------------------------------------
    env_file: Annotated[
        str | None,
        typer.Option(
            "--env-file",
            help="Load environment variables from file (replaces the packaged conffile).",
            metavar="PATH",
        ),
    ] = None,
    version: Annotated[
        bool | None,
        typer.Option(
            "-V",
            "--version",
            help="Show version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = None,
) -> None:
    """
    HSYNC Server - HTTP-based file synchronization server.

    Central server for HSYNC clients. Manages buckets (shared directories),
    handles file uploads/downloads via REST API, and broadcasts real-time
    events to connected clients via WebSocket.

    [bold]Option Groups:[/bold]

        [cyan]Server[/cyan]      Network port and logging configuration
        [cyan]SSL/TLS[/cyan]     HTTPS/WSS encryption settings

    [bold]Examples:[/bold]

        [dim]# Start server on default port (9753)[/dim]
        $ hsync-server

        [dim]# Start server on custom port[/dim]
        $ hsync-server --port 9000

        [dim]# Start with HTTPS enabled (auto-generates certificates)[/dim]
        $ hsync-server --ssl

        [dim]# Start with custom SSL certificates[/dim]
        $ hsync-server --ssl --ssl-cert /path/to/cert.pem --ssl-key /path/to/key.pem

        [dim]# Start with debug logging[/dim]
        $ hsync-server --log-level debug

        [dim]# Load configuration from environment file[/dim]
        $ hsync-server --env-file /path/to/prod.env

    [bold]Environment Variables:[/bold]

        HSYNC_ADMIN_KEY         Built-in admin secret (64 hex, optional)
        HSYNC_BUCKETS           Path to buckets directory
        HSYNC_STATE_DIR         Path to state DB directory
        HSYNC_CORS_ENABLED      Enable CORS (true/false)
        HSYNC_CORS_ORIGINS      Allowed CORS origins (comma-separated)
        HSYNC_MAX_UPLOAD_SIZE   Maximum upload size in bytes
        HSYNC_RATE_LIMIT_*      Rate limit settings
        HSYNC_TRUSTED_PROXIES   Trusted reverse proxies for X-Forwarded-For

    [bold]Project:[/bold]

        https://github.com/albertsdk/hsync-server

    [bold]Authors:[/bold]

        Alberto Basso
    """
    # Resolve the configuration source before any setting is read: an explicit
    # --env-file replaces the packaged conffile, which a frozen build reads by
    # itself so a manual start and the admin CLI see the packaged paths.
    configured_from: Path | None = None
    if env_file:
        try:
            load_env_file(env_file)
        except FileNotFoundError as e:
            _fail(str(e))
        configured_from = Path(env_file)
    else:
        try:
            configured_from = _load_system_env_file()
        except PermissionError:
            if _config_injected_by_systemd():
                # The packaged unit runs the daemon as `_hsync-server`; systemd
                # read the root-only conffile as root and injected its HSYNC_*
                # values via EnvironmentFile=. Re-reading it here cannot succeed
                # and is unnecessary, so keep the injected configuration. Only a
                # non-root run with no injected config is a hard error (the CLI
                # case), which is what keeps `admin ...` from acting on defaults.
                configured_from = None
            else:
                _fail(
                    f"cannot read {SYSTEM_CONFIG_FILE}: permission denied. Run the "
                    "command as root (the conffile is root-only) or pass --env-file."
                )

    # If a subcommand was invoked (e.g. "admin"), let it handle the call.
    if ctx.invoked_subcommand is not None:
        return

    # Get configuration values (CLI args take precedence over env vars).
    # Settings validation runs lazily here; translate any ValidationError into
    # a user-friendly message before the logger is even configured.
    try:
        effective_log_level = log_level or get_log_level()
        effective_host, port_candidate = _resolve_bind_host_port(host, port)
        effective_port = port_candidate or get_port()
        effective_ssl_enabled = ssl_enabled or get_ssl_enabled()
        effective_ssl_certfile = ssl_certfile or get_ssl_certfile()
        effective_ssl_keyfile = ssl_keyfile or get_ssl_keyfile()
        effective_ssl_cert_dir = ssl_cert_dir or get_ssl_cert_dir()
    except ValidationError as exc:
        for err in exc.errors():
            print(f"Configuration error: {err['msg']}", file=sys.stderr)
        raise typer.Exit(1) from None

    # Reject an unusable storage root here, with one actionable line: the
    # lifespan hash preload would otherwise abort startup with a traceback.
    from hsync_server import config as server_config

    buckets_path = server_config.get_buckets_path()
    if not Path(buckets_path).is_dir():
        _fail(
            f"buckets directory not found: {buckets_path}. Set HSYNC_BUCKETS to the "
            f"directory holding the buckets (packaged installs read it from {SYSTEM_CONFIG_FILE})."
        )

    # Configure logging before starting the server. An unwritable log file (a
    # root-owned leftover from a manual run, a read-only mount) is a
    # configuration error: report it as one line instead of a loguru traceback.
    try:
        log = setup_logging(level=effective_log_level, color=color)
    except OSError as exc:
        _fail(
            f"cannot open the log file {server_config.get_log_file()}: {exc}. "
            "It must be writable by the user running the server (a file created "
            "by a previous root run keeps root ownership)."
        )

    log.info(f"HSYNC Server v{HSYNC_VERSION}")
    if configured_from is not None:
        log.info(f"Loaded configuration from {configured_from}")
    log.info(runtime_summary())

    # Get SSL configuration (empty dict if SSL disabled)
    ssl_config = get_ssl_config(
        ssl_enabled=effective_ssl_enabled,
        ssl_certfile=effective_ssl_certfile or None,
        ssl_keyfile=effective_ssl_keyfile or None,
        ssl_cert_dir=effective_ssl_cert_dir,
    )

    # Warn when the persisted certificate is near or past expiry (a pinned
    # identity lives 20 years, so an expiring one means the deployment is old
    # and the operator must rotate it — see `admin tls rotate`).
    _warn_if_certificate_expiring(ssl_config.get("ssl_certfile") if ssl_config else None, log)

    # Fail closed: a cleartext API on a routable interface puts the bearer token
    # and the payload on the network. The three sanctioned setups are loopback,
    # built-in TLS, or an explicit opt-in for a backend only a TLS terminator
    # can reach.
    if (
        not effective_ssl_enabled
        and not _is_loopback_host(effective_host)
        and not get_allow_plaintext()
    ):
        log.error(
            f"Refusing to serve plaintext HTTP/WS on {effective_host}: the API "
            "key and file contents would travel unencrypted."
        )
        _fail(
            f"refusing to serve plaintext on {effective_host}. Bind loopback "
            "(HSYNC_HOST=127.0.0.1 or --host 127.0.0.1), enable TLS (--ssl or "
            "HSYNC_SSL_ENABLED=true), or set HSYNC_ALLOW_PLAINTEXT=true when a "
            "TLS-terminating proxy is the only reachable path."
        )

    if effective_ssl_enabled:
        log.info(f"Starting HSYNC server with HTTPS/WSS on port {effective_port}")
        log.info(f"Certificate: {ssl_config.get('ssl_certfile', 'N/A')}")
    else:
        log.info(f"Starting HSYNC server with HTTP/WS on port {effective_port}")
        log.warning(
            "SSL is disabled: HSYNC clients only speak https://, so they can reach "
            "this server only through a TLS-terminating proxy. Communication is NOT "
            "encrypted!"
        )

    # Canonical "serving" line: operators can find the exact URL (and whether
    # the API docs are exposed) without deriving SSL settings by themselves.
    scheme = "https" if effective_ssl_enabled else "http"
    log.info(f"Serving at {scheme}://localhost:{effective_port}")
    if get_settings().enable_docs:
        log.info(f"API documentation: {scheme}://localhost:{effective_port}/docs")
        if not _is_loopback_host(effective_host):
            log.warning(
                f"API documentation is reachable on every interface ({effective_host}). "
                "Swagger UI and the OpenAPI schema map the whole API for "
                "unauthenticated callers: set HSYNC_ENABLE_DOCS=false in production."
            )

    # Auto-reload (dev mode) and multiple workers are mutually exclusive in
    # uvicorn: reload always runs single-process. Honor HSYNC_WORKERS only when
    # reload is off, mirroring the Docker entrypoint's --workers behavior.
    reload_enabled = get_reload()
    effective_workers = None if reload_enabled else get_workers()

    uvicorn.run(
        "hsync_server.main:app",
        host=effective_host,
        port=effective_port,
        log_level=effective_log_level,
        reload=reload_enabled,
        workers=effective_workers,
        # No ``Server: uvicorn``: the header identifies the stack to every probe
        # and is consumed by no client.
        server_header=False,
        **ssl_config,
    )


def run() -> None:
    """Entry point for the CLI application."""
    # The lifespan covers a served process; the admin subcommands never enter
    # it, so their state DB would otherwise be left to the garbage collector.
    # The close is idempotent, so a served process closes twice by design.
    atexit.register(close_shared_state)
    app()


# =============================================================================
# Admin CLI (operates directly on the store, no auth required)
# =============================================================================

admin_app = typer.Typer(
    name="admin",
    help="Local administration commands (filesystem authority, no key required).",
    add_completion=False,
    rich_markup_mode="rich",
)
app.add_typer(admin_app, name="admin")

client_app = typer.Typer(name="client", help="Account management.")
bucket_cli_app = typer.Typer(name="bucket", help="Bucket and membership management.")
admin_app.add_typer(client_app, name="client")
admin_app.add_typer(bucket_cli_app, name="bucket")

tls_app = typer.Typer(name="tls", help="Inspect the server TLS certificate.")
admin_app.add_typer(tls_app, name="tls")

maintenance_app = typer.Typer(name="maintenance", help="Opt-in storage maintenance.")
admin_app.add_typer(maintenance_app, name="maintenance")

history_app = typer.Typer(
    name="history",
    help="Inspect or prune the bytes kept for overwritten and deleted paths (ADR-0057).",
)
admin_app.add_typer(history_app, name="history")


def _warn_if_certificate_expiring(cert_path: str | None, log) -> None:
    """Log a warning when the served TLS certificate is near or past expiry.

    A pinned service identity lives for 20 years (ADR-0037), so an expiring
    certificate means the deployment is old and should be rotated with
    ``admin tls rotate``.
    """
    if not cert_path:
        return
    path = Path(cert_path)
    if not path.is_file():
        return
    try:
        cert = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return
    days_left = (cert.not_valid_after_utc - datetime.now(UTC)).days
    if days_left <= _CERT_EXPIRY_WARN_DAYS:
        log.warning(
            f"TLS certificate {path} expires in {days_left} day(s); rotate it with "
            "'hsync-server admin tls rotate'."
        )


def _server_identity_paths() -> tuple[Path, Path]:
    """Resolve the (certificate, private key) paths the server serves TLS with.

    Prefers explicit ``--ssl-certfile``/``--ssl-keyfile`` (``HSYNC_SSL_CERTFILE``
    / ``HSYNC_SSL_KEYFILE``); otherwise the auto-generated ``server.crt`` /
    ``server.key`` inside ``HSYNC_SSL_CERT_DIR``.
    """
    from hsync_server.config import get_ssl_cert_dir, get_ssl_certfile, get_ssl_keyfile

    cert = get_ssl_certfile()
    key = get_ssl_keyfile()
    if cert and key:
        return Path(cert), Path(key)
    cert_dir = Path(get_ssl_cert_dir())
    return cert_dir / "server.crt", cert_dir / "server.key"


def _server_certificate_path() -> Path | None:
    """Resolve the certificate the server serves TLS with, or None."""
    return _server_identity_paths()[0]


@tls_app.command("fingerprint")
def tls_fingerprint(
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Print the server certificate's SHA-256 fingerprint for out-of-band verification.

    This reads the **persisted certificate file**. A running server keeps serving
    the certificate it loaded at startup until it is restarted, so this is not a
    "served" check: after rotating, restart the service and verify what clients
    actually see with ``hsync trust server fingerprint <host>``. The fingerprint
    is stable across restarts (the certificate is persisted), so it is safe to
    distribute out of band.
    """
    from hsync_common.ssl_utils import fingerprint_from_der

    from hsync_server.config import get_ssl_enabled

    if not get_ssl_enabled():
        _fail("server TLS is disabled; there is no certificate to inspect.")
    cert_path = _server_certificate_path()
    if cert_path is None or not cert_path.is_file():
        _fail(f"certificate not found at {cert_path}; start the server once to generate it.")
    try:
        der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        _fail(f"cannot read certificate {cert_path}: {exc}")
    fingerprint = f"sha256:{fingerprint_from_der(der)}"
    if as_json:
        typer.echo(json.dumps({"fingerprint": fingerprint, "certificate": str(cert_path)}))
    else:
        typer.echo(fingerprint)


@tls_app.command("rotate")
def tls_rotate(
    hostname: Annotated[
        str | None,
        typer.Option("--hostname", help="Certificate common name (default: system hostname)."),
    ] = None,
) -> None:
    """Regenerate the server TLS certificate and key, and print the new fingerprint.

    The certificate is self-signed and validated by fingerprint pinning. The
    running server keeps serving the **previously loaded** certificate until it
    is restarted (uvicorn reads ``ssl_certfile`` once at bind), so after rotating:

    1. give clients both the old and the new fingerprint (rotation window);
    2. restart the service;
    3. verify the **served** certificate from a client
       (``hsync trust server fingerprint <host>``), not the file.
    """
    from hsync_common.ssl_utils import (
        compute_cert_fingerprint,
        load_pem_certificate_and_key,
        verify_keypair_matches,
    )

    from hsync_server.config import get_ssl_certfile, get_ssl_enabled, get_ssl_keyfile
    from hsync_server.ssl_utils import generate_self_signed_cert

    if not get_ssl_enabled():
        _fail("server TLS is disabled; there is no certificate to rotate.")
    if get_ssl_certfile() and get_ssl_keyfile():
        _fail(
            "the certificate is provided explicitly "
            "(HSYNC_SSL_CERTFILE/HSYNC_SSL_KEYFILE); rotate it outside HSYNC."
        )
    cert_path, key_path = _server_identity_paths()
    generate_self_signed_cert(str(cert_path), str(key_path), hostname=hostname)
    # Re-read what was written: a half-completed rotation (key without its
    # certificate, or a mismatched pair) must fail here instead of being announced
    # with a fingerprint the server cannot serve.
    try:
        certificate, private_key = load_pem_certificate_and_key(cert_path, key_path)
        verify_keypair_matches(certificate, private_key, who="server TLS certificate")
    except (OSError, ValueError) as exc:
        _fail(f"rotated certificate failed verification: {exc}")
    fingerprint = compute_cert_fingerprint(certificate)
    typer.echo(f"Certificate rotated: {cert_path}")
    typer.echo(f"New fingerprint: sha256:{fingerprint}")
    typer.echo(
        "Restart the service to serve the new certificate, then verify it from a client "
        "with 'hsync trust server fingerprint <host>'.",
        err=True,
    )


def _resolve_account_id(name: str | None, account_id: str | None) -> str:
    """Resolve --name or --id to an account id."""
    from hsync_server.auth_store import TargetNotFoundError, get_auth_store

    if (name is None) == (account_id is None):
        _fail("provide exactly one of --name or --id")
    store = get_auth_store()
    try:
        target = store.resolve_target(account_id, name)
    except TargetNotFoundError:
        _exit_account_not_found()
    return target.id


def _resolve_client_target(client: str):
    """Resolve a --client value (account id or name) to an account.

    A value with the account-id length (``ACCOUNT_ID_LEN``) is treated as an id,
    anything else as a name.
    """
    from hsync_server.auth_store import TargetNotFoundError, get_auth_store

    store = get_auth_store()
    is_id = len(client) == ACCOUNT_ID_LEN and client.isalnum()
    try:
        return store.resolve_target(client if is_id else None, None if is_id else client)
    except TargetNotFoundError:
        _exit_account_not_found()


@client_app.command("add")
def client_add(
    name: Annotated[str, typer.Option("--name", help="Account name.")],
    role: Annotated[str, typer.Option("--role", help="Role: admin or client.")] = "client",
    valid_days: Annotated[int | None, typer.Option("--valid-days", min=1)] = None,
    expires_at: Annotated[str | None, typer.Option("--expires-at", help="RFC3339 UTC.")] = None,
) -> None:
    """Create a new account. The token is printed once."""
    from hsync_server.auth_store import ConflictError, get_auth_store, validate_name

    try:
        validate_name(name)
    except ValueError as e:
        _fail(str(e))

    if role not in ("admin", "client"):
        _fail("role must be 'admin' or 'client'")

    expiry = _cli_parse_expiry(expires_at, valid_days)
    store = get_auth_store()
    try:
        aid, token = store.create_account(name, role, expiry)
    except ConflictError as e:
        _fail(str(e))

    typer.echo(f"Account created: id={aid}, name={name}, role={role}")
    typer.echo(f"Token (save now, not recoverable): {token}")


@client_app.command("list")
def client_list() -> None:
    """List all accounts."""
    from hsync_server.auth_store import get_auth_store
    from hsync_server.config import get_auth_db_path

    store = get_auth_store()
    accounts = store.list_accounts()
    if not accounts:
        # Name the DB: an empty list almost always means a different data tree,
        # not an installation without accounts (the server always creates one).
        typer.echo(f"(no accounts in {get_auth_db_path()})")
        return
    for a in accounts:
        typer.echo(
            f"{a.id}  {a.name:20s}  {a.role:7s}  {a.status:8s}  "
            f"gen={a.key_generation}  prefix={a.key_prefix}  "
            f"exp={a.key_expires_at or '-'}"
        )


@client_app.command("rotate-key")
def client_rotate_key(
    name: Annotated[str | None, typer.Option("--name")] = None,
    account_id: Annotated[str | None, typer.Option("--id")] = None,
    grace: Annotated[int | None, typer.Option("--grace", min=1)] = None,
    valid_days: Annotated[int | None, typer.Option("--valid-days", min=1)] = None,
    expires_at: Annotated[str | None, typer.Option("--expires-at")] = None,
) -> None:
    """Rotate an account's key. The new token is printed once."""
    from hsync_server.auth_store import TargetNotFoundError, get_auth_store

    aid = _resolve_account_id(name, account_id)
    expiry = _cli_parse_expiry(expires_at, valid_days)
    store = get_auth_store()
    try:
        token = store.rotate_key(aid, grace_seconds=grace, expires_at=expiry)
    except TargetNotFoundError:
        _exit_account_not_found()
    typer.echo(f"Token (save now, not recoverable): {token}")


@client_app.command("set-expiry")
def client_set_expiry(
    name: Annotated[str | None, typer.Option("--name")] = None,
    account_id: Annotated[str | None, typer.Option("--id")] = None,
    valid_days: Annotated[int | None, typer.Option("--valid-days", min=1)] = None,
    expires_at: Annotated[str | None, typer.Option("--expires-at")] = None,
    none: Annotated[bool, typer.Option("--none", help="Remove expiry.")] = False,
) -> None:
    """Set, extend, or remove the key expiry."""
    from hsync_server.auth_store import TargetNotFoundError, get_auth_store

    aid = _resolve_account_id(name, account_id)
    if none:
        expiry = None
    else:
        expiry = _cli_parse_expiry(expires_at, valid_days)
        if expiry is None:
            _fail("provide --valid-days, --expires-at, or --none")
    store = get_auth_store()
    try:
        store.set_expiry(aid, expiry)
    except TargetNotFoundError:
        _exit_account_not_found()
    typer.echo(f"Expiry set: {expiry or 'none'}")


@client_app.command("disable")
def client_disable(
    name: Annotated[str | None, typer.Option("--name")] = None,
    account_id: Annotated[str | None, typer.Option("--id")] = None,
    force: Annotated[bool, typer.Option("--force", help="Allow disabling the last admin.")] = False,
) -> None:
    """Disable an account."""
    from hsync_server.auth_store import ConflictError, TargetNotFoundError, get_auth_store

    aid = _resolve_account_id(name, account_id)
    store = get_auth_store()
    try:
        store.disable(aid, force=force)
    except TargetNotFoundError:
        _exit_account_not_found()
    except ConflictError as e:
        _fail(f"{e} (use --force to override)")
    typer.echo(f"Disabled: {aid}")


@client_app.command("enable")
def client_enable(
    name: Annotated[str | None, typer.Option("--name")] = None,
    account_id: Annotated[str | None, typer.Option("--id")] = None,
) -> None:
    """Enable a disabled account."""
    from hsync_server.auth_store import TargetNotFoundError, get_auth_store

    aid = _resolve_account_id(name, account_id)
    store = get_auth_store()
    try:
        store.enable(aid)
    except TargetNotFoundError:
        _exit_account_not_found()
    typer.echo(f"Enabled: {aid}")


@client_app.command("remove")
def client_remove(
    name: Annotated[str | None, typer.Option("--name")] = None,
    account_id: Annotated[str | None, typer.Option("--id")] = None,
    cascade: Annotated[bool, typer.Option("--cascade", help="Delete owned buckets.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Allow removing the last admin.")] = False,
) -> None:
    """Delete an account."""
    from hsync_server.auth_store import ConflictError, TargetNotFoundError, get_auth_store

    aid = _resolve_account_id(name, account_id)
    store = get_auth_store()
    try:
        store.delete_account(aid, cascade=cascade, force=force)
    except TargetNotFoundError:
        _exit_account_not_found()
    except ConflictError as e:
        _fail(str(e))
    typer.echo(f"Deleted: {aid}")


@bucket_cli_app.command("list")
def bucket_list() -> None:
    """List all buckets (FS ∪ membership)."""
    from hsync_server.auth_store import get_auth_store
    from hsync_server.config import get_auth_db_path, get_buckets_path

    store = get_auth_store()
    buckets = store.list_all_buckets()
    if not buckets:
        # Name both roots: an empty list is almost always a wrong data tree
        # (e.g. the conffile was not read), not an empty installation.
        typer.echo(f"(no buckets in {get_buckets_path()}, memberships in {get_auth_db_path()})")
        return
    for b in buckets:
        owner = b["owner"]
        owner_str = f"{owner['name']} ({owner['id']})" if owner else "(orphan)"
        members_str = ", ".join(m["name"] for m in b["members"]) or "(none)"
        disk = "on-disk" if b["on_disk"] else "ghost"
        typer.echo(f"{b['name']:20s}  {disk:8s}  owner={owner_str}  members=[{members_str}]")


@bucket_cli_app.command("create")
def bucket_create(
    bucket: Annotated[
        str,
        typer.Option("--bucket", help="Bucket name."),
    ],
) -> None:
    """Create a new bucket. The built-in admin account becomes its owner."""
    from hsync_server.auth_store import BUILTIN_ADMIN_ID, get_auth_store
    from hsync_server.bucket_provisioning import create_bucket
    from hsync_server.config import get_auth_db_path
    from hsync_server.exceptions import (
        ConflictError,
        DeleteError,
        InvalidBucketNameError,
    )

    # The owner row references the built-in admin, so the account must exist
    # in the database this command opened. It is created by the server's first
    # start: without it, creating the bucket would fail on the foreign key.
    if get_auth_store().get_account(BUILTIN_ADMIN_ID) is None:
        _fail(
            f"no built-in admin account in {get_auth_db_path()}: start the "
            "server once (systemctl start hsync-server) and run this as root so "
            "it reads the packaged conffile."
        )

    try:
        create_bucket(
            bucket,
            owner_account_id=BUILTIN_ADMIN_ID,
            owner_name="admin",
        )
    except (ConflictError, DeleteError, InvalidBucketNameError) as exc:
        _fail(str(exc))
    typer.echo(f"Bucket created: {bucket}")


@bucket_cli_app.command("delete")
def bucket_delete(
    bucket: Annotated[str, typer.Option("--bucket", help="Bucket name.")],
    db_only: Annotated[
        bool,
        typer.Option(
            "--db-only",
            help="Remove only the DB rows (cleanup of ghost buckets whose directory no longer exists).",
        ),
    ] = False,
) -> None:
    """Delete a bucket and all its contents."""
    from hsync_server.bucket_provisioning import delete_bucket
    from hsync_server.exceptions import BucketNotFoundError

    try:
        delete_bucket(bucket, delete_files=not db_only)
    except BucketNotFoundError as exc:
        _fail(str(exc))
    typer.echo(f"Bucket deleted: {bucket}")


@bucket_cli_app.command("grant")
def bucket_grant(
    bucket: Annotated[str, typer.Option("--bucket")],
    client: Annotated[str, typer.Option("--client", help="Account name or id.")],
) -> None:
    """Grant membership to an account on a bucket."""
    _require_valid_bucket(bucket)
    from hsync_server.auth_store import (
        BUILTIN_ADMIN_ID,
        ConflictError,
        ForbiddenError,
        get_auth_store,
    )

    store = get_auth_store()
    # CLI operates as admin (filesystem authority).
    target = _resolve_client_target(client)
    try:
        store.grant_member(bucket, target, BUILTIN_ADMIN_ID, caller_is_admin=True)
    except (ConflictError, ForbiddenError) as e:
        _fail(str(e))
    typer.echo(f"Granted: {target.name} → member of {bucket}")


@bucket_cli_app.command("revoke")
def bucket_revoke(
    bucket: Annotated[str, typer.Option("--bucket")],
    client: Annotated[str, typer.Option("--client", help="Account name or id.")],
) -> None:
    """Revoke membership from a bucket."""
    _require_valid_bucket(bucket)
    from hsync_server.auth_store import (
        BUILTIN_ADMIN_ID,
        ConflictError,
        ForbiddenError,
        TargetNotFoundError,
        get_auth_store,
    )

    store = get_auth_store()
    target = _resolve_client_target(client)
    try:
        store.revoke_member(bucket, target.id, BUILTIN_ADMIN_ID, caller_is_admin=True)
    except (ConflictError, ForbiddenError, TargetNotFoundError) as e:
        _fail(str(e))
    typer.echo(f"Revoked: {target.name} from {bucket}")


@bucket_cli_app.command("set-owner")
def bucket_set_owner(
    bucket: Annotated[str, typer.Option("--bucket")],
    client: Annotated[str, typer.Option("--client", help="Account name or id.")],
) -> None:
    """Set or transfer bucket ownership."""
    _require_valid_bucket(bucket)
    from pathlib import Path

    from hsync_server.auth_store import (
        BUILTIN_ADMIN_ID,
        ConflictError,
        ForbiddenError,
        get_auth_store,
    )
    from hsync_server.config import get_buckets_path

    store = get_auth_store()
    target = _resolve_client_target(client)

    bucket_dir = Path(get_buckets_path()) / bucket
    if not bucket_dir.exists():
        _fail("bucket directory does not exist")

    current_owner = store.get_owner(bucket)
    try:
        if current_owner is None:
            store.reclaim_orphan(bucket, target, caller_is_admin=True)
            action = "reclaimed"
        else:
            store.transfer_owner(bucket, target, BUILTIN_ADMIN_ID, caller_is_admin=True)
            action = "transferred"
    except (ConflictError, ForbiddenError) as e:
        _fail(str(e))
    typer.echo(f"Ownership {action}: {bucket} → {target.name}")


def _run_prune(
    prune_fn: Callable[..., list[Path]],
    noun: str,
    bucket: str | None,
    older_than_days: float,
    dry_run: bool,
) -> None:
    """Resolve the target root, run *prune_fn*, echo removals and the summary."""
    root = _resolve_bucket_root(bucket)
    removed = prune_fn(
        buckets_root=root,
        bucket=bucket,
        older_than_s=older_than_days * 86400.0,
        dry_run=dry_run,
    )
    for path in removed:
        typer.echo(str(path))
    verb = "Would delete" if dry_run else "Deleted"
    typer.echo(f"{verb} {len(removed)} {noun}")


@maintenance_app.command("prune-conflicts")
def maintenance_prune_conflicts(
    older_than_days: Annotated[
        float,
        typer.Option(
            "--older-than-days",
            help="Delete conflicted copies whose mtime is at least this many days old.",
            min=0.0,
        ),
    ],
    bucket: Annotated[
        str | None,
        typer.Option("--bucket", help="Restrict to one bucket (default: every bucket)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="List the targets without deleting anything."),
    ] = False,
) -> None:
    """Delete conflicted-copy siblings older than the given age (opt-in).

    Only files named by the canonical ``_conflicted_copy_<ts>_`` marker are
    eligible; every removal goes through the same state-consistent delete as the
    REST endpoint (tombstone, hash/version cleanup, directory prune).
    """
    from hsync_server.maintenance import prune_conflicted_copies

    _run_prune(prune_conflicted_copies, "conflicted copy/-ies", bucket, older_than_days, dry_run)


def _cli_parse_expiry(expires_at: str | None, valid_days: int | None) -> int | None:
    """Parse expires_at or valid_days into a Unix UTC timestamp."""
    from hsync_server.auth_store import parse_expiry

    try:
        return parse_expiry(expires_at, valid_days)
    except ValueError as e:
        _fail(str(e))


@maintenance_app.command("prune-backups")
def maintenance_prune_backups(
    older_than_days: Annotated[
        float,
        typer.Option(
            "--older-than-days",
            help="Delete overwrite snapshots whose mtime is at least this many days old.",
            min=0.0,
        ),
    ],
    bucket: Annotated[
        str | None,
        typer.Option("--bucket", help="Restrict to one bucket (default: every bucket)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="List the targets without deleting anything."),
    ] = False,
) -> None:
    """Delete leftover ``<path>.backup`` overwrite snapshots (opt-in).

    A snapshot whose primary file is missing is the last complete copy left by an
    interrupted publish, so it is kept; only the residue of a publish that did
    finish is removed.
    """
    from hsync_server.maintenance import prune_orphaned_backups

    _run_prune(prune_orphaned_backups, "overwrite snapshot(s)", bucket, older_than_days, dry_run)


@history_app.command("list")
def history_list(
    bucket: Annotated[
        str | None,
        typer.Option("--bucket", help="Restrict to one bucket (default: every bucket)."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """List the versions the server preserved, newest first."""
    import time

    from hsync_server import history

    if bucket is not None:
        _require_valid_bucket(bucket)
    items = [item for name in _history_scope(bucket) for item in history.entries(name)]
    items.sort(key=lambda item: (item.entry["recorded_at"], item.entry_id), reverse=True)
    if as_json:
        typer.echo(
            json.dumps(
                [
                    {
                        "entry_id": item.entry_id,
                        "bucket": item.entry["bucket"],
                        "path": item.entry["relpath"],
                        "size": item.entry["size"],
                        "recorded_at": item.entry["recorded_at"],
                        "reason": item.entry["reason"],
                        "cid": item.entry["cid"],
                    }
                    for item in items
                ],
                indent=2,
                sort_keys=True,
            )
        )
        return
    if not items:
        typer.echo("No preserved versions.")
        return
    for item in items:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(item.entry["recorded_at"]))
        typer.echo(
            f"{item.entry_id}  {when}  {item.entry['bucket']}  {item.entry['reason']:<9}  "
            f"{item.entry['size']:>10} B  {item.entry['relpath']}"
        )
    total = sum(item.entry["size"] for item in items)
    typer.echo(f"\n{len(items)} entr{'y' if len(items) == 1 else 'ies'}, {total} B.")


@history_app.command("prune")
def history_prune(
    bucket: Annotated[
        str | None,
        typer.Option("--bucket", help="Restrict to one bucket (default: every bucket)."),
    ] = None,
    older_than_days: Annotated[
        int | None,
        typer.Option(
            "--older-than-days",
            help="Delete entries older than this (default: the shared retention default).",
            min=0,
        ),
    ] = None,
    max_size_mb: Annotated[
        int | None,
        typer.Option(
            "--max-size",
            help="Byte budget in MB (0 = age bound only; default: the shared quota).",
            min=0,
            metavar="MB",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Report the targets without deleting anything."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Delete preserved versions past the retention window or the size budget.

    Age is the primary bound; the budget only reacts to a burst (a file rewritten
    repeatedly fits the window but not the disk).
    """
    from hsync_common.disk import BYTES_PER_MB

    from hsync_server import history
    from hsync_server.history_maintenance import PruneBounds, default_bounds, prune_now

    if bucket is not None:
        _require_valid_bucket(bucket)
    defaults = default_bounds()
    bounds = PruneBounds(
        retention_days=defaults.retention_days if older_than_days is None else older_than_days,
        max_bytes=(
            defaults.max_bytes if max_size_mb is None else max_size_mb * BYTES_PER_MB or None
        ),
    )
    report = prune_now(bounds, bucket=bucket, dry_run=dry_run)
    if as_json:
        typer.echo(
            json.dumps(
                {"removed": report.removed, "freed": report.freed, "dry_run": dry_run},
                indent=2,
                sort_keys=True,
            )
        )
        return
    verb = "Would remove" if dry_run else "Removed"
    typer.echo(
        f"{verb} {report.removed} preserved version(s), {report.freed} B "
        f"(store now {history.storage_bytes(bucket)} B)."
    )


@history_app.command("restore")
def history_restore(
    entry_id: Annotated[str, typer.Argument(help="Entry id, as printed by ``history list``.")],
    bucket: Annotated[
        str,
        typer.Option("--bucket", help="Bucket the entry belongs to."),
    ],
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite",
            help="Replace a file that is already at that path (it is preserved first).",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Put a preserved version back at its path.

    The restored file becomes the server's current version: the deletion marker is
    cleared and a new version is recorded, so peers pick it up on their next cycle
    (a local command broadcasts no live event). The entry itself is kept.
    """
    from hsync_server.config import get_buckets_path
    from hsync_server.maintenance import RestoreStatus, restore_entry

    _require_valid_bucket(bucket)
    bucket_dir = Path(get_buckets_path()) / bucket
    if not bucket_dir.is_dir():
        _fail(f"bucket does not exist: {bucket}")

    outcome = restore_entry(bucket, entry_id, bucket_dir=str(bucket_dir), overwrite=overwrite)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "status": outcome.status.value,
                    "path": outcome.relpath,
                    "file": outcome.abs_path,
                    "size": outcome.size,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return
    if outcome.status is RestoreStatus.RESTORED:
        typer.echo(f"Restored {outcome.relpath} ({outcome.size} B).")
        return
    if outcome.status is RestoreStatus.UNCHANGED:
        typer.echo(f"{outcome.relpath} already holds these bytes.")
        return
    if outcome.status is RestoreStatus.CONFLICT:
        _fail(f"{outcome.relpath} exists; pass --overwrite to replace it.")
    if outcome.status is RestoreStatus.DAMAGED:
        _fail(f"the preserved copy of {outcome.relpath} does not match its record.")
    if outcome.status is RestoreStatus.MISSING:
        _fail(f"no usable history entry {entry_id} in bucket {bucket}.")
    _fail(f"could not write {outcome.relpath}")


def _history_scope(bucket: str | None) -> list[str]:
    """Buckets the history commands operate on: the requested one, or all."""
    from hsync_server import history

    return [bucket] if bucket is not None else history.buckets()


if __name__ == "__main__":
    run()

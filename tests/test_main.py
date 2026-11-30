"""Tests for the CLI entrypoint (hsync_server.__main__)."""

import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hsync_server import __main__ as cli
from hsync_server import config as server_config
from hsync_server import main as app_main
from hsync_server.constants import HSYNC_VERSION

runner = CliRunner()


def _patches(*, reload: bool, workers: int):
    """Common patch context for invoking main() without starting a server."""
    return (
        patch.object(cli.uvicorn, "run"),
        patch.object(cli, "setup_logging", return_value=MagicMock()),
        patch.object(cli, "get_ssl_config", return_value={}),
        patch.object(cli, "get_reload", return_value=reload),
        patch.object(cli, "get_workers", return_value=workers),
    )


class TestWorkersReloadParity:
    def test_workers_honored_when_reload_off(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=3)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["reload"] is False
        assert kwargs["workers"] == 3

    def test_workers_forced_none_when_reload_on(self):
        """reload and workers>1 are mutually exclusive in uvicorn."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=True, workers=4)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["reload"] is True
        assert kwargs["workers"] is None


class TestStartupOptions:
    def test_custom_port_passed_to_uvicorn(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--port", "9123"])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["port"] == 9123

    def test_default_host_is_loopback(self):
        """Exposing the API on a routable interface is an explicit decision."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "127.0.0.1"

    def test_custom_host_passed_to_uvicorn(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "127.0.0.1"])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "127.0.0.1"

    def test_host_port_shorthand_sets_host_and_port(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "127.0.0.1:9124"])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 9124

    def test_ipv6_host_is_passed_unbracketed(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "[::1]:9124"])
        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "::1"
        assert kwargs["port"] == 9124

    def test_host_port_and_port_flag_are_mutually_exclusive(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "127.0.0.1:9124", "--port", "9124"])
        assert result.exit_code != 0
        assert "not both" in result.output
        mock_run.assert_not_called()

    def test_ssl_enabled_branch(self):
        run_p, log_p, _, reload_p, workers_p = _patches(reload=False, workers=1)
        with (
            run_p as mock_run,
            log_p,
            patch.object(cli, "get_ssl_config", return_value={"ssl_certfile": "/c.pem"}),
            reload_p,
            workers_p,
        ):
            result = runner.invoke(cli.app, ["--ssl"])
        assert result.exit_code == 0
        mock_run.assert_called_once()

    def test_ssl_disabled_warning_mentions_https_only_clients(self):
        """The warning must say clients cannot connect without TLS or a proxy."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p, log_p as mock_log, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 0
        warnings = [call.args[0] for call in mock_log.return_value.warning.call_args_list]
        assert any("https://" in message for message in warnings)

    def test_uvicorn_server_header_disabled(self):
        """uvicorn must not stamp ``Server: uvicorn`` on responses."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["server_header"] is False

    def test_docs_on_public_bind_warns(self):
        """API docs on a wildcard bind map the whole API to a remote caller."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with (
            run_p,
            log_p as mock_log,
            ssl_p,
            reload_p,
            workers_p,
            patch.object(cli, "get_allow_plaintext", return_value=True),
            patch.object(cli, "get_settings", return_value=MagicMock(enable_docs=True)),
        ):
            result = runner.invoke(cli.app, ["--host", "0.0.0.0"])

        assert result.exit_code == 0
        warnings = [call.args[0] for call in mock_log.return_value.warning.call_args_list]
        assert any("HSYNC_ENABLE_DOCS" in message for message in warnings)

    def test_docs_on_loopback_bind_does_not_warn(self):
        """A loopback-only bind keeps the docs warning silent."""
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with (
            run_p,
            log_p as mock_log,
            ssl_p,
            reload_p,
            workers_p,
            patch.object(cli, "get_settings", return_value=MagicMock(enable_docs=True)),
        ):
            result = runner.invoke(cli.app, ["--host", "127.0.0.1"])

        assert result.exit_code == 0
        warnings = [call.args[0] for call in mock_log.return_value.warning.call_args_list]
        assert not any("HSYNC_ENABLE_DOCS" in message for message in warnings)


class TestPlaintextExposureGuard:
    """A cleartext API on a routable interface is refused unless opted in."""

    def test_plaintext_on_wildcard_bind_is_refused(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "0.0.0.0"])

        assert result.exit_code == 1
        output = result.output + result.stderr
        assert "refusing to serve plaintext" in output
        assert "HSYNC_ALLOW_PLAINTEXT" in output
        mock_run.assert_not_called()

    def test_plaintext_on_wildcard_bind_is_allowed_with_the_opt_in(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with (
            run_p as mock_run,
            log_p,
            ssl_p,
            reload_p,
            workers_p,
            patch.object(cli, "get_allow_plaintext", return_value=True),
        ):
            result = runner.invoke(cli.app, ["--host", "0.0.0.0"])

        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "0.0.0.0"

    def test_tls_on_wildcard_bind_is_allowed(self):
        run_p, log_p, _, reload_p, workers_p = _patches(reload=False, workers=1)
        with (
            run_p as mock_run,
            log_p,
            patch.object(cli, "get_ssl_config", return_value={"ssl_certfile": "/c.pem"}),
            reload_p,
            workers_p,
        ):
            result = runner.invoke(cli.app, ["--host", "0.0.0.0", "--ssl"])

        assert result.exit_code == 0
        mock_run.assert_called_once()

    def test_plaintext_on_loopback_is_allowed(self):
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, ["--host", "127.0.0.1"])

        assert result.exit_code == 0
        mock_run.assert_called_once()

    def test_env_host_and_opt_in_are_honored(self, monkeypatch):
        """``HSYNC_HOST``/``HSYNC_ALLOW_PLAINTEXT`` configure the same decision."""
        monkeypatch.setenv("HSYNC_HOST", "0.0.0.0")
        monkeypatch.setenv("HSYNC_ALLOW_PLAINTEXT", "true")
        server_config.get_settings.cache_clear()
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)
        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 0
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "0.0.0.0"


class TestLoopbackHostDetection:
    """``_is_loopback_host`` decides whether the docs warning applies."""

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("127.0.0.1", True),
            ("127.5.6.7", True),
            ("::1", True),
            ("[::1]", True),
            ("localhost", True),
            ("LOCALHOST", True),
            ("0.0.0.0", False),
            ("::", False),
            ("192.168.1.10", False),
            ("example.com", False),
        ],
    )
    def test_is_loopback_host(self, host, expected):
        assert cli._is_loopback_host(host) is expected


class TestVersionAndEnvFile:
    def test_console_script_targets_typer_app_wrapper(self):
        """The installed console script must invoke Typer, not the command body directly."""
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text())
        assert data["project"]["scripts"]["hsync-server"] == "hsync_server.__main__:run"

    def test_version_flag(self):
        result = runner.invoke(cli.app, ["--version"])
        assert result.exit_code == 0
        assert HSYNC_VERSION in result.stdout

    def test_missing_env_file_exits_with_error(self):
        result = runner.invoke(cli.app, ["--env-file", "/no/such/file.env"])
        assert result.exit_code == 1

    def test_invalid_log_level_rejected(self):
        result = runner.invoke(cli.app, ["--log-level", "bogus"])
        assert result.exit_code != 0


class TestStartupFailures:
    """Startup configuration errors are reported as one actionable line."""

    def test_unwritable_log_file_exits_with_actionable_error(self, monkeypatch, tmp_path):
        """A log file the service user cannot write must not raise a traceback."""
        log_file = str(tmp_path / "hsync-server.log")
        monkeypatch.setattr(server_config, "get_log_file", lambda: log_file)
        monkeypatch.setattr(
            cli,
            "setup_logging",
            MagicMock(side_effect=PermissionError(13, "Permission denied")),
        )
        run_p, _log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)

        with run_p as mock_run, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 1
        output = result.output + result.stderr
        assert log_file in output
        assert "writable" in output
        mock_run.assert_not_called()


class TestPackagedConfig:
    """A frozen install reads its own conffile and rejects an unusable storage root."""

    def test_frozen_build_loads_the_packaged_conffile(self, monkeypatch, tmp_path):
        conffile = tmp_path / "hsync-server.conf"
        conffile.write_text("HSYNC_SSL_CERT_DIR=/srv/hsync/certs\n")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(cli, "SYSTEM_CONFIG_FILE", str(conffile))
        monkeypatch.delenv("HSYNC_SSL_CERT_DIR", raising=False)

        loaded = cli._load_system_env_file()

        assert loaded == conffile
        assert os.environ["HSYNC_SSL_CERT_DIR"] == "/srv/hsync/certs"

    def test_source_run_ignores_the_packaged_conffile(self, monkeypatch, tmp_path):
        """A checkout must keep its own HSYNC_* values, not a host install's."""
        conffile = tmp_path / "hsync-server.conf"
        conffile.write_text("HSYNC_SSL_CERT_DIR=/srv/hsync/certs\n")
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setattr(cli, "SYSTEM_CONFIG_FILE", str(conffile))
        monkeypatch.delenv("HSYNC_SSL_CERT_DIR", raising=False)

        assert cli._load_system_env_file() is None
        assert "HSYNC_SSL_CERT_DIR" not in os.environ

    def test_absent_packaged_conffile_is_not_an_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(cli, "SYSTEM_CONFIG_FILE", str(tmp_path / "absent.conf"))

        assert cli._load_system_env_file() is None

    def test_unreadable_packaged_conffile_propagates_permission_error(self, monkeypatch, tmp_path):
        """An unreadable conffile must not silently fall back to the defaults."""
        conffile = tmp_path / "hsync-server.conf"
        conffile.write_text("HSYNC_TZ=Europe/Rome\n")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(cli, "SYSTEM_CONFIG_FILE", str(conffile))
        monkeypatch.setattr(
            cli,
            "load_env_file",
            MagicMock(side_effect=PermissionError(13, "Permission denied")),
        )

        with pytest.raises(PermissionError):
            cli._load_system_env_file()

    def test_unreadable_conffile_exits_instead_of_using_other_defaults(self, monkeypatch, tmp_path):
        """Running as a user that cannot read the conffile is a hard error."""
        monkeypatch.delenv("HSYNC_BUCKETS", raising=False)
        monkeypatch.delenv("HSYNC_STATE_DIR", raising=False)
        conffile = str(tmp_path / "hsync-server.conf")
        monkeypatch.setattr(cli, "SYSTEM_CONFIG_FILE", conffile)
        monkeypatch.setattr(
            cli,
            "_load_system_env_file",
            MagicMock(side_effect=PermissionError(13, "Permission denied")),
        )
        run_p, _log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)

        with run_p as mock_run, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 1
        output = result.output + result.stderr
        assert conffile in output
        assert "--env-file" in output
        mock_run.assert_not_called()

    def test_unreadable_conffile_is_tolerated_when_systemd_injected_the_config(
        self, monkeypatch, tmp_path
    ):
        """The packaged unit runs as _hsync-server; systemd injects the conffile.

        Re-reading the root-only file from the daemon cannot succeed, but the
        configuration already arrived through ``EnvironmentFile=``, so the failed
        self-read must not abort the service.
        """
        monkeypatch.setenv("HSYNC_BUCKETS", str(tmp_path))
        monkeypatch.setenv("HSYNC_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(
            cli,
            "_load_system_env_file",
            MagicMock(side_effect=PermissionError(13, "Permission denied")),
        )
        monkeypatch.setattr(server_config, "get_buckets_path", lambda: str(tmp_path))
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)

        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert "permission denied" not in (result.output + result.stderr).lower()
        mock_run.assert_called_once()

    def test_env_file_flag_applies_to_subcommands_and_skips_the_conffile(
        self, monkeypatch, tmp_path
    ):
        env_file = tmp_path / "custom.env"
        env_file.write_text("HSYNC_TZ=Europe/Rome\n")
        monkeypatch.delenv("HSYNC_TZ", raising=False)
        monkeypatch.setattr(cli, "_load_system_env_file", MagicMock())

        runner.invoke(cli.app, ["--env-file", str(env_file), "admin", "tls", "fingerprint"])

        assert os.environ["HSYNC_TZ"] == "Europe/Rome"
        cli._load_system_env_file.assert_not_called()

    def test_missing_buckets_dir_exits_with_actionable_error(self, monkeypatch, tmp_path):
        """No lifespan traceback: the storage root is validated before uvicorn runs."""
        missing = str(tmp_path / "absent-buckets")
        monkeypatch.setattr(server_config, "get_buckets_path", lambda: missing)
        run_p, log_p, ssl_p, reload_p, workers_p = _patches(reload=False, workers=1)

        with run_p as mock_run, log_p, ssl_p, reload_p, workers_p:
            result = runner.invoke(cli.app, [])

        assert result.exit_code == 1
        output = result.output + result.stderr
        assert "buckets directory not found" in output
        assert "HSYNC_BUCKETS" in output
        mock_run.assert_not_called()


class TestAdminClientCli:
    def test_client_list_empty_names_the_auth_db(self, monkeypatch):
        """An empty list must show which database it read."""
        from hsync_server.auth_store import get_auth_store
        from hsync_server.config import get_auth_db_path

        monkeypatch.setattr(get_auth_store(), "list_accounts", lambda: [])

        result = runner.invoke(cli.app, ["admin", "client", "list"])

        assert result.exit_code == 0
        assert "(no accounts in " in result.stdout
        assert get_auth_db_path() in result.stdout


class TestAdminBucketCli:
    def test_bucket_list_empty_names_both_data_roots(self):
        """An empty list must show which roots it read (wrong-tree detection)."""
        from hsync_server.config import get_auth_db_path, get_buckets_path

        result = runner.invoke(cli.app, ["admin", "bucket", "list"])

        assert result.exit_code == 0
        assert "(no buckets in " in result.stdout
        assert get_buckets_path() in result.stdout
        assert get_auth_db_path() in result.stdout

    def test_bucket_create_requires_the_builtin_admin(self, monkeypatch):
        """Without the admin row the FK would fail: report it instead."""
        from pathlib import Path

        from hsync_server.auth_store import get_auth_store
        from hsync_server.config import get_buckets_path

        monkeypatch.setattr(get_auth_store(), "get_account", lambda account_id: None)

        result = runner.invoke(cli.app, ["admin", "bucket", "create", "--bucket", "photos"])

        assert result.exit_code == 1
        assert "no built-in admin account" in (result.output + result.stderr)
        assert not (Path(get_buckets_path()) / "photos").exists()

    def test_bucket_create_creates_directory_and_owner(self):
        """`admin bucket create` creates the bucket dir and assigns the owner."""
        from hsync_server.auth_store import BUILTIN_ADMIN_ID, get_auth_store
        from hsync_server.config import get_buckets_path

        result = runner.invoke(cli.app, ["admin", "bucket", "create", "--bucket", "photos"])
        assert result.exit_code == 0, result.output
        assert "Bucket created: photos" in result.stdout

        from pathlib import Path

        assert (Path(get_buckets_path()) / "photos").is_dir()
        store = get_auth_store()
        assert store.get_owner("photos").id == BUILTIN_ADMIN_ID  # type: ignore[union-attr]

    def test_bucket_create_duplicate_fails(self):
        """Creating an existing bucket fails with exit code 1."""
        runner.invoke(cli.app, ["admin", "bucket", "create", "--bucket", "photos"])
        result = runner.invoke(cli.app, ["admin", "bucket", "create", "--bucket", "photos"])
        assert result.exit_code == 1
        assert "Error:" in result.output

    def test_bucket_delete_removes_directory_and_rows(self):
        """`admin bucket delete` removes the bucket dir and its DB rows."""
        from pathlib import Path

        from hsync_server.auth_store import get_auth_store
        from hsync_server.config import get_buckets_path

        runner.invoke(cli.app, ["admin", "bucket", "create", "--bucket", "photos"])
        result = runner.invoke(cli.app, ["admin", "bucket", "delete", "--bucket", "photos"])
        assert result.exit_code == 0, result.output
        assert "Bucket deleted: photos" in result.stdout

        assert not (Path(get_buckets_path()) / "photos").exists()
        store = get_auth_store()
        assert store.get_owner("photos") is None

    def test_bucket_delete_missing_fails(self):
        """Deleting a non-existent bucket fails with exit code 1."""
        result = runner.invoke(cli.app, ["admin", "bucket", "delete", "--bucket", "nope"])
        assert result.exit_code == 1
        assert "Error:" in result.output

    def test_bucket_delete_db_only_removes_db_rows_without_dir(self):
        """`--db-only` removes the DB rows of a ghost bucket (no dir on disk)."""
        import sqlite3

        from hsync_server.auth_store import get_auth_store
        from hsync_server.config import get_auth_db_path

        # Simulate a "ghost" bucket: DB rows exist, directory does not.
        store = get_auth_store()
        with store._lock:
            store._begin()
            store.conn.execute(
                "INSERT INTO bucket_members (bucket, client_id, role) VALUES (?, ?, 'owner')",
                ("ghostbucket", "HsyncAdminBuiltinId01"),
            )
            store._commit()

        result = runner.invoke(
            cli.app, ["admin", "bucket", "delete", "--bucket", "ghostbucket", "--db-only"]
        )
        assert result.exit_code == 0, result.output
        assert "Bucket deleted: ghostbucket" in result.stdout

        # ``with sqlite3.connect(...)`` only commits/rolls back; it never closes
        # the handle, so the connection must be closed explicitly.
        conn = sqlite3.connect(get_auth_db_path())
        try:
            row = conn.execute(
                "SELECT 1 FROM bucket_members WHERE bucket = ?", ("ghostbucket",)
            ).fetchone()
        finally:
            conn.close()
        assert row is None

    def test_bucket_delete_without_db_only_fails_on_ghost(self):
        """Plain delete keeps rejecting ghosts with exit code 1 (REST parity)."""
        result = runner.invoke(cli.app, ["admin", "bucket", "delete", "--bucket", "ghostbucket"])
        assert result.exit_code == 1
        assert "Error:" in result.output

    def test_bucket_grant_rejects_invalid_name(self):
        """Membership commands validate the bucket before touching the DB."""
        result = runner.invoke(
            cli.app,
            ["admin", "bucket", "grant", "--bucket", "../etc", "--client", "admin"],
        )
        assert result.exit_code == 1
        assert "invalid bucket name" in result.output

    def test_bucket_revoke_rejects_invalid_name(self):
        result = runner.invoke(
            cli.app,
            ["admin", "bucket", "revoke", "--bucket", "../etc", "--client", "admin"],
        )
        assert result.exit_code == 1
        assert "invalid bucket name" in result.output

    def test_bucket_set_owner_rejects_invalid_name(self):
        """set-owner must not use an unvalidated name as a filesystem path."""
        result = runner.invoke(
            cli.app,
            ["admin", "bucket", "set-owner", "--bucket", "../etc", "--client", "admin"],
        )
        assert result.exit_code == 1
        assert "invalid bucket name" in result.output


class TestCorsConfiguration:
    """CORS is only attached for an explicit allow-list, without credentials."""

    @staticmethod
    def _app(origins: list[str]) -> FastAPI:
        app = FastAPI()
        app_main.configure_cors(app, enabled=True, origins=origins)

        @app.get("/x")
        async def _x():
            return {"ok": True}

        return app

    def test_preflight_allows_configured_origin_and_patch(self):
        client = TestClient(self._app(["https://app.example"]))
        response = client.options(
            "/x",
            headers={
                "Origin": "https://app.example",
                "Access-Control-Request-Method": "PATCH",
                "Access-Control-Request-Headers": "authorization,x-protocol-version",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "https://app.example"
        assert "access-control-allow-credentials" not in response.headers
        assert "PATCH" in response.headers["access-control-allow-methods"]

    def test_preflight_rejects_unknown_origin(self):
        client = TestClient(self._app(["https://app.example"]))
        response = client.options(
            "/x",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 400

    def test_enabled_without_origins_adds_no_cors(self):
        app = FastAPI()
        app_main.configure_cors(app, enabled=True, origins=[])

        @app.get("/x")
        async def _x():
            return {"ok": True}

        response = TestClient(app).get("/x", headers={"Origin": "https://evil.example"})
        assert response.status_code == 200
        assert "access-control-allow-origin" not in response.headers

    def test_disabled_adds_no_cors(self):
        app = FastAPI()
        app_main.configure_cors(app, enabled=False, origins=["https://app.example"])

        @app.get("/x")
        async def _x():
            return {"ok": True}

        response = TestClient(app).get("/x", headers={"Origin": "https://app.example"})
        assert "access-control-allow-origin" not in response.headers


class TestNoRealRepoStateIsolation:
    def test_real_state_lies_outside_tmp_fixtures(self, tmp_path):
        """The repo's real state/buckets dirs are never the tmp isolation dirs."""
        from tests.conftest import _REAL_BUCKETS_DIR, _REAL_STATE_DIR

        db_path = str(_REAL_STATE_DIR / "server")
        assert tmp_path not in _REAL_STATE_DIR.parents
        assert _REAL_STATE_DIR.is_dir() or not _REAL_STATE_DIR.exists()
        assert _REAL_BUCKETS_DIR.is_dir() or not _REAL_BUCKETS_DIR.exists()
        assert len(db_path) > 0


class TestFastApiApplication:
    def test_files_package_reexports_endpoint_functions(self):
        """The files package exports endpoint functions used by compatibility imports."""
        from hsync_server.api import files
        from hsync_server.api.files.delete import delete_file
        from hsync_server.api.files.download import download_file
        from hsync_server.api.files.list import get_files, get_tombstones, get_upload_status
        from hsync_server.api.files.upload import upload_file

        assert files.upload_file is upload_file
        assert files.download_file is download_file
        assert files.get_files is get_files
        assert files.get_tombstones is get_tombstones
        assert files.get_upload_status is get_upload_status
        assert files.delete_file is delete_file

    @pytest.mark.asyncio
    async def test_lifespan_preloads_hashes_from_configured_bucket_path(
        self, tmp_path, monkeypatch
    ):
        """Lifespan creates the built-in admin and preloads hashes from the bucket path."""
        from hsync_common.models.sqlstore import reset_state_db_cache

        from hsync_server import main as app_main
        from hsync_server.auth_store import reset_auth_cache

        calls = {}

        def fake_set_sha256_hashes(path: str) -> int:
            calls["path"] = path
            return 3

        monkeypatch.setattr(app_main, "get_buckets_path", lambda: str(tmp_path))
        monkeypatch.setattr(app_main, "set_sha256_hashes", fake_set_sha256_hashes)
        monkeypatch.setattr("hsync_server.config.get_state_dir", lambda: str(tmp_path / "_state"))
        reset_auth_cache()
        reset_state_db_cache()

        try:
            async with app_main.lifespan(FastAPI()):
                assert calls["path"] == str(tmp_path)
        finally:
            reset_auth_cache()
            reset_state_db_cache()


class TestTlsFingerprint:
    """`hsync-server admin tls fingerprint` prints the persisted server pin."""

    def test_prints_the_certificate_fingerprint(self, tmp_path, monkeypatch):
        from hsync_common.ssl_utils import fingerprint_from_der

        from hsync_server import config as server_config
        from hsync_server.ssl_utils import ensure_certificates

        cert_path, _ = ensure_certificates(str(tmp_path))
        monkeypatch.setattr(server_config, "get_ssl_enabled", lambda: True)
        monkeypatch.setattr(server_config, "get_ssl_certfile", lambda: "")
        monkeypatch.setattr(server_config, "get_ssl_cert_dir", lambda: str(tmp_path))

        result = runner.invoke(cli.app, ["admin", "tls", "fingerprint"])
        assert result.exit_code == 0, result.output
        import ssl as ssl_module

        with open(cert_path, encoding="ascii") as cert_file:
            expected = fingerprint_from_der(ssl_module.PEM_cert_to_DER_cert(cert_file.read()))
        assert result.output.strip() == f"sha256:{expected}"

    def test_json_output(self, tmp_path, monkeypatch):
        import json as json_module

        from hsync_server import config as server_config
        from hsync_server.ssl_utils import ensure_certificates

        ensure_certificates(str(tmp_path))
        monkeypatch.setattr(server_config, "get_ssl_enabled", lambda: True)
        monkeypatch.setattr(server_config, "get_ssl_certfile", lambda: "")
        monkeypatch.setattr(server_config, "get_ssl_cert_dir", lambda: str(tmp_path))

        result = runner.invoke(cli.app, ["admin", "tls", "fingerprint", "--json"])
        assert result.exit_code == 0, result.output
        payload = json_module.loads(result.output)
        assert payload["fingerprint"].startswith("sha256:")
        assert payload["certificate"].endswith("server.crt")

    def test_rotate_changes_the_fingerprint(self, tmp_path, monkeypatch):
        from hsync_server import config as server_config
        from hsync_server.ssl_utils import ensure_certificates

        ensure_certificates(str(tmp_path))
        monkeypatch.setattr(server_config, "get_ssl_enabled", lambda: True)
        monkeypatch.setattr(server_config, "get_ssl_certfile", lambda: "")
        monkeypatch.setattr(server_config, "get_ssl_keyfile", lambda: "")
        monkeypatch.setattr(server_config, "get_ssl_cert_dir", lambda: str(tmp_path))

        before = runner.invoke(cli.app, ["admin", "tls", "fingerprint"])
        assert before.exit_code == 0, before.output

        result = runner.invoke(cli.app, ["admin", "tls", "rotate"])
        assert result.exit_code == 0, result.output
        assert "New fingerprint: sha256:" in result.output

        # The command reports a verified, freshly parsed pair: the printed
        # fingerprint must be the one on disk and the key must match its cert.
        from hsync_common.ssl_utils import (
            compute_cert_fingerprint,
            load_pem_certificate_and_key,
            verify_keypair_matches,
        )

        certificate, private_key = load_pem_certificate_and_key(
            tmp_path / "server.crt", tmp_path / "server.key"
        )
        verify_keypair_matches(certificate, private_key, who="server TLS certificate")
        assert f"sha256:{compute_cert_fingerprint(certificate)}" in result.output
        # A running server keeps serving the certificate loaded at startup, so the
        # command must state the apply step.
        assert "Restart the service" in result.output

        after = runner.invoke(cli.app, ["admin", "tls", "fingerprint"])
        assert after.exit_code == 0, after.output
        assert after.output.strip() != before.output.strip()

    def test_tls_disabled_exits_with_error(self, monkeypatch):
        from hsync_server import config as server_config

        monkeypatch.setattr(server_config, "get_ssl_enabled", lambda: False)
        result = runner.invoke(cli.app, ["admin", "tls", "fingerprint"])
        assert result.exit_code == 1
        assert "TLS is disabled" in result.output


class TestAtexitWiring:
    def test_run_registers_the_state_close_for_non_lifespan_paths(self):
        """The admin subcommands never enter the lifespan, so ``run`` closes via atexit."""
        with (
            patch.object(cli, "app") as mock_app,
            patch.object(cli.atexit, "register") as mock_register,
        ):
            cli.run()

        mock_app.assert_called_once_with()
        mock_register.assert_called_once_with(cli.close_shared_state)

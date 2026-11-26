"""Tests for single-instance system ACS paths, anchor locking, and legacy conflict cleanup."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from runtime.system_install import (
    ANCHOR_SCHEMA_VERSION,
    SingleInstanceConflictError,
    SystemAcsAnchor,
    detect_legacy_conflicts,
    doctor_report,
    main as system_install_main,
    read_service_anchor,
    resolve_canonical_paths,
    uninstall_legacy_installations,
    write_service_anchor,
)


def test_resolve_canonical_paths_windows_and_posix(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_app = tmp_path / "LocalAppData"

    win_paths = resolve_canonical_paths(
        platform_name="win32",
        home_dir=home,
        local_app_data=local_app,
        env={},
    )
    assert win_paths.platform_mode == "windows-native"
    assert win_paths.install_root == local_app / "ACS"
    assert win_paths.data_root == local_app / "ACS" / "data"
    assert win_paths.anchor_file == home / ".acs" / "service.json"

    posix_paths = resolve_canonical_paths(
        platform_name="linux",
        home_dir=home,
        env={},
    )
    assert posix_paths.platform_mode == "posix-native"
    assert posix_paths.install_root == home / ".local" / "share" / "acs"
    assert posix_paths.data_root == home / ".local" / "share" / "acs" / "data"
    assert posix_paths.anchor_file == home / ".acs" / "service.json"


def test_single_active_anchor_roundtrip_and_conflict_guard(tmp_path: Path) -> None:
    home = tmp_path / "home"
    install_a = tmp_path / "LocalAppData" / "ACS"
    install_b = tmp_path / "Other" / "ACS"

    anchor_a = SystemAcsAnchor(
        install_id="inst-1",
        acs_version="2.4.0",
        platform_mode="windows-native",
        install_root=str(install_a),
        data_root=str(install_a / "data"),
        endpoint="http://127.0.0.1:61234",
        mcp_url="http://127.0.0.1:61234/mcp",
        pid=4321,
        owner_identity={"provider": "local-account", "account_ref": "acct-01", "namespace": "personal"},
    )
    written_path = write_service_anchor(anchor_a, home_dir=home, is_pid_alive=lambda _pid: True)
    assert written_path == home / ".acs" / "service.json"

    loaded = read_service_anchor(home_dir=home)
    assert loaded is not None
    assert loaded.schema_version == ANCHOR_SCHEMA_VERSION
    assert loaded.owner_identity == {
        "provider": "local-account",
        "account_ref": "acct-01",
        "namespace": "personal",
    }

    # Same install_root updates cleanly in place.
    updated_same_root = SystemAcsAnchor(
        install_id="inst-1",
        acs_version="2.4.1",
        platform_mode="windows-native",
        install_root=str(install_a),
        data_root=str(install_a / "data"),
        endpoint="http://127.0.0.1:61235",
        mcp_url="http://127.0.0.1:61235/mcp",
        pid=5432,
        owner_identity=None,
    )
    write_service_anchor(updated_same_root, home_dir=home, is_pid_alive=lambda _pid: True)
    assert read_service_anchor(home_dir=home).endpoint == "http://127.0.0.1:61235"

    # Different install_root is rejected unless allow_replace=True.
    anchor_b = SystemAcsAnchor(
        install_id="inst-2",
        acs_version="2.4.0",
        platform_mode="windows-native",
        install_root=str(install_b),
        data_root=str(install_b / "data"),
        endpoint="http://127.0.0.1:61999",
        mcp_url="http://127.0.0.1:61999/mcp",
        pid=9999,
    )
    with pytest.raises(SingleInstanceConflictError):
        write_service_anchor(anchor_b, home_dir=home, is_pid_alive=lambda _pid: True)

    write_service_anchor(anchor_b, home_dir=home, allow_replace=True, is_pid_alive=lambda _pid: False)
    assert read_service_anchor(home_dir=home).install_root == str(install_b)


def test_detect_and_uninstall_legacy_conflicts_with_backup(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_app = tmp_path / "LocalAppData"
    app_data = tmp_path / "Roaming"

    # Canonical shared anchor.
    canonical_root = local_app / "ACS"
    write_service_anchor(
        SystemAcsAnchor(
            install_id="canonical",
            acs_version="2.4.0",
            platform_mode="windows-native" if sys.platform == "win32" else "posix-native",
            install_root=str(canonical_root),
            data_root=str(canonical_root / "data"),
            endpoint="http://127.0.0.1:60241",
            mcp_url="http://127.0.0.1:60241/mcp",
            pid=None,
        ),
        home_dir=home,
    )

    # 1. Legacy WSL startup dir
    wsl_dir = home / ".agent-collaboration" / "startup" / "abc"
    wsl_dir.mkdir(parents=True)
    (wsl_dir / "runner.pid").write_text("10100", encoding="utf-8")

    # 2. Legacy Porpita private directory
    porpita_private = app_data / "Porpita" / "porpita" / "acs"
    porpita_private.mkdir(parents=True)
    (porpita_private / "agent-identities.json").write_text('{"s1": {"name": "Codex"}}\n', encoding="utf-8")
    (porpita_private / "installation.json").write_text('{"acs_version": "2.3.2"}\n', encoding="utf-8")

    # 3. Codex config with stale legacy entries + canonical entry + unrelated server
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(
        'model = "gpt-6.2-sol"\n\n'
        '[mcp_servers.agent_collaboration]\nurl = "http://127.0.0.1:49999/mcp"\n\n'
        '[mcp_servers.acs]\nurl = "http://127.0.0.1:60241/mcp"\n\n'
        '[mcp_servers.context7]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    # 4. OpenCode JSONC config with legacy porpita_acs + unrelated server
    oc_dir = home / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    oc_cfg = oc_dir / "opencode.jsonc"
    oc_cfg.write_text(
        '{\n  // user comment\n  "mcp": {\n'
        '    "porpita_acs": {"url": "http://127.0.0.1:60241/mcp"},\n'
        '    "acs": {"url": "http://127.0.0.1:60241/mcp"},\n'
        '    "github": {"url": "https://example.invalid"}\n  }\n}\n',
        encoding="utf-8",
    )

    conflicts = detect_legacy_conflicts(
        home_dir=home,
        local_app_data=local_app,
        app_data=app_data,
        platform_name="win32",
        env={"XDG_CONFIG_HOME": ""},
    )
    kinds = {item.kind: item for item in conflicts}
    assert set(kinds) == {"wsl_startup", "porpita_private_acs", "codex_mcp", "opencode_mcp"}
    assert kinds["codex_mcp"].server_names == ("agent_collaboration",)
    assert kinds["opencode_mcp"].server_names == ("porpita_acs",)

    # Dry-run leaves everything untouched.
    export_dir = tmp_path / "export"
    dry_report = uninstall_legacy_installations(conflicts, export_dir=export_dir, dry_run=True)
    assert dry_report["dry_run"] is True
    assert porpita_private.exists()
    assert wsl_dir.parent.exists()

    # Apply removes legacy installations after exporting safe metadata backups.
    apply_report = uninstall_legacy_installations(conflicts, export_dir=export_dir, dry_run=False)
    assert apply_report["errors"] == []
    assert not (home / ".agent-collaboration" / "startup").exists()
    assert not porpita_private.exists()
    assert (export_dir / "porpita_private_acs" / "agent-identities.json").is_file()
    assert (export_dir / "porpita_private_acs" / "installation.json").is_file()

    # Unrelated settings & canonical shared `acs` server stay intact.
    cleaned_toml = codex_cfg.read_text(encoding="utf-8")
    assert "agent_collaboration" not in cleaned_toml
    assert "[mcp_servers.acs]" in cleaned_toml
    assert "[mcp_servers.context7]" in cleaned_toml
    cleaned_oc = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert "porpita_acs" not in cleaned_oc["mcp"]
    assert "acs" in cleaned_oc["mcp"]
    assert "github" in cleaned_oc["mcp"]

    # Re-scanning returns clean ok=True.
    remaining = detect_legacy_conflicts(
        home_dir=home,
        local_app_data=local_app,
        app_data=app_data,
        platform_name="win32",
        env={"XDG_CONFIG_HOME": ""},
    )
    assert remaining == []


def test_doctor_cli_exit_code_reflects_conflict_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "home"
    local_app = tmp_path / "LocalAppData"
    app_data = tmp_path / "Roaming"

    code_clean = system_install_main(
        ["doctor", "--home", str(home), "--local-app-data", str(local_app), "--app-data", str(app_data)]
    )
    out_clean = json.loads(capsys.readouterr().out)
    assert code_clean == 0
    assert out_clean["ok"] is True

    (app_data / "Porpita" / "porpita" / "acs").mkdir(parents=True)
    code_dirty = system_install_main(
        ["doctor", "--home", str(home), "--local-app-data", str(local_app), "--app-data", str(app_data)]
    )
    out_dirty = json.loads(capsys.readouterr().out)
    assert code_dirty == 1
    assert out_dirty["ok"] is False
    assert out_dirty["legacy_conflicts"][0]["kind"] == "porpita_private_acs"
    assert doctor_report(home_dir=home, local_app_data=local_app, app_data=app_data)["ok"] is False

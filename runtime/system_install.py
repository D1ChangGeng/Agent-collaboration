"""Single-instance system-level ACS path resolution, anchor management, and legacy cleanup."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

ANCHOR_SCHEMA_VERSION = "acs-system-anchor/1"
SHARED_MCP_NAME = "acs"
LEGACY_MCP_NAMES = ("agent-collaboration", "agent_collaboration", "porpita_acs", "acs")
_SAFE_BACKUP_FILENAMES = ("installation.json", "agent-identities.json", "managed-instance.json", "authority.json")


class SingleInstanceConflictError(RuntimeError):
    """Raised when attempting to register a second ACS installation root without replacing."""


@dataclass(frozen=True, slots=True)
class OwnerIdentity:
    """Optional account binding extension point while keeping ACS core user-agnostic."""

    provider: str
    account_ref: str
    namespace: str | None = None


@dataclass(frozen=True, slots=True)
class SystemAcsPaths:
    """Canonical single-system ACS directories for the current OS platform."""

    platform_mode: Literal["windows-native", "posix-native"]
    install_root: Path
    data_root: Path
    anchor_file: Path


@dataclass(frozen=True, slots=True)
class SystemAcsAnchor:
    """Single-active system discovery anchor persisted at ~/.acs/service.json."""

    install_id: str
    acs_version: str
    platform_mode: Literal["windows-native", "posix-native"]
    install_root: str
    data_root: str
    endpoint: str
    mcp_url: str
    pid: int | None = None
    owner_identity: dict[str, Any] | None = None
    schema_version: str = ANCHOR_SCHEMA_VERSION

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SystemAcsAnchor:
        if payload.get("schema_version") != ANCHOR_SCHEMA_VERSION:
            raise ValueError(f"Unsupported anchor schema_version: {payload.get('schema_version')!r}")
        mode = payload.get("platform_mode")
        if mode not in ("windows-native", "posix-native"):
            raise ValueError(f"Unsupported platform_mode: {mode!r}")
        owner = payload.get("owner_identity")
        if owner is not None and not isinstance(owner, dict):
            raise ValueError("owner_identity must be a mapping or null")
        return cls(
            schema_version=ANCHOR_SCHEMA_VERSION,
            install_id=str(payload["install_id"]),
            acs_version=str(payload["acs_version"]),
            platform_mode=mode,
            install_root=str(payload["install_root"]),
            data_root=str(payload["data_root"]),
            endpoint=str(payload["endpoint"]),
            mcp_url=str(payload["mcp_url"]),
            pid=int(payload["pid"]) if payload.get("pid") is not None else None,
            owner_identity=dict(owner) if owner is not None else None,
        )


@dataclass(frozen=True, slots=True)
class LegacyConflict:
    """Detected pre-unification ACS installation or stale Harness MCP registration."""

    kind: Literal["wsl_startup", "porpita_private_acs", "codex_mcp", "opencode_mcp"]
    path: str
    detail: str
    endpoint: str | None = None
    server_names: tuple[str, ...] = ()


def _norm_path(value: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied means process exists.
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def resolve_canonical_paths(
    *,
    platform_name: str | None = None,
    home_dir: str | Path | None = None,
    local_app_data: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> SystemAcsPaths:
    """Resolve the single system-level install root, data root, and ~/.acs/service.json path."""
    active_env = os.environ if env is None else env
    home = Path(home_dir) if home_dir is not None else Path.home()
    plat = platform_name or sys.platform
    is_windows = plat in ("win32", "nt")
    if is_windows:
        base_local = (
            Path(local_app_data)
            if local_app_data is not None
            else Path(active_env.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        )
        install_root = base_local / "ACS"
        platform_mode: Literal["windows-native", "posix-native"] = "windows-native"
    else:
        xdg_data = active_env.get("XDG_DATA_HOME")
        base_data = Path(xdg_data) if xdg_data else (home / ".local" / "share")
        install_root = base_data / "acs"
        platform_mode = "posix-native"
    return SystemAcsPaths(
        platform_mode=platform_mode,
        install_root=install_root,
        data_root=install_root / "data",
        anchor_file=home / ".acs" / "service.json",
    )


def read_service_anchor(home_dir: str | Path | None = None) -> SystemAcsAnchor | None:
    """Read ~/.acs/service.json if present; raise ValueError when malformed."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    anchor_path = home / ".acs" / "service.json"
    if not anchor_path.exists():
        return None
    raw = json.loads(anchor_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("Anchor JSON root must be an object")
    return SystemAcsAnchor.from_dict(raw)


def write_service_anchor(
    anchor: SystemAcsAnchor,
    home_dir: str | Path | None = None,
    *,
    allow_replace: bool = False,
    is_pid_alive: Callable[[int | None], bool] = _pid_alive,
) -> Path:
    """Atomically write ~/.acs/service.json while preventing dual-root coexistence."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    anchor_dir = home / ".acs"
    anchor_path = anchor_dir / "service.json"
    existing = read_service_anchor(home) if anchor_path.exists() else None
    if existing is not None and _norm_path(existing.install_root) != _norm_path(anchor.install_root):
        if not allow_replace:
            state_hint = "active" if is_pid_alive(existing.pid) else "registered"
            raise SingleInstanceConflictError(
                f"Another ACS installation is already {state_hint} at {existing.install_root!r}. "
                f"Uninstall or pass allow_replace=True before switching to {anchor.install_root!r}."
            )
    anchor_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(anchor_dir, 0o700)
    payload = asdict(anchor)
    payload["schema_version"] = ANCHOR_SCHEMA_VERSION
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    staged = anchor_dir / "service.json.stage"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, anchor_path)
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)
    return anchor_path


def _strip_jsonc(source: str) -> str:
    """Remove // and /* */ comments outside JSON string literals."""
    result: list[str] = []
    i = 0
    length = len(source)
    in_string = False
    while i < length:
        ch = source[i]
        if in_string:
            result.append(ch)
            if ch == "\\" and i + 1 < length:
                result.append(source[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
        elif ch == "/" and i + 1 < length and source[i + 1] == "/":
            i += 2
            while i < length and source[i] not in ("\r", "\n"):
                i += 1
        elif ch == "/" and i + 1 < length and source[i + 1] == "*":
            i += 2
            while i + 1 < length and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
        else:
            result.append(ch)
            i += 1
    return "".join(result)


def _find_opencode_configs(home: Path, app_data_dir: Path, xdg_config: str | None) -> list[Path]:
    candidates = [home / ".config" / "opencode", app_data_dir / "opencode"]
    if xdg_config:
        candidates.append(Path(xdg_config) / "opencode")
    found: list[Path] = []
    seen: set[str] = set()
    for directory in candidates:
        for filename in ("opencode.jsonc", "opencode.json"):
            candidate = directory / filename
            norm = _norm_path(candidate)
            if norm not in seen and candidate.exists():
                seen.add(norm)
                found.append(candidate)
    return found


def detect_legacy_conflicts(
    *,
    home_dir: str | Path | None = None,
    local_app_data: str | Path | None = None,
    app_data: str | Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[LegacyConflict]:
    """Scan local machine paths and Harness configs for legacy or duplicate ACS installations."""
    active_env = os.environ if env is None else env
    home = Path(home_dir) if home_dir is not None else Path.home()
    canonical = resolve_canonical_paths(
        platform_name=platform_name,
        home_dir=home,
        local_app_data=local_app_data,
        env=active_env,
    )
    app_data_dir = (
        Path(app_data)
        if app_data is not None
        else Path(active_env.get("APPDATA") or (home / "AppData" / "Roaming"))
    )
    anchor = None
    try:
        anchor = read_service_anchor(home)
    except (ValueError, OSError, json.JSONDecodeError):
        anchor = None

    conflicts: list[LegacyConflict] = []

    wsl_root = home / ".agent-collaboration"
    wsl_startup = wsl_root / "startup"
    if wsl_startup.exists() or (wsl_root / "runner").exists():
        target = wsl_startup if wsl_startup.exists() else wsl_root
        conflicts.append(
            LegacyConflict(
                kind="wsl_startup",
                path=str(target),
                detail="Legacy WSL / ~/.agent-collaboration runtime directory detected",
            )
        )

    porpita_private = app_data_dir / "Porpita" / "porpita" / "acs"
    if (
        porpita_private.exists()
        and _norm_path(porpita_private) not in {_norm_path(canonical.install_root), _norm_path(canonical.data_root)}
    ):
        conflicts.append(
            LegacyConflict(
                kind="porpita_private_acs",
                path=str(porpita_private),
                detail="Legacy Porpita-private ACS directory conflicts with single shared system ACS",
            )
        )

    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.exists():
        try:
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError):
            parsed = {}
        servers = parsed.get("mcp_servers")
        if isinstance(servers, dict):
            stale_names: list[str] = []
            for name, entry in servers.items():
                if name not in LEGACY_MCP_NAMES:
                    continue
                if name == SHARED_MCP_NAME and anchor and isinstance(entry, dict) and entry.get("url") == anchor.mcp_url:
                    continue
                stale_names.append(name)
            if stale_names:
                conflicts.append(
                    LegacyConflict(
                        kind="codex_mcp",
                        path=str(codex_cfg),
                        detail="Legacy or mismatched ACS MCP entries in Codex config.toml",
                        server_names=tuple(sorted(stale_names)),
                    )
                )

    for oc_cfg in _find_opencode_configs(home, app_data_dir, active_env.get("XDG_CONFIG_HOME")):
        try:
            parsed_oc = json.loads(_strip_jsonc(oc_cfg.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            parsed_oc = {}
        mcp = parsed_oc.get("mcp") if isinstance(parsed_oc, dict) else None
        if isinstance(mcp, dict):
            stale_oc: list[str] = []
            for name, entry in mcp.items():
                if name not in LEGACY_MCP_NAMES:
                    continue
                url = entry.get("url") if isinstance(entry, dict) else None
                if name == SHARED_MCP_NAME and anchor and url == anchor.mcp_url:
                    continue
                stale_oc.append(name)
            if stale_oc:
                conflicts.append(
                    LegacyConflict(
                        kind="opencode_mcp",
                        path=str(oc_cfg),
                        detail="Legacy or mismatched ACS MCP entries in OpenCode config",
                        server_names=tuple(sorted(stale_oc)),
                    )
                )

    return conflicts


def _remove_toml_mcp_sections(text: str, names: tuple[str, ...]) -> str:
    """Remove top-level [mcp_servers.<name>] (and nested subsections) cleanly from TOML text."""
    targets = {f"mcp_servers.{name}" for name in names}
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    skipping = False
    section_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    for line in lines:
        match = section_re.match(line)
        if match:
            header = match.group(1).strip()
            skipping = any(header == target or header.startswith(target + ".") for target in targets)
        if not skipping:
            kept.append(line)
    return "".join(kept)


def uninstall_legacy_installations(
    conflicts: list[LegacyConflict],
    *,
    export_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Optionally export metadata backups and remove detected legacy ACS dirs/MCP entries."""
    exported_paths: list[str] = []
    removed_paths: list[str] = []
    cleaned_configs: list[str] = []
    errors: list[str] = []

    export_root = Path(export_dir) if export_dir is not None else None

    for conflict in conflicts:
        target = Path(conflict.path)
        if conflict.kind in ("wsl_startup", "porpita_private_acs"):
            if not target.exists():
                continue
            if not dry_run and export_root is not None:
                dest_dir = export_root / conflict.kind
                dest_dir.mkdir(parents=True, exist_ok=True)
                for filename in _SAFE_BACKUP_FILENAMES:
                    candidate = target / filename
                    if candidate.is_file():
                        copied = dest_dir / filename
                        shutil.copy2(candidate, copied)
                        exported_paths.append(str(copied))
            if not dry_run:
                try:
                    shutil.rmtree(target)
                    removed_paths.append(str(target))
                except OSError as exc:
                    errors.append(f"{target}: {exc}")
            else:
                removed_paths.append(str(target))
        elif conflict.kind == "codex_mcp" and conflict.server_names and target.is_file():
            if not dry_run:
                try:
                    original = target.read_text(encoding="utf-8")
                    updated = _remove_toml_mcp_sections(original, conflict.server_names)
                    if updated != original:
                        if export_root is not None:
                            cfg_backup = export_root / "configs"
                            cfg_backup.mkdir(parents=True, exist_ok=True)
                            backup_file = cfg_backup / target.name
                            shutil.copy2(target, backup_file)
                            exported_paths.append(str(backup_file))
                        target.write_text(updated, encoding="utf-8")
                        cleaned_configs.append(str(target))
                except OSError as exc:
                    errors.append(f"{target}: {exc}")
            else:
                cleaned_configs.append(str(target))
        elif conflict.kind == "opencode_mcp" and conflict.server_names and target.is_file():
            if not dry_run:
                try:
                    original = target.read_text(encoding="utf-8")
                    parsed = json.loads(_strip_jsonc(original))
                    if isinstance(parsed, dict) and isinstance(parsed.get("mcp"), dict):
                        if export_root is not None:
                            cfg_backup = export_root / "configs"
                            cfg_backup.mkdir(parents=True, exist_ok=True)
                            backup_file = cfg_backup / target.name
                            shutil.copy2(target, backup_file)
                            exported_paths.append(str(backup_file))
                        for name in conflict.server_names:
                            parsed["mcp"].pop(name, None)
                        target.write_text(json.dumps(parsed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                        cleaned_configs.append(str(target))
                except (OSError, json.JSONDecodeError) as exc:
                    errors.append(f"{target}: {exc}")
            else:
                cleaned_configs.append(str(target))

    return {
        "dry_run": dry_run,
        "exported_paths": exported_paths,
        "removed_paths": removed_paths,
        "cleaned_configs": cleaned_configs,
        "errors": errors,
    }


def doctor_report(
    *,
    home_dir: str | Path | None = None,
    local_app_data: str | Path | None = None,
    app_data: str | Path | None = None,
) -> dict[str, Any]:
    """Produce a single JSON-serializable health & conflict diagnostic snapshot."""
    paths = resolve_canonical_paths(home_dir=home_dir, local_app_data=local_app_data)
    anchor_error: str | None = None
    anchor: SystemAcsAnchor | None = None
    try:
        anchor = read_service_anchor(home_dir)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        anchor_error = str(exc)
    conflicts = detect_legacy_conflicts(home_dir=home_dir, local_app_data=local_app_data, app_data=app_data)
    return {
        "canonical": {
            "platform_mode": paths.platform_mode,
            "install_root": str(paths.install_root),
            "data_root": str(paths.data_root),
            "anchor_file": str(paths.anchor_file),
        },
        "anchor": asdict(anchor) if anchor is not None else None,
        "anchor_alive": _pid_alive(anchor.pid) if anchor is not None else False,
        "anchor_error": anchor_error,
        "legacy_conflicts": [asdict(item) for item in conflicts],
        "ok": anchor_error is None and not conflicts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="acs-system")
    parser.add_argument("action", choices=("status", "doctor", "uninstall-legacy"))
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--local-app-data", type=Path, default=None)
    parser.add_argument("--app-data", type=Path, default=None)
    parser.add_argument("--export-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    if args.action in ("status", "doctor"):
        report = doctor_report(home_dir=args.home, local_app_data=args.local_app_data, app_data=args.app_data)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["ok"] else 1

    conflicts = detect_legacy_conflicts(
        home_dir=args.home,
        local_app_data=args.local_app_data,
        app_data=args.app_data,
    )
    dry_run = args.dry_run or not args.apply
    home = args.home or Path.home()
    export_dir = args.export_dir or (home / ".acs" / "archive" / "legacy-export")
    outcome = uninstall_legacy_installations(conflicts, export_dir=export_dir, dry_run=dry_run)
    print(json.dumps(outcome, indent=2, ensure_ascii=False))
    return 0 if not outcome["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Read-only runtime build identity derived from package version and build manifests."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
from typing import Any

from online_trader import __version__

_MANIFEST_MAX_BYTES = 2 * 1024 * 1024
_GIT_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')


@dataclass(frozen=True)
class BuildIdentity:
    """Immutable build metadata exposed to the Workbench About view and diagnostics."""

    version: str
    release_tier: str
    git_sha: str | None
    git_short_sha: str | None
    git_dirty: bool | None
    architecture: str
    built_at_utc: str | None
    include_algo_execution: bool | None
    ctp_md_supported: bool | None
    manifest_source: str | None
    manifest_sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            'version': self.version,
            'release_tier': self.release_tier,
            'git_sha': self.git_sha,
            'git_short_sha': self.git_short_sha,
            'git_dirty': self.git_dirty,
            'architecture': self.architecture,
            'built_at_utc': self.built_at_utc,
            'include_algo_execution': self.include_algo_execution,
            'ctp_md_supported': self.ctp_md_supported,
            'manifest_source': self.manifest_source,
            'manifest_sha256': self.manifest_sha256,
        }


def classify_release_tier(version: str) -> str:
    """Classify a PEP-style product version into dev, rc, or stable."""
    if '.dev' in version:
        return 'dev'
    if '.rc' in version:
        return 'rc'
    return 'stable'


def _optional_bool(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _optional_git_sha(value: Any) -> str | None:
    text = _optional_text(value)
    if text is None or not _GIT_SHA_RE.match(text):
        return None
    return text.lower()


def _probe_ctp_md_installed() -> bool:
    try:
        return importlib.util.find_spec('openctp_ctp') is not None
    except (ImportError, ValueError):
        return False


def _read_manifest(path: Path) -> tuple[dict[str, Any], str] | None:
    try:
        if not path.is_file() or path.stat().st_size > _MANIFEST_MAX_BYTES:
            return None
        raw = path.read_bytes()
        document = json.loads(raw.decode('utf-8-sig'))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    return document, hashlib.sha256(raw).hexdigest()


def _candidate_manifest_paths(
    runtime_root: Path | str | None,
    executable_path: Path | str | None,
) -> list[tuple[Path, bool]]:
    exe_dir: Path | None = None
    if executable_path is not None:
        exe = Path(executable_path).resolve()
        exe_dir = exe.parent if exe.suffix else exe
    elif getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent

    candidates: list[tuple[Path, bool]] = []
    seen: set[Path] = set()

    def _append_directory(directory: Path, *, from_exe_dir: bool) -> None:
        for filename in ('update-payload.json', 'base-build-manifest.json'):
            candidate = directory / filename
            if candidate not in seen:
                seen.add(candidate)
                candidates.append((candidate, from_exe_dir))

    if exe_dir is not None:
        _append_directory(exe_dir, from_exe_dir=True)

    if runtime_root is not None:
        root = Path(runtime_root).resolve()
        _append_directory(root, from_exe_dir=False)
        _append_directory(root.parent, from_exe_dir=False)

    if exe_dir is not None and exe_dir.parent.name.casefold() == 'versions':
        _append_directory(exe_dir.parent.parent, from_exe_dir=False)

    return candidates


def read_build_identity(
    runtime_root: Path | str | None = None,
    *,
    executable_path: Path | str | None = None,
) -> BuildIdentity:
    """Resolve current build identity without spawning subprocesses."""
    manifest: dict[str, Any] = {}
    manifest_source: str | None = None
    manifest_sha256: str | None = None
    for candidate, from_exe_dir in _candidate_manifest_paths(runtime_root, executable_path):
        loaded = _read_manifest(candidate)
        if loaded is None:
            continue
        document, digest = loaded
        if not from_exe_dir:
            manifest_version = _optional_text(document.get('version'))
            if manifest_version is not None and manifest_version != __version__:
                continue
        manifest, manifest_sha256 = document, digest
        manifest_source = candidate.name
        break

    version = _optional_text(manifest.get('version')) or __version__
    git_sha = _optional_git_sha(manifest.get('git_sha'))
    git_short_sha = git_sha[:7] if git_sha is not None else None
    git_dirty = _optional_bool(manifest.get('git_dirty'))
    architecture = _optional_text(manifest.get('architecture')) or 'Standalone'
    built_at_utc = _optional_text(manifest.get('built_at_utc'))
    include_algo_execution = _optional_bool(manifest.get('include_algo_execution'))
    ctp_md_supported = _optional_bool(manifest.get('ctp_md_supported'))
    if ctp_md_supported is None:
        ctp_md_supported = _probe_ctp_md_installed()

    return BuildIdentity(
        version=version,
        release_tier=classify_release_tier(version),
        git_sha=git_sha,
        git_short_sha=git_short_sha,
        git_dirty=git_dirty,
        architecture=architecture,
        built_at_utc=built_at_utc,
        include_algo_execution=include_algo_execution,
        ctp_md_supported=ctp_md_supported,
        manifest_source=manifest_source,
        manifest_sha256=manifest_sha256,
    )


def format_about_text(identity: BuildIdentity) -> str:
    """Format build identity into user-facing text for the About dialog."""
    tier_label = {'dev': '开发版', 'rc': '候选稳定版', 'stable': '正式稳定版'}.get(
        identity.release_tier,
        identity.release_tier,
    )
    if identity.git_short_sha is not None:
        source_text = f'{identity.git_short_sha}（含未提交变更）' if identity.git_dirty is True else identity.git_short_sha
    else:
        source_text = '源码运行（未写入构建清单）'
    built_text = identity.built_at_utc or '—'
    if identity.include_algo_execution is True:
        algo_text = '已包含（按构建清单）'
    elif identity.include_algo_execution is False:
        algo_text = '未包含（默认排除）'
    else:
        algo_text = '未写入构建清单'
    if identity.ctp_md_supported is True:
        ctp_text = '支持（已安装只读 CTP 行情驱动）'
    elif identity.ctp_md_supported is False:
        ctp_text = '未启用（仅天勤行情）'
    else:
        ctp_text = '未知'
    lines = [
        f'软件版本：{identity.version}（{tier_label}）',
        f'源码版本：{source_text}',
        f'运行架构：{identity.architecture}',
        f'构建时间：{built_text}',
        f'可选算法模块：{algo_text}',
        f'CTP 行情支持：{ctp_text}',
    ]
    if identity.manifest_source is not None:
        short_hash = identity.manifest_sha256[:12] if identity.manifest_sha256 else '—'
        lines.append(f'构建清单：{identity.manifest_source}（SHA-256: {short_hash}）')
    return '\n'.join(lines) + '\n'

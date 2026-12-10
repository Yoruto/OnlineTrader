"""Validate delivery inputs and verify the assembled Windows portable archive."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from online_trader.accounts import validate_simulation_defaults
from online_trader.errors import TraderError
from online_trader.configuration.baseline import APPROVAL_RESOURCE, BASELINE_RESOURCE
from online_trader.configuration.dsv import DsvProfile
from online_trader.runtime.portable_config import PortableAccountStore
from online_trader.diagnostics.backend import load_upload_config
from online_trader.updates import (
    PAYLOAD_MARKER,
    PAYLOAD_SCHEMA,
    UpdateError,
    archive_name,
    extract_bundle,
    load_update_source,
)


DEFAULTS = 'OnlineTrader-defaults.json'
PARAMETERS = 'OnlineTrader-parameters.json'
PARAMETER_OVERRIDES = 'OnlineTrader-overrides.json'
DIAGNOSTIC_UPLOAD = 'private/diagnostics-upload.json'
EXECUTABLES = ('OnlineTrader.exe', 'OnlineTraderCLI.exe')
STARTUP_FILES = ('OnlineTrader.ini', 'update-source.json')
RUNTIME_STARTUP_FILES = ('start-trading-runtime.cmd', 'open-runtime-workbench.ps1')


def ensure_readable_json(raw, name):
    try:
        json.loads(raw.decode('utf-8-sig'))
    except (ValueError, RecursionError):
        raise ValueError(f'{name} must contain readable JSON.') from None


def validate_config(directory):
    defaults = directory / DEFAULTS
    try:
        with defaults.open('rb') as stream:
            raw = stream.read(262145)
        if len(raw) > 262144:
            raise ValueError
        document = json.loads(raw.decode('utf-8-sig'))
        validate_simulation_defaults(document['simulation'])
    except (OSError, ValueError, RecursionError, KeyError, TypeError, TraderError):
        raise ValueError(f'{DEFAULTS} must contain all four valid SimNow and KQ simulation fields.') from None
    parameters = directory / PARAMETERS
    try:
        with parameters.open('rb') as stream:
            parameter_bytes = stream.read(262145)
        if len(parameter_bytes) > 262144:
            raise ValueError
        DsvProfile.from_dsv_json(parameter_bytes)
    except (OSError, ValueError, RecursionError, TypeError):
        raise ValueError(f'{PARAMETERS} must contain valid DSV business settings.') from None
    ensure_readable_json(raw, DEFAULTS)
    ensure_readable_json(parameter_bytes, PARAMETERS)
    return [defaults, parameters]


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def update_build_manifest(bundle, directory, names, *, deliverable):
    path = bundle / 'base-build-manifest.json'
    try:
        document = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, TypeError):
        raise ValueError('The base bundle is missing a readable build manifest.') from None
    version = document.get('version') if isinstance(document, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError('The base build manifest is missing a valid version.')
    document.update({
        'artifact_class': 'DELIVERY' if deliverable else 'TEST-ONLY',
        'deliverable': deliverable,
        'delivery': {
            'mode': 'RuntimeConfigured',
            'config_hashes': {name: digest(directory / name) for name in sorted(names)},
            'retired_file_check': 'PASS',
        },
    })
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return version


def _runtime_files(directory, kind):
    directory = directory.resolve()
    store = PortableAccountStore(directory)
    store.profile()
    names = ['runtime.json', PARAMETERS, 'private/' + DEFAULTS, DIAGNOSTIC_UPLOAD]
    if (directory / PARAMETER_OVERRIDES).is_file():
        names.append(PARAMETER_OVERRIDES)
    for name in names:
        ensure_readable_json((directory / name).read_bytes(), name)
    if load_upload_config(directory) is None:
        raise ValueError('Runtime delivery requires an enabled private diagnostics upload configuration.')
    if kind != 'fresh':
        raise ValueError('Runtime delivery no longer accepts execution-ledger handoff state.')
    return names


_FORBIDDEN_BUNDLE_DIRS = frozenset({'.local', '.git', '.venv', '.agents', '.pytest_cache', '.ruff_cache'})
_FORBIDDEN_BUNDLE_FILES = frozenset({'jihulab-release.json', 'sim-futures-accounts.txt', '.env'})
_PRIVILEGED_LOCAL_TOKEN_FILES = ('jihulab-release.token', 'jihulab-owner.token')
_REPO_ROOT = Path(__file__).resolve().parents[1]


def scan_bundle_security(bundle, *, repo_root=_REPO_ROOT):
    """Fail closed if a deliverable bundle contains dev directories, secret files, or a privileged write token."""
    bundle_root = Path(bundle)
    for path in sorted(bundle_root.rglob('*')):
        rel = path.relative_to(bundle_root)
        parts_lower = [part.casefold() for part in rel.parts]
        if any(part in _FORBIDDEN_BUNDLE_DIRS for part in parts_lower):
            raise ValueError(f'Delivery bundle contains forbidden development or local directory: {rel.as_posix()}')
        if not path.is_file():
            continue
        name = path.name.casefold()
        if (
            name in _FORBIDDEN_BUNDLE_FILES
            or name.endswith('.token')
            or name.startswith('.env.')
        ):
            raise ValueError(f'Delivery bundle contains forbidden local secret file: {rel.as_posix()}')
    source_path = bundle_root / 'update-source.json'
    local_dir = Path(repo_root) / '.local' if repo_root is not None else None
    if source_path.is_file() and local_dir is not None and local_dir.is_dir():
        try:
            doc = json.loads(source_path.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError):
            doc = None
        read_token = doc.get('read_token') if isinstance(doc, dict) else None
        if isinstance(read_token, str) and read_token.strip():
            read_digest = hashlib.sha256(read_token.strip().encode('utf-8')).hexdigest()
            for token_name in _PRIVILEGED_LOCAL_TOKEN_FILES:
                token_file = local_dir / token_name
                if not token_file.is_file():
                    continue
                try:
                    secret = token_file.read_text(encoding='utf-8-sig').strip()
                except (OSError, UnicodeError):
                    continue
                if secret and hashlib.sha256(secret.encode('utf-8')).hexdigest() == read_digest:
                    raise ValueError(
                        f'update-source.json read_token matches privileged local token ({token_name}); '
                        'use a read-only token instead.',
                    )


def verify_bundle(bundle, directory, runtime_kind=None):
    scan_bundle_security(bundle)
    if not all((bundle / name).is_file() for name in (*EXECUTABLES, *STARTUP_FILES)) or not (bundle / '_internal').is_dir():
        raise ValueError('Portable bundle is missing required executables, startup files or the shared runtime.')
    resources = bundle / '_internal' / 'online_trader' / 'resources'
    if (not (resources / APPROVAL_RESOURCE).is_file()
            or any(path.name.casefold() == BASELINE_RESOURCE.casefold() for path in bundle.rglob('*'))):
        raise ValueError('Portable bundle must contain the DSV approval with no historical trading preset.')
    defaults = [path for path in bundle.rglob('*') if path.name.casefold() == DEFAULTS.casefold()]
    if runtime_kind is not None:
        if defaults != [bundle / 'runtime' / 'private' / DEFAULTS]:
            raise ValueError('The standalone runtime requires one private account config in runtime/private.')
        if not all((bundle / name).is_file() for name in RUNTIME_STARTUP_FILES):
            raise ValueError('The standalone runtime bundle is missing its startup scripts.')
        runtime = bundle / 'runtime'
        names = _runtime_files(directory, runtime_kind)
        if set(names) != set(_runtime_files(runtime, runtime_kind)):
            raise ValueError('The delivered runtime file list differs from the input.')
        if any(digest(directory / name) != digest(runtime / name) for name in names):
            raise ValueError('A delivered runtime configuration differs from the authorized input.')
        return (*RUNTIME_STARTUP_FILES, *('runtime/' + name for name in names))
    parameters = [path for path in bundle.rglob('*') if path.name.casefold() == PARAMETERS.casefold()]
    if directory is None:
        raise ValueError('A portable delivery must include an explicitly confirmed configuration.')
    if defaults != [bundle / DEFAULTS]:
        raise ValueError('Configured portable bundles require one account defaults file at the bundle root.')
    if parameters != [bundle / PARAMETERS]:
        raise ValueError('Configured portable bundles require one parameter file at the bundle root.')
    for source in validate_config(directory):
        if digest(source) != digest(bundle / source.name):
            raise ValueError(f'Bundled {source.name} differs from the delivery input.')
    validate_config(bundle)


def build_archive(
    bundle, destination, *, configured, output=None, important_members=(), metrics=None, expected_version=None
):
    if configured and expected_version is None:
        raise ValueError('Configured ZIP verification requires the base build version.')
    scan_bundle_security(bundle)
    if destination.exists():
        raise ValueError('Choose a new archive file.')
    named_configured = destination.name.casefold().endswith('-configured.zip')
    if destination.suffix.casefold() != '.zip' or named_configured != configured:
        raise ValueError('Use a .zip filename with the -Configured suffix only for Configured deliveries.')
    prefix = destination.stem + '/' if configured else ''
    source_files = {prefix + file.relative_to(bundle).as_posix(): file
                    for file in sorted(bundle.rglob('*')) if file.is_file()}
    important = {prefix + name for name in (*EXECUTABLES, *STARTUP_FILES, DEFAULTS, PARAMETERS, *important_members)}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, prefix='.online-trader-', suffix='.tmp', delete=False) as stream:
        staging = Path(stream.name)
    try:
        archive_started = perf_counter()
        with ZipFile(staging, 'w', compression=ZIP_DEFLATED, compresslevel=5) as archive:
            for member, source in source_files.items():
                archive.write(source, member)
        if metrics is not None:
            metrics['archive_seconds'] = round(perf_counter() - archive_started, 6)
        verify_started = perf_counter()
        with ZipFile(staging) as archive:
            if set(archive.namelist()) != source_files.keys() or archive.testzip() is not None:
                raise ValueError('Portable ZIP content or CRC verification failed.')
            if configured:
                member = prefix + 'update-source.json'
                if member not in source_files:
                    raise ValueError('Configured ZIP is missing update-source.json.')
                raw = archive.read(member)
                ensure_readable_json(raw, member)
                source = json.loads(raw.decode('utf-8-sig'))
                actual_version = source.get('portable_version') if isinstance(source, dict) else None
                if actual_version != expected_version:
                    raise ValueError(
                        f'Configured ZIP portable_version mismatch: expected {expected_version!r}, got {actual_version!r}.'
                    )
            for member in important & source_files.keys():
                with archive.open(member) as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != digest(source_files[member]):
                        raise ValueError('Portable ZIP member verification failed.')
        archive_sha256 = digest(staging)
        if metrics is not None:
            metrics['archive_verify_seconds'] = round(perf_counter() - verify_started, 6)
            metrics['archive_members'] = len(source_files)
            metrics['archive_sha256'] = archive_sha256
        if output is not None:
            bundle.rename(output)
        try:
            staging.rename(destination)
        except OSError:
            if output is not None:
                output.rename(bundle)
            raise
        return archive_sha256
    finally:
        staging.unlink(missing_ok=True)


def apply_update_source(bundle, *, version=None, host=None, project_id=None, channel=None, read_token_file=None):
    source_path = bundle / 'update-source.json'
    document = json.loads(source_path.read_text(encoding='utf-8-sig')) if source_path.is_file() else {}
    if not isinstance(document, dict):
        raise ValueError('Base update-source.json must be a JSON object.')
    if version is not None:
        document['portable_version'] = version
    if host is not None:
        document['host'] = host
    if project_id is not None:
        document['project_id'] = project_id
    if channel is not None:
        document['channel'] = channel
    if read_token_file is not None:
        token = Path(read_token_file).read_text(encoding='utf-8-sig').strip()
        if not token:
            raise ValueError('Read token file must not be empty.')
        document['read_token'] = token
    source_path.write_text(json.dumps(document, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    load_update_source(bundle)


def prepare_update_payload(bundle, version):
    build_metadata = {}
    base_manifest = bundle / 'base-build-manifest.json'
    if base_manifest.is_file():
        try:
            loaded = json.loads(base_manifest.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            for key in ('git_sha', 'git_dirty', 'built_at_utc', 'architecture', 'include_algo_execution', 'ctp_md_supported'):
                if key in loaded and loaded[key] is not None:
                    build_metadata[key] = loaded[key]
    for rel in (
        'OnlineTrader.ini',
        'update-source.json',
        'active.json',
        'base-build-manifest.json',
        'algo-execution.json',
        'market-data.json',
        DEFAULTS,
        PARAMETERS,
        PARAMETER_OVERRIDES,
        *RUNTIME_STARTUP_FILES,
    ):
        target = bundle / rel
        if target.is_file():
            target.unlink()
    for folder in ('runtime', 'updates', 'versions'):
        target = bundle / folder
        if target.is_dir():
            shutil.rmtree(target)
    if not all((bundle / name).is_file() for name in EXECUTABLES) or not (bundle / '_internal').is_dir():
        raise ValueError('Update payload bundle is missing required executables or _internal.')
    resources = bundle / '_internal' / 'online_trader' / 'resources'
    if (not (resources / APPROVAL_RESOURCE).is_file()
            or any(path.name.casefold() == BASELINE_RESOURCE.casefold() for path in bundle.rglob('*'))):
        raise ValueError('Update payload must contain the DSV approval with no historical trading preset.')
    marker = bundle / PAYLOAD_MARKER
    payload_document = {
        'schema_version': PAYLOAD_SCHEMA,
        'version': version,
        'standalone': False,
        'requires_managed_root': True,
        **build_metadata,
    }
    marker.write_text(
        json.dumps(
            payload_document,
            ensure_ascii=False,
            indent=2,
        ) + '\n',
        encoding='utf-8',
    )
    for path in sorted(bundle.rglob('*.json')):
        if path.relative_to(bundle).parts[0].casefold() == '_internal':
            continue
        ensure_readable_json(path.read_bytes(), path.relative_to(bundle).as_posix())
    scan_bundle_security(bundle)
    return (PAYLOAD_MARKER,)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-directory', type=Path)
    parser.add_argument('--runtime-kind', choices=('fresh',))
    parser.add_argument('--update-payload', action='store_true')
    parser.add_argument('--version')
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--performance-report', type=Path)
    parser.add_argument('--update-host')
    parser.add_argument('--update-project-id', type=int)
    parser.add_argument('--update-channel')
    parser.add_argument('--update-read-token-file', type=Path)
    args = parser.parse_args()
    if args.output is not None and (args.bundle is None or args.archive is None):
        parser.error('--output requires both --bundle and --archive')
    if args.update_payload:
        if args.bundle is None or args.archive is None or not args.version:
            parser.error('--update-payload requires --bundle, --archive, and --version')
        if args.runtime_kind is not None or args.config_directory is not None:
            parser.error('--update-payload cannot be combined with --runtime-kind or --config-directory')
    else:
        if args.runtime_kind is not None and args.config_directory is None:
            parser.error('--runtime-kind requires --config-directory')
        if args.bundle is not None and args.runtime_kind is None:
            parser.error('assembled delivery bundles require --runtime-kind fresh')
    metrics = {'schema_version': 'ONLINE_TRADER_DELIVERY_PERFORMANCE/1', 'result': 'FAIL'}
    total_started = perf_counter()
    try:
        if args.update_payload:
            assembly_started = perf_counter()
            if args.archive.name != archive_name(args.version):
                raise ValueError(f'Update payload archive must be named {archive_name(args.version)}.')
            important = prepare_update_payload(args.bundle, args.version)
            metrics['assembly_seconds'] = round(perf_counter() - assembly_started, 6)
            archive_sha256 = build_archive(
                args.bundle,
                args.archive,
                output=args.output,
                configured=False,
                important_members=important,
                metrics=metrics,
            )
            verify_started = perf_counter()
            with TemporaryDirectory(prefix='.verify-payload-') as verify_dir:
                extract_bundle(args.archive, Path(verify_dir), expected_version=args.version)
            metrics['bundle_verify_seconds'] = round(perf_counter() - verify_started, 6)
            print(f'ZIP SHA-256: {archive_sha256}')
        else:
            if args.runtime_kind is not None:
                assembly_started = perf_counter()
                names = _runtime_files(args.config_directory, args.runtime_kind)
                if args.bundle is not None:
                    for name in names:
                        destination = args.bundle / 'runtime' / name
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(args.config_directory / name, destination)
                    version = update_build_manifest(
                        args.bundle, args.config_directory, names, deliverable=args.archive is not None
                    )
                    apply_update_source(
                        args.bundle,
                        version=version,
                        host=args.update_host,
                        project_id=args.update_project_id,
                        channel=args.update_channel,
                        read_token_file=args.update_read_token_file,
                    )
                metrics['assembly_seconds'] = round(perf_counter() - assembly_started, 6)
            if args.bundle is None:
                if args.runtime_kind is None:
                    validate_config(args.config_directory)
            else:
                verify_started = perf_counter()
                important = verify_bundle(args.bundle, args.config_directory, args.runtime_kind)
                metrics['bundle_verify_seconds'] = round(perf_counter() - verify_started, 6)
                if args.archive is not None:
                    archive_sha256 = build_archive(args.bundle, args.archive, output=args.output,
                                                   configured=args.config_directory is not None,
                                                   important_members=important or (), metrics=metrics,
                                                   expected_version=version)
                    print(f'ZIP SHA-256: {archive_sha256}')
        metrics['result'] = 'PASS'
    except (OSError, ValueError, TraderError, UpdateError) as error:
        print(error, file=sys.stderr)
        return 2
    finally:
        metrics['total_seconds'] = round(perf_counter() - total_started, 6)
        if args.performance_report is not None:
            args.performance_report.parent.mkdir(parents=True, exist_ok=True)
            args.performance_report.write_text(
                json.dumps(metrics, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
            )
    return 0


if __name__ == '__main__':
    sys.exit(main())

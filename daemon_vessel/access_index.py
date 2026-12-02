"""Private, local Access Index installation and bounded resolution."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Mapping

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from . import registry


class AccessIndexError(RuntimeError):
    """A deliberate refusal to install, validate, or resolve an Access Index."""


class AccessIndexDigestMismatchError(AccessIndexError):
    pass


class AccessIndexSchemaError(AccessIndexError):
    pass


class DuplicateEntryIdError(AccessIndexError):
    pass


class UnknownEntryIdError(AccessIndexError):
    pass


class AccessIndexRegistryBindingError(AccessIndexError):
    """The Access Index does not name the exact validated Registry bytes."""


MODULE_DIR = pathlib.Path(__file__).resolve().parent
REPOSITORY_ROOT = MODULE_DIR.parent
FORMAT_CHECKER = FormatChecker()
RFC3339_FALLBACK = re.compile(
    r"^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$"
)
REGISTRY_SOURCE_REVISION = re.compile(r"^registry-sha256:([0-9a-f]{64})$")
LEGACY_REGISTRY_SOURCE_REVISION = re.compile(
    r"^M3 bounded candidate; registry digest ([0-9a-f]{64}); "
    r"exact source payloads verified; unresolved authority tension and "
    r"Map Landmarks locator/blob mismatch preserved\.$"
)


@dataclass(frozen=True)
class ValidatedSnapshot:
    """A validated immutable Access Index byte snapshot."""

    raw: bytes
    schema_raw: bytes
    value: object
    sha256: str
    schema_sha256: str
    generation_id: str | None = None
    view_root: pathlib.Path | None = None


def _freeze(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(child) for child in value)
    return value


if "date-time" not in FORMAT_CHECKER.checkers:
    @FORMAT_CHECKER.checks("date-time")
    def _is_date_time(value: object) -> bool:
        if not isinstance(value, str) or not RFC3339_FALLBACK.fullmatch(value):
            return False
        try:
            dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
        return True


@dataclass(frozen=True)
class AccessIndexPaths:
    home: pathlib.Path

    @property
    def schema(self) -> pathlib.Path:
        return self.home / "contracts" / "access-index.schema.json"

    @property
    def index(self) -> pathlib.Path:
        return self.home / "index" / "access-index.json"

    @property
    def digest(self) -> pathlib.Path:
        return self.home / "index" / "access-index.sha256"

    @property
    def receipt(self) -> pathlib.Path:
        return self.home / "index" / "install-receipt.json"

    @property
    def receipt_digest(self) -> pathlib.Path:
        return self.home / "index" / "install-receipt.sha256"


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def resolve_home(home: str | pathlib.Path | None, *, repository_root: pathlib.Path = REPOSITORY_ROOT) -> AccessIndexPaths:
    selected = home if home is not None else os.environ.get("GLITCH_CONTINUITY_HOME")
    if not selected:
        raise AccessIndexError("refused: GLITCH_CONTINUITY_HOME or --home is required")
    candidate = pathlib.Path(selected).expanduser().resolve(strict=False)
    root = repository_root.resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError:
        pass
    else:
        raise AccessIndexError("refused: continuity home cannot be inside the daemon-vessel repository")
    if any(parent.joinpath(".git").exists() for parent in (candidate, *candidate.parents)):
        raise AccessIndexError("refused: continuity home cannot be within a Git worktree")
    return AccessIndexPaths(candidate)


def _read_bytes(path: pathlib.Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        raise AccessIndexError(f"refused: missing {label}") from exc
    except OSError as exc:
        raise AccessIndexError(f"refused: unreadable {label}") from exc


def _decode_json(content: bytes, label: str) -> object:
    try:
        return json.loads(content.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise AccessIndexSchemaError(f"refused: unreadable {label}") from exc


def _validation_error(error: object) -> AccessIndexSchemaError:
    path = "$"
    for part in getattr(error, "absolute_path", ()):
        path += f"[{part}]" if isinstance(part, int) else (f".{part}" if isinstance(part, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) else ".<property>")
    return AccessIndexSchemaError(f"refused: access index validation failed at {path} ({getattr(error, 'validator', None) or 'unknown'})")


def _validate_schema(index: object, schema: object) -> None:
    try:
        Draft202012Validator.check_schema(schema)
        if not isinstance(schema, dict) or not isinstance(schema.get("$id"), str):
            raise AccessIndexSchemaError("refused: invalid access index schema")
        refs = Registry().with_resource(schema["$id"], Resource.from_contents(schema, default_specification=DRAFT202012))
        errors = list(Draft202012Validator(schema, registry=refs, format_checker=FORMAT_CHECKER).iter_errors(index))
    except SchemaError as exc:
        raise AccessIndexSchemaError("refused: invalid access index schema") from exc
    except Unresolvable as exc:
        raise AccessIndexSchemaError("refused: unresolved schema reference") from exc
    if errors:
        raise _validation_error(errors[0])


def _validated_registry_snapshot(registry_snapshot: object) -> registry.ValidatedSnapshot:
    """Revalidate and bind a caller snapshot to its exact Registry bytes."""

    if not isinstance(registry_snapshot, registry.ValidatedSnapshot):
        raise AccessIndexRegistryBindingError("refused: invalid Registry snapshot binding")
    try:
        return registry.validate_snapshot(
            registry_snapshot.raw,
            registry_snapshot.schema_raw,
            expected_sha256=_sha256(registry_snapshot.raw),
        )
    except registry.RegistryError as exc:
        raise AccessIndexRegistryBindingError("refused: invalid Registry snapshot binding") from exc


def _source_registry_sha256(index: object) -> str:
    if not isinstance(index, dict):
        raise AccessIndexRegistryBindingError("refused: invalid Registry digest binding")
    source_revision = index.get("source_revision")
    if not isinstance(source_revision, str):
        raise AccessIndexRegistryBindingError("refused: invalid Registry digest binding")
    for grammar in (REGISTRY_SOURCE_REVISION, LEGACY_REGISTRY_SOURCE_REVISION):
        match = grammar.fullmatch(source_revision)
        if match is not None:
            return match.group(1)
    raise AccessIndexRegistryBindingError("refused: invalid Registry digest binding")


def _validate_semantics(index: object, installed_registry: Mapping, registry_sha256: str) -> None:
    if not isinstance(index, dict) or not isinstance(index.get("entries"), list):
        raise AccessIndexSchemaError("refused: access index root must be an object")
    if _source_registry_sha256(index) != registry_sha256:
        raise AccessIndexRegistryBindingError("refused: Registry digest binding mismatch")
    entries = index["entries"]
    if not 12 <= len(entries) <= 20:
        raise AccessIndexSchemaError("refused: access index must contain 12 through 20 entries")
    ids = [entry.get("id") for entry in entries if isinstance(entry, dict)]
    if len(ids) != len(entries) or len(ids) != len(set(ids)):
        raise DuplicateEntryIdError("refused: duplicate stable entry IDs")
    entry_ids = set(ids)
    resource_ids = {item.get("id") for item in installed_registry.get("resources", []) if isinstance(item, Mapping)}
    for entry in entries:
        for resource_id in entry.get("resource_ids", []):
            if resource_id not in resource_ids:
                raise AccessIndexSchemaError("refused: unknown registered resource ID")
        for targets in entry.get("links", {}).values():
            if any(target not in entry_ids for target in targets):
                raise AccessIndexSchemaError("refused: unknown typed-link target")
        if any(item.get("entry_id") not in entry_ids for item in entry.get("follow_if_thin", [])):
            raise AccessIndexSchemaError("refused: unknown fallback target")
    graph = {entry["id"]: [item["entry_id"] for item in entry.get("follow_if_thin", [])] for entry in entries}
    visiting: set[str] = set(); visited: set[str] = set()
    def visit(node: str) -> None:
        if node in visiting:
            raise AccessIndexSchemaError("refused: follow_if_thin cycle")
        if node not in visited:
            visiting.add(node)
            for target in graph[node]: visit(target)
            visiting.remove(node); visited.add(node)
    for node in graph: visit(node)


def validate_snapshot(index_bytes: bytes, schema_bytes: bytes, registry_snapshot: object, *, expected_sha256: str | None = None) -> ValidatedSnapshot:
    """Validate captured Access Index bytes against exact validated Registry bytes.

    This additive API deliberately never reads an installation, so callers can
    prove that planning consumed the exact snapshot covered by their receipts.
    """
    actual = _sha256(index_bytes)
    if expected_sha256 is not None and actual != expected_sha256:
        raise AccessIndexDigestMismatchError("refused: access index snapshot digest mismatch")
    validated_registry = _validated_registry_snapshot(registry_snapshot)
    value = _decode_json(index_bytes, "access index snapshot")
    schema = _decode_json(schema_bytes, "access index schema snapshot")
    _validate_schema(value, schema)
    _validate_semantics(value, validated_registry.value, validated_registry.sha256)
    return ValidatedSnapshot(index_bytes, schema_bytes, _freeze(value), actual, _sha256(schema_bytes))


def _validate_installed_snapshot_at(
    root: pathlib.Path,
    registry_snapshot: object,
    *,
    expected: dict[str, str] | None = None,
    generation_id: str | None,
) -> ValidatedSnapshot:
    """Validate installed bytes at an already resolved immutable view root."""
    paths = AccessIndexPaths(root)
    index_bytes = _read_bytes(paths.index, "installed access index")
    schema_bytes = _read_bytes(paths.schema, "installed schema")
    digest_bytes = _read_bytes(paths.digest, "installed access index digest")
    receipt_bytes = _read_bytes(paths.receipt, "installation receipt")
    receipt_digest_bytes = _read_bytes(paths.receipt_digest, "installed receipt digest")
    if expected is not None:
        actual_members = {
            "schema": _sha256(schema_bytes),
            "index": _sha256(index_bytes),
            "digest": _sha256(digest_bytes),
            "receipt": _sha256(receipt_bytes),
            "receipt_digest": _sha256(receipt_digest_bytes),
        }
        if actual_members != expected:
            raise AccessIndexDigestMismatchError("refused: immutable Access Index member mismatch")
    try:
        digest, receipt_digest = digest_bytes.decode("ascii"), receipt_digest_bytes.decode("ascii")
    except UnicodeError as exc:
        raise AccessIndexDigestMismatchError("refused: malformed installed evidence digest") from exc
    if not re.fullmatch(r"[0-9a-f]{64}\n", digest) or not re.fullmatch(r"[0-9a-f]{64}\n", receipt_digest):
        raise AccessIndexDigestMismatchError("refused: malformed installed evidence digest")
    receipt = _decode_json(receipt_bytes, "installation receipt")
    if not isinstance(receipt, dict) or _sha256(receipt_bytes) != receipt_digest[:-1]:
        raise AccessIndexDigestMismatchError("refused: installed receipt digest mismatch")
    snapshot = validate_snapshot(index_bytes, schema_bytes, registry_snapshot, expected_sha256=digest[:-1])
    schema = _decode_json(schema_bytes, "installed schema")
    if (receipt.get("index_sha256") != snapshot.sha256 or receipt.get("schema_sha256") != snapshot.schema_sha256 or
            not isinstance(schema, dict) or receipt.get("schema_id") != schema.get("$id")):
        raise AccessIndexDigestMismatchError("refused: installed Access Index receipt linkage mismatch")
    return ValidatedSnapshot(
        snapshot.raw,
        snapshot.schema_raw,
        snapshot.value,
        snapshot.sha256,
        snapshot.schema_sha256,
        generation_id,
        root,
    )


def validate_installed_snapshot(
    registry_snapshot: object,
    *,
    home: str | pathlib.Path | None = None,
    resolved_view: object | None = None,
) -> ValidatedSnapshot:
    """Resolve Access Index and Registry from the same generation view."""
    from . import immutable_generation

    selected = home if home is not None else os.environ.get("GLITCH_CONTINUITY_HOME")
    if not selected:
        raise AccessIndexError("refused: GLITCH_CONTINUITY_HOME or --home is required")
    with immutable_generation.RootIdentityGuard(selected) as guarded_root:
        resolve_home(guarded_root)
        if resolved_view is None:
            view = immutable_generation._resolve_generation_view(guarded_root)
        else:
            view = resolved_view
            immutable_generation._assert_resolved_view_root(view, guarded_root)
        return _validated_snapshot_from_view(registry_snapshot, view)


def _validated_snapshot_from_view(registry_snapshot: object, view: object) -> ValidatedSnapshot:
    registry_generation = getattr(registry_snapshot, "generation_id", None)
    registry_root = getattr(registry_snapshot, "view_root", None)
    if registry_root is not None and (
        registry_generation != getattr(view, "generation_id", None)
        or pathlib.Path(registry_root) != pathlib.Path(view.registry_root)
    ):
        raise AccessIndexError("refused: Registry and Access Index views differ")
    cached = getattr(view, "access_snapshot", None)
    if cached is not None:
        rebound = validate_snapshot(
            cached.raw,
            cached.schema_raw,
            registry_snapshot,
            expected_sha256=cached.sha256,
        )
        return ValidatedSnapshot(
            rebound.raw,
            rebound.schema_raw,
            rebound.value,
            rebound.sha256,
            rebound.schema_sha256,
            getattr(view, "generation_id", None),
            pathlib.Path(view.access_root),
        )
    return _validate_installed_snapshot_at(
        view.access_root,
        registry_snapshot,
        generation_id=getattr(view, "generation_id", None),
    )


def _atomic_write(path: pathlib.Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent); temp = pathlib.Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists(): temp.unlink()


def _backup(paths: AccessIndexPaths) -> None:
    existing = [path for path in (paths.schema, paths.index, paths.digest, paths.receipt, paths.receipt_digest) if path.exists()]
    if not existing: return
    backup = paths.home / f"access-index-backup-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    if backup.exists(): raise AccessIndexError("refused: backup destination already exists")
    for source in existing:
        destination = backup / source.relative_to(paths.home); destination.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(source, destination)


def _replace_complete_installation(paths: AccessIndexPaths, contents: dict[pathlib.Path, bytes]) -> None:
    """Replace all live files or restore the exact former installation."""
    previous: dict[pathlib.Path, bytes | None] = {}
    for path in contents:
        previous[path] = path.read_bytes() if path.exists() else None
    try:
        for path, content in contents.items():
            _atomic_write(path, content)
    except OSError as exc:
        rollback_error = None
        for path, old in previous.items():
            try:
                if old is None:
                    if path.exists(): path.unlink()
                else:
                    _atomic_write(path, old)
            except OSError as restore_exc:
                rollback_error = restore_exc
        if rollback_error:
            raise AccessIndexError("refused: access index write failed and rollback failed") from rollback_error
        raise AccessIndexError("refused: unable to write access index installation") from exc


def install(*, source: pathlib.Path, schema_source: pathlib.Path, expected_sha256: str, home: str | pathlib.Path | None = None, replace: bool = False) -> AccessIndexPaths:
    paths = resolve_home(home)
    if not paths.home.exists():
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise AccessIndexDigestMismatchError("refused: --expect-sha256 must be a lowercase SHA-256 digest")
        if _sha256(_read_bytes(source, "source access index")) != expected_sha256:
            raise AccessIndexDigestMismatchError("refused: access index digest does not match --expect-sha256")
    from .immutable_generation_mutation import legacy_install_lock

    with legacy_install_lock(paths.home):
        return _install_under_lock(
            paths=paths,
            source=source,
            schema_source=schema_source,
            expected_sha256=expected_sha256,
            replace=replace,
        )


def _install_under_lock(*, paths: AccessIndexPaths, source: pathlib.Path, schema_source: pathlib.Path, expected_sha256: str, replace: bool) -> AccessIndexPaths:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise AccessIndexDigestMismatchError("refused: --expect-sha256 must be a lowercase SHA-256 digest")
    source_bytes = _read_bytes(source, "source access index"); schema_bytes = _read_bytes(schema_source, "source schema")
    actual = _sha256(source_bytes)
    if actual != expected_sha256: raise AccessIndexDigestMismatchError("refused: access index digest does not match --expect-sha256")
    index = _decode_json(source_bytes, "source access index"); schema = _decode_json(schema_bytes, "source schema")
    _validate_schema(index, schema)
    try:
        installed_registry = registry.validate_installed_snapshot(home=paths.home)
    except registry.RegistryError as exc:
        raise AccessIndexError("refused: installed Resource Registry is missing or invalid") from exc
    _validate_semantics(index, installed_registry.value, installed_registry.sha256)
    existing = any(path.exists() for path in (paths.schema, paths.index, paths.digest, paths.receipt))
    if existing and not replace: raise AccessIndexError("refused: access index already installed; pass --replace to preserve a backup and replace it")
    if existing: _backup(paths)
    schema_digest = _sha256(schema_bytes)
    receipt = {"schema_id": schema.get("$id") if isinstance(schema, dict) else None, "index_sha256": actual, "schema_sha256": schema_digest, "installed_at": dt.datetime.now(dt.timezone.utc).isoformat(), "entry_count": len(index["entries"]), "source_filenames": {"index": source.name, "schema": schema_source.name}}
    receipt_bytes = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("utf-8")
    _replace_complete_installation(paths, {
        paths.schema: schema_bytes, paths.index: source_bytes, paths.digest: f"{actual}\n".encode("ascii"),
        paths.receipt: receipt_bytes, paths.receipt_digest: f"{_sha256(receipt_bytes)}\n".encode("ascii"),
    })
    return paths


def validate(*, home: str | pathlib.Path | None = None) -> tuple[AccessIndexPaths, dict]:
    try:
        registry_snapshot = registry.validate_installed_snapshot(home=home)
        snapshot = validate_installed_snapshot(registry_snapshot, home=home)
    except registry.RegistryError as exc:
        raise AccessIndexError("refused: installed Resource Registry is missing or invalid") from exc
    root = snapshot.view_root or resolve_home(home).home
    return AccessIndexPaths(root), _decode_json(snapshot.raw, "installed access index")


def resolve(entry_id: str, *, home: str | pathlib.Path | None = None) -> dict:
    _, index = validate(home=home)
    for entry in index["entries"]:
        if entry["id"] == entry_id: return entry
    raise UnknownEntryIdError("refused: unknown entry ID")

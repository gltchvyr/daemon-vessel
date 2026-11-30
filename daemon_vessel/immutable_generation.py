"""Read-only Phase A support for the V5R1 immutable-generation format.

The module verifies and resolves generations.  It intentionally contains no
publication, pointer replacement, deletion, repair, or migration operation.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012


SCHEMA_DIR = pathlib.Path(__file__).with_name("schemas")
HEX = re.compile(r"^[0-9a-f]{64}$")
SAFE_SOURCE_PATH = re.compile(
    r"^(?!/)(?!.*(?:^|/)\.?(?:/|$))(?!.*//)"
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$"
)
SAFE_INTEGER = (1 << 53) - 1
REPARSE_POINT = 0x400
CONTENT_MANIFEST_SCHEMA_ID = "https://gltch.invalid/schemas/immutable-generation-content-manifest/0.5.1"
ZERO_ATTESTATION_SCHEMA_ID = "https://gltch.invalid/schemas/generation-zero-attestation/0.5.1"
SCHEMA_CATALOG_FILENAME = "immutable-generation-schema-catalog-v5r2.json"
CONTENT_MANIFEST_SCHEMA_NAME = "gltch.immutable-generation-content-manifest/0.5.1"
ZERO_ATTESTATION_SCHEMA_NAME = "gltch.generation-zero-attestation/0.5.1"
GENERATION_CONTROL_PATHS = frozenset({
    "manifest.json", "generation-receipt.json", "generation-envelope.json",
})
SOURCE_RESERVED_PREFIXES = (
    "control/", ".tmp/", "schemas/", "evidence/", "mirrors/",
    "contracts/", "registry/", "index/",
)
SOURCE_AUTHORITY_ALLOWLIST = frozenset({"original", "authoritative_mirror"})


class ImmutableGenerationRefusal(RuntimeError):
    """A privacy-safe, stable semantic refusal."""

    def __init__(
        self,
        code: str,
        *,
        resource_id: str | None = None,
        locator_ordinal: int | None = None,
        generation_prefix: str | None = None,
    ):
        self.code = code
        self.diagnostic = {
            "code": code,
            **({"resource_id": resource_id} if resource_id is not None else {}),
            **({"locator_ordinal": locator_ordinal} if locator_ordinal is not None else {}),
            **({"generation_prefix": generation_prefix} if generation_prefix is not None else {}),
        }
        super().__init__(f"refused: {code}")


@dataclass(frozen=True)
class GenerationLayout:
    """All V5R1 paths relative to an explicit external home."""

    home: pathlib.Path
    control_root: str = "control"
    generation_root: str = "generations"

    registry: Mapping[str, str] = MappingProxyType({
        "schema": "contracts/resource-registry.schema.json",
        "resources": "registry/resources.json",
        "digest": "registry/resources.sha256",
        "receipt": "registry/install-receipt.json",
    })
    access_index: Mapping[str, str] = MappingProxyType({
        "schema": "contracts/access-index.schema.json",
        "index": "index/access-index.json",
        "digest": "index/access-index.sha256",
        "receipt": "index/install-receipt.json",
        "receipt_digest": "index/install-receipt.sha256",
    })
    mirrors: Mapping[str, str] = MappingProxyType({
        "registry": "mirrors/registry/resources.json",
        "access_index": "mirrors/access-index/access-index.json",
    })
    evidence: Mapping[str, str] = MappingProxyType({
        "m2": "evidence/m2/retained-m2.json",
        "m3": "evidence/m3/retained-m3.json",
    })

    @property
    def control(self) -> pathlib.Path:
        return self.home / self.control_root

    @property
    def schemas(self) -> pathlib.Path:
        return self.control / "schemas"

    @property
    def catalog(self) -> pathlib.Path:
        return self.schemas / "catalog.json"

    @property
    def zero_manifest(self) -> pathlib.Path:
        return self.control / "generation-zero-content-manifest.json"

    @property
    def zero_attestation(self) -> pathlib.Path:
        return self.control / "generation-zero-attestation.json"

    @property
    def marker(self) -> pathlib.Path:
        return self.control / "immutable-migration-marker.json"

    @property
    def active_pointer(self) -> pathlib.Path:
        return self.control / "active-generation.json"

    @property
    def rollback_pointer(self) -> pathlib.Path:
        return self.control / "rollback-pointer.json"

    @property
    def pointer_history(self) -> pathlib.Path:
        return self.control / "prior-pointers"

    @property
    def external_audits(self) -> pathlib.Path:
        return self.control / "post-activation-audits"

    @property
    def temporary(self) -> pathlib.Path:
        return self.control / ".tmp"

    def generation(self, generation_id: str) -> pathlib.Path:
        if not HEX.fullmatch(generation_id):
            raise ImmutableGenerationRefusal("pointer_identity")
        return self.home / self.generation_root / generation_id

    def footprint(self) -> tuple[pathlib.Path, ...]:
        return (
            self.schemas,
            self.zero_manifest,
            self.zero_attestation,
            self.marker,
            self.active_pointer,
            self.rollback_pointer,
            self.pointer_history,
            self.external_audits,
            self.temporary,
        )


def fixed_member_paths() -> tuple[str, ...]:
    """Return the unchanged V5R1 payload-member set in canonical order."""

    layout = GenerationLayout(pathlib.Path("."))
    return (
        *layout.registry.values(),
        *layout.access_index.values(),
        *layout.mirrors.values(),
        *layout.evidence.values(),
        "evidence/git-lineage.json",
        "evidence/materialization.json",
    )


def _assert_json_value(value: Any) -> None:
    if value is None or isinstance(value, (str, bool)):
        if isinstance(value, str) and any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ImmutableGenerationRefusal("canonical_bytes")
        return
    if isinstance(value, int) and not isinstance(value, bool):
        if not -SAFE_INTEGER <= value <= SAFE_INTEGER:
            raise ImmutableGenerationRefusal("canonical_bytes")
        return
    if isinstance(value, float) or isinstance(value, tuple):
        raise ImmutableGenerationRefusal("canonical_bytes")
    if isinstance(value, list):
        for child in value:
            _assert_json_value(child)
        return
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ImmutableGenerationRefusal("canonical_bytes")
        for key, child in value.items():
            _assert_json_value(key)
            _assert_json_value(child)
        return
    raise ImmutableGenerationRefusal("canonical_bytes")


def jcs(value: Any) -> bytes:
    """Canonicalize the deliberately bounded JSON subset used by V5R1.

    Floats are not accepted: Python does not ship the ECMAScript number
    rendering required by RFC 8785. Tuples and integers outside the exact
    IEEE-754 integer range are rejected for the same fail-closed reason.
    """

    _assert_json_value(value)

    def emit(item: Any) -> str:
        if item is None:
            return "null"
        if item is True:
            return "true"
        if item is False:
            return "false"
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        if isinstance(item, int):
            return str(item)
        if isinstance(item, list):
            return "[" + ",".join(emit(child) for child in item) + "]"
        return "{" + ",".join(
            json.dumps(key, ensure_ascii=False, separators=(",", ":")) + ":" + emit(item[key])
            for key in sorted(item, key=lambda candidate: candidate.encode("utf-16be"))
        ) + "}"

    try:
        return emit(value).encode("utf-8")
    except UnicodeError as exc:
        raise ImmutableGenerationRefusal("canonical_bytes") from exc


def sha256_jcs(value: Any) -> str:
    return hashlib.sha256(jcs(value)).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class PreparedSourceMembers:
    """Exact source bytes and descriptors bound to one validated Registry."""

    registry_sha256: str
    descriptors: tuple[Mapping[str, Any], ...]
    members: Mapping[str, bytes]


def _source_path_collision(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _source_path_allowed(path: object) -> bool:
    return isinstance(path, str) and SAFE_SOURCE_PATH.fullmatch(path) is not None


def eligible_source_locator(locator: Mapping[str, Any]) -> bool:
    """Apply the V5R2R2 positive authority rule and retained predicates."""

    return (
        locator.get("authority") in SOURCE_AUTHORITY_ALLOWLIST
        and locator.get("surface") == "continuity_home"
        and locator.get("access_mode") == "local"
        and locator.get("status") == "active"
        and _source_path_allowed(locator.get("uri"))
        and isinstance(locator.get("content_hash"), str)
        and HEX.fullmatch(locator["content_hash"]) is not None
    )


def validate_source_locator_structure(
    locator: Mapping[str, Any],
    *,
    resource_id: object = None,
    locator_ordinal: object = None,
    generation_id: str | None = None,
) -> None:
    """Validate source-path structure before applying authority eligibility."""

    attempted = (
        locator.get("surface") == "continuity_home"
        and locator.get("access_mode") == "local"
        and locator.get("status") == "active"
    )
    if (
        attempted
        and isinstance(locator.get("content_hash"), str)
        and HEX.fullmatch(locator["content_hash"])
        and not _source_path_allowed(locator.get("uri"))
    ):
        raise _source_refusal(
            "source_path",
            resource_id,
            locator_ordinal,
            generation_id,
        )


def source_locator_identity(resource_id: str, ordinal: int, locator: Mapping[str, Any]) -> str:
    identity_input = {
        "resource_id": resource_id,
        "locator_ordinal": ordinal,
        "surface": locator["surface"],
        "uri": locator["uri"],
        "authority": locator["authority"],
        "access_mode": locator["access_mode"],
        "status": locator["status"],
        "version_ref": locator.get("version_ref"),
        "content_hash": locator["content_hash"],
    }
    return sha256_jcs(identity_input)


def _source_descriptor(
    resource_id: str,
    ordinal: int,
    locator: Mapping[str, Any],
    raw: bytes,
) -> Mapping[str, Any]:
    return MappingProxyType({
        "resource_id": resource_id,
        "locator_ordinal": ordinal,
        "locator_identity": source_locator_identity(resource_id, ordinal, locator),
        "surface": locator["surface"],
        "locator_uri": locator["uri"],
        "member_path": locator["uri"],
        "sha256": sha256_bytes(raw),
        "bytes": len(raw),
        "authority": locator["authority"],
        "access_mode": locator["access_mode"],
        "status": locator["status"],
        "version_ref": locator.get("version_ref"),
        "content_hash": locator["content_hash"],
    })


def _descriptor_sort_key(descriptor: Mapping[str, Any]) -> tuple[bytes, int, bytes]:
    return (
        descriptor["resource_id"].encode("utf-8"),
        descriptor["locator_ordinal"],
        descriptor["locator_identity"].encode("ascii"),
    )


def _source_refusal(
    code: str,
    resource_id: object = None,
    locator_ordinal: object = None,
    generation_id: str | None = None,
) -> ImmutableGenerationRefusal:
    public_id = resource_id if isinstance(resource_id, str) and len(resource_id) <= 200 else None
    ordinal = locator_ordinal if type(locator_ordinal) is int and locator_ordinal >= 0 else None
    prefix = generation_id[:12] if isinstance(generation_id, str) and HEX.fullmatch(generation_id) else None
    return ImmutableGenerationRefusal(
        code,
        resource_id=public_id,
        locator_ordinal=ordinal,
        generation_prefix=prefix,
    )


def prepare_source_members(
    registry_snapshot: Any,
    members: Mapping[str, bytes],
    *,
    generation_id: str | None = None,
) -> PreparedSourceMembers:
    """Validate and freeze the exact eligible-locator/source-member bijection."""

    from . import registry

    if not isinstance(registry_snapshot, registry.ValidatedSnapshot) or not isinstance(members, Mapping):
        raise _source_refusal("source_bijection", generation_id=generation_id)
    try:
        validated = registry.validate_snapshot(
            registry_snapshot.raw,
            registry_snapshot.schema_raw,
            expected_sha256=registry_snapshot.sha256,
        )
    except registry.RegistrySchemaError as exc:
        raise _source_refusal("registry_schema", generation_id=generation_id) from exc
    except registry.DuplicateResourceIdError as exc:
        raise _source_refusal("source_bijection", generation_id=generation_id) from exc
    except registry.RegistryError as exc:
        raise _source_refusal("source_bijection", generation_id=generation_id) from exc
    if validated.sha256 != registry_snapshot.sha256 or validated.value != registry_snapshot.value:
        raise _source_refusal("source_bijection", generation_id=generation_id)

    supplied: dict[str, bytes] = {}
    for path, raw in members.items():
        if not isinstance(path, str) or not isinstance(raw, bytes):
            raise _source_refusal("source_bijection", generation_id=generation_id)
        supplied[path] = bytes(raw)

    resources = validated.value.get("resources") if isinstance(validated.value, Mapping) else None
    if not isinstance(resources, tuple):
        raise _source_refusal("source_bijection", generation_id=generation_id)
    eligible: list[tuple[str, int, Mapping[str, Any]]] = []
    resource_ids: set[str] = set()
    for resource in resources:
        if not isinstance(resource, Mapping):
            raise _source_refusal("source_bijection", generation_id=generation_id)
        resource_id = resource.get("id")
        if not isinstance(resource_id, str) or resource_id in resource_ids:
            raise _source_refusal("source_bijection", resource_id, generation_id=generation_id)
        resource_ids.add(resource_id)
        locators = resource.get("locators", ())
        if not isinstance(locators, tuple):
            raise _source_refusal("source_bijection", resource_id, generation_id=generation_id)
        resource_eligible = 0
        for ordinal, locator in enumerate(locators):
            if not isinstance(locator, Mapping):
                raise _source_refusal("source_bijection", resource_id, ordinal, generation_id)
            validate_source_locator_structure(
                locator,
                resource_id=resource_id,
                locator_ordinal=ordinal,
                generation_id=generation_id,
            )
            if eligible_source_locator(locator):
                resource_eligible += 1
                eligible.append((resource_id, ordinal, locator))
        if resource_eligible > 1:
            raise _source_refusal("source_bijection", resource_id, generation_id=generation_id)

    expected_paths = {locator["uri"] for _, _, locator in eligible}
    if set(supplied) - expected_paths:
        raise _source_refusal("extra_member", generation_id=generation_id)
    if expected_paths - set(supplied):
        raise _source_refusal("source_bijection", generation_id=generation_id)

    descriptors: list[Mapping[str, Any]] = []
    identities: set[str] = set()
    source_paths: list[str] = []
    fixed = fixed_member_paths()
    reserved_roots = tuple(prefix[:-1] for prefix in SOURCE_RESERVED_PREFIXES)
    for resource_id, ordinal, locator in eligible:
        path = locator["uri"]
        if path in source_paths:
            raise _source_refusal("source_bijection", resource_id, ordinal, generation_id)
        if (
            any(_source_path_collision(path, candidate) for candidate in fixed)
            or any(_source_path_collision(path, candidate) for candidate in GENERATION_CONTROL_PATHS)
            or any(path == root or path.startswith(root + "/") for root in reserved_roots)
            or any(_source_path_collision(path, candidate) for candidate in source_paths)
        ):
            raise _source_refusal("source_path", resource_id, ordinal, generation_id)
        source_paths.append(path)
        raw = supplied[path]
        if sha256_bytes(raw) != locator["content_hash"]:
            raise _source_refusal("source_member", resource_id, ordinal, generation_id)
        descriptor = _source_descriptor(resource_id, ordinal, locator, raw)
        if descriptor["locator_identity"] in identities:
            raise _source_refusal("source_bijection", resource_id, ordinal, generation_id)
        identities.add(descriptor["locator_identity"])
        descriptors.append(descriptor)
    descriptors.sort(key=_descriptor_sort_key)
    frozen_members = MappingProxyType({descriptor["member_path"]: supplied[descriptor["member_path"]] for descriptor in descriptors})
    return PreparedSourceMembers(validated.sha256, tuple(descriptors), frozen_members)


def _duplicate_key(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ImmutableGenerationRefusal("canonical_bytes")
        result[key] = value
    return result


def _reject_number(_value: str) -> Any:
    raise ImmutableGenerationRefusal("canonical_bytes")


def parse_canonical_json(raw: bytes) -> Any:
    """Parse one exact canonical JSON value, rejecting all trailing material."""

    if raw.startswith(b"\xef\xbb\xbf"):
        raise ImmutableGenerationRefusal("canonical_bytes")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_duplicate_key,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except ImmutableGenerationRefusal:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ImmutableGenerationRefusal("canonical_bytes") from exc
    _assert_json_value(value)
    if jcs(value) != raw:
        raise ImmutableGenerationRefusal("canonical_bytes")
    return value


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & REPARSE_POINT)


def _identity(info: os.stat_result) -> tuple[int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mode)


@dataclass
class _GuardedComponent:
    path: pathlib.Path
    identity: tuple[int, int, int]
    descriptor: int | None = None
    handle: int | None = None
    handle_identity: tuple[int, int, int] | None = None


def _windows_open_directory(path: pathlib.Path) -> tuple[int, tuple[int, int, int]]:
    import ctypes
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", wintypes.FILETIME),
            ("access", wintypes.FILETIME),
            ("write", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    handle = create(
        str(path),
        0x80,  # FILE_READ_ATTRIBUTES
        0x1 | 0x2 | 0x4,  # share read, write, and delete
        None,
        3,  # OPEN_EXISTING
        0x02000000 | 0x00200000,  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "unable to open root component")
    information = FileInformation()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(information)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise OSError(error, "unable to identify root component")
    if information.attributes & REPARSE_POINT:
        kernel.CloseHandle(handle)
        raise ImmutableGenerationRefusal("control_footprint")
    return int(handle), (information.volume, information.index_high, information.index_low)


def _windows_handle_identity(handle: int) -> tuple[int, int, int]:
    import ctypes
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", wintypes.FILETIME),
            ("access", wintypes.FILETIME),
            ("write", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    information = FileInformation()
    if not kernel.GetFileInformationByHandle(wintypes.HANDLE(handle), ctypes.byref(information)):
        raise OSError(ctypes.get_last_error(), "unable to re-identify root component")
    if information.attributes & REPARSE_POINT:
        raise ImmutableGenerationRefusal("control_footprint")
    return (information.volume, information.index_high, information.index_low)


def _windows_close_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(handle))


class RootIdentityGuard:
    """Hold and recheck every existing caller-supplied root component."""

    def __init__(self, supplied: str | pathlib.Path):
        text = str(supplied)
        if not text or "\x00" in text:
            raise ImmutableGenerationRefusal("control_footprint")
        expanded = pathlib.Path(supplied).expanduser()
        if ".." in expanded.parts:
            raise ImmutableGenerationRefusal("control_footprint")
        self.lexical = expanded if expanded.is_absolute() else pathlib.Path.cwd() / expanded
        self.root: pathlib.Path | None = None
        self.components: list[_GuardedComponent] = []

    def __enter__(self) -> pathlib.Path:
        try:
            anchor = pathlib.Path(self.lexical.anchor)
            current = anchor
            parts = self.lexical.parts[1:] if self.lexical.anchor else self.lexical.parts
            candidates = [anchor]
            for part in parts:
                current = current / part
                candidates.append(current)
            for candidate in candidates:
                if not os.path.lexists(candidate):
                    break
                info = os.lstat(candidate)
                if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
                    raise ImmutableGenerationRefusal("control_footprint")
                component = _GuardedComponent(candidate, _identity(info))
                if os.name == "nt":
                    component.handle, component.handle_identity = _windows_open_directory(candidate)
                else:
                    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
                    component.descriptor = os.open(candidate, flags)
                    if _identity(os.fstat(component.descriptor)) != component.identity:
                        raise ImmutableGenerationRefusal("control_footprint")
                self.components.append(component)
            self.root = self.lexical.resolve(strict=False)
            self.verify()
            return self.root
        except ImmutableGenerationRefusal:
            self.close()
            raise
        except OSError as exc:
            self.close()
            raise ImmutableGenerationRefusal("control_footprint") from exc

    def verify(self) -> None:
        try:
            for component in self.components:
                info = os.lstat(component.path)
                if stat.S_ISLNK(info.st_mode) or _is_reparse(info) or _identity(info) != component.identity:
                    raise ImmutableGenerationRefusal("control_footprint")
                if component.descriptor is not None and _identity(os.fstat(component.descriptor)) != component.identity:
                    raise ImmutableGenerationRefusal("control_footprint")
                if component.handle is not None and _windows_handle_identity(component.handle) != component.handle_identity:
                    raise ImmutableGenerationRefusal("control_footprint")
        except ImmutableGenerationRefusal:
            raise
        except OSError as exc:
            raise ImmutableGenerationRefusal("control_footprint") from exc

    def close(self) -> None:
        for component in reversed(self.components):
            if component.descriptor is not None:
                os.close(component.descriptor)
                component.descriptor = None
            if component.handle is not None:
                _windows_close_handle(component.handle)
                component.handle = None
        self.components.clear()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        verification_error: ImmutableGenerationRefusal | None = None
        try:
            self.verify()
        except ImmutableGenerationRefusal as caught:
            verification_error = caught
        finally:
            self.close()
        if verification_error is not None:
            raise verification_error


def _safe_relative(path: str) -> pathlib.PurePosixPath:
    candidate = pathlib.PurePosixPath(path)
    if (
        not path
        or candidate.is_absolute()
        or candidate.as_posix() != path
        or any(part in {"", ".", ".."} for part in candidate.parts)
        or "\\" in path
    ):
        raise ImmutableGenerationRefusal("member_identity")
    return candidate


def _safe_path(root: pathlib.Path, relative: str, *, directory: bool = False) -> pathlib.Path:
    parts = _safe_relative(relative).parts
    current = root
    try:
        root_info = os.lstat(root)
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode) or _is_reparse(root_info):
            raise ImmutableGenerationRefusal("path_identity")
        identities = [(root, _identity(root_info))]
        for index, part in enumerate(parts):
            current = current / part
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
                raise ImmutableGenerationRefusal("path_identity")
            expected_directory = directory or index < len(parts) - 1
            if expected_directory != stat.S_ISDIR(info.st_mode):
                raise ImmutableGenerationRefusal("path_identity")
            if not expected_directory and not stat.S_ISREG(info.st_mode):
                raise ImmutableGenerationRefusal("path_identity")
            identities.append((current, _identity(info)))
        for candidate, expected in identities:
            if _identity(os.lstat(candidate)) != expected:
                raise ImmutableGenerationRefusal("path_identity")
    except ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise ImmutableGenerationRefusal("path_identity") from exc
    return current


def _safe_read(root: pathlib.Path, relative: str, code: str) -> bytes:
    try:
        path = _safe_path(root, relative)
        before = os.lstat(path)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if _identity(opened) != _identity(before) or not stat.S_ISREG(opened.st_mode):
                raise ImmutableGenerationRefusal("path_identity")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        if _identity(os.lstat(path)) != _identity(before):
            raise ImmutableGenerationRefusal("path_identity")
        return b"".join(chunks)
    except ImmutableGenerationRefusal as exc:
        if exc.code == "path_identity":
            raise ImmutableGenerationRefusal(code) from exc
        raise
    except OSError as exc:
        raise ImmutableGenerationRefusal(code) from exc


def _canonical_from(root: pathlib.Path, relative: str, code: str) -> tuple[bytes, Any]:
    raw = _safe_read(root, relative, code)
    try:
        return raw, parse_canonical_json(raw)
    except ImmutableGenerationRefusal as exc:
        raise ImmutableGenerationRefusal(code if exc.code != "canonical_bytes" else "canonical_bytes") from exc


def _packaged(name: str) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = _safe_read(SCHEMA_DIR, name, "catalog_identity")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_duplicate_key)
    except ImmutableGenerationRefusal as exc:
        if exc.code == "canonical_bytes":
            raise ImmutableGenerationRefusal("catalog_identity") from exc
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ImmutableGenerationRefusal("catalog_identity") from exc
    if not isinstance(value, dict):
        raise ImmutableGenerationRefusal("catalog_identity")
    return raw, value


def verified_offline_catalog(control_schemas: pathlib.Path | None = None) -> Mapping[str, Mapping[str, Any]]:
    """Verify the six shipped schemas and, optionally, an exact installed copy."""

    catalog_raw, catalog = _packaged(SCHEMA_CATALOG_FILENAME)
    if set(catalog) != {"schema", "path", "resolution_base", "network_retrieval", "entries"}:
        raise ImmutableGenerationRefusal("catalog_identity")
    if (
        catalog.get("schema") != "gltch.immutable-generation-schema-catalog/0.5.1"
        or catalog.get("path") != "control/schemas/catalog.json"
        or catalog.get("resolution_base") != "control/schemas"
        or catalog.get("network_retrieval") != "forbidden"
    ):
        raise ImmutableGenerationRefusal("catalog_identity")
    entries = catalog.get("entries")
    if not isinstance(entries, list) or len(entries) != 6:
        raise ImmutableGenerationRefusal("catalog_identity")
    result: dict[str, Mapping[str, Any]] = {}
    filenames: set[str] = set()
    expected_names = {"catalog.json"}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"filename", "id", "bytes", "sha256"}:
            raise ImmutableGenerationRefusal("catalog_identity")
        filename, identifier = entry.get("filename"), entry.get("id")
        if not isinstance(filename, str) or pathlib.PurePosixPath(filename).name != filename:
            raise ImmutableGenerationRefusal("catalog_identity")
        if filename in filenames or not isinstance(identifier, str) or identifier in result:
            raise ImmutableGenerationRefusal("catalog_identity")
        raw, schema = _packaged(filename)
        if (
            len(raw) != entry.get("bytes")
            or sha256_bytes(raw) != entry.get("sha256")
            or schema.get("$id") != identifier
        ):
            raise ImmutableGenerationRefusal("catalog_identity")
        filenames.add(filename)
        expected_names.add(filename)
        result[identifier] = schema
    if control_schemas is not None:
        _safe_path(control_schemas.parent, control_schemas.name, directory=True)
        try:
            actual_names = {child.name for child in control_schemas.iterdir()}
        except OSError as exc:
            raise ImmutableGenerationRefusal("catalog_identity") from exc
        if actual_names != expected_names:
            raise ImmutableGenerationRefusal("catalog_identity")
        if _safe_read(control_schemas, "catalog.json", "catalog_identity") != catalog_raw:
            raise ImmutableGenerationRefusal("catalog_identity")
        for filename in filenames:
            if _safe_read(control_schemas, filename, "catalog_identity") != _packaged(filename)[0]:
                raise ImmutableGenerationRefusal("catalog_identity")
    return MappingProxyType(result)


def validate_schema(value: Any, schema_id: str, schemas: Mapping[str, Mapping[str, Any]] | None = None) -> None:
    _assert_json_value(value)
    available = schemas if schemas is not None else verified_offline_catalog()
    schema = available.get(schema_id)
    if schema is None:
        raise ImmutableGenerationRefusal("catalog_identity")
    references = Registry()
    for identifier, candidate in available.items():
        references = references.with_resource(identifier, Resource.from_contents(candidate, default_specification=DRAFT202012))
    try:
        errors = list(Draft202012Validator(schema, registry=references).iter_errors(value))
    except Unresolvable as exc:
        raise ImmutableGenerationRefusal("catalog_identity") from exc
    if errors:
        raise ImmutableGenerationRefusal("member_identity")


def _descriptor(value: Mapping[str, Any], role: str, path: str, classification: str) -> None:
    if value.get("role") != role or value.get("path") != path or value.get("classification") != classification:
        raise ImmutableGenerationRefusal("member_identity")
    size = value.get("bytes")
    if not HEX.fullmatch(str(value.get("sha256", ""))) or isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ImmutableGenerationRefusal("member_identity")


def verify_manifest(manifest: Mapping[str, Any], schemas: Mapping[str, Mapping[str, Any]] | None = None) -> None:
    validate_schema(manifest, CONTENT_MANIFEST_SCHEMA_ID, schemas)
    layout = GenerationLayout(pathlib.Path("."))
    for key, path in layout.registry.items():
        _descriptor(manifest["registry"][key], "registry." + key, path, "public" if key in {"schema", "resources"} else "operational")
    for key, path in layout.access_index.items():
        _descriptor(manifest["access_index"][key], "access_index." + key, path, "public" if key in {"schema", "index"} else "operational")
    if manifest["registry"]["digest"]["bytes"] != 65 or manifest["access_index"]["digest"]["bytes"] != 65 or manifest["access_index"]["receipt_digest"]["bytes"] != 65:
        raise ImmutableGenerationRefusal("member_identity")
    mirrors = {row.get("id"): row for row in manifest["mirrors"]}
    if set(mirrors) != {"registry", "access_index"} or len(mirrors) != 2:
        raise ImmutableGenerationRefusal("mirror_identity")
    for identity, member in (("registry", "resources"), ("access_index", "index")):
        row, source = mirrors[identity], manifest[identity][member]
        _descriptor(row, "mirror." + identity, layout.mirrors[identity], "operational")
        if row.get("source_role") != identity + "." + member or row.get("sha256") != source["sha256"] or row.get("bytes") != source["bytes"]:
            raise ImmutableGenerationRefusal("mirror_identity")
    _descriptor(manifest["retained_evidence"]["m2"], "evidence.m2", layout.evidence["m2"], "restricted")
    _descriptor(manifest["retained_evidence"]["m3"], "evidence.m3", layout.evidence["m3"], "restricted")
    lineage = {row.get("id"): row for row in manifest["lineage_evidence"]}
    if set(lineage) != {"git_lineage", "materialization"} or len(lineage) != 2:
        raise ImmutableGenerationRefusal("lineage_identity")
    literals = {"git_lineage": ("evidence.git_lineage", "evidence/git-lineage.json"), "materialization": ("evidence.materialization", "evidence/materialization.json")}
    for identity, needs_index in (("git_lineage", False), ("materialization", True)):
        row = lineage[identity]
        _descriptor(row, literals[identity][0], literals[identity][1], "restricted")
        source = manifest["registry"]["resources"]
        if row.get("registry_sha256") != source["sha256"] or row.get("registry_bytes") != source["bytes"]:
            raise ImmutableGenerationRefusal("lineage_identity")
        if needs_index:
            source = manifest["access_index"]["index"]
            if row.get("access_index_sha256") != source["sha256"] or row.get("access_index_bytes") != source["bytes"]:
                raise ImmutableGenerationRefusal("lineage_identity")
    source_members = manifest.get("source_members")
    if not isinstance(source_members, list):
        raise ImmutableGenerationRefusal("source_bijection")
    paths: list[str] = []
    identities: set[str] = set()
    locator_keys: set[tuple[str, int]] = set()
    descriptors: set[bytes] = set()
    for row in source_members:
        if not isinstance(row, Mapping):
            raise ImmutableGenerationRefusal("source_bijection")
        resource_id, ordinal = row.get("resource_id"), row.get("locator_ordinal")
        path, locator_uri = row.get("member_path"), row.get("locator_uri")
        if path != locator_uri:
            raise _source_refusal("source_bijection", resource_id, ordinal)
        if row.get("sha256") != row.get("content_hash"):
            raise _source_refusal("source_member", resource_id, ordinal)
        if not _source_path_allowed(path):
            raise _source_refusal("source_path", resource_id, ordinal)
        if (
            any(_source_path_collision(path, candidate) for candidate in fixed_member_paths())
            or any(_source_path_collision(path, candidate) for candidate in GENERATION_CONTROL_PATHS)
            or any(path == prefix[:-1] or path.startswith(prefix) for prefix in SOURCE_RESERVED_PREFIXES)
            or any(_source_path_collision(path, candidate) for candidate in paths)
        ):
            raise _source_refusal("source_path", resource_id, ordinal)
        key = (resource_id, ordinal)
        identity = row.get("locator_identity")
        canonical = jcs(dict(row))
        if key in locator_keys or identity in identities or canonical in descriptors:
            raise _source_refusal("source_bijection", resource_id, ordinal)
        locator_keys.add(key)
        identities.add(identity)
        descriptors.add(canonical)
        paths.append(path)
    if source_members != sorted(source_members, key=_descriptor_sort_key):
        raise ImmutableGenerationRefusal("source_bijection")


def _manifest_descriptors(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        *manifest["registry"].values(),
        *manifest["access_index"].values(),
        *manifest["mirrors"],
        *manifest["retained_evidence"].values(),
        *manifest["lineage_evidence"],
        *manifest["source_members"],
    ]


def _verify_descriptor_bytes(root: pathlib.Path, manifest: Mapping[str, Any]) -> Mapping[str, bytes]:
    descriptors = _manifest_descriptors(manifest)
    paths = [descriptor.get("path", descriptor.get("member_path")) for descriptor in descriptors]
    if len(paths) != len(set(paths)):
        raise ImmutableGenerationRefusal("member_identity")
    contents: dict[str, bytes] = {}
    for descriptor in descriptors:
        path = descriptor.get("path", descriptor.get("member_path"))
        is_source = "resource_id" in descriptor
        code = "source_member" if is_source else "member_identity"
        raw = _safe_read(root, path, code)
        if len(raw) != descriptor["bytes"] or sha256_bytes(raw) != descriptor["sha256"]:
            if is_source:
                raise _source_refusal(
                    "source_member",
                    descriptor.get("resource_id"),
                    descriptor.get("locator_ordinal"),
                )
            raise ImmutableGenerationRefusal("member_identity")
        content_key = descriptor.get("role")
        if content_key is None:
            content_key = "source:" + descriptor["locator_identity"]
        contents[content_key] = raw
    if contents["mirror.registry"] != contents["registry.resources"]:
        raise ImmutableGenerationRefusal("mirror_identity")
    if contents["mirror.access_index"] != contents["access_index.index"]:
        raise ImmutableGenerationRefusal("mirror_identity")
    return MappingProxyType(contents)


def _verify_members(root: pathlib.Path, manifest: Mapping[str, Any]) -> Mapping[str, bytes]:
    paths = [descriptor.get("path", descriptor.get("member_path")) for descriptor in _manifest_descriptors(manifest)]
    expected = {"manifest.json", "generation-receipt.json", "generation-envelope.json", *paths}
    try:
        actual = {child.relative_to(root).as_posix() for child in root.rglob("*") if child.is_file() or child.is_symlink() or _is_reparse(os.lstat(child))}
        directories = [child for child in root.rglob("*") if child.is_dir()]
    except OSError as exc:
        raise ImmutableGenerationRefusal("member_identity") from exc
    if actual != expected:
        raise ImmutableGenerationRefusal("member_identity")
    for directory in directories:
        _safe_path(root, directory.relative_to(root).as_posix(), directory=True)
    return _verify_descriptor_bytes(root, manifest)


def verify_source_bijection(
    manifest: Mapping[str, Any],
    registry_snapshot: Any,
    root: pathlib.Path,
    *,
    generation_id: str | None = None,
) -> PreparedSourceMembers:
    """Bind manifest descriptors and actual files to the validated Registry."""

    verify_manifest(manifest)
    supplied: dict[str, bytes] = {}
    for descriptor in manifest.get("source_members", []):
        if not isinstance(descriptor, Mapping):
            raise _source_refusal("source_bijection", generation_id=generation_id)
        path = descriptor.get("member_path")
        if not isinstance(path, str) or path in supplied:
            raise _source_refusal(
                "source_bijection",
                descriptor.get("resource_id"),
                descriptor.get("locator_ordinal"),
                generation_id,
            )
        supplied[path] = _safe_read(root, path, "source_member")
    prepared = prepare_source_members(
        registry_snapshot,
        supplied,
        generation_id=generation_id,
    )
    expected = [dict(descriptor) for descriptor in prepared.descriptors]
    actual = manifest.get("source_members")
    if actual != expected:
        if isinstance(actual, list) and len(actual) == len(expected) == 1:
            observed, derived = actual[0], expected[0]
            if (
                isinstance(observed, Mapping)
                and observed.get("member_path") == derived["member_path"]
                and any(observed.get(field) != derived[field] for field in ("sha256", "bytes", "content_hash"))
            ):
                raise _source_refusal(
                    "source_member",
                    derived["resource_id"],
                    derived["locator_ordinal"],
                    generation_id,
                )
        raise _source_refusal("source_bijection", generation_id=generation_id)
    return prepared


def verify_generation_zero(
    manifest: Mapping[str, Any],
    attestation: Mapping[str, Any],
    registry_snapshot: Any,
    members: Mapping[str, bytes],
) -> Mapping[str, int | str]:
    """Verify the explicit empty-source generation-zero contract in memory."""

    try:
        verify_manifest(manifest)
        validate_schema(attestation, ZERO_ATTESTATION_SCHEMA_ID)
        if not isinstance(members, Mapping) or set(members) != set(fixed_member_paths()):
            raise ImmutableGenerationRefusal("zero_equality")
        for descriptor in _manifest_descriptors(manifest):
            if "resource_id" in descriptor:
                raise ImmutableGenerationRefusal("zero_equality")
            path = descriptor["path"]
            raw = members.get(path)
            if not isinstance(raw, bytes) or len(raw) != descriptor["bytes"] or sha256_bytes(raw) != descriptor["sha256"]:
                raise ImmutableGenerationRefusal("zero_equality")
        prepared = prepare_source_members(registry_snapshot, {})
        if prepared.descriptors or manifest.get("source_members") != [] or attestation.get("source_members") != []:
            raise ImmutableGenerationRefusal("zero_equality")
        for field in ("registry", "access_index", "mirrors", "source_members", "retained_evidence", "lineage_evidence"):
            if attestation.get(field) != manifest.get(field):
                raise ImmutableGenerationRefusal("zero_equality")
        manifest_raw = jcs(manifest)
        if (
            attestation.get("zero_manifest_bytes") != len(manifest_raw)
            or attestation.get("zero_manifest_sha256") != sha256_bytes(manifest_raw)
        ):
            raise ImmutableGenerationRefusal("zero_equality")
        attestation_raw = jcs(attestation)
        return MappingProxyType({
            "zero_manifest_sha256": sha256_bytes(manifest_raw),
            "zero_manifest_bytes": len(manifest_raw),
            "zero_attestation_sha256": sha256_bytes(attestation_raw),
            "zero_attestation_bytes": len(attestation_raw),
        })
    except ImmutableGenerationRefusal as exc:
        if exc.code == "zero_equality":
            raise
        raise ImmutableGenerationRefusal("zero_equality") from exc
    except Exception as exc:
        raise ImmutableGenerationRefusal("zero_equality") from exc


@dataclass(frozen=True)
class BundleDigests:
    manifest_sha256: str
    receipt_sha256: str
    envelope_sha256: str
    generation_id: str
    pointer_payload_sha256: str
    pointer_sha256: str
    marker_payload_sha256: str | None = None
    marker_sha256: str | None = None


def verify_bundle(*, manifest: Mapping[str, Any], receipt: Mapping[str, Any], envelope: Mapping[str, Any], pointer: Mapping[str, Any], previous_pointer: Mapping[str, Any], zero_manifest: Mapping[str, Any] | None = None, attestation: Mapping[str, Any] | None = None, marker: Mapping[str, Any] | None = None, catalog: Mapping[str, Any] | None = None, schemas: Mapping[str, Mapping[str, Any]] | None = None) -> BundleDigests:
    """Reconstruct the hash DAG without accepting caller-supplied digests."""

    available = schemas if schemas is not None else verified_offline_catalog()
    verify_manifest(manifest, available)
    manifest_hash = sha256_jcs(manifest)
    validate_schema(receipt, "https://gltch.invalid/schemas/immutable-generation-receipt/0.5.0", available)
    previous_hash = sha256_jcs(previous_pointer)
    if receipt.get("content_manifest_sha256") != manifest_hash or receipt.get("previous_pointer_sha256") != previous_hash:
        raise ImmutableGenerationRefusal("receipt_predecessor")
    validate_schema(envelope, "https://gltch.invalid/schemas/immutable-generation-envelope/0.5.0", available)
    receipt_hash = sha256_jcs(receipt)
    if envelope.get("content_manifest_sha256") != manifest_hash or envelope.get("generation_receipt_sha256") != receipt_hash:
        raise ImmutableGenerationRefusal("envelope_identity")
    envelope_hash = sha256_jcs(envelope)
    validate_schema(pointer, "https://gltch.invalid/schemas/active-generation-pointer/0.5.0", available)
    payload = pointer.get("payload")
    payload_hash, pointer_hash = sha256_jcs(payload), sha256_jcs(pointer)
    if pointer.get("payload_sha256") != payload_hash:
        raise ImmutableGenerationRefusal("pointer_identity")
    if payload.get("layout") == "immutable" and (payload.get("generation_id") != envelope_hash or payload.get("generation_envelope_sha256") != envelope_hash or payload.get("manifest_sha256") != manifest_hash or payload.get("generation_receipt_sha256") != receipt_hash or payload.get("previous_pointer_sha256") != previous_hash):
        raise ImmutableGenerationRefusal("pointer_identity")
    marker_payload_hash = marker_hash = None
    if zero_manifest is not None or attestation is not None:
        if not isinstance(zero_manifest, Mapping) or not isinstance(attestation, Mapping):
            raise ImmutableGenerationRefusal("zero_equality")
        verify_manifest(zero_manifest, available)
        validate_schema(attestation, ZERO_ATTESTATION_SCHEMA_ID, available)
        zero_hash = sha256_jcs(zero_manifest)
        if attestation.get("zero_manifest_sha256") != zero_hash or attestation.get("zero_manifest_bytes") != len(jcs(zero_manifest)):
            raise ImmutableGenerationRefusal("zero_equality")
        for field in ("registry", "access_index", "mirrors", "source_members", "retained_evidence", "lineage_evidence"):
            if attestation.get(field) != zero_manifest.get(field):
                raise ImmutableGenerationRefusal("zero_equality")
        if payload.get("layout") == "legacy_fixed" and (payload.get("zero_manifest_sha256") != zero_hash or payload.get("zero_manifest_bytes") != len(jcs(zero_manifest)) or payload.get("zero_attestation_sha256") != sha256_jcs(attestation)):
            raise ImmutableGenerationRefusal("pointer_identity")
    if marker is not None:
        validate_schema(marker, "https://gltch.invalid/schemas/immutable-migration-marker/0.5.0", available)
        marker_payload_hash, marker_hash = sha256_jcs(marker.get("payload")), sha256_jcs(marker)
        if marker.get("payload_sha256") != marker_payload_hash:
            raise ImmutableGenerationRefusal("marker_identity")
        if not isinstance(zero_manifest, Mapping) or not isinstance(attestation, Mapping):
            raise ImmutableGenerationRefusal("marker_identity")
        packaged_catalog = _packaged(SCHEMA_CATALOG_FILENAME)[1]
        if catalog is not None and catalog != packaged_catalog:
            raise ImmutableGenerationRefusal("catalog_identity")
        marker_payload = marker["payload"]
        if marker_payload.get("zero_manifest_sha256") != sha256_jcs(zero_manifest) or marker_payload.get("zero_manifest_bytes") != len(jcs(zero_manifest)) or marker_payload.get("zero_attestation_sha256") != sha256_jcs(attestation) or marker_payload.get("legacy_pointer_sha256") != previous_hash or marker_payload.get("schema_catalog_sha256") != sha256_jcs(packaged_catalog):
            raise ImmutableGenerationRefusal("marker_identity")
    return BundleDigests(manifest_hash, receipt_hash, envelope_hash, envelope_hash, payload_hash, pointer_hash, marker_payload_hash, marker_hash)


@dataclass(frozen=True)
class TransitionRule:
    source: str
    event: str
    guard: str
    observation: str
    target: str
    refusal_code: str = "hard_refusal"


def _chain_rules(states: list[str], events: list[str]) -> list[TransitionRule]:
    return [TransitionRule(source, event, "validated_source_state", "expected_durable_boundary", target) for source, event, target in zip(states, events, states[1:])]


_FIRST = ("legacy_active schema_temp schema_flushed schema_published schema_observed schema_validated catalog_temp catalog_flushed catalog_published catalog_observed catalog_validated first_generation_prepared first_directory_created first_members_flushed first_directory_published first_validated zero_manifest_temp zero_manifest_flushed zero_manifest_published zero_manifest_observed zero_manifest_validated zero_attestation_temp zero_attestation_flushed zero_attestation_published zero_attestation_observed zero_attestation_validated legacy_history_temp legacy_history_flushed legacy_history_published legacy_history_observed legacy_history_validated marker_temp marker_flushed marker_published marker_observed marker_validated active_pointer_temp active_pointer_flushed active_pointer_replaced active_pointer_observed activation_verified immutable_generation_active").split()
_FIRST_EVENTS = ("begin_first_migration_with_absent_footprint create_schema_temp flush_schema_temp publish_schema observe_schema validate_schema_set create_catalog_temp flush_catalog_temp publish_catalog observe_catalog validate_catalog prepare_first_generation create_first_staging flush_first_members publish_first_generation reopen_first_generation create_zero_manifest_temp flush_zero_manifest publish_zero_manifest observe_zero_manifest validate_zero_manifest create_zero_attestation_temp flush_zero_attestation publish_zero_attestation observe_zero_attestation validate_zero_attestation create_legacy_history_temp flush_legacy_history publish_legacy_history observe_legacy_history validate_legacy_history create_marker_temp flush_marker publish_marker observe_marker validate_marker create_active_pointer_temp flush_active_pointer replace_active_pointer observe_active_pointer validate_active_view serve_active_view").split()
_LATER = ("immutable_generation_active later_generation_prepared later_generation_directory_created later_generation_members_flushed later_generation_directory_published later_published_generation_validated later_prior_history_temp later_prior_history_flushed later_prior_history_published later_prior_history_observed later_prior_history_validated later_pointer_temp later_pointer_flushed later_pointer_replaced later_pointer_observed later_activation_verified immutable_generation_active").split()
_LATER_EVENTS = ("prepare_later_generation create_later_staging flush_later_members publish_later_generation reopen_later_generation create_later_history_temp flush_later_history publish_later_history observe_later_history validate_later_history create_later_pointer_temp flush_later_pointer replace_later_pointer observe_later_pointer validate_later_view serve_later_view").split()
_ROLLBACK = ("immutable_generation_active rollback_pointer_temp rollback_pointer_flushed rollback_pointer_replaced rollback_pointer_observed rollback_verified immutable_generation_active").split()
_ROLLBACK_EVENTS = "begin_rollback flush_rollback_pointer replace_rollback_pointer observe_rollback_pointer validate_rollback_view serve_rollback_view".split()

_RULES = [
    *_chain_rules(_FIRST, _FIRST_EVENTS), *_chain_rules(_LATER, _LATER_EVENTS), *_chain_rules(_ROLLBACK, _ROLLBACK_EVENTS),
    TransitionRule("reusable_generation", "resume_missing_schema", "footprint_valid_to_boundary", "schema_absent", "schema_temp"),
    TransitionRule("reusable_generation", "resume_missing_catalog", "schemas_exact", "catalog_absent", "catalog_temp"),
    TransitionRule("reusable_generation", "resume_after_catalog", "catalog_and_schemas_exact", "zero_manifest_absent", "zero_manifest_temp"),
    TransitionRule("reusable_generation", "resume_later_history", "published_generation_fully_valid", "history_absent", "later_prior_history_temp"),
    TransitionRule("immutable_generation_active", "cleanup_unreachable", "active_view_fully_valid", "unreachable_generation_identified", "unreachable_cleanup"),
    TransitionRule("unreachable_cleanup", "cleanup_complete", "active_view_unchanged", "target_absent", "immutable_generation_active"),
    TransitionRule("schema_temp", "abandon_unpublished_staging", "durable_predecessor_unchanged", "temporary_only", "staging_cleanup"),
    TransitionRule("catalog_temp", "abandon_unpublished_staging", "durable_predecessor_unchanged", "temporary_only", "staging_cleanup"),
    TransitionRule("first_directory_created", "abandon_unpublished_staging", "durable_predecessor_unchanged", "temporary_only", "staging_cleanup"),
    TransitionRule("later_generation_directory_created", "abandon_unpublished_staging", "durable_predecessor_unchanged", "temporary_only", "staging_cleanup"),
    TransitionRule("staging_cleanup", "cleanup_complete", "no_durable_boundary_changed", "temporary_absent", "reusable_generation"),
    TransitionRule("active_pointer_replaced", "observe_exact_previous", "previous_view_fully_valid", "exact_previous", "immutable_generation_active"),
    TransitionRule("later_pointer_replaced", "observe_exact_previous", "previous_view_fully_valid", "exact_previous", "immutable_generation_active"),
    TransitionRule("rollback_pointer_replaced", "observe_exact_previous", "previous_view_fully_valid", "exact_previous", "immutable_generation_active"),
    TransitionRule("hard_refusal", "operator_requests_review", "no_automatic_repair", "review_requested", "reviewed_recovery"),
    TransitionRule("reviewed_recovery", "select_retained_pointer", "exactly_one_retained_pointer_fully_valid", "active_view_verified", "immutable_generation_active"),
]
TRANSITION_RULES: tuple[TransitionRule, ...] = tuple(_RULES)
TRANSITIONS: Mapping[str, tuple[str, ...]] = MappingProxyType({source: tuple(rule.target for rule in TRANSITION_RULES if rule.source == source) for source in {rule.source for rule in TRANSITION_RULES}})


def _guard_requirements(rule: TransitionRule) -> Mapping[str, Any]:
    if rule.guard == "validated_source_state":
        return {"validated_state": rule.source, "durable_boundary": rule.source}
    if rule.guard == "footprint_valid_to_boundary":
        return {"validated_boundary": "reusable_generation", "resume_scope": "schema"}
    if rule.guard == "schemas_exact":
        return {"validated_boundary": "schema_validated", "resume_scope": "catalog"}
    if rule.guard == "catalog_and_schemas_exact":
        return {"validated_boundary": "catalog_validated", "resume_scope": "zero_manifest"}
    if rule.guard == "published_generation_fully_valid":
        return {"validated_boundary": "later_published_generation_validated", "resume_scope": "history"}
    if rule.guard == "active_view_fully_valid":
        return {"validated_boundary": "immutable_generation_active", "cleanup_scope": "unreachable_only"}
    if rule.guard == "active_view_unchanged":
        return {"validated_boundary": "immutable_generation_active", "active_identity": "unchanged"}
    if rule.guard == "durable_predecessor_unchanged":
        return {"validated_boundary": rule.source, "durable_predecessor": "unchanged"}
    if rule.guard == "no_durable_boundary_changed":
        return {"validated_boundary": "staging_cleanup", "durable_predecessor": "unchanged"}
    if rule.guard == "previous_view_fully_valid":
        return {"validated_boundary": "immutable_generation_active", "previous_view": "fully_valid"}
    if rule.guard == "no_automatic_repair":
        return {"recovery_mode": "operator_review", "automatic_repair": "forbidden"}
    if rule.guard == "exactly_one_retained_pointer_fully_valid":
        return {"retained_valid_pointer_count": 1, "selected_view": "fully_valid"}
    raise ImmutableGenerationRefusal("hard_refusal")


def _type_sensitive_json_equal(actual: object, expected: object) -> bool:
    """Compare bounded JSON evidence without Python's bool/int coercion."""

    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        actual_dict = actual
        expected_dict = expected
        if set(actual_dict) != set(expected_dict):
            return False
        return all(
            type(key) is str
            and _type_sensitive_json_equal(actual_dict[key], expected_dict[key])
            for key in expected_dict
        )
    if type(expected) is list:
        return len(actual) == len(expected) and all(
            _type_sensitive_json_equal(actual_item, expected_item)
            for actual_item, expected_item in zip(actual, expected)
        )
    if expected is None:
        return True
    if type(expected) in {str, bool, int}:
        return actual == expected
    return False


def _transition_evidence_matches(rule: TransitionRule, evidence: object) -> bool:
    try:
        if type(evidence) is not dict:
            return False
        expected = {
            "source": rule.source,
            "guard": dict(_guard_requirements(rule)),
            "observation": {"kind": rule.observation},
        }
        return _type_sensitive_json_equal(evidence, expected)
    except Exception:
        # The public boundary accepts arbitrary Python objects. Malformed
        # mappings and hostile equality/hash implementations still fail closed.
        return False


def transition(
    state: str,
    event: str,
    target: str | None = None,
    *,
    evidence: Mapping[str, Any] | None = None,
) -> str:
    candidates = [rule for rule in TRANSITION_RULES if rule.source == state and rule.event == event]
    if len(candidates) != 1:
        raise ImmutableGenerationRefusal("hard_refusal")
    rule = candidates[0]
    if target != rule.target or not _transition_evidence_matches(rule, evidence):
        raise ImmutableGenerationRefusal("hard_refusal")
    return rule.target


@dataclass(frozen=True)
class ResolvedView:
    layout: str
    registry_root: pathlib.Path
    access_root: pathlib.Path
    generation_id: str | None
    pointer_sha256: str | None = None
    marker_sha256: str | None = None
    registry_snapshot: Any = None
    access_snapshot: Any = None
    continuity_root: pathlib.Path | None = None
    continuity_identity: tuple[int, int, int] | None = None
    source_members: tuple[Mapping[str, Any], ...] = ()


def _continuity_root_identity(root: pathlib.Path) -> tuple[int, int, int]:
    try:
        info = os.lstat(root)
    except OSError as exc:
        raise ImmutableGenerationRefusal("control_footprint") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
        raise ImmutableGenerationRefusal("control_footprint")
    return _identity(info)


def _assert_resolved_view_root(view: object, guarded_root: pathlib.Path) -> None:
    """Bind a supplied resolved view to the guarded caller root by identity."""

    try:
        recorded_root = getattr(view, "continuity_root", None)
        recorded_identity = getattr(view, "continuity_identity", None)
        if not isinstance(recorded_root, pathlib.Path) or type(recorded_identity) is not tuple:
            raise ImmutableGenerationRefusal("control_footprint")
        if len(recorded_identity) != 3 or any(type(value) is not int for value in recorded_identity):
            raise ImmutableGenerationRefusal("control_footprint")
        caller_identity = _continuity_root_identity(guarded_root)
        recorded_current_identity = _continuity_root_identity(recorded_root)
        if caller_identity != recorded_identity or recorded_current_identity != recorded_identity:
            raise ImmutableGenerationRefusal("control_footprint")
    except ImmutableGenerationRefusal:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise ImmutableGenerationRefusal("control_footprint") from exc


def detect_footprint(home: str | pathlib.Path) -> tuple[str, tuple[str, ...]]:
    layout = GenerationLayout(pathlib.Path(home))
    try:
        if not os.path.lexists(layout.control):
            if os.path.lexists(layout.home / layout.generation_root):
                raise ImmutableGenerationRefusal("control_footprint")
            return "legacy", ()
        _safe_path(layout.home, layout.control_root, directory=True)
        names = {child.name for child in layout.control.iterdir()}
    except ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise ImmutableGenerationRefusal("control_footprint") from exc
    allowed = {"schemas", "generation-zero-content-manifest.json", "generation-zero-attestation.json", "immutable-migration-marker.json", "active-generation.json", "rollback-pointer.json", "prior-pointers", ".tmp", "post-activation-audits"}
    if names != allowed:
        raise ImmutableGenerationRefusal("control_footprint")
    for path in layout.footprint():
        relative = path.relative_to(layout.home).as_posix()
        directory = path in {layout.schemas, layout.pointer_history, layout.external_audits, layout.temporary}
        try:
            _safe_path(layout.home, relative, directory=directory)
        except ImmutableGenerationRefusal as exc:
            raise ImmutableGenerationRefusal("control_footprint") from exc
    present = tuple(path.relative_to(layout.home).as_posix() for path in layout.footprint())
    return "immutable", present


@dataclass(frozen=True)
class HistoryEntry:
    filename: str
    raw: bytes
    pointer: Mapping[str, Any]
    digest: str


def _history(layout: GenerationLayout) -> tuple[dict[str, HistoryEntry], HistoryEntry]:
    try:
        children = sorted(layout.pointer_history.iterdir(), key=lambda child: child.name)
    except OSError as exc:
        raise ImmutableGenerationRefusal("pointer_identity") from exc
    if not children:
        raise ImmutableGenerationRefusal("pointer_identity")
    by_hash: dict[str, HistoryEntry] = {}
    legacy: list[HistoryEntry] = []
    schemas = verified_offline_catalog(layout.schemas)
    for child in children:
        try:
            info = os.lstat(child)
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
                raise ImmutableGenerationRefusal("pointer_identity")
            raw, pointer = _canonical_from(layout.pointer_history, child.name, "pointer_identity")
            if not isinstance(pointer, Mapping):
                raise ImmutableGenerationRefusal("pointer_identity")
            validate_schema(pointer, "https://gltch.invalid/schemas/active-generation-pointer/0.5.0", schemas)
            if pointer.get("payload_sha256") != sha256_jcs(pointer.get("payload")):
                raise ImmutableGenerationRefusal("pointer_identity")
        except ImmutableGenerationRefusal as exc:
            raise ImmutableGenerationRefusal("pointer_identity") from exc
        except OSError as exc:
            raise ImmutableGenerationRefusal("pointer_identity") from exc
        digest = sha256_bytes(raw)
        expected_name = f"legacy_history_{digest}.json"
        if child.name != expected_name or digest in by_hash:
            raise ImmutableGenerationRefusal("pointer_identity")
        entry = HistoryEntry(child.name, raw, pointer, digest)
        by_hash[digest] = entry
        if pointer["payload"]["layout"] == "legacy_fixed":
            legacy.append(entry)
    if len(legacy) != 1:
        raise ImmutableGenerationRefusal("pointer_identity")
    return by_hash, legacy[0]


def _reconstruct_history_chain(
    active_raw: bytes,
    active_pointer: Mapping[str, Any],
    history: Mapping[str, HistoryEntry],
    *,
    allow_retained_descendants: bool = False,
) -> tuple[str, ...]:
    """Require one exact chain consuming every retained pointer once.

    Phase B rollback may make an ancestor active while retaining one linear
    descendant chain.  The default remains the Phase A ancestor-only rule so
    direct validation callers do not silently gain a broader contract.
    """

    active_digest = sha256_bytes(active_raw)
    seen = {active_digest}
    consumed: list[str] = []
    active_copy = history.get(active_digest)
    if active_copy is not None:
        if (
            active_copy.digest != active_digest
            or active_copy.raw != active_raw
            or active_copy.pointer != active_pointer
        ):
            raise ImmutableGenerationRefusal("pointer_identity")
        consumed.append(active_digest)
    current = active_pointer
    while current["payload"]["layout"] == "immutable":
        predecessor = current["payload"].get("previous_pointer_sha256")
        if not isinstance(predecessor, str) or not HEX.fullmatch(predecessor) or predecessor in seen:
            raise ImmutableGenerationRefusal("pointer_identity")
        entry = history.get(predecessor)
        if entry is None or entry.digest != predecessor or sha256_bytes(entry.raw) != predecessor:
            raise ImmutableGenerationRefusal("pointer_identity")
        seen.add(predecessor)
        consumed.append(predecessor)
        current = entry.pointer
    if current["payload"].get("previous_pointer_sha256") is not None:
        raise ImmutableGenerationRefusal("pointer_identity")
    if allow_retained_descendants:
        remaining = set(history) - set(consumed)
        descendant_of = active_digest
        while remaining:
            matches = [
                digest for digest in remaining
                if history[digest].pointer["payload"].get("layout") == "immutable"
                and history[digest].pointer["payload"].get("previous_pointer_sha256") == descendant_of
            ]
            if len(matches) != 1:
                raise ImmutableGenerationRefusal("pointer_identity")
            descendant_of = matches[0]
            consumed.append(descendant_of)
            remaining.remove(descendant_of)
    if len(consumed) != len(set(consumed)) or set(consumed) != set(history):
        raise ImmutableGenerationRefusal("pointer_identity")
    return tuple(consumed)


def _verify_zero_and_marker(layout: GenerationLayout, schemas: Mapping[str, Mapping[str, Any]], legacy_pointer: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], str]:
    _, zero = _canonical_from(layout.control, "generation-zero-content-manifest.json", "zero_equality")
    _, attestation = _canonical_from(layout.control, "generation-zero-attestation.json", "zero_equality")
    marker_raw, marker = _canonical_from(layout.control, "immutable-migration-marker.json", "marker_identity")
    if not all(isinstance(value, Mapping) for value in (zero, attestation, marker)):
        raise ImmutableGenerationRefusal("marker_identity")
    verify_manifest(zero, schemas)
    _verify_descriptor_bytes(layout.home, zero)
    validate_schema(attestation, ZERO_ATTESTATION_SCHEMA_ID, schemas)
    zero_hash = sha256_jcs(zero)
    if attestation.get("zero_manifest_sha256") != zero_hash or attestation.get("zero_manifest_bytes") != len(jcs(zero)):
        raise ImmutableGenerationRefusal("zero_equality")
    for field in ("registry", "access_index", "mirrors", "source_members", "retained_evidence", "lineage_evidence"):
        if attestation.get(field) != zero.get(field):
            raise ImmutableGenerationRefusal("zero_equality")
    try:
        from . import registry
        registry_snapshot = registry._validate_installed_snapshot_at(
            layout.home,
            expected={key: zero["registry"][key]["sha256"] for key in layout.registry},
            generation_id=None,
        )
        prepared = verify_source_bijection(zero, registry_snapshot, layout.home)
        if prepared.descriptors or zero.get("source_members") != [] or attestation.get("source_members") != []:
            raise ImmutableGenerationRefusal("zero_equality")
    except ImmutableGenerationRefusal as exc:
        if exc.code == "zero_equality":
            raise
        raise ImmutableGenerationRefusal("zero_equality") from exc
    except Exception as exc:
        raise ImmutableGenerationRefusal("zero_equality") from exc
    validate_schema(marker, "https://gltch.invalid/schemas/immutable-migration-marker/0.5.0", schemas)
    if marker.get("payload_sha256") != sha256_jcs(marker.get("payload")):
        raise ImmutableGenerationRefusal("marker_identity")
    catalog_value = _packaged(SCHEMA_CATALOG_FILENAME)[1]
    payload = marker["payload"]
    if payload.get("zero_manifest_sha256") != zero_hash or payload.get("zero_manifest_bytes") != len(jcs(zero)) or payload.get("zero_attestation_sha256") != sha256_jcs(attestation) or payload.get("legacy_pointer_sha256") != sha256_jcs(legacy_pointer) or payload.get("schema_catalog_sha256") != sha256_jcs(catalog_value):
        raise ImmutableGenerationRefusal("marker_identity")
    legacy_payload = legacy_pointer["payload"]
    if legacy_payload.get("zero_manifest_sha256") != zero_hash or legacy_payload.get("zero_manifest_bytes") != len(jcs(zero)) or legacy_payload.get("zero_attestation_sha256") != sha256_jcs(attestation) or legacy_payload.get("previous_pointer_sha256") is not None:
        raise ImmutableGenerationRefusal("pointer_identity")
    return zero, attestation, marker, sha256_bytes(marker_raw)


def _verify_generation(layout: GenerationLayout, pointer: Mapping[str, Any], pointer_raw: bytes, history: Mapping[str, HistoryEntry], schemas: Mapping[str, Mapping[str, Any]], visited: set[str]) -> tuple[Any, Any, PreparedSourceMembers]:
    payload = pointer["payload"]
    generation_id = payload.get("generation_id")
    if not isinstance(generation_id, str) or generation_id in visited:
        raise ImmutableGenerationRefusal("pointer_identity")
    visited.add(generation_id)
    directory = layout.generation(generation_id)
    try:
        _safe_path(layout.home, directory.relative_to(layout.home).as_posix(), directory=True)
    except (ValueError, ImmutableGenerationRefusal) as exc:
        raise ImmutableGenerationRefusal("pointer_identity") from exc
    manifest_raw, manifest = _canonical_from(directory, "manifest.json", "member_identity")
    receipt_raw, receipt = _canonical_from(directory, "generation-receipt.json", "receipt_predecessor")
    envelope_raw, envelope = _canonical_from(directory, "generation-envelope.json", "envelope_identity")
    if not all(isinstance(value, Mapping) for value in (manifest, receipt, envelope)):
        raise ImmutableGenerationRefusal("member_identity")
    verify_manifest(manifest, schemas)
    contents = _verify_members(directory, manifest)
    manifest_hash, receipt_hash, envelope_hash = map(sha256_bytes, (manifest_raw, receipt_raw, envelope_raw))
    if manifest_hash != sha256_jcs(manifest) or receipt_hash != sha256_jcs(receipt) or envelope_hash != sha256_jcs(envelope):
        raise ImmutableGenerationRefusal("canonical_bytes")
    validate_schema(receipt, "https://gltch.invalid/schemas/immutable-generation-receipt/0.5.0", schemas)
    validate_schema(envelope, "https://gltch.invalid/schemas/immutable-generation-envelope/0.5.0", schemas)
    predecessor_hash = receipt.get("previous_pointer_sha256")
    predecessor = history.get(str(predecessor_hash))
    if predecessor is None:
        raise ImmutableGenerationRefusal("pointer_identity")
    predecessor_raw, predecessor_pointer = predecessor.raw, predecessor.pointer
    if sha256_bytes(predecessor_raw) != predecessor_hash:
        raise ImmutableGenerationRefusal("pointer_identity")
    if receipt.get("content_manifest_sha256") != manifest_hash:
        raise ImmutableGenerationRefusal("receipt_predecessor")
    if envelope.get("content_manifest_sha256") != manifest_hash or envelope.get("generation_receipt_sha256") != receipt_hash:
        raise ImmutableGenerationRefusal("envelope_identity")
    if generation_id != envelope_hash:
        raise ImmutableGenerationRefusal("envelope_identity")
    if pointer.get("payload_sha256") != sha256_jcs(payload) or payload.get("generation_envelope_sha256") != envelope_hash or payload.get("manifest_sha256") != manifest_hash or payload.get("generation_receipt_sha256") != receipt_hash or payload.get("previous_pointer_sha256") != predecessor_hash:
        raise ImmutableGenerationRefusal("pointer_identity")
    if predecessor_pointer["payload"]["layout"] == "immutable":
        _verify_generation(layout, predecessor_pointer, predecessor_raw, history, schemas, visited)
    from . import access_index, registry
    registry_snapshot = registry._validate_installed_snapshot_at(directory, expected={key: manifest["registry"][key]["sha256"] for key in layout.registry}, generation_id=generation_id)
    access_snapshot = access_index._validate_installed_snapshot_at(directory, registry_snapshot.value, expected={key: manifest["access_index"][key]["sha256"] for key in layout.access_index}, generation_id=generation_id)
    if registry_snapshot.raw != contents["registry.resources"] or access_snapshot.raw != contents["access_index.index"]:
        raise ImmutableGenerationRefusal("member_identity")
    prepared_sources = verify_source_bijection(
        manifest,
        registry_snapshot,
        directory,
        generation_id=generation_id,
    )
    return registry_snapshot, access_snapshot, prepared_sources


def resolve_generation_view(home: str | pathlib.Path) -> ResolvedView:
    """Resolve one completely verified Registry/Access view, or refuse."""

    with RootIdentityGuard(home) as root:
        return _resolve_generation_view(root)


def _resolve_generation_view(root: pathlib.Path) -> ResolvedView:
    root_identity = _continuity_root_identity(root)
    mode, _ = detect_footprint(root)
    if mode == "legacy":
        return ResolvedView(
            "legacy_fixed", root, root, None,
            continuity_root=root, continuity_identity=root_identity,
        )
    layout = GenerationLayout(root)
    schemas = verified_offline_catalog(layout.schemas)
    history, legacy_entry = _history(layout)
    legacy_pointer = legacy_entry.pointer
    _, _, _, marker_hash = _verify_zero_and_marker(layout, schemas, legacy_pointer)
    pointer_raw, pointer = _canonical_from(layout.control, "active-generation.json", "pointer_identity")
    rollback_raw, rollback = _canonical_from(layout.control, "rollback-pointer.json", "pointer_identity")
    if not isinstance(pointer, Mapping) or not isinstance(rollback, Mapping):
        raise ImmutableGenerationRefusal("pointer_identity")
    for candidate in (pointer, rollback):
        validate_schema(candidate, "https://gltch.invalid/schemas/active-generation-pointer/0.5.0", schemas)
        if candidate.get("payload_sha256") != sha256_jcs(candidate.get("payload")):
            raise ImmutableGenerationRefusal("pointer_identity")
    allow_rollback_descendants = (
        pointer["payload"]["layout"] == "legacy_fixed"
        and rollback["payload"]["layout"] == "immutable"
    )
    _reconstruct_history_chain(
        pointer_raw,
        pointer,
        history,
        allow_retained_descendants=allow_rollback_descendants,
    )
    known_pointer_bytes = {pointer_raw, *(entry.raw for entry in history.values())}
    if rollback_raw not in known_pointer_bytes and rollback["payload"]["layout"] == "legacy_fixed":
        raise ImmutableGenerationRefusal("pointer_identity")
    if pointer["payload"]["layout"] == "legacy_fixed":
        if pointer != legacy_pointer:
            raise ImmutableGenerationRefusal("pointer_identity")
        if rollback["payload"]["layout"] == "legacy_fixed" and rollback != legacy_pointer:
            raise ImmutableGenerationRefusal("pointer_identity")
        from . import access_index, registry
        registry_snapshot = registry._validate_installed_snapshot_at(root, generation_id=None)
        access_snapshot = access_index._validate_installed_snapshot_at(root, registry_snapshot.value, generation_id=None)
        if rollback["payload"]["layout"] == "immutable":
            _verify_generation(layout, rollback, rollback_raw, history, schemas, set())
        return ResolvedView(
            "legacy_fixed", root, root, None, sha256_bytes(pointer_raw),
            marker_hash, registry_snapshot, access_snapshot, root, root_identity,
        )
    registry_snapshot, access_snapshot, prepared_sources = _verify_generation(layout, pointer, pointer_raw, history, schemas, set())
    if rollback["payload"]["layout"] == "legacy_fixed":
        if rollback != legacy_pointer:
            raise ImmutableGenerationRefusal("pointer_identity")
    elif rollback_raw != pointer_raw:
        _verify_generation(layout, rollback, rollback_raw, history, schemas, set())
    generation_id = pointer["payload"]["generation_id"]
    directory = layout.generation(generation_id)
    return ResolvedView(
        "immutable", directory, directory, generation_id, sha256_bytes(pointer_raw),
        marker_hash, registry_snapshot, access_snapshot, root, root_identity,
        tuple(prepared_sources.descriptors),
    )

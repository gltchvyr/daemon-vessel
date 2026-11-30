"""Synthetic-only V5R1 immutable-generation mutation and recovery.

This module is intentionally separate from the Phase A verifier.  All durable
objects are constructed with :mod:`daemon_vessel.immutable_generation` and are
accepted only when that module can validate the resulting view.  Public
mutation entry points require an explicit synthetic home and serialize through
the H3 lock.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import pathlib
import shutil
import stat
import uuid
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping

from jsonschema import Draft202012Validator

from . import access_index, crossing, immutable_generation as ig, registry


FaultHook = Callable[[str], None]
_NO_FAULT: FaultHook = lambda _boundary: None

_WIN_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WIN_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_FILE_FLAG_WRITE_THROUGH = 0x80000000
_WIN_FILE_READ_ATTRIBUTES = 0x80
_WIN_FILE_SHARE_READ = 0x1
_WIN_FILE_SHARE_WRITE = 0x2
_WIN_GENERIC_WRITE = 0x40000000
_WIN_OPEN_EXISTING = 3
_WIN_CREATE_NEW = 1
_WIN_MOVEFILE_REPLACE_EXISTING = 0x1
_WIN_MOVEFILE_WRITE_THROUGH = 0x8
_WIN_FILE_ATTRIBUTE_TAG_INFO_CLASS = 9
_WIN_FILE_ID_INFO_CLASS = 18


class _WinFileAttributeTagInfo(ctypes.Structure):
    _fields_ = [("file_attributes", ctypes.c_uint32), ("reparse_tag", ctypes.c_uint32)]


class _WinFileId128(ctypes.Structure):
    _fields_ = [("identifier", ctypes.c_ubyte * 16)]


class _WinFileIdInfo(ctypes.Structure):
    _fields_ = [("volume_serial_number", ctypes.c_ulonglong), ("file_id", _WinFileId128)]


@dataclass(frozen=True)
class _WinIdentity:
    volume: int
    file_id: bytes
    attributes: int


@dataclass
class _DirectoryAnchor:
    path: pathlib.Path
    identity: object
    descriptor: int | None = None
    handles: tuple[int, ...] = ()

    @property
    def volume(self) -> int:
        if os.name == "nt":
            return self.identity.volume  # type: ignore[union-attr]
        return int(self.identity[0])  # type: ignore[index]

    def verify(self) -> None:
        if os.name == "nt":
            if not self.handles or _windows_handle_identity(self.handles[-1], directory=True) != self.identity:
                raise _refuse("hard_refusal")
            if _windows_path_identity(self.path, directory=True) != self.identity:
                raise _refuse("hard_refusal")
            return
        if self.descriptor is None:
            raise _refuse("hard_refusal")
        if ig._identity(os.fstat(self.descriptor)) != self.identity:
            raise _refuse("hard_refusal")
        if _directory_identity(self.path) != self.identity:
            raise _refuse("hard_refusal")

    def flush(self) -> None:
        self.verify()
        if os.name != "nt":
            try:
                os.fsync(self.descriptor)
            except OSError as exc:
                raise _refuse("hard_refusal") from exc


@dataclass(frozen=True)
class GenerationCandidate:
    """A complete, deterministic generation prepared entirely in memory."""

    members: Mapping[str, bytes]
    manifest: Mapping[str, Any]
    receipt: Mapping[str, Any]
    envelope: Mapping[str, Any]
    pointer: Mapping[str, Any]
    previous_pointer: Mapping[str, Any]
    generation_id: str
    manifest_raw: bytes
    receipt_raw: bytes
    envelope_raw: bytes
    pointer_raw: bytes


@dataclass(frozen=True)
class GenerationZeroPlan:
    manifest: Mapping[str, Any]
    attestation: Mapping[str, Any]
    legacy_pointer: Mapping[str, Any]
    manifest_raw: bytes
    attestation_raw: bytes
    legacy_pointer_raw: bytes
    legacy_pointer_sha256: str


@dataclass(frozen=True)
class MigrationResult:
    generation_id: str
    pointer_sha256: str
    view: ig.ResolvedView


@dataclass(frozen=True)
class GenerationIdentityObjects:
    receipt: Mapping[str, Any]
    envelope: Mapping[str, Any]
    generation_id: str
    manifest_raw: bytes
    receipt_raw: bytes
    envelope_raw: bytes


def construct_generation_identity_objects(
    manifest: Mapping[str, Any],
    previous_pointer_sha256: str,
) -> GenerationIdentityObjects:
    """Construct the acyclic manifest/receipt/envelope identity chain."""

    if not isinstance(previous_pointer_sha256, str) or ig.HEX.fullmatch(previous_pointer_sha256) is None:
        raise _refuse("receipt_predecessor")
    ig.verify_manifest(manifest)
    manifest_raw = ig.jcs(manifest)
    receipt: Mapping[str, Any] = {
        "schema": "gltch.immutable-generation-receipt/0.5.0",
        "content_manifest_sha256": ig.sha256_bytes(manifest_raw),
        "previous_pointer_sha256": previous_pointer_sha256,
        "eligibility": "completely_validated_eligible_for_reviewed_activation",
    }
    receipt_raw = ig.jcs(receipt)
    ig.validate_schema(receipt, "https://gltch.invalid/schemas/immutable-generation-receipt/0.5.0")
    envelope: Mapping[str, Any] = {
        "schema": "gltch.immutable-generation-envelope/0.5.0",
        "content_manifest_sha256": ig.sha256_bytes(manifest_raw),
        "generation_receipt_sha256": ig.sha256_bytes(receipt_raw),
    }
    envelope_raw = ig.jcs(envelope)
    ig.validate_schema(envelope, "https://gltch.invalid/schemas/immutable-generation-envelope/0.5.0")
    return GenerationIdentityObjects(
        receipt,
        envelope,
        ig.sha256_bytes(envelope_raw),
        manifest_raw,
        receipt_raw,
        envelope_raw,
    )


def _refuse(code: str = "hard_refusal") -> ig.ImmutableGenerationRefusal:
    return ig.ImmutableGenerationRefusal(code)


def _configured_real_home(explicit: str | pathlib.Path | None = None) -> pathlib.Path | None:
    selected = explicit or os.environ.get("GLITCH_REAL_CONTINUITY_HOME")
    if selected is None:
        return None
    try:
        return pathlib.Path(selected).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _refuse("control_footprint") from exc


def assert_synthetic_home(
    home: str | pathlib.Path,
    *,
    real_home: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Reject a test root that overlaps the configured real continuity home."""

    try:
        expanded = pathlib.Path(home).expanduser()
        candidate = expanded if expanded.is_absolute() else pathlib.Path.cwd() / expanded
        with ig.RootIdentityGuard(candidate):
            pass
        resolved_candidate = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _refuse("control_footprint") from exc
    actual = _configured_real_home(real_home)
    if actual is not None:
        try:
            resolved_candidate.relative_to(actual)
            raise _refuse("control_footprint")
        except ValueError:
            pass
        try:
            actual.relative_to(resolved_candidate)
            raise _refuse("control_footprint")
        except ValueError:
            pass
    return candidate


def _h3_lock(home: pathlib.Path) -> pathlib.Path:
    return home / "context" / ".h3.lock"


def _any_control_residue(home: pathlib.Path) -> bool:
    layout = ig.GenerationLayout(home)
    if os.path.lexists(layout.control) or os.path.lexists(home / layout.generation_root):
        return True
    try:
        return any(child.name.startswith("legacy_history_") for child in home.iterdir())
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _refuse("control_footprint") from exc


@contextlib.contextmanager
def legacy_install_lock(home: str | pathlib.Path) -> Iterator[None]:
    """Serialize a legacy installer and refuse every generation-control residue."""

    expanded = pathlib.Path(home).expanduser()
    root = expanded if expanded.is_absolute() else pathlib.Path.cwd() / expanded
    context = _h3_lock(root).parent
    root_existed = root.exists()
    context_existed = context.exists()
    try:
        with crossing.serialization_lock(_h3_lock(root)):
            with ig.RootIdentityGuard(root) as guarded:
                if _any_control_residue(guarded):
                    raise _refuse("control_footprint")
                yield
                if _any_control_residue(guarded):
                    raise _refuse("control_footprint")
    finally:
        if not context_existed:
            try:
                context.rmdir()
            except (FileNotFoundError, OSError):
                pass
        if not root_existed:
            try:
                root.rmdir()
            except (FileNotFoundError, OSError):
                pass


def _descriptor(role: str, path: str, classification: str, raw: bytes) -> dict[str, Any]:
    return {
        "role": role,
        "path": path,
        "classification": classification,
        "sha256": ig.sha256_bytes(raw),
        "bytes": len(raw),
    }


def required_member_paths(
    prepared_sources: ig.PreparedSourceMembers | None = None,
) -> tuple[str, ...]:
    fixed = ig.fixed_member_paths()
    if prepared_sources is None:
        return fixed
    return (*fixed, *(descriptor["member_path"] for descriptor in prepared_sources.descriptors))


def _freeze_bytes(members: Mapping[str, bytes]) -> Mapping[str, bytes]:
    if not isinstance(members, Mapping) or set(members) != set(ig.fixed_member_paths()):
        raise _refuse("member_identity")
    result: dict[str, bytes] = {}
    for path in ig.fixed_member_paths():
        ig._safe_relative(path)
        raw = members.get(path)
        if not isinstance(raw, bytes):
            raise _refuse("member_identity")
        result[path] = bytes(raw)
    return MappingProxyType(result)


def construct_manifest(
    members: Mapping[str, bytes],
    *,
    prepared_sources: ig.PreparedSourceMembers | None = None,
    _registry_snapshot: registry.ValidatedSnapshot | None = None,
) -> Mapping[str, Any]:
    """Construct the exact V5R2R1 fixed-plus-Registry-derived inventory."""

    frozen = _freeze_bytes(members)
    if _registry_snapshot is None:
        registry_snapshot = _validate_domain_members(frozen)
    else:
        layout = ig.GenerationLayout(pathlib.Path("."))
        registry_snapshot = registry.validate_snapshot(
            frozen[layout.registry["resources"]],
            frozen[layout.registry["schema"]],
            expected_sha256=ig.sha256_bytes(frozen[layout.registry["resources"]]),
        )
        try:
            access_value = json.loads(frozen[layout.access_index["index"]].decode("utf-8"))
            access_schema = json.loads(frozen[layout.access_index["schema"]].decode("utf-8"))
            Draft202012Validator.check_schema(access_schema)
            if list(Draft202012Validator(access_schema).iter_errors(access_value)):
                raise _refuse("member_identity")
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise _refuse("member_identity") from exc
        access_sha256 = ig.sha256_bytes(frozen[layout.access_index["index"]])
        if (
            registry_snapshot.raw != _registry_snapshot.raw
            or registry_snapshot.schema_raw != _registry_snapshot.schema_raw
            or registry_snapshot.sha256 != _registry_snapshot.sha256
        ):
            raise _refuse("member_identity")
        if (
            frozen[layout.registry["digest"]] != f"{registry_snapshot.sha256}\n".encode("ascii")
            or frozen[layout.access_index["digest"]] != f"{access_sha256}\n".encode("ascii")
            or frozen[layout.access_index["receipt_digest"]]
            != f"{ig.sha256_bytes(frozen[layout.access_index['receipt']])}\n".encode("ascii")
        ):
            raise _refuse("member_identity")
    if prepared_sources is None:
        sources = ig.prepare_source_members(registry_snapshot, {})
    else:
        if not isinstance(prepared_sources, ig.PreparedSourceMembers):
            raise _refuse("source_bijection")
        if registry_snapshot.sha256 != prepared_sources.registry_sha256:
            raise _refuse("source_bijection")
        sources = ig.prepare_source_members(registry_snapshot, prepared_sources.members)
        if (
            sources.registry_sha256 != prepared_sources.registry_sha256
            or [dict(row) for row in sources.descriptors]
            != [dict(row) for row in prepared_sources.descriptors]
        ):
            raise _refuse("source_bijection")
    layout = ig.GenerationLayout(pathlib.Path("."))
    registry_members = {
        key: _descriptor(
            f"registry.{key}",
            path,
            "public" if key in {"schema", "resources"} else "operational",
            frozen[path],
        )
        for key, path in layout.registry.items()
    }
    access_members = {
        key: _descriptor(
            f"access_index.{key}",
            path,
            "public" if key in {"schema", "index"} else "operational",
            frozen[path],
        )
        for key, path in layout.access_index.items()
    }
    manifest: dict[str, Any] = {
        "schema": ig.CONTENT_MANIFEST_SCHEMA_NAME,
        "registry": registry_members,
        "access_index": access_members,
        "mirrors": [
            {
                **_descriptor("mirror.registry", layout.mirrors["registry"], "operational", frozen[layout.mirrors["registry"]]),
                "id": "registry",
                "source_role": "registry.resources",
            },
            {
                **_descriptor("mirror.access_index", layout.mirrors["access_index"], "operational", frozen[layout.mirrors["access_index"]]),
                "id": "access_index",
                "source_role": "access_index.index",
            },
        ],
        "retained_evidence": {
            "m2": _descriptor("evidence.m2", layout.evidence["m2"], "restricted", frozen[layout.evidence["m2"]]),
            "m3": _descriptor("evidence.m3", layout.evidence["m3"], "restricted", frozen[layout.evidence["m3"]]),
        },
        "lineage_evidence": [
            {
                **_descriptor("evidence.git_lineage", "evidence/git-lineage.json", "restricted", frozen["evidence/git-lineage.json"]),
                "id": "git_lineage",
                "registry_sha256": registry_members["resources"]["sha256"],
                "registry_bytes": registry_members["resources"]["bytes"],
            },
            {
                **_descriptor("evidence.materialization", "evidence/materialization.json", "restricted", frozen["evidence/materialization.json"]),
                "id": "materialization",
                "registry_sha256": registry_members["resources"]["sha256"],
                "registry_bytes": registry_members["resources"]["bytes"],
                "access_index_sha256": access_members["index"]["sha256"],
                "access_index_bytes": access_members["index"]["bytes"],
            },
        ],
        "source_members": [dict(descriptor) for descriptor in sources.descriptors],
    }
    ig.verify_manifest(manifest)
    if frozen[layout.mirrors["registry"]] != frozen[layout.registry["resources"]]:
        raise _refuse("mirror_identity")
    if frozen[layout.mirrors["access_index"]] != frozen[layout.access_index["index"]]:
        raise _refuse("mirror_identity")
    return manifest


def construct_manifest_from_validated_snapshots(
    members: Mapping[str, bytes],
    registry_snapshot: registry.ValidatedSnapshot,
    *,
    prepared_sources: ig.PreparedSourceMembers | None = None,
) -> Mapping[str, Any]:
    """Conformance boundary for already validated immutable snapshots."""

    return construct_manifest(
        members,
        prepared_sources=prepared_sources,
        _registry_snapshot=registry_snapshot,
    )


def _json_object(raw: bytes, code: str) -> Mapping[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=ig._duplicate_key)
    except (UnicodeError, json.JSONDecodeError, ig.ImmutableGenerationRefusal) as exc:
        raise _refuse(code) from exc
    if not isinstance(value, dict):
        raise _refuse(code)
    return value


def _validate_domain_members(members: Mapping[str, bytes]) -> registry.ValidatedSnapshot:
    layout = ig.GenerationLayout(pathlib.Path("."))
    registry_raw = members[layout.registry["resources"]]
    registry_schema = members[layout.registry["schema"]]
    registry_digest = members[layout.registry["digest"]]
    registry_receipt = _json_object(members[layout.registry["receipt"]], "member_identity")
    registry_sha = ig.sha256_bytes(registry_raw)
    schema_sha = ig.sha256_bytes(registry_schema)
    if registry_digest != f"{registry_sha}\n".encode("ascii"):
        raise _refuse("member_identity")
    if registry_receipt.get("registry_sha256") != registry_sha or registry_receipt.get("schema_sha256") != schema_sha:
        raise _refuse("member_identity")
    snapshot = registry.validate_snapshot(registry_raw, registry_schema, expected_sha256=registry_sha)

    index_raw = members[layout.access_index["index"]]
    index_schema = members[layout.access_index["schema"]]
    index_digest = members[layout.access_index["digest"]]
    index_receipt_raw = members[layout.access_index["receipt"]]
    index_receipt_digest = members[layout.access_index["receipt_digest"]]
    index_receipt = _json_object(index_receipt_raw, "member_identity")
    index_sha = ig.sha256_bytes(index_raw)
    index_schema_sha = ig.sha256_bytes(index_schema)
    if index_digest != f"{index_sha}\n".encode("ascii") or index_receipt_digest != f"{ig.sha256_bytes(index_receipt_raw)}\n".encode("ascii"):
        raise _refuse("member_identity")
    if index_receipt.get("index_sha256") != index_sha or index_receipt.get("schema_sha256") != index_schema_sha:
        raise _refuse("member_identity")
    access_index.validate_snapshot(index_raw, index_schema, snapshot.value, expected_sha256=index_sha)
    return snapshot


def _validate_pointer(pointer: Mapping[str, Any]) -> None:
    ig.validate_schema(pointer, "https://gltch.invalid/schemas/active-generation-pointer/0.5.0")
    if pointer.get("payload_sha256") != ig.sha256_jcs(pointer.get("payload")):
        raise _refuse("pointer_identity")


def construct_generation(
    members: Mapping[str, bytes],
    previous_pointer: Mapping[str, Any],
    *,
    prepared_sources: ig.PreparedSourceMembers | None = None,
) -> GenerationCandidate:
    """Build a fully validated, byte-deterministic immutable generation."""

    _validate_pointer(previous_pointer)
    frozen_fixed = _freeze_bytes(members)
    manifest = construct_manifest(dict(frozen_fixed), prepared_sources=prepared_sources)
    source_members = {} if prepared_sources is None else dict(prepared_sources.members)
    frozen = MappingProxyType({**dict(frozen_fixed), **source_members})
    previous_hash = ig.sha256_jcs(previous_pointer)
    identity = construct_generation_identity_objects(manifest, previous_hash)
    receipt, envelope = identity.receipt, identity.envelope
    manifest_raw, receipt_raw, envelope_raw = identity.manifest_raw, identity.receipt_raw, identity.envelope_raw
    generation_id = identity.generation_id
    payload: Mapping[str, Any] = {
        "schema": "gltch.active-generation/0.5.0",
        "layout": "immutable",
        "generation_id": generation_id,
        "generation_envelope_sha256": generation_id,
        "manifest_sha256": ig.sha256_bytes(manifest_raw),
        "generation_receipt_sha256": ig.sha256_bytes(receipt_raw),
        "previous_pointer_sha256": previous_hash,
    }
    pointer: Mapping[str, Any] = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
    pointer_raw = ig.jcs(pointer)
    ig.verify_bundle(
        manifest=manifest,
        receipt=receipt,
        envelope=envelope,
        pointer=pointer,
        previous_pointer=previous_pointer,
    )
    return GenerationCandidate(
        frozen, manifest, receipt, envelope, pointer, previous_pointer,
        generation_id, manifest_raw, receipt_raw, envelope_raw, pointer_raw,
    )


def _read_legacy_members(home: pathlib.Path) -> Mapping[str, bytes]:
    result: dict[str, bytes] = {}
    for path in required_member_paths():
        result[path] = ig._safe_read(home, path, "member_identity")
    return MappingProxyType(result)


def prepare_generation_zero(home: str | pathlib.Path) -> GenerationZeroPlan:
    """Attest the unchanged fixed-layout bytes as generation zero."""

    root = pathlib.Path(home).resolve(strict=False)
    members = _read_legacy_members(root)
    manifest = construct_manifest(dict(members))
    manifest_raw = ig.jcs(manifest)
    attestation: Mapping[str, Any] = {
        "schema": ig.ZERO_ATTESTATION_SCHEMA_NAME,
        "layout": "legacy_fixed",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(manifest_raw),
        "zero_manifest_sha256": ig.sha256_bytes(manifest_raw),
        **{field: manifest[field] for field in ("registry", "access_index", "mirrors", "source_members", "retained_evidence", "lineage_evidence")},
    }
    attestation_raw = ig.jcs(attestation)
    payload: Mapping[str, Any] = {
        "schema": "gltch.active-generation/0.5.0",
        "layout": "legacy_fixed",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(manifest_raw),
        "zero_manifest_sha256": ig.sha256_bytes(manifest_raw),
        "zero_attestation_sha256": ig.sha256_bytes(attestation_raw),
        "previous_pointer_sha256": None,
    }
    pointer: Mapping[str, Any] = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
    pointer_raw = ig.jcs(pointer)
    _validate_pointer(pointer)
    ig.validate_schema(attestation, ig.ZERO_ATTESTATION_SCHEMA_ID)
    for descriptor in ig._manifest_descriptors(manifest):
        raw = members[descriptor["path"]]
        if len(raw) != descriptor["bytes"] or ig.sha256_bytes(raw) != descriptor["sha256"]:
            raise _refuse("zero_equality")
    return GenerationZeroPlan(
        manifest, attestation, pointer, manifest_raw, attestation_raw,
        pointer_raw, ig.sha256_bytes(pointer_raw),
    )


def _lstat_regular(path: pathlib.Path, code: str) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _refuse(code) from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or ig._is_reparse(info):
        raise _refuse(code)
    return info


def _lstat_directory(path: pathlib.Path, code: str) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _refuse(code) from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or ig._is_reparse(info):
        raise _refuse(code)
    return info


def _directory_identity(path: pathlib.Path, code: str = "hard_refusal") -> tuple[int, int, int]:
    return ig._identity(_lstat_directory(path, code))


def _verify_directory_identity(path: pathlib.Path, expected: tuple[int, int, int]) -> None:
    if _directory_identity(path) != expected:
        raise _refuse("hard_refusal")


def _windows_kernel() -> Any:
    if os.name != "nt":
        raise _refuse("hard_refusal")
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _windows_close_handle(handle: int) -> None:
    kernel = _windows_kernel()
    close = kernel.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close.restype = ctypes.c_int
    if not close(ctypes.c_void_p(handle)):
        raise OSError(ctypes.get_last_error(), "CloseHandle failed")


def _windows_handle_identity(handle: int, *, directory: bool) -> _WinIdentity:
    """Read a no-follow Windows identity using the frozen HandleEx API."""

    kernel = _windows_kernel()
    get_info = kernel.GetFileInformationByHandleEx
    get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    get_info.restype = ctypes.c_int
    tag = _WinFileAttributeTagInfo()
    if not get_info(
        ctypes.c_void_p(handle), _WIN_FILE_ATTRIBUTE_TAG_INFO_CLASS,
        ctypes.byref(tag), ctypes.sizeof(tag),
    ):
        raise OSError(ctypes.get_last_error(), "FileAttributeTagInfo failed")
    if tag.file_attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
        raise _refuse("hard_refusal")
    observed_directory = bool(tag.file_attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY)
    if observed_directory != directory:
        raise _refuse("hard_refusal")
    file_id = _WinFileIdInfo()
    if not get_info(
        ctypes.c_void_p(handle), _WIN_FILE_ID_INFO_CLASS,
        ctypes.byref(file_id), ctypes.sizeof(file_id),
    ):
        raise OSError(ctypes.get_last_error(), "FileIdInfo failed")
    return _WinIdentity(
        int(file_id.volume_serial_number),
        bytes(file_id.file_id.identifier),
        int(tag.file_attributes),
    )


def _windows_open_handle(
    path: pathlib.Path,
    *,
    directory: bool,
    writable: bool = False,
    create_new: bool = False,
) -> int:
    """Open one object itself, never its reparse target, without delete sharing."""

    kernel = _windows_kernel()
    create = kernel.CreateFileW
    create.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    create.restype = ctypes.c_void_p
    access = _WIN_FILE_READ_ATTRIBUTES | (_WIN_GENERIC_WRITE if writable else 0)
    flags = _windows_create_file_flags(directory=directory, writable=writable)
    handle = create(
        str(path), access, _WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
        None, _WIN_CREATE_NEW if create_new else _WIN_OPEN_EXISTING,
        flags, None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        raise OSError(ctypes.get_last_error(), "CreateFileW failed")
    return int(handle)


def _windows_create_file_flags(*, directory: bool, writable: bool) -> int:
    flags = _WIN_FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= _WIN_FILE_FLAG_BACKUP_SEMANTICS
    if writable:
        flags |= _WIN_FILE_FLAG_WRITE_THROUGH
    return flags


def _windows_move_flags(*, replace: bool) -> int:
    return _WIN_MOVEFILE_WRITE_THROUGH | (_WIN_MOVEFILE_REPLACE_EXISTING if replace else 0)


def _windows_path_identity(path: pathlib.Path, *, directory: bool) -> _WinIdentity:
    handle = _windows_open_handle(path, directory=directory)
    try:
        return _windows_handle_identity(handle, directory=directory)
    finally:
        _windows_close_handle(handle)


def _require_same_volume(anchor: _DirectoryAnchor, path: pathlib.Path, *, directory: bool) -> None:
    if os.name == "nt" and _windows_path_identity(path, directory=directory).volume != anchor.volume:
        raise _refuse("hard_refusal")


def _windows_directory_chain(path: pathlib.Path) -> tuple[pathlib.Path, ...]:
    absolute = pathlib.Path(os.path.abspath(path))
    parts = absolute.parts
    if not parts:
        raise _refuse("hard_refusal")
    current = pathlib.Path(parts[0])
    result = [current]
    for part in parts[1:]:
        current = current / part
        result.append(current)
    return tuple(result)


@contextlib.contextmanager
def _hold_directory(path: pathlib.Path) -> Iterator[_DirectoryAnchor]:
    """Hold a verified parent identity across a publication boundary."""

    if os.name == "nt":
        handles: list[int] = []
        try:
            for component in _windows_directory_chain(path):
                handle = _windows_open_handle(component, directory=True)
                _windows_handle_identity(handle, directory=True)
                handles.append(handle)
            identity = _windows_handle_identity(handles[-1], directory=True)
            anchor = _DirectoryAnchor(path, identity, handles=tuple(handles))
            anchor.verify()
            yield anchor
            anchor.verify()
        except ig.ImmutableGenerationRefusal:
            raise
        except OSError as exc:
            raise _refuse("hard_refusal") from exc
        finally:
            for handle in reversed(handles):
                try:
                    _windows_close_handle(handle)
                except OSError:
                    pass
        return
    flags = (
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(path, flags)
        identity = ig._identity(os.fstat(descriptor))
        anchor = _DirectoryAnchor(path, identity, descriptor=descriptor)
        anchor.verify()
        yield anchor
        anchor.verify()
    except ig.ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise _refuse("hard_refusal") from exc
    finally:
        if "descriptor" in locals():
            os.close(descriptor)


def _assert_windows_supported_volume(path: pathlib.Path) -> None:
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    volume_path = ctypes.create_unicode_buffer(32768)
    if not kernel.GetVolumePathNameW(str(path), volume_path, len(volume_path)):
        raise _refuse("hard_refusal")
    filesystem = ctypes.create_unicode_buffer(64)
    if not kernel.GetVolumeInformationW(
        volume_path.value, None, 0, None, None, None, filesystem, len(filesystem)
    ):
        raise _refuse("hard_refusal")
    if filesystem.value.upper() not in {"NTFS", "REFS"}:
        raise _refuse("hard_refusal")


def _ensure_directory(root: pathlib.Path, relative: str) -> pathlib.Path:
    current = root
    _lstat_directory(current, "control_footprint")
    for part in ig._safe_relative(relative).parts:
        candidate = current / part
        try:
            os.mkdir(candidate)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _refuse("control_footprint") from exc
        _lstat_directory(candidate, "control_footprint")
        current = candidate
    return current


def _fsync_directory(path: pathlib.Path) -> None:
    if os.name == "nt":
        # Windows publication uses write-through primitives.  Directory-handle
        # FlushFileBuffers is not supported consistently and is not claimed.
        return
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise _refuse("hard_refusal") from exc


def _read_exact(path: pathlib.Path, code: str) -> bytes:
    info = _lstat_regular(path, code)
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            if ig._identity(os.fstat(descriptor)) != ig._identity(info):
                raise _refuse(code)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        if ig._identity(os.lstat(path)) != ig._identity(info):
            raise _refuse(code)
        return b"".join(chunks)
    except ig.ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise _refuse(code) from exc


def _write_new(path: pathlib.Path, raw: bytes) -> None:
    if os.name == "nt":
        handle: int | None = None
        try:
            handle = _windows_open_handle(path, directory=False, writable=True, create_new=True)
            kernel = _windows_kernel()
            write = kernel.WriteFile
            write.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
            write.restype = ctypes.c_int
            offset = 0
            while offset < len(raw):
                chunk = raw[offset:offset + 1024 * 1024]
                buffer = ctypes.create_string_buffer(chunk)
                written = ctypes.c_uint32()
                if not write(
                    ctypes.c_void_p(handle), buffer, len(chunk), ctypes.byref(written), None,
                ) or written.value != len(chunk):
                    raise OSError(ctypes.get_last_error(), "WriteFile failed")
                offset += written.value
            _windows_handle_identity(handle, directory=False)
            _windows_flush_handle(handle)
        except ig.ImmutableGenerationRefusal:
            raise
        except OSError as exc:
            raise _refuse("hard_refusal") from exc
        finally:
            if handle is not None:
                try:
                    _windows_close_handle(handle)
                except OSError:
                    pass
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
        try:
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short durable write")
                view = view[written:]
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise _refuse("hard_refusal") from exc


def _write_new_at(anchor: _DirectoryAnchor, relative: str, raw: bytes) -> None:
    """Create a member relative to a held directory on POSIX."""

    if os.name == "nt":
        anchor.verify()
        _write_new(anchor.path / pathlib.PurePosixPath(relative), raw)
        anchor.verify()
        return
    if anchor.descriptor is None:
        raise _refuse("hard_refusal")
    parts = ig._safe_relative(relative).parts
    opened: list[int] = []
    current = anchor.descriptor
    directory_flags = (
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=current)
            except FileExistsError:
                pass
            next_descriptor = os.open(part, directory_flags, dir_fd=current)
            opened.append(next_descriptor)
            current = next_descriptor
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(parts[-1], flags, 0o600, dir_fd=current)
        try:
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short durable write")
                view = view[written:]
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise _refuse("hard_refusal") from exc
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


def _windows_flush_handle(handle: int) -> None:
    kernel = _windows_kernel()
    flush = kernel.FlushFileBuffers
    flush.argtypes = [ctypes.c_void_p]
    flush.restype = ctypes.c_int
    if not flush(ctypes.c_void_p(handle)):
        raise OSError(ctypes.get_last_error(), "FlushFileBuffers failed")


def _flush_file(path: pathlib.Path) -> None:
    _lstat_regular(path, "hard_refusal")
    if os.name == "nt":
        handle: int | None = None
        try:
            handle = _windows_open_handle(path, directory=False, writable=True)
            before = _windows_handle_identity(handle, directory=False)
            _windows_flush_handle(handle)
            after = _windows_handle_identity(handle, directory=False)
            if before != after or _windows_path_identity(path, directory=False) != before:
                raise _refuse("hard_refusal")
        except ig.ImmutableGenerationRefusal:
            raise
        except OSError as exc:
            raise _refuse("hard_refusal") from exc
        finally:
            if handle is not None:
                try:
                    _windows_close_handle(handle)
                except OSError:
                    pass
        return
    try:
        descriptor = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise _refuse("hard_refusal") from exc


def _windows_move_no_replace(source: pathlib.Path, destination: pathlib.Path) -> None:
    kernel = _windows_kernel()
    move = kernel.MoveFileExW
    move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    move.restype = ctypes.c_int
    if not move(str(source), str(destination), _windows_move_flags(replace=False)):
        raise OSError(ctypes.get_last_error(), "no-replace move failed")


def _posix_rename_no_replace(parent_descriptor: int, source: str, destination: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("atomic no-replace directory publication unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    if renameat2(
        parent_descriptor, os.fsencode(source),
        parent_descriptor, os.fsencode(destination), 1,
    ) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _move_no_replace(anchor: _DirectoryAnchor, source: pathlib.Path, destination: pathlib.Path) -> None:
    try:
        anchor.verify()
        if source.parent != anchor.path or destination.parent != anchor.path:
            raise _refuse("hard_refusal")
        if os.name == "nt":
            _windows_move_no_replace(source, destination)
        else:
            if anchor.descriptor is None:
                raise _refuse("hard_refusal")
            _posix_rename_no_replace(anchor.descriptor, source.name, destination.name)
        anchor.flush()
        anchor.verify()
    except ig.ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise _refuse("hard_refusal") from exc


def _publish_file_new(
    destination: pathlib.Path,
    raw: bytes,
    label: str,
    fault: FaultHook,
) -> None:
    """Create-new, flush, no-replace publish, observe, and validate one file."""

    parent = destination.parent
    _assert_windows_supported_volume(parent)
    with _hold_directory(parent) as anchor:
        digest = ig.sha256_bytes(raw)
        temp = parent / f".{destination.name}.{digest}.tmp"
        destination_exists = os.path.lexists(destination)
        temp_exists = os.path.lexists(temp)
        if destination_exists:
            if _read_exact(destination, "hard_refusal") != raw or temp_exists:
                raise _refuse("hard_refusal")
            _require_same_volume(anchor, destination, directory=False)
            fault(f"{label}.reused")
            return
        if temp_exists:
            if _read_exact(temp, "hard_refusal") != raw:
                raise _refuse("hard_refusal")
        else:
            fault(f"{label}.temp.before")
            anchor.verify()
            _write_new_at(anchor, temp.name, raw)
            fault(f"{label}.temp.after")
        if _read_exact(temp, "hard_refusal") != raw:
            raise _refuse("hard_refusal")
        fault(f"{label}.flush.before")
        anchor.verify()
        _flush_file(temp)
        fault(f"{label}.flush.after")
        fault(f"{label}.publish.before")
        anchor.verify()
        try:
            if os.name == "nt":
                os.link(temp, destination)
                os.unlink(temp)
            else:
                if anchor.descriptor is None:
                    raise _refuse("hard_refusal")
                os.link(
                    temp.name, destination.name,
                    src_dir_fd=anchor.descriptor, dst_dir_fd=anchor.descriptor,
                    follow_symlinks=False,
                )
                os.unlink(temp.name, dir_fd=anchor.descriptor)
        except FileExistsError as exc:
            raise _refuse("hard_refusal") from exc
        except OSError as exc:
            raise _refuse("hard_refusal") from exc
        anchor.flush()
        fault(f"{label}.publish.after")
        fault(f"{label}.observe.before")
        anchor.verify()
        if not os.path.lexists(destination) or os.path.lexists(temp):
            raise _refuse("hard_refusal")
        _require_same_volume(anchor, destination, directory=False)
        fault(f"{label}.observe.after")
        fault(f"{label}.validate.before")
        anchor.verify()
        if _read_exact(destination, "hard_refusal") != raw:
            raise _refuse("hard_refusal")
        fault(f"{label}.validate.after")


def _replace_file_exact(
    destination: pathlib.Path,
    previous: bytes,
    proposed: bytes,
    label: str,
    fault: FaultHook,
) -> str:
    """Replace a control file and classify only exact previous/proposed states."""

    parent = destination.parent
    _assert_windows_supported_volume(parent)
    with _hold_directory(parent) as anchor:
        if not os.path.lexists(destination):
            raise _refuse("hard_refusal")
        observed = _read_exact(destination, "hard_refusal")
        _require_same_volume(anchor, destination, directory=False)
        if observed == proposed:
            fault(f"{label}.proposed_reused")
            return "proposed"
        if observed != previous:
            raise _refuse("hard_refusal")
        temp = parent / f".{destination.name}.{ig.sha256_bytes(proposed)}.replace.tmp"
        if os.path.lexists(temp):
            if _read_exact(temp, "hard_refusal") != proposed:
                raise _refuse("hard_refusal")
        else:
            fault(f"{label}.temp.before")
            anchor.verify()
            _write_new_at(anchor, temp.name, proposed)
            fault(f"{label}.temp.after")
        if _read_exact(temp, "hard_refusal") != proposed:
            raise _refuse("hard_refusal")
        fault(f"{label}.flush.before")
        anchor.verify()
        _flush_file(temp)
        fault(f"{label}.flush.after")
        fault(f"{label}.replace.before")
        anchor.verify()
        try:
            if os.name == "nt":
                kernel = _windows_kernel()
                move = kernel.MoveFileExW
                move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
                move.restype = ctypes.c_int
                if not move(
                    str(temp), str(destination),
                    _windows_move_flags(replace=True),
                ):
                    raise OSError(ctypes.get_last_error(), "write-through pointer replacement failed")
            else:
                if anchor.descriptor is None:
                    raise _refuse("hard_refusal")
                os.replace(
                    temp.name, destination.name,
                    src_dir_fd=anchor.descriptor, dst_dir_fd=anchor.descriptor,
                )
            anchor.flush()
        except OSError as exc:
            raise _refuse("hard_refusal") from exc
        fault(f"{label}.replace.after")
        fault(f"{label}.observe.before")
        anchor.verify()
        current = _read_exact(destination, "hard_refusal")
        if current == previous:
            classification = "previous"
        elif current == proposed:
            classification = "proposed"
        else:
            raise _refuse("hard_refusal")
        if os.path.lexists(temp):
            raise _refuse("hard_refusal")
        _require_same_volume(anchor, destination, directory=False)
        fault(f"{label}.observe.{classification}.after")
        return classification


def _candidate_files(candidate: GenerationCandidate) -> Mapping[str, bytes]:
    files = dict(candidate.members)
    files.update({
        "manifest.json": candidate.manifest_raw,
        "generation-receipt.json": candidate.receipt_raw,
        "generation-envelope.json": candidate.envelope_raw,
    })
    return MappingProxyType(files)


def _actual_tree_files(root: pathlib.Path) -> set[str]:
    try:
        result: set[str] = set()
        for child in root.rglob("*"):
            info = os.lstat(child)
            if stat.S_ISLNK(info.st_mode) or ig._is_reparse(info):
                raise _refuse("member_identity")
            if stat.S_ISREG(info.st_mode):
                result.add(child.relative_to(root).as_posix())
            elif not stat.S_ISDIR(info.st_mode):
                raise _refuse("member_identity")
        return result
    except ig.ImmutableGenerationRefusal:
        raise
    except OSError as exc:
        raise _refuse("member_identity") from exc


def _validate_generation_directory(candidate: GenerationCandidate, root: pathlib.Path) -> None:
    _lstat_directory(root, "member_identity")
    expected = _candidate_files(candidate)
    if _actual_tree_files(root) != set(expected):
        raise _refuse("member_identity")
    for relative, raw in expected.items():
        if ig._safe_read(root, relative, "member_identity") != raw:
            raise _refuse("member_identity")
    manifest_raw, manifest = ig._canonical_from(root, "manifest.json", "member_identity")
    receipt_raw, receipt = ig._canonical_from(root, "generation-receipt.json", "receipt_predecessor")
    envelope_raw, envelope = ig._canonical_from(root, "generation-envelope.json", "envelope_identity")
    if (manifest_raw, receipt_raw, envelope_raw) != (
        candidate.manifest_raw, candidate.receipt_raw, candidate.envelope_raw,
    ):
        raise _refuse("canonical_bytes")
    ig.verify_bundle(
        manifest=manifest,
        receipt=receipt,
        envelope=envelope,
        pointer=candidate.pointer,
        previous_pointer=candidate.previous_pointer,
    )
    if ig.sha256_bytes(envelope_raw) != candidate.generation_id:
        raise _refuse("envelope_identity")
    ig._verify_members(root, manifest)
    registry_snapshot = registry._validate_installed_snapshot_at(
        root,
        expected={key: manifest["registry"][key]["sha256"] for key in ig.GenerationLayout(root).registry},
        generation_id=candidate.generation_id,
    )
    access_index._validate_installed_snapshot_at(
        root,
        registry_snapshot.value,
        expected={key: manifest["access_index"][key]["sha256"] for key in ig.GenerationLayout(root).access_index},
        generation_id=candidate.generation_id,
    )
    ig.verify_source_bijection(
        manifest,
        registry_snapshot,
        root,
        generation_id=candidate.generation_id,
    )


def _flush_tree_directories(root: pathlib.Path) -> None:
    directories = [root, *(child for child in root.rglob("*") if child.is_dir())]
    for directory in sorted(directories, key=lambda value: len(value.parts), reverse=True):
        _fsync_directory(directory)


def _publish_generation_locked(
    home: pathlib.Path,
    candidate: GenerationCandidate,
    *,
    fault: FaultHook | None = None,
) -> pathlib.Path:
    """Durably publish or byte-for-byte reuse one immutable generation."""

    hook = fault or _NO_FAULT
    root = pathlib.Path(home).resolve(strict=False)
    generation_root = _ensure_directory(root, "generations")
    _assert_windows_supported_volume(generation_root)
    destination = generation_root / candidate.generation_id
    staging = generation_root / f".{candidate.generation_id}.staging"
    with _hold_directory(generation_root) as generation_anchor:
        if os.path.lexists(destination):
            if os.path.lexists(staging):
                raise _refuse("hard_refusal")
            _require_same_volume(generation_anchor, destination, directory=True)
            _validate_generation_directory(candidate, destination)
            hook("generation.reused")
            return destination
        if os.path.lexists(staging):
            _lstat_directory(staging, "hard_refusal")
        else:
            hook("generation.staging.before")
            generation_anchor.verify()
            try:
                if os.name == "nt":
                    os.mkdir(staging)
                else:
                    if generation_anchor.descriptor is None:
                        raise _refuse("hard_refusal")
                    os.mkdir(staging.name, 0o700, dir_fd=generation_anchor.descriptor)
            except OSError as exc:
                raise _refuse("hard_refusal") from exc
            hook("generation.staging.after")
        with _hold_directory(staging) as staging_anchor:
            if staging_anchor.volume != generation_anchor.volume:
                raise _refuse("hard_refusal")
            for relative, raw in _candidate_files(candidate).items():
                relative_path = pathlib.PurePosixPath(relative)
                if os.name == "nt" and len(relative_path.parts) > 1:
                    _ensure_directory(staging, pathlib.PurePosixPath(*relative_path.parts[:-1]).as_posix())
                path = staging / relative_path
                if os.path.lexists(path):
                    if _read_exact(path, "hard_refusal") != raw:
                        raise _refuse("hard_refusal")
                    continue
                hook(f"generation.member.{relative}.write.before")
                generation_anchor.verify()
                staging_anchor.verify()
                _write_new_at(staging_anchor, relative, raw)
                hook(f"generation.member.{relative}.write.after")
                staging_anchor.verify()
                if _read_exact(path, "hard_refusal") != raw:
                    raise _refuse("hard_refusal")
                hook(f"generation.member.{relative}.flush.before")
                staging_anchor.verify()
                _flush_file(path)
                hook(f"generation.member.{relative}.flush.after")
                staging_anchor.verify()
            _validate_generation_directory(candidate, staging)
            hook("generation.directories.flush.before")
            staging_anchor.verify()
            _flush_tree_directories(staging)
            hook("generation.directories.flush.after")
        hook("generation.publish.before")
        generation_anchor.verify()
        with _hold_directory(staging) as staging_observation:
            if staging_observation.volume != generation_anchor.volume:
                raise _refuse("hard_refusal")
            staging_observation.verify()
        _move_no_replace(generation_anchor, staging, destination)
        hook("generation.publish.after")
        hook("generation.observe.before")
        generation_anchor.verify()
        if os.path.lexists(staging) or not os.path.lexists(destination):
            raise _refuse("hard_refusal")
        _require_same_volume(generation_anchor, destination, directory=True)
        hook("generation.observe.after")
        hook("generation.validate.before")
        generation_anchor.verify()
        _validate_generation_directory(candidate, destination)
        hook("generation.validate.after")
        return destination


def publish_generation(
    home: str | pathlib.Path,
    candidate: GenerationCandidate,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> pathlib.Path:
    """Synthetic public boundary for locked immutable-directory publication."""

    root = assert_synthetic_home(home, real_home=real_home)
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            return _publish_generation_locked(guarded, candidate, fault=fault)


def _publish_packaged_schemas(layout: ig.GenerationLayout, fault: FaultHook) -> None:
    catalog_raw, catalog = ig._packaged(ig.SCHEMA_CATALOG_FILENAME)
    for entry in catalog["entries"]:
        raw, _ = ig._packaged(entry["filename"])
        _publish_file_new(layout.schemas / entry["filename"], raw, f"schema.{entry['filename']}", fault)
    _publish_file_new(layout.catalog, catalog_raw, "catalog", fault)
    ig.verified_offline_catalog(layout.schemas)


def _marker(plan: GenerationZeroPlan) -> tuple[Mapping[str, Any], bytes]:
    _, catalog = ig._packaged(ig.SCHEMA_CATALOG_FILENAME)
    payload: Mapping[str, Any] = {
        "schema": "gltch.immutable-migration-marker/0.5.0",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(plan.manifest_raw),
        "zero_manifest_sha256": ig.sha256_bytes(plan.manifest_raw),
        "zero_attestation_sha256": ig.sha256_bytes(plan.attestation_raw),
        "legacy_pointer_sha256": plan.legacy_pointer_sha256,
        "schema_catalog_sha256": ig.sha256_jcs(catalog),
    }
    marker: Mapping[str, Any] = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
    ig.validate_schema(marker, "https://gltch.invalid/schemas/immutable-migration-marker/0.5.0")
    return marker, ig.jcs(marker)


def _prepare_control_directories(layout: ig.GenerationLayout) -> None:
    for relative in (
        "control", "control/schemas", "control/prior-pointers", "control/.tmp",
        "control/post-activation-audits",
    ):
        _ensure_directory(layout.home, relative)


def _validate_zero_objects(layout: ig.GenerationLayout, plan: GenerationZeroPlan) -> None:
    if _read_exact(layout.zero_manifest, "zero_equality") != plan.manifest_raw:
        raise _refuse("zero_equality")
    if _read_exact(layout.zero_attestation, "zero_equality") != plan.attestation_raw:
        raise _refuse("zero_equality")
    for descriptor in ig._manifest_descriptors(plan.manifest):
        raw = ig._safe_read(layout.home, descriptor["path"], "zero_equality")
        if len(raw) != descriptor["bytes"] or ig.sha256_bytes(raw) != descriptor["sha256"]:
            raise _refuse("zero_equality")


def migrate_legacy(
    home: str | pathlib.Path,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> MigrationResult:
    """Prepare generation zero, publish generation one, and activate it."""

    root = assert_synthetic_home(home, real_home=real_home)
    hook = fault or _NO_FAULT
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            layout = ig.GenerationLayout(guarded)
            plan = prepare_generation_zero(guarded)
            candidate = construct_generation(_read_legacy_members(guarded), plan.legacy_pointer)
            hook("migration.begin")
            _prepare_control_directories(layout)
            _publish_packaged_schemas(layout, hook)
            _publish_generation_locked(guarded, candidate, fault=hook)
            _publish_file_new(layout.zero_manifest, plan.manifest_raw, "zero.manifest", hook)
            _publish_file_new(layout.zero_attestation, plan.attestation_raw, "zero.attestation", hook)
            _validate_zero_objects(layout, plan)
            history = layout.pointer_history / f"legacy_history_{plan.legacy_pointer_sha256}.json"
            _publish_file_new(history, plan.legacy_pointer_raw, "history.legacy", hook)
            _publish_file_new(layout.rollback_pointer, plan.legacy_pointer_raw, "rollback.initial", hook)
            marker, marker_raw = _marker(plan)
            _publish_file_new(layout.marker, marker_raw, "marker", hook)
            # A recovered migration may have selected the retained legacy
            # pointer as its exact previous state.
            if os.path.lexists(layout.active_pointer):
                state = _replace_file_exact(
                    layout.active_pointer, plan.legacy_pointer_raw,
                    candidate.pointer_raw, "active.first", hook,
                )
                if state != "proposed":
                    raise _refuse("hard_refusal")
            else:
                _publish_file_new(layout.active_pointer, candidate.pointer_raw, "active.first", hook)
            view = ig._resolve_generation_view(guarded)
            if view.layout != "immutable" or view.generation_id != candidate.generation_id:
                raise _refuse("hard_refusal")
            hook("active.first.verify")
            return MigrationResult(candidate.generation_id, ig.sha256_bytes(candidate.pointer_raw), view)


def prepare_later_generation(
    home: str | pathlib.Path,
    members: Mapping[str, bytes],
    *,
    prepared_sources: ig.PreparedSourceMembers | None = None,
    real_home: str | pathlib.Path | None = None,
) -> GenerationCandidate:
    root = assert_synthetic_home(home, real_home=real_home)
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            ig._resolve_generation_view(guarded)
            layout = ig.GenerationLayout(guarded)
            raw, pointer = ig._canonical_from(layout.control, "active-generation.json", "pointer_identity")
            if not isinstance(pointer, Mapping) or ig.sha256_bytes(raw) != ig.sha256_jcs(pointer):
                raise _refuse("pointer_identity")
            return construct_generation(
                members,
                pointer,
                prepared_sources=prepared_sources,
            )


def activate_generation(
    home: str | pathlib.Path,
    candidate: GenerationCandidate,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> MigrationResult:
    """Publish and activate a later generation after retaining its predecessor."""

    root = assert_synthetic_home(home, real_home=real_home)
    hook = fault or _NO_FAULT
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            layout = ig.GenerationLayout(guarded)
            active_raw, active_pointer = ig._canonical_from(layout.control, "active-generation.json", "pointer_identity")
            previous_raw = ig.jcs(candidate.previous_pointer)
            if active_raw not in {previous_raw, candidate.pointer_raw}:
                raise _refuse("receipt_predecessor")
            if active_raw == previous_raw and active_pointer != candidate.previous_pointer:
                raise _refuse("receipt_predecessor")
            _publish_generation_locked(guarded, candidate, fault=hook)
            previous_hash = ig.sha256_bytes(previous_raw)
            _publish_file_new(
                layout.pointer_history / f"legacy_history_{previous_hash}.json",
                previous_raw,
                "history.later",
                hook,
            )
            rollback_previous = _read_exact(layout.rollback_pointer, "pointer_identity")
            rollback_state = _replace_file_exact(
                layout.rollback_pointer, rollback_previous, previous_raw,
                "rollback.later", hook,
            )
            if rollback_state != "proposed":
                raise _refuse("hard_refusal")
            active_state = _replace_file_exact(
                layout.active_pointer, previous_raw, candidate.pointer_raw,
                "active.later", hook,
            )
            if active_state != "proposed":
                raise _refuse("hard_refusal")
            view = ig._resolve_generation_view(guarded)
            if view.layout != "immutable" or view.generation_id != candidate.generation_id:
                raise _refuse("hard_refusal")
            hook("active.later.verify")
            return MigrationResult(candidate.generation_id, ig.sha256_bytes(candidate.pointer_raw), view)


def _prevalidate_rollback_source(layout: ig.GenerationLayout) -> None:
    """Validate the current view while admitting only exact pointer resume temps."""

    allowed = {
        "schemas", "generation-zero-content-manifest.json",
        "generation-zero-attestation.json", "immutable-migration-marker.json",
        "active-generation.json", "rollback-pointer.json", "prior-pointers",
        ".tmp", "post-activation-audits",
    }
    try:
        children = tuple(layout.control.iterdir())
    except OSError as exc:
        raise _refuse("control_footprint") from exc
    for child in children:
        if child.name in allowed:
            continue
        valid_temp = False
        for pointer_name in ("active-generation.json", "rollback-pointer.json"):
            prefix = f".{pointer_name}."
            suffix = ".replace.tmp"
            if child.name.startswith(prefix) and child.name.endswith(suffix):
                digest = child.name[len(prefix):-len(suffix)]
                valid_temp = bool(ig.HEX.fullmatch(digest))
                break
        if not valid_temp:
            raise _refuse("control_footprint")
        _lstat_regular(child, "control_footprint")
    schemas = ig.verified_offline_catalog(layout.schemas)
    history, legacy = ig._history(layout)
    ig._verify_zero_and_marker(layout, schemas, legacy.pointer)
    active_raw, active = ig._canonical_from(layout.control, "active-generation.json", "pointer_identity")
    rollback_raw, rollback_pointer = ig._canonical_from(layout.control, "rollback-pointer.json", "pointer_identity")
    if not isinstance(active, Mapping) or not isinstance(rollback_pointer, Mapping):
        raise _refuse("pointer_identity")
    for pointer in (active, rollback_pointer):
        _validate_pointer(pointer)
    allow_rollback_descendants = (
        active["payload"]["layout"] == "legacy_fixed"
        and rollback_pointer["payload"]["layout"] == "immutable"
    )
    ig._reconstruct_history_chain(
        active_raw, active, history,
        allow_retained_descendants=allow_rollback_descendants,
    )
    known_pointer_bytes = {active_raw, *(entry.raw for entry in history.values())}
    if rollback_raw not in known_pointer_bytes and rollback_pointer["payload"]["layout"] == "legacy_fixed":
        raise _refuse("pointer_identity")
    if active["payload"]["layout"] == "legacy_fixed":
        if active != legacy.pointer:
            raise _refuse("pointer_identity")
        _validate_zero_objects(layout, prepare_generation_zero(layout.home))
        if rollback_pointer["payload"]["layout"] == "legacy_fixed":
            if rollback_pointer != legacy.pointer:
                raise _refuse("pointer_identity")
        else:
            ig._verify_generation(layout, rollback_pointer, rollback_raw, history, schemas, set())
        return
    ig._verify_generation(layout, active, active_raw, history, schemas, set())
    if rollback_pointer["payload"]["layout"] == "legacy_fixed":
        if rollback_pointer != legacy.pointer:
            raise _refuse("pointer_identity")
    elif rollback_raw != active_raw:
        ig._verify_generation(layout, rollback_pointer, rollback_raw, history, schemas, set())


def _validate_rollback_resume_temps(
    layout: ig.GenerationLayout,
    current_raw: bytes,
    target_raw: bytes,
) -> None:
    expected = {
        f".rollback-pointer.json.{ig.sha256_bytes(current_raw)}.replace.tmp": current_raw,
        f".active-generation.json.{ig.sha256_bytes(target_raw)}.replace.tmp": target_raw,
    }
    durable = {
        "schemas", "generation-zero-content-manifest.json",
        "generation-zero-attestation.json", "immutable-migration-marker.json",
        "active-generation.json", "rollback-pointer.json", "prior-pointers",
        ".tmp", "post-activation-audits",
    }
    try:
        extras = tuple(child for child in layout.control.iterdir() if child.name not in durable)
    except OSError as exc:
        raise _refuse("control_footprint") from exc
    for child in extras:
        raw = expected.get(child.name)
        if raw is None or _read_exact(child, "control_footprint") != raw:
            raise _refuse("control_footprint")


def rollback(
    home: str | pathlib.Path,
    retained_pointer_sha256: str,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> ig.ResolvedView:
    """Select an exact retained pointer without mutating generation contents."""

    if not ig.HEX.fullmatch(retained_pointer_sha256):
        raise _refuse("pointer_identity")
    root = assert_synthetic_home(home, real_home=real_home)
    hook = fault or _NO_FAULT
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            layout = ig.GenerationLayout(guarded)
            _prevalidate_rollback_source(layout)
            current_raw, current = ig._canonical_from(layout.control, "active-generation.json", "pointer_identity")
            target_path = layout.pointer_history / f"legacy_history_{retained_pointer_sha256}.json"
            if not os.path.lexists(target_path):
                raise _refuse("pointer_identity")
            target_raw = _read_exact(target_path, "pointer_identity")
            if ig.sha256_bytes(target_raw) != retained_pointer_sha256:
                raise _refuse("pointer_identity")
            target = ig.parse_canonical_json(target_raw)
            if not isinstance(target, Mapping):
                raise _refuse("pointer_identity")
            _validate_pointer(target)
            if target_raw == current_raw:
                return ig._resolve_generation_view(guarded)
            schemas = ig.verified_offline_catalog(layout.schemas)
            history, legacy = ig._history(layout)
            ig._verify_zero_and_marker(layout, schemas, legacy.pointer)
            retained = history.get(retained_pointer_sha256)
            if retained is None or retained.raw != target_raw or retained.pointer != target:
                raise _refuse("pointer_identity")
            ig._reconstruct_history_chain(
                target_raw, target, history, allow_retained_descendants=True,
            )
            if target["payload"]["layout"] == "legacy_fixed":
                if target != legacy.pointer:
                    raise _refuse("pointer_identity")
            else:
                ig._verify_generation(layout, target, target_raw, history, schemas, set())
            _validate_rollback_resume_temps(layout, current_raw, target_raw)
            rollback_previous = _read_exact(layout.rollback_pointer, "pointer_identity")
            state = _replace_file_exact(
                layout.rollback_pointer, rollback_previous, current_raw,
                "rollback.select", hook,
            )
            if state != "proposed":
                raise _refuse("hard_refusal")
            state = _replace_file_exact(
                layout.active_pointer, current_raw, target_raw,
                "active.rollback", hook,
            )
            if state != "proposed":
                raise _refuse("hard_refusal")
            if _read_exact(layout.active_pointer, "pointer_identity") != target_raw:
                raise _refuse("pointer_identity")
            view = ig._resolve_generation_view(guarded)
            expected_id = target["payload"].get("generation_id")
            if view.generation_id != expected_id:
                raise _refuse("hard_refusal")
            hook("active.rollback.verify")
            return view


def recover(
    home: str | pathlib.Path,
    *,
    candidate: GenerationCandidate | None = None,
    retained_pointer_sha256: str | None = None,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> ig.ResolvedView:
    """Recover using only exact caller-supplied or already retained evidence."""

    root = assert_synthetic_home(home, real_home=real_home)
    if candidate is not None and retained_pointer_sha256 is not None:
        raise _refuse("hard_refusal")
    if candidate is not None:
        return activate_generation(root, candidate, real_home=real_home, fault=fault).view
    if retained_pointer_sha256 is not None:
        return rollback(
            root, retained_pointer_sha256,
            real_home=real_home, fault=fault,
        )
    try:
        return ig.resolve_generation_view(root)
    except ig.ImmutableGenerationRefusal:
        layout = ig.GenerationLayout(root)
        # Automatic recovery has exactly one durable mutation: publishing an
        # absent active pointer from already validated rollback evidence.  No
        # other resolver failure is reinterpreted as an interrupted migration.
        if (
            not os.path.lexists(layout.active_pointer)
            and os.path.lexists(layout.rollback_pointer)
            and os.path.lexists(layout.marker)
        ):
            return recover_active_from_rollback(root, real_home=real_home, fault=fault)
        raise


def recover_active_from_rollback(
    home: str | pathlib.Path,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> ig.ResolvedView:
    """Reviewed recovery: select the one exact rollback pointer if active is absent."""

    root = assert_synthetic_home(home, real_home=real_home)
    hook = fault or _NO_FAULT
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            layout = ig.GenerationLayout(guarded)
            if os.path.lexists(layout.active_pointer) or not os.path.lexists(layout.rollback_pointer):
                raise _refuse("hard_refusal")
            schemas = ig.verified_offline_catalog(layout.schemas)
            history, legacy = ig._history(layout)
            ig._verify_zero_and_marker(layout, schemas, legacy.pointer)
            rollback_raw, pointer = ig._canonical_from(layout.control, "rollback-pointer.json", "pointer_identity")
            if not isinstance(pointer, Mapping):
                raise _refuse("pointer_identity")
            _validate_pointer(pointer)
            if pointer["payload"]["layout"] == "legacy_fixed":
                if pointer != legacy.pointer:
                    raise _refuse("pointer_identity")
            else:
                ig._verify_generation(layout, pointer, rollback_raw, history, schemas, set())
            _publish_file_new(layout.active_pointer, rollback_raw, "active.recovery", hook)
            view = ig._resolve_generation_view(guarded)
            hook("active.recovery.verify")
            return view


def cleanup_unreachable_generations(
    home: str | pathlib.Path,
    *,
    real_home: str | pathlib.Path | None = None,
    fault: FaultHook | None = None,
) -> tuple[str, ...]:
    """Remove only generation directories unreachable from every retained pointer."""

    root = assert_synthetic_home(home, real_home=real_home)
    hook = fault or _NO_FAULT
    removed: list[str] = []
    with crossing.serialization_lock(_h3_lock(root)):
        with ig.RootIdentityGuard(root) as guarded:
            ig._resolve_generation_view(guarded)
            layout = ig.GenerationLayout(guarded)
            pointer_raws = [
                _read_exact(layout.active_pointer, "pointer_identity"),
                _read_exact(layout.rollback_pointer, "pointer_identity"),
            ]
            try:
                pointer_raws.extend(_read_exact(child, "pointer_identity") for child in layout.pointer_history.iterdir())
            except OSError as exc:
                raise _refuse("pointer_identity") from exc
            reachable: set[str] = set()
            for raw in pointer_raws:
                pointer = ig.parse_canonical_json(raw)
                if not isinstance(pointer, Mapping):
                    raise _refuse("pointer_identity")
                _validate_pointer(pointer)
                generation_id = pointer["payload"].get("generation_id")
                if generation_id is not None:
                    if not isinstance(generation_id, str) or not ig.HEX.fullmatch(generation_id):
                        raise _refuse("pointer_identity")
                    reachable.add(generation_id)
            generation_root = layout.home / layout.generation_root
            _lstat_directory(generation_root, "control_footprint")
            for child in sorted(generation_root.iterdir(), key=lambda value: value.name):
                if not ig.HEX.fullmatch(child.name):
                    raise _refuse("hard_refusal")
                if child.name in reachable:
                    continue
                _lstat_directory(child, "hard_refusal")
                _actual_tree_files(child)  # rejects links/reparse points before deletion
                hook(f"cleanup.{child.name}.before")
                try:
                    shutil.rmtree(child)
                except OSError as exc:
                    raise _refuse("hard_refusal") from exc
                if os.path.lexists(child):
                    raise _refuse("hard_refusal")
                _fsync_directory(generation_root)
                hook(f"cleanup.{child.name}.after")
                removed.append(child.name)
            if ig._resolve_generation_view(guarded).pointer_sha256 is None:
                raise _refuse("hard_refusal")
    return tuple(removed)

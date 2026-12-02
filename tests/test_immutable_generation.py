import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from daemon_vessel import access_index, h3, immutable_generation as ig, registry


RESOURCE_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://example.test/registry",
    "type": "object",
    "required": ["schema", "generated_at", "resources"],
    "properties": {
        "schema": {"const": "gltch.resource-registry/0.2.0"},
        "generated_at": {"type": "string", "format": "date-time"},
        "resources": {"type": "array", "items": {"type": "object", "required": ["id"]}},
    },
}
INDEX_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://example.test/index",
    "type": "object",
    "required": ["schema", "generated_at", "source_revision", "entries"],
    "properties": {
        "schema": {"const": "gltch.access-index/0.2.0"},
        "generated_at": {"type": "string", "format": "date-time"},
        "source_revision": {"type": "string"},
        "entries": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "kind", "title", "resource_ids"],
                "properties": {
                    "id": {"type": "string"},
                    "kind": {"type": "string"},
                    "title": {"type": "string"},
                    "resource_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}


def _registry_payload():
    return {
        "schema": "gltch.resource-registry/0.2.0",
        "generated_at": "2026-01-01T00:00:00Z",
        "resources": [{"id": "resource:one"}],
    }


def _index_payload():
    registry_raw = json.dumps(_registry_payload()).encode("utf-8")
    return {
        "schema": "gltch.access-index/0.2.0",
        "generated_at": "2026-01-01T00:00:00Z",
        "source_revision": f"registry-sha256:{hashlib.sha256(registry_raw).hexdigest()}",
        "entries": [
            {"id": f"entry-{number}", "kind": "document", "title": f"Entry {number}", "resource_ids": ["resource:one"]}
            for number in range(12)
        ],
    }


def _write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def _descriptor(role: str, path: str, classification: str, raw: bytes) -> dict:
    return {
        "role": role,
        "path": path,
        "classification": classification,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def build_immutable_home(root: Path) -> tuple[Path, ig.ResolvedView]:
    """Build one complete, valid, synthetic immutable generation."""
    home = root / "continuity"
    sources = root / "sources"
    sources.mkdir()
    registry_source = sources / "resources.json"
    registry_schema = sources / "resource-schema.json"
    index_source = sources / "access-index.json"
    index_schema = sources / "access-schema.json"
    registry_source.write_text(json.dumps(_registry_payload()), encoding="utf-8")
    registry_schema.write_text(json.dumps(RESOURCE_SCHEMA), encoding="utf-8")
    index_source.write_text(json.dumps(_index_payload()), encoding="utf-8")
    index_schema.write_text(json.dumps(INDEX_SCHEMA), encoding="utf-8")
    registry.install(
        source=registry_source,
        schema_source=registry_schema,
        expected_sha256=hashlib.sha256(registry_source.read_bytes()).hexdigest(),
        home=home,
    )
    access_index.install(
        source=index_source,
        schema_source=index_schema,
        expected_sha256=hashlib.sha256(index_source.read_bytes()).hexdigest(),
        home=home,
    )
    layout = ig.GenerationLayout(home)
    registry_paths = registry.RegistryPaths(home)
    access_paths = access_index.AccessIndexPaths(home)

    extra = {
        layout.mirrors["registry"]: registry_paths.registry.read_bytes(),
        layout.mirrors["access_index"]: access_paths.index.read_bytes(),
        layout.evidence["m2"]: b'{"evidence":"m2"}',
        layout.evidence["m3"]: b'{"evidence":"m3"}',
        "evidence/git-lineage.json": b'{"lineage":"git"}',
        "evidence/materialization.json": b'{"lineage":"materialization"}',
    }
    for relative, raw in extra.items():
        _write(home / relative, raw)

    registry_members = {}
    for key, relative in layout.registry.items():
        raw = (home / relative).read_bytes()
        registry_members[key] = _descriptor(
            "registry." + key,
            relative,
            "public" if key in {"schema", "resources"} else "operational",
            raw,
        )
    access_members = {}
    for key, relative in layout.access_index.items():
        raw = (home / relative).read_bytes()
        access_members[key] = _descriptor(
            "access_index." + key,
            relative,
            "public" if key in {"schema", "index"} else "operational",
            raw,
        )
    manifest = {
        "schema": "gltch.immutable-generation-content-manifest/0.5.1",
        "registry": registry_members,
        "access_index": access_members,
        "mirrors": [
            {
                **_descriptor("mirror.registry", layout.mirrors["registry"], "operational", extra[layout.mirrors["registry"]]),
                "id": "registry",
                "source_role": "registry.resources",
            },
            {
                **_descriptor("mirror.access_index", layout.mirrors["access_index"], "operational", extra[layout.mirrors["access_index"]]),
                "id": "access_index",
                "source_role": "access_index.index",
            },
        ],
        "retained_evidence": {
            "m2": _descriptor("evidence.m2", layout.evidence["m2"], "restricted", extra[layout.evidence["m2"]]),
            "m3": _descriptor("evidence.m3", layout.evidence["m3"], "restricted", extra[layout.evidence["m3"]]),
        },
        "lineage_evidence": [
            {
                **_descriptor("evidence.git_lineage", "evidence/git-lineage.json", "restricted", extra["evidence/git-lineage.json"]),
                "id": "git_lineage",
                "registry_sha256": registry_members["resources"]["sha256"],
                "registry_bytes": registry_members["resources"]["bytes"],
            },
            {
                **_descriptor("evidence.materialization", "evidence/materialization.json", "restricted", extra["evidence/materialization.json"]),
                "id": "materialization",
                "registry_sha256": registry_members["resources"]["sha256"],
                "registry_bytes": registry_members["resources"]["bytes"],
                "access_index_sha256": access_members["index"]["sha256"],
                "access_index_bytes": access_members["index"]["bytes"],
            },
        ],
        "source_members": [],
    }
    zero_raw = ig.jcs(manifest)
    attestation = {
        "schema": "gltch.generation-zero-attestation/0.5.1",
        "layout": "legacy_fixed",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(zero_raw),
        "zero_manifest_sha256": hashlib.sha256(zero_raw).hexdigest(),
        **{key: copy.deepcopy(manifest[key]) for key in ("registry", "access_index", "mirrors", "source_members", "retained_evidence", "lineage_evidence")},
    }
    legacy_payload = {
        "schema": "gltch.active-generation/0.5.0",
        "layout": "legacy_fixed",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(zero_raw),
        "zero_manifest_sha256": hashlib.sha256(zero_raw).hexdigest(),
        "zero_attestation_sha256": ig.sha256_jcs(attestation),
        "previous_pointer_sha256": None,
    }
    legacy_pointer = {"payload": legacy_payload, "payload_sha256": ig.sha256_jcs(legacy_payload)}
    legacy_raw = ig.jcs(legacy_pointer)
    legacy_hash = hashlib.sha256(legacy_raw).hexdigest()
    receipt = {
        "schema": "gltch.immutable-generation-receipt/0.5.0",
        "content_manifest_sha256": ig.sha256_jcs(manifest),
        "previous_pointer_sha256": legacy_hash,
        "eligibility": "completely_validated_eligible_for_reviewed_activation",
    }
    envelope = {
        "schema": "gltch.immutable-generation-envelope/0.5.0",
        "content_manifest_sha256": ig.sha256_jcs(manifest),
        "generation_receipt_sha256": ig.sha256_jcs(receipt),
    }
    generation_id = ig.sha256_jcs(envelope)
    generation = layout.generation(generation_id)
    for descriptor in ig._manifest_descriptors(manifest):
        _write(generation / descriptor["path"], (home / descriptor["path"]).read_bytes())
    _write(generation / "manifest.json", ig.jcs(manifest))
    _write(generation / "generation-receipt.json", ig.jcs(receipt))
    _write(generation / "generation-envelope.json", ig.jcs(envelope))

    payload = {
        "schema": "gltch.active-generation/0.5.0",
        "layout": "immutable",
        "generation_id": generation_id,
        "generation_envelope_sha256": generation_id,
        "manifest_sha256": ig.sha256_jcs(manifest),
        "generation_receipt_sha256": ig.sha256_jcs(receipt),
        "previous_pointer_sha256": legacy_hash,
    }
    pointer = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
    catalog_raw, catalog = ig._packaged(ig.SCHEMA_CATALOG_FILENAME)
    marker_payload = {
        "schema": "gltch.immutable-migration-marker/0.5.0",
        "zero_manifest_path": "control/generation-zero-content-manifest.json",
        "zero_manifest_bytes": len(zero_raw),
        "zero_manifest_sha256": hashlib.sha256(zero_raw).hexdigest(),
        "zero_attestation_sha256": ig.sha256_jcs(attestation),
        "legacy_pointer_sha256": legacy_hash,
        "schema_catalog_sha256": ig.sha256_jcs(catalog),
    }
    marker = {"payload": marker_payload, "payload_sha256": ig.sha256_jcs(marker_payload)}
    layout.schemas.mkdir(parents=True)
    for entry in catalog["entries"]:
        _write(layout.schemas / entry["filename"], ig._packaged(entry["filename"])[0])
    _write(layout.catalog, catalog_raw)
    layout.pointer_history.mkdir(parents=True)
    layout.temporary.mkdir()
    layout.external_audits.mkdir()
    _write(layout.zero_manifest, zero_raw)
    _write(layout.zero_attestation, ig.jcs(attestation))
    _write(layout.pointer_history / f"legacy_history_{legacy_hash}.json", legacy_raw)
    _write(layout.marker, ig.jcs(marker))
    _write(layout.active_pointer, ig.jcs(pointer))
    _write(layout.rollback_pointer, legacy_raw)
    return home, ig.resolve_generation_view(home)


def append_generation(home: Path) -> ig.ResolvedView:
    """Append one synthetic generation and retain the exact prior pointer."""
    layout = ig.GenerationLayout(home)
    previous_raw = layout.active_pointer.read_bytes()
    previous = ig.parse_canonical_json(previous_raw)
    previous_hash = hashlib.sha256(previous_raw).hexdigest()
    previous_generation = layout.generation(previous["payload"]["generation_id"])
    manifest = ig.parse_canonical_json((previous_generation / "manifest.json").read_bytes())
    receipt = {
        "schema": "gltch.immutable-generation-receipt/0.5.0",
        "content_manifest_sha256": ig.sha256_jcs(manifest),
        "previous_pointer_sha256": previous_hash,
        "eligibility": "completely_validated_eligible_for_reviewed_activation",
    }
    envelope = {
        "schema": "gltch.immutable-generation-envelope/0.5.0",
        "content_manifest_sha256": ig.sha256_jcs(manifest),
        "generation_receipt_sha256": ig.sha256_jcs(receipt),
    }
    generation_id = ig.sha256_jcs(envelope)
    generation = layout.generation(generation_id)
    for descriptor in ig._manifest_descriptors(manifest):
        _write(generation / descriptor["path"], (previous_generation / descriptor["path"]).read_bytes())
    _write(generation / "manifest.json", ig.jcs(manifest))
    _write(generation / "generation-receipt.json", ig.jcs(receipt))
    _write(generation / "generation-envelope.json", ig.jcs(envelope))
    payload = {
        "schema": "gltch.active-generation/0.5.0",
        "layout": "immutable",
        "generation_id": generation_id,
        "generation_envelope_sha256": generation_id,
        "manifest_sha256": ig.sha256_jcs(manifest),
        "generation_receipt_sha256": ig.sha256_jcs(receipt),
        "previous_pointer_sha256": previous_hash,
    }
    pointer = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
    _write(layout.pointer_history / f"legacy_history_{previous_hash}.json", previous_raw)
    _write(layout.active_pointer, ig.jcs(pointer))
    return ig.resolve_generation_view(home)


class ImmutableGenerationPhaseATests(unittest.TestCase):
    def refusal(self, code, action):
        with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
            action()
        self.assertEqual(code, caught.exception.code)
        self.assertEqual(f"refused: {code}", str(caught.exception))

    def test_canonical_subset_and_strict_parser(self):
        self.assertEqual(b'{"a":1,"b":[true,null]}', ig.jcs({"b": [True, None], "a": 1}))
        self.assertEqual(b'{"\xf0\x90\x80\x80":2,"\xee\x80\x80":1}', ig.jcs({"\ue000": 1, "\U00010000": 2}))
        for value in (1.5, float("nan"), (1,), 1 << 53, -(1 << 53)):
            self.refusal("canonical_bytes", lambda value=value: ig.jcs(value))
        invalid = (
            b"\xef\xbb\xbf{}",
            b'{"a":1,"a":1}',
            b"{}\n",
            b"{}x",
            b'{"b":1,"a":2}',
            b'{"n":1.0}',
            b'{"n":9007199254740992}',
        )
        for raw in invalid:
            self.refusal("canonical_bytes", lambda raw=raw: ig.parse_canonical_json(raw))

    def test_catalog_is_exact_and_offline(self):
        self.assertEqual(6, len(ig.verified_offline_catalog()))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _, view = build_immutable_home(root)
            catalog = view.registry_root.parents[1] / "control" / "schemas" / "catalog.json"
            catalog.write_bytes(catalog.read_bytes() + b"\n")
            self.refusal("catalog_identity", lambda: ig.resolve_generation_view(root / "continuity"))

    def test_complete_hash_dag_and_supplied_catalog_refusal(self):
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            layout = ig.GenerationLayout(home)
            pointer = ig.parse_canonical_json(layout.active_pointer.read_bytes())
            previous = ig.parse_canonical_json(next(layout.pointer_history.iterdir()).read_bytes())
            generation = layout.generation(pointer["payload"]["generation_id"])
            manifest = ig.parse_canonical_json((generation / "manifest.json").read_bytes())
            receipt = ig.parse_canonical_json((generation / "generation-receipt.json").read_bytes())
            envelope = ig.parse_canonical_json((generation / "generation-envelope.json").read_bytes())
            zero = ig.parse_canonical_json(layout.zero_manifest.read_bytes())
            attestation = ig.parse_canonical_json(layout.zero_attestation.read_bytes())
            marker = ig.parse_canonical_json(layout.marker.read_bytes())
            digests = ig.verify_bundle(
                manifest=manifest, receipt=receipt, envelope=envelope, pointer=pointer,
                previous_pointer=previous, zero_manifest=zero, attestation=attestation, marker=marker,
            )
            self.assertEqual(view.pointer_sha256, digests.pointer_sha256)
            self.assertEqual(view.marker_sha256, digests.marker_sha256)
            wrong_catalog = copy.deepcopy(ig._packaged(ig.SCHEMA_CATALOG_FILENAME)[1])
            wrong_catalog["network_retrieval"] = "allowed"
            self.refusal("catalog_identity", lambda: ig.verify_bundle(
                manifest=manifest, receipt=receipt, envelope=envelope, pointer=pointer,
                previous_pointer=previous, zero_manifest=zero, attestation=attestation,
                marker=marker, catalog=wrong_catalog,
            ))

    def test_manifest_literal_negative_cases(self):
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            manifest_path = view.registry_root / "manifest.json"
            original = ig.parse_canonical_json(manifest_path.read_bytes())
            for collection, keys in (("registry", tuple(original["registry"])), ("access_index", tuple(original["access_index"]))):
                for key in keys:
                    for field in ("role", "path", "classification"):
                        value = copy.deepcopy(original)
                        value[collection][key][field] = "wrong"
                        self.refusal("member_identity", lambda value=value: ig.verify_manifest(value))
            for key in ("m2", "m3"):
                for field in ("role", "path", "classification"):
                    value = copy.deepcopy(original)
                    value["retained_evidence"][key][field] = "wrong"
                    self.refusal("member_identity", lambda value=value: ig.verify_manifest(value))
            value = copy.deepcopy(original)
            value["mirrors"][0]["sha256"] = "0" * 64
            self.refusal("mirror_identity", lambda: ig.verify_manifest(value))
            value = copy.deepcopy(original)
            value["lineage_evidence"][1]["access_index_bytes"] += 1
            self.refusal("lineage_identity", lambda: ig.verify_manifest(value))

    def test_complete_valid_generation_reaches_registry_access_and_h3(self):
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            registry_snapshot = registry.validate_installed_snapshot(home=home)
            index_snapshot = access_index.validate_installed_snapshot(registry_snapshot, home=home)
            h3_index, h3_registry, index_hash, registry_hash = h3._installed(home)
            self.assertEqual("immutable", view.layout)
            self.assertEqual(view.generation_id, registry_snapshot.generation_id)
            self.assertEqual(view.generation_id, index_snapshot.generation_id)
            self.assertEqual("resource:one", registry.resolve("resource:one", home=home)["id"])
            self.assertEqual("entry-0", access_index.resolve("entry-0", home=home)["id"])
            self.assertEqual(registry_snapshot.sha256, registry_hash)
            self.assertEqual(index_snapshot.sha256, index_hash)
            self.assertEqual(registry_snapshot.value, h3_registry)
            self.assertEqual(index_snapshot.value, h3_index)

    def test_incomplete_footprint_and_empty_generation_refuse(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "control").mkdir()
            self.refusal("control_footprint", lambda: ig.resolve_generation_view(root))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "generations").mkdir()
            self.refusal("control_footprint", lambda: ig.resolve_generation_view(root))
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            shutil.rmtree(view.registry_root)
            view.registry_root.mkdir()
            self.refusal("member_identity", lambda: ig.resolve_generation_view(home))

    def test_member_allowlist_hash_and_mirror_bytes_refuse(self):
        for mutation in ("extra", "hash", "mirror"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temp:
                home, view = build_immutable_home(Path(temp))
                if mutation == "extra":
                    _write(view.registry_root / "unexpected.bin", b"x")
                elif mutation == "hash":
                    (view.registry_root / "registry" / "resources.json").write_bytes(b"{}")
                else:
                    mirror = view.registry_root / "mirrors" / "registry" / "resources.json"
                    mirror.write_bytes((view.registry_root / "registry" / "resources.json").read_bytes() + b"x")
                self.refusal("member_identity", lambda: ig.resolve_generation_view(home))

    def test_pointer_envelope_receipt_and_history_negative_cases(self):
        for mutation, code in (("pointer", "pointer_identity"), ("envelope", "envelope_identity"), ("receipt", "pointer_identity"), ("history", "pointer_identity")):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temp:
                home, view = build_immutable_home(Path(temp))
                layout = ig.GenerationLayout(home)
                if mutation == "pointer":
                    pointer = ig.parse_canonical_json(layout.active_pointer.read_bytes())
                    pointer["payload"]["manifest_sha256"] = "0" * 64
                    pointer["payload_sha256"] = ig.sha256_jcs(pointer["payload"])
                    layout.active_pointer.write_bytes(ig.jcs(pointer))
                elif mutation == "envelope":
                    envelope = ig.parse_canonical_json((view.registry_root / "generation-envelope.json").read_bytes())
                    envelope["generation_receipt_sha256"] = "0" * 64
                    (view.registry_root / "generation-envelope.json").write_bytes(ig.jcs(envelope))
                elif mutation == "receipt":
                    receipt = ig.parse_canonical_json((view.registry_root / "generation-receipt.json").read_bytes())
                    receipt["previous_pointer_sha256"] = "0" * 64
                    (view.registry_root / "generation-receipt.json").write_bytes(ig.jcs(receipt))
                else:
                    next(layout.pointer_history.iterdir()).unlink()
                self.refusal(code, lambda: ig.resolve_generation_view(home))

    def test_unreferenced_altered_pointer_history_refuses(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_immutable_home(Path(temp))
            layout = ig.GenerationLayout(home)
            altered = ig.parse_canonical_json(layout.active_pointer.read_bytes())
            altered["payload"]["manifest_sha256"] = "0" * 64
            altered["payload_sha256"] = ig.sha256_jcs(altered["payload"])
            raw = ig.jcs(altered)
            digest = hashlib.sha256(raw).hexdigest()
            _write(layout.pointer_history / f"legacy_history_{digest}.json", raw)
            self.refusal("pointer_identity", lambda: ig.resolve_generation_view(home))

    def test_complete_pointer_history_negative_cases(self):
        cases = ("extra_valid", "missing", "duplicate", "wrong_filename", "unexpected_file", "cross_generation")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                home, view = build_immutable_home(Path(temp))
                layout = ig.GenerationLayout(home)
                legacy_path = next(layout.pointer_history.iterdir())
                if case == "extra_valid":
                    prior_raw = layout.active_pointer.read_bytes()
                    append_generation(home)
                    extra_raw = layout.active_pointer.read_bytes()
                    layout.active_pointer.write_bytes(prior_raw)
                    digest = hashlib.sha256(extra_raw).hexdigest()
                    _write(layout.pointer_history / f"legacy_history_{digest}.json", extra_raw)
                elif case == "missing":
                    legacy_path.unlink()
                elif case == "duplicate":
                    _write(layout.pointer_history / f"duplicate_{legacy_path.name}", legacy_path.read_bytes())
                elif case == "wrong_filename":
                    legacy_path.rename(layout.pointer_history / "legacy_history_wrong.json")
                elif case == "unexpected_file":
                    _write(layout.pointer_history / "README.txt", b"unexpected")
                else:
                    later = append_generation(home)
                    retained = [path for path in layout.pointer_history.iterdir() if ig.parse_canonical_json(path.read_bytes())["payload"]["layout"] == "immutable"][0]
                    value = ig.parse_canonical_json(retained.read_bytes())
                    value["payload"]["generation_id"] = later.generation_id
                    value["payload"]["generation_envelope_sha256"] = later.generation_id
                    value["payload_sha256"] = ig.sha256_jcs(value["payload"])
                    retained.unlink()
                    raw = ig.jcs(value)
                    _write(layout.pointer_history / f"legacy_history_{hashlib.sha256(raw).hexdigest()}.json", raw)
                self.refusal("pointer_identity", lambda: ig.resolve_generation_view(home))

    def test_end_to_end_initial_later_rollback_and_reactivation_views(self):
        with tempfile.TemporaryDirectory() as temp:
            home, initial = build_immutable_home(Path(temp))
            layout = ig.GenerationLayout(home)
            initial_pointer = layout.active_pointer.read_bytes()

            self.assertEqual("immutable", initial.layout)
            self.assertEqual(initial.generation_id, ig.resolve_generation_view(home).generation_id)

            layout.active_pointer.write_bytes(layout.rollback_pointer.read_bytes())
            zero = ig.resolve_generation_view(home)
            self.assertEqual(("legacy_fixed", None), (zero.layout, zero.generation_id))

            layout.active_pointer.write_bytes(initial_pointer)
            first_reactivated = ig.resolve_generation_view(home)
            self.assertEqual(initial.generation_id, first_reactivated.generation_id)

            later = append_generation(home)
            later_pointer = layout.active_pointer.read_bytes()
            retained = [
                path for path in layout.pointer_history.iterdir()
                if ig.parse_canonical_json(path.read_bytes())["payload"]["layout"] == "immutable"
            ]
            self.assertEqual(1, len(retained))
            layout.active_pointer.write_bytes(retained[0].read_bytes())
            rolled_back = ig.resolve_generation_view(home)
            self.assertEqual(initial.generation_id, rolled_back.generation_id)

            layout.active_pointer.write_bytes(later_pointer)
            later_reactivated = ig.resolve_generation_view(home)
            self.assertEqual(later.generation_id, later_reactivated.generation_id)

    def test_pointer_history_cycle_refuses(self):
        first_raw, second_raw = b"first", b"second"
        first_hash = hashlib.sha256(first_raw).hexdigest()
        second_hash = hashlib.sha256(second_raw).hexdigest()
        first = {"payload": {"layout": "immutable", "previous_pointer_sha256": second_hash}}
        second = {"payload": {"layout": "immutable", "previous_pointer_sha256": first_hash}}
        history = {
            first_hash: ig.HistoryEntry("first", first_raw, first, first_hash),
            second_hash: ig.HistoryEntry("second", second_raw, second, second_hash),
        }
        active = {"payload": {"layout": "immutable", "previous_pointer_sha256": first_hash}}
        self.refusal("pointer_identity", lambda: ig._reconstruct_history_chain(b"active", active, history))

    def test_duplicate_key_bom_and_trailing_bytes_in_durable_json_refuse(self):
        for raw in (b'{"payload":{},"payload":{},"payload_sha256":"' + b"0" * 64 + b'"}', b"\xef\xbb\xbf{}", b"{}\n", b"{}x"):
            with self.subTest(raw=raw[:8]), tempfile.TemporaryDirectory() as temp:
                home, _ = build_immutable_home(Path(temp))
                ig.GenerationLayout(home).active_pointer.write_bytes(raw)
                self.refusal("canonical_bytes", lambda: ig.resolve_generation_view(home))

    def test_root_reparse_home_refuses_before_resolution(self):
        sentinel = "EXTERNAL-ROOT-SENTINEL"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, expected = build_immutable_home(root)
            (home / "external-sentinel.txt").write_text(sentinel, encoding="utf-8")
            ordinary = ig.resolve_generation_view(home)
            self.assertEqual(expected.generation_id, ordinary.generation_id)

            aliases = []
            try:
                direct = root / "root-alias"
                parent_alias = root / "parent-alias"
                if os.name == "nt":
                    for link, target in ((direct, home), (parent_alias, home.parent)):
                        result = subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if result.returncode:
                            self.fail("unable to create Windows junction for root-identity test")
                        aliases.append(link)
                else:
                    os.symlink(home, direct, target_is_directory=True)
                    os.symlink(home.parent, parent_alias, target_is_directory=True)
                    aliases.extend((direct, parent_alias))
                for supplied in (direct, parent_alias / home.name):
                    with self.subTest(supplied=supplied), self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
                        ig.resolve_generation_view(supplied)
                    self.assertEqual("control_footprint", caught.exception.code)
                    self.assertNotIn(sentinel, str(caught.exception))
                with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
                    registry.validate_installed_snapshot(home=direct)
                self.assertEqual("control_footprint", caught.exception.code)
                self.assertNotIn(sentinel, str(caught.exception))
                registry_snapshot = registry.validate_installed_snapshot(home=home)
                with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
                    access_index.validate_installed_snapshot(registry_snapshot, home=direct)
                self.assertEqual("control_footprint", caught.exception.code)
                self.assertNotIn(sentinel, str(caught.exception))
            finally:
                for alias in reversed(aliases):
                    if os.path.lexists(alias):
                        if os.name == "nt":
                            os.rmdir(alias)
                        else:
                            alias.unlink()

    def test_supplied_view_still_guards_root_identity_and_root_binding(self):
        sentinel = "EXTERNAL-RESOLVED-VIEW-SENTINEL"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, view = build_immutable_home(root)
            sentinel_path = home / "external-resolved-view-sentinel.txt"
            sentinel_path.write_text(sentinel, encoding="utf-8")
            registry_snapshot = registry.validate_installed_snapshot(home=home, resolved_view=view)
            access_snapshot = access_index.validate_installed_snapshot(
                registry_snapshot, home=home, resolved_view=view
            )
            self.assertEqual(view.generation_id, registry_snapshot.generation_id)
            self.assertEqual(view.generation_id, access_snapshot.generation_id)

            aliases = []
            try:
                direct = root / "resolved-view-root-alias"
                parent_alias = root / "resolved-view-parent-alias"
                if os.name == "nt":
                    for link, target in ((direct, home), (parent_alias, home.parent)):
                        result = subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if result.returncode:
                            self.fail("unable to create Windows junction for resolved-view root test")
                        aliases.append(link)
                else:
                    os.symlink(home, direct, target_is_directory=True)
                    os.symlink(home.parent, parent_alias, target_is_directory=True)
                    aliases.extend((direct, parent_alias))
                for supplied in (direct, parent_alias / home.name):
                    actions = (
                        lambda supplied=supplied: registry.validate_installed_snapshot(
                            home=supplied, resolved_view=view
                        ),
                        lambda supplied=supplied: access_index.validate_installed_snapshot(
                            registry_snapshot, home=supplied, resolved_view=view
                        ),
                    )
                    for action in actions:
                        with self.subTest(supplied=supplied, action=action), self.assertRaises(
                            ig.ImmutableGenerationRefusal
                        ) as caught:
                            action()
                        self.assertEqual("control_footprint", caught.exception.code)
                        diagnostic = str(caught.exception)
                        for private in (sentinel, str(sentinel_path), str(home), str(supplied)):
                            self.assertNotIn(private, diagnostic)
            finally:
                for alias in reversed(aliases):
                    if os.path.lexists(alias):
                        if os.name == "nt":
                            os.rmdir(alias)
                        else:
                            alias.unlink()

        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            home_one, view_one = build_immutable_home(Path(first))
            home_two, _ = build_immutable_home(Path(second))
            registry_snapshot = registry.validate_installed_snapshot(
                home=home_one, resolved_view=view_one
            )
            for action in (
                lambda: registry.validate_installed_snapshot(home=home_two, resolved_view=view_one),
                lambda: access_index.validate_installed_snapshot(
                    registry_snapshot, home=home_two, resolved_view=view_one
                ),
            ):
                with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
                    action()
                self.assertEqual("control_footprint", caught.exception.code)
                diagnostic = str(caught.exception)
                self.assertNotIn(str(home_one), diagnostic)
                self.assertNotIn(str(home_two), diagnostic)

    def test_symlink_and_ancestor_substitution_refuse(self):
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            member = view.registry_root / "mirrors" / "registry" / "resources.json"
            target = view.registry_root / "registry" / "resources.json"
            member.unlink()
            try:
                os.symlink(target, member)
            except OSError:
                # Windows may deny symbolic-link creation without Developer
                # Mode. The junction case below still exercises a real reparse
                # point and ancestor substitution on that platform.
                member.write_bytes(target.read_bytes())
            else:
                self.refusal("member_identity", lambda: ig.resolve_generation_view(home))
        with tempfile.TemporaryDirectory() as temp:
            home, view = build_immutable_home(Path(temp))
            directory = view.registry_root / "mirrors" / "registry"
            saved = Path(temp) / "saved-registry"
            directory.rename(saved)
            if os.name == "nt":
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(directory), str(saved)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode:
                    self.fail("unable to create Windows junction for reparse-point test")
            else:
                os.symlink(saved, directory, target_is_directory=True)
            self.refusal("member_identity", lambda: ig.resolve_generation_view(home))

    def test_same_view_mismatch_refuses(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            home_one, _ = build_immutable_home(Path(first))
            home_two, _ = build_immutable_home(Path(second))
            registry_snapshot = registry.validate_installed_snapshot(home=home_one)
            with self.assertRaises(access_index.AccessIndexError):
                access_index.validate_installed_snapshot(registry_snapshot, home=home_two)

    def transition_evidence(self, rule):
        return {
            "source": rule.source,
            "guard": dict(ig._guard_requirements(rule)),
            "observation": {"kind": rule.observation},
        }

    def transition_rule(self, source, event):
        rules = [rule for rule in ig.TRANSITION_RULES if rule.source == source and rule.event == event]
        self.assertEqual(1, len(rules))
        return rules[0]

    def run_transition_sequence(self, steps):
        state = steps[0][0]
        for source, event, target in steps:
            self.assertEqual(state, source)
            rule = self.transition_rule(source, event)
            state = ig.transition(source, event, target, evidence=self.transition_evidence(rule))
        return state

    def test_transition_requires_explicit_guard_and_observation(self):
        rule = self.transition_rule("legacy_active", "begin_first_migration_with_absent_footprint")
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target))
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target, evidence=True))
        missing_guard = self.transition_evidence(rule)
        missing_guard["guard"] = {}
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target, evidence=missing_guard))
        boolean_guard = self.transition_evidence(rule)
        boolean_guard["guard"] = {rule.guard: True}
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target, evidence=boolean_guard))
        wrong_observation = self.transition_evidence(rule)
        wrong_observation["observation"] = {"kind": "wrong"}
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target, evidence=wrong_observation))
        unknown = self.transition_evidence(rule)
        unknown["unknown"] = "value"
        self.refusal("hard_refusal", lambda: ig.transition(rule.source, rule.event, rule.target, evidence=unknown))

    def test_transition_evidence_comparison_is_recursive_and_type_sensitive(self):
        rule = self.transition_rule("reviewed_recovery", "select_retained_pointer")
        for invalid in (True, False, "1", 1.0, None, [], {}, object()):
            with self.subTest(invalid=type(invalid).__name__):
                evidence = self.transition_evidence(rule)
                evidence["guard"]["retained_valid_pointer_count"] = invalid
                self.refusal(
                    "hard_refusal",
                    lambda evidence=evidence: ig.transition(
                        rule.source, rule.event, rule.target, evidence=evidence
                    ),
                )

        valid = self.transition_evidence(rule)
        valid["guard"]["retained_valid_pointer_count"] = 1
        self.assertEqual(
            rule.target,
            ig.transition(rule.source, rule.event, rule.target, evidence=valid),
        )

        expected = {"outer": {"count": 2}, "items": [3]}
        self.assertFalse(ig._type_sensitive_json_equal({"outer": {"count": True}, "items": [3]}, expected))
        self.assertFalse(ig._type_sensitive_json_equal({"outer": {"count": 2}, "items": [True]}, expected))

        class NonJsonMapping(dict):
            pass

        self.refusal(
            "hard_refusal",
            lambda: ig.transition(
                rule.source,
                rule.event,
                rule.target,
                evidence=NonJsonMapping(self.transition_evidence(rule)),
            ),
        )

    def test_complete_transition_sequences(self):
        first = list(zip(ig._FIRST, ig._FIRST_EVENTS, ig._FIRST[1:]))
        later = list(zip(ig._LATER, ig._LATER_EVENTS, ig._LATER[1:]))
        rollback = list(zip(ig._ROLLBACK, ig._ROLLBACK_EVENTS, ig._ROLLBACK[1:]))
        reviewed = [
            ("hard_refusal", "operator_requests_review", "reviewed_recovery"),
            ("reviewed_recovery", "select_retained_pointer", "immutable_generation_active"),
        ]
        reusable = [("reusable_generation", "resume_missing_schema", "schema_temp")]
        reusable.extend(list(zip(ig._FIRST[1:], ig._FIRST_EVENTS[1:], ig._FIRST[2:])))
        staging = [
            ("schema_temp", "abandon_unpublished_staging", "staging_cleanup"),
            ("staging_cleanup", "cleanup_complete", "reusable_generation"),
            ("reusable_generation", "resume_missing_schema", "schema_temp"),
        ]
        sequences = {
            "first": (first, "immutable_generation_active"),
            "later": (later, "immutable_generation_active"),
            "rollback": (rollback, "immutable_generation_active"),
            "reviewed_recovery": (reviewed, "immutable_generation_active"),
            "reusable_generation": (reusable, "immutable_generation_active"),
            "staging_cleanup": (staging, "schema_temp"),
        }
        for name, (steps, expected) in sequences.items():
            with self.subTest(sequence=name):
                self.assertEqual(expected, self.run_transition_sequence(steps))
                source, event, target = steps[0]
                rule = self.transition_rule(source, event)
                self.refusal("hard_refusal", lambda source=source, event=event, target=target: ig.transition(source, event, target))
                wrong = self.transition_evidence(rule)
                wrong["observation"] = {"kind": "nonmatching"}
                self.refusal("hard_refusal", lambda source=source, event=event, target=target, wrong=wrong: ig.transition(source, event, target, evidence=wrong))

    def test_executable_transition_rules_include_cleanup_and_recovery(self):
        self.assertTrue(ig.TRANSITION_RULES)
        for rule in ig.TRANSITION_RULES:
            self.assertTrue(all((rule.source, rule.event, rule.guard, rule.observation, rule.target, rule.refusal_code)))
            self.assertEqual(rule.target, ig.transition(rule.source, rule.event, rule.target, evidence=self.transition_evidence(rule)))
            wrong = self.transition_evidence(rule)
            wrong["guard"] = {}
            self.refusal("hard_refusal", lambda rule=rule, wrong=wrong: ig.transition(rule.source, rule.event, rule.target, evidence=wrong))
        self.assertTrue(any(rule.target == "staging_cleanup" for rule in ig.TRANSITION_RULES))
        self.assertTrue(any(rule.source == "hard_refusal" and rule.target == "reviewed_recovery" for rule in ig.TRANSITION_RULES))
        self.refusal("hard_refusal", lambda: ig.transition("legacy_active", "publish_marker", "marker_published", evidence={}))

    def test_legacy_behavior_when_control_footprint_absent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "continuity"
            source = root / "registry.json"
            schema = root / "schema.json"
            source.write_text(json.dumps(_registry_payload()), encoding="utf-8")
            schema.write_text(json.dumps(RESOURCE_SCHEMA), encoding="utf-8")
            registry.install(source=source, schema_source=schema, expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(), home=home)
            view = ig.resolve_generation_view(home)
            self.assertEqual(("legacy_fixed", home, home, None), (view.layout, view.registry_root, view.access_root, view.generation_id))
            self.assertEqual("resource:one", registry.resolve("resource:one", home=home)["id"])


if __name__ == "__main__":
    unittest.main()

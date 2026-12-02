from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import unittest

from daemon_vessel import access_index, h3, immutable_generation as ig, registry


FIXTURES = pathlib.Path(__file__).with_name("fixtures")
PAIR_FIXTURES = FIXTURES / "registry-index-pairs"
REGISTRY_SCHEMA = (FIXTURES / "resource-registry.schema.json").read_bytes()
INDEX_SCHEMA = (FIXTURES / "access-index.schema.json").read_bytes()
EXPECTED = {
    "legacy-registry.json": "c70a6d50cc22583a533afade37d64dee961bc545134343753454eaf56a3b3f74",
    "legacy-index.json": "6ea0213d61ac494a6ffc19d261782552ccfa8eea518f9fccfbeea9cb4d52f92c",
    "candidate-registry.json": "bf3893a2c510f8dae73cd538949329e252ee03dfa3ff749296bf7982c30d1430",
    "candidate-index.json": "dbc1249553c07935c51560057b42b211474c0ea7625ee2c4ddfa0bcfbee1887d",
}


def fixture_bytes(name: str) -> bytes:
    raw = (PAIR_FIXTURES / name).read_bytes()
    if name.startswith("candidate-"):
        raw = raw.rstrip(b"\n")
    if hashlib.sha256(raw).hexdigest() != EXPECTED[name]:
        raise AssertionError(f"fixture identity mismatch: {name}")
    return raw


def registry_snapshot(kind: str) -> registry.ValidatedSnapshot:
    return registry.validate_snapshot(fixture_bytes(f"{kind}-registry.json"), REGISTRY_SCHEMA)


def index_bytes(kind: str) -> bytes:
    return fixture_bytes(f"{kind}-index.json")


def write_pair(home: pathlib.Path, registry_raw: bytes, index_raw: bytes) -> None:
    registry_sha = hashlib.sha256(registry_raw).hexdigest()
    index_sha = hashlib.sha256(index_raw).hexdigest()
    registry_schema_sha = hashlib.sha256(REGISTRY_SCHEMA).hexdigest()
    index_schema_sha = hashlib.sha256(INDEX_SCHEMA).hexdigest()
    registry_receipt = json.dumps({
        "schema_id": json.loads(REGISTRY_SCHEMA)["$id"],
        "registry_sha256": registry_sha,
        "schema_sha256": registry_schema_sha,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    index_receipt = json.dumps({
        "schema_id": json.loads(INDEX_SCHEMA)["$id"],
        "index_sha256": index_sha,
        "schema_sha256": index_schema_sha,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    files = {
        "contracts/resource-registry.schema.json": REGISTRY_SCHEMA,
        "contracts/access-index.schema.json": INDEX_SCHEMA,
        "registry/resources.json": registry_raw,
        "registry/resources.sha256": f"{registry_sha}\n".encode("ascii"),
        "registry/install-receipt.json": registry_receipt,
        "index/access-index.json": index_raw,
        "index/access-index.sha256": f"{index_sha}\n".encode("ascii"),
        "index/install-receipt.json": index_receipt,
        "index/install-receipt.sha256": f"{hashlib.sha256(index_receipt).hexdigest()}\n".encode("ascii"),
    }
    for relative, raw in files.items():
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def request_bytes() -> bytes:
    value = {
        "schema": "gltch.context-request/0.1.0",
        "request_id": "request:pair-binding",
        "created_at": "2026-11-30T00:00:00Z",
        "task": "pair binding refusal",
        "intent": "current",
        "surface_id": "surface:test",
        "room_id": "room:test",
        "namespaces": ["self"],
        "allowed_privacy": ["public"],
        "seed_ids": ["mount-manifest"],
        "budgets": {"max_hops": 4, "max_resources": 12, "max_chars": 1000, "max_tokens": 0},
        "mutation_authorized": False,
    }
    return h3._canonical(value)


class RegistryIndexBindingTests(unittest.TestCase):
    def assert_private_refusal(self, callback) -> None:
        with self.assertRaises((access_index.AccessIndexError, h3.H3Error)) as caught:
            callback()
        diagnostic = str(caught.exception)
        self.assertNotIn("PRIVATE-SENTINEL", diagnostic)
        self.assertNotIn("registry-index-pairs", diagnostic)
        self.assertNotIn(str(PAIR_FIXTURES), diagnostic)

    def test_exact_legacy_and_candidate_pairs_validate(self) -> None:
        for kind in ("legacy", "candidate"):
            with self.subTest(kind=kind):
                registry_value = registry_snapshot(kind)
                validated = access_index.validate_snapshot(
                    index_bytes(kind), INDEX_SCHEMA, registry_value,
                )
                self.assertEqual(EXPECTED[f"{kind}-index.json"], validated.sha256)

    def test_mismatched_exact_pairs_and_forged_snapshot_refuse(self) -> None:
        cases = (
            ("candidate", "legacy"),
            ("legacy", "candidate"),
        )
        for index_kind, registry_kind in cases:
            with self.subTest(index=index_kind, registry=registry_kind):
                self.assert_private_refusal(lambda: access_index.validate_snapshot(
                    index_bytes(index_kind), INDEX_SCHEMA, registry_snapshot(registry_kind),
                ))
        legacy = registry_snapshot("legacy")
        forged = registry.ValidatedSnapshot(
            legacy.raw, legacy.schema_raw, legacy.value,
            EXPECTED["candidate-registry.json"], legacy.schema_sha256,
        )
        self.assert_private_refusal(lambda: access_index.validate_snapshot(
            index_bytes("candidate"), INDEX_SCHEMA, forged,
        ))

    def test_altered_registry_redigested_index_and_source_revision_grammar_refuse(self) -> None:
        candidate_registry = registry_snapshot("candidate")
        altered_value = json.loads(candidate_registry.raw)
        altered_value["generated_at"] = "2026-11-30T21:54:43Z"
        altered_raw = json.dumps(altered_value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        altered_registry = registry.validate_snapshot(altered_raw, REGISTRY_SCHEMA)
        self.assert_private_refusal(lambda: access_index.validate_snapshot(
            index_bytes("candidate"), INDEX_SCHEMA, altered_registry,
        ))

        original = json.loads(index_bytes("candidate"))
        invalid_revisions = (
            "registry-sha256:" + "0" * 64,
            "malformed",
            None,
            "registry-sha256:" + candidate_registry.sha256.upper(),
            "registry-sha256:" + candidate_registry.sha256[:-1],
            "registry-sha256:" + candidate_registry.sha256 + " ",
            "registry-sha256:" + candidate_registry.sha256 + "00",
            "registry-sha256:" + candidate_registry.sha256 + ";registry-sha256:" + candidate_registry.sha256,
        )
        for revision in invalid_revisions:
            with self.subTest(revision=revision):
                changed = dict(original)
                if revision is None:
                    changed.pop("source_revision")
                else:
                    changed["source_revision"] = revision
                raw = json.dumps(changed, sort_keys=True, separators=(",", ":")).encode("utf-8")
                self.assert_private_refusal(lambda raw=raw: access_index.validate_snapshot(
                    raw, INDEX_SCHEMA, candidate_registry,
                    expected_sha256=hashlib.sha256(raw).hexdigest(),
                ))

    def test_installed_and_resolved_paths_refuse_mismatched_pair(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp) / "continuity"
            write_pair(home, fixture_bytes("legacy-registry.json"), index_bytes("candidate"))
            registry_value = registry.validate_installed_snapshot(home=home)
            self.assert_private_refusal(lambda: access_index.validate_installed_snapshot(
                registry_value, home=home,
            ))
            self.assert_private_refusal(lambda: access_index.validate(home=home))
            self.assert_private_refusal(lambda: access_index.resolve("mount-manifest", home=home))

    def test_h3_refuses_before_hydration_or_durable_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home = root / "continuity"
            write_pair(home, fixture_bytes("legacy-registry.json"), index_bytes("candidate"))
            request = root / "request.json"
            raw = request_bytes()
            request.write_bytes(raw)
            before = {path.relative_to(home).as_posix(): path.read_bytes() for path in home.rglob("*") if path.is_file()}
            self.assert_private_refusal(lambda: h3.build(
                request, hashlib.sha256(raw).hexdigest(), home,
            ))
            after = {path.relative_to(home).as_posix(): path.read_bytes() for path in home.rglob("*") if path.is_file()}
            self.assertEqual(before, after)
            self.assertFalse((home / "context").exists())

    def test_cached_immutable_view_cannot_attach_unrelated_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            candidate_registry = registry_snapshot("candidate")
            candidate_access = access_index.validate_snapshot(
                index_bytes("candidate"), INDEX_SCHEMA, candidate_registry,
            )
            view = ig.ResolvedView(
                "immutable", root, root, "0" * 64,
                registry_snapshot=candidate_registry,
                access_snapshot=candidate_access,
                continuity_root=root,
                continuity_identity=ig._continuity_root_identity(root),
            )
            legacy = registry_snapshot("legacy")
            unrelated = registry.ValidatedSnapshot(
                legacy.raw, legacy.schema_raw, legacy.value, legacy.sha256,
                legacy.schema_sha256, "0" * 64, root,
            )
            self.assert_private_refusal(lambda: access_index._validated_snapshot_from_view(
                unrelated, view,
            ))


if __name__ == "__main__":
    unittest.main()

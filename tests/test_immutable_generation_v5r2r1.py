from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import tempfile
import unittest

from daemon_vessel import h3, immutable_generation as ig, registry
from daemon_vessel import immutable_generation_mutation as mut
from tests.test_immutable_generation_phase_b import build_legacy_home, members_at


FIXTURES = pathlib.Path(__file__).with_name("fixtures") / "v5r2r1"
PAIR_FIXTURES = pathlib.Path(__file__).with_name("fixtures") / "registry-index-pairs"
CANDIDATE_ID = "6665175ba8c5da467bd1e17943658db8238d1243522498f2204e96182e15cbf2"
ZERO_MANIFEST_ID = "26581f218ad25602c9af3637b1afa2d61d9e1129d429759fb86a62a17aacb892"
ZERO_ATTESTATION_ID = "2ebbb2b5b6f18427f0d4ee6737297bf942d3ca2c5e400de416a76dd4bd135d2c"
SOURCE_PATH = "sources/h3/mount-manifest/a5d704be52c853432578053419318d56bce16242/mount-manifest.md"


def fixture_json(kind: str, name: str) -> dict:
    return json.loads((FIXTURES / kind / name).read_bytes())


def fixture_members(kind: str) -> dict[str, bytes]:
    root = FIXTURES / kind / "members"
    return {path: (root / path).read_bytes() for path in ig.fixed_member_paths()}


def _pair_fixture(name: str) -> bytes:
    raw = (PAIR_FIXTURES / name).read_bytes()
    return raw.rstrip(b"\n") if name.startswith("candidate-") else raw


def rebind_fixed_pair(
    fixed: dict[str, bytes], registry_raw: bytes, index_raw: bytes,
) -> dict[str, bytes]:
    """Return fixed members with all Registry/Index evidence rebound."""

    rebound = dict(fixed)
    registry_sha = ig.sha256_bytes(registry_raw)
    index_sha = ig.sha256_bytes(index_raw)
    rebound["registry/resources.json"] = registry_raw
    rebound["mirrors/registry/resources.json"] = registry_raw
    rebound["registry/resources.sha256"] = f"{registry_sha}\n".encode("ascii")
    registry_receipt = json.loads(rebound["registry/install-receipt.json"])
    registry_receipt["registry_sha256"] = registry_sha
    registry_receipt["schema_sha256"] = ig.sha256_bytes(rebound["contracts/resource-registry.schema.json"])
    registry_receipt["schema_id"] = json.loads(rebound["contracts/resource-registry.schema.json"])["$id"]
    rebound["registry/install-receipt.json"] = ig.jcs(registry_receipt)
    rebound["index/access-index.json"] = index_raw
    rebound["mirrors/access-index/access-index.json"] = index_raw
    rebound["index/access-index.sha256"] = f"{index_sha}\n".encode("ascii")
    index_receipt = json.loads(rebound["index/install-receipt.json"])
    index_receipt["index_sha256"] = index_sha
    index_receipt["schema_sha256"] = ig.sha256_bytes(rebound["contracts/access-index.schema.json"])
    index_receipt["schema_id"] = json.loads(rebound["contracts/access-index.schema.json"])["$id"]
    receipt_raw = ig.jcs(index_receipt)
    rebound["index/install-receipt.json"] = receipt_raw
    rebound["index/install-receipt.sha256"] = f"{ig.sha256_bytes(receipt_raw)}\n".encode("ascii")
    return rebound


def rebind_home_index(home: pathlib.Path, registry_sha: str) -> None:
    layout = ig.GenerationLayout(home)
    index_path = home / layout.access_index["index"]
    value = json.loads(index_path.read_bytes())
    value["source_revision"] = f"registry-sha256:{registry_sha}"
    index_raw = json.dumps(value).encode("utf-8")
    index_path.write_bytes(index_raw)
    (home / layout.mirrors["access_index"]).write_bytes(index_raw)
    (home / layout.access_index["digest"]).write_bytes(
        f"{ig.sha256_bytes(index_raw)}\n".encode("ascii")
    )
    receipt_path = home / layout.access_index["receipt"]
    receipt = json.loads(receipt_path.read_bytes())
    receipt["index_sha256"] = ig.sha256_bytes(index_raw)
    receipt_raw = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("utf-8")
    receipt_path.write_bytes(receipt_raw)
    (home / layout.access_index["receipt_digest"]).write_bytes(
        f"{ig.sha256_bytes(receipt_raw)}\n".encode("ascii")
    )


def candidate_objects():
    root = FIXTURES / "candidate" / "members"
    historical = fixture_members("candidate")
    historical["contracts/resource-registry.schema.json"] = (PAIR_FIXTURES.parent / "resource-registry.schema.json").read_bytes()
    historical["contracts/access-index.schema.json"] = (PAIR_FIXTURES.parent / "access-index.schema.json").read_bytes()
    fixed = rebind_fixed_pair(
        historical,
        _pair_fixture("candidate-registry.json"),
        _pair_fixture("candidate-index.json"),
    )
    snapshot = registry.validate_snapshot(
        fixed["registry/resources.json"],
        fixed["contracts/resource-registry.schema.json"],
    )
    prepared = ig.prepare_source_members(snapshot, {SOURCE_PATH: (root / SOURCE_PATH).read_bytes()})
    manifest = mut.construct_manifest_from_validated_snapshots(
        fixed,
        snapshot,
        prepared_sources=prepared,
    )
    predecessor = fixture_json("candidate", "fixture-index.json")["previous_pointer_sha256"]
    identities = mut.construct_generation_identity_objects(manifest, predecessor)
    return fixed, snapshot, prepared, manifest, identities


def locator(path: str, raw: bytes, **updates: object) -> dict:
    value = {
        "surface": "continuity_home",
        "uri": path,
        "authority": "authoritative_mirror",
        "access_mode": "local",
        "status": "active",
        "version_ref": "synthetic:v1",
        "content_hash": hashlib.sha256(raw).hexdigest(),
    }
    value.update(updates)
    return value


def resource(identity: str, locators: list[dict]) -> dict:
    return {
        "id": identity,
        "kind": "document",
        "title": identity,
        "privacy": "public",
        "continuity_role": "operational",
        "locator_state": "resolved",
        "locators": locators,
    }


def snapshot_for(resources: list[dict]) -> registry.ValidatedSnapshot:
    schema = (FIXTURES / "candidate" / "members" / "contracts" / "resource-registry.schema.json").read_bytes()
    value = {
        "schema": "gltch.resource-registry/0.2.0",
        "generated_at": "2026-11-29T00:00:00Z",
        "resources": resources,
    }
    return registry.validate_snapshot(ig.jcs(value), schema)


class ImmutableGenerationV5R2R1Tests(unittest.TestCase):
    def refusal(self, code: str, callback):
        with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
            callback()
        self.assertEqual(code, caught.exception.code)
        self.assertLessEqual(
            set(caught.exception.diagnostic),
            {"code", "resource_id", "locator_ordinal", "generation_prefix"},
        )
        self.assertNotIn("sources/h3/", json.dumps(caught.exception.diagnostic, sort_keys=True))
        return caught.exception

    def test_packaged_contracts_are_exact_and_v5r1_files_remain_present(self):
        schemas = pathlib.Path(ig.SCHEMA_DIR)
        expected = {
            "immutable-generation-content-manifest-v5r2.schema.json": "6c4d8a28e2144e4098f318c03a27a35f7f8ec6b414d004528112c69eddd3925d",
            "generation-zero-attestation-v5r2.schema.json": "22919bac3c51bffd591d95384376f213da4170987b4c449828b065c985c42c3d",
            "immutable-generation-schema-catalog-v5r2.json": "48d8ce7b42b50603ebf535c2a9232a82805386f48259412311be0fa5cd4aff11",
        }
        for name, digest in expected.items():
            with self.subTest(name=name):
                self.assertEqual(digest, hashlib.sha256((schemas / name).read_bytes()).hexdigest())
        for name in (
            "immutable-generation-content-manifest-v5.schema.json",
            "generation-zero-attestation-v5.schema.json",
            "immutable-generation-schema-catalog-v5.json",
        ):
            self.assertTrue((schemas / name).is_file())
        self.assertEqual(6, len(ig.verified_offline_catalog()))

    def test_exact_generic_candidate_construction(self):
        fixed, snapshot, prepared, manifest, identities = candidate_objects()
        historical_manifest = (FIXTURES / "candidate" / "manifest.json").read_bytes()
        historical_receipt = (FIXTURES / "candidate" / "generation-receipt.json").read_bytes()
        historical_envelope = (FIXTURES / "candidate" / "generation-envelope.json").read_bytes()
        self.assertEqual("a40eeb850e55cc0ac0c1b7250f68cb7dbea18d3c7726f06abddfc114c420e284", ig.sha256_bytes(historical_manifest))
        self.assertEqual("2f45bd9736f4dd5ca92dac348e8fa1122de6b91d03c6a558c2a9718e7df37dd4", ig.sha256_bytes(historical_receipt))
        self.assertEqual(CANDIDATE_ID, ig.sha256_bytes(historical_envelope))
        self.assertEqual(
            "fe92bf1e842fe2a8b5053b8f09f517ce435b64c7eb1c987a62234016fc0e6e01",
            prepared.descriptors[0]["locator_identity"],
        )
        frozen_root = FIXTURES / "rebound-exact"
        frozen = {
            "manifest": {
                "filename": "manifest.json",
                "bytes": 4328,
                "sha256": "301f594002be0a857a910a58ff88ea393e049b3ddcc6e59cc0f273a92c2b46fc",
            },
            "receipt": {
                "filename": "generation-receipt.json",
                "bytes": 309,
                "sha256": "330115e28c9ed8a1699fa8736ee04bf84a94d300b7af96ee2189baa9d20553ed",
            },
            "envelope": {
                "filename": "generation-envelope.json",
                "bytes": 242,
                "sha256": "8d6fc2dafdb241d08d1dfb3856811f1b165545cc1b4344f9b931573e5af66f16",
            },
        }
        expected_generation_id = "8d6fc2dafdb241d08d1dfb3856811f1b165545cc1b4344f9b931573e5af66f16"
        derivation = json.loads((frozen_root / "derivation-receipt.json").read_bytes())
        expected_raw = {}
        for name, expectation in frozen.items():
            fixture_raw = (frozen_root / expectation["filename"]).read_bytes()
            transport = derivation["fixture_transport"]["files"][expectation["filename"]]
            self.assertEqual(transport["bytes"], len(fixture_raw))
            self.assertEqual(transport["sha256"], ig.sha256_bytes(fixture_raw))
            self.assertTrue(fixture_raw.endswith(b"\n"))
            canonical_raw = fixture_raw[:-1]
            self.assertEqual(expectation["bytes"], len(canonical_raw))
            self.assertEqual(expectation["sha256"], ig.sha256_bytes(canonical_raw))
            self.assertEqual(expectation["bytes"], derivation["outputs"][name]["bytes"])
            self.assertEqual(expectation["sha256"], derivation["outputs"][name]["sha256"])
            expected_raw[name] = canonical_raw
        self.assertEqual(expected_generation_id, derivation["generation_id"])
        self.assertEqual(expected_raw["manifest"], identities.manifest_raw)
        self.assertEqual(expected_raw["manifest"], ig.jcs(manifest))
        self.assertEqual(expected_raw["receipt"], identities.receipt_raw)
        self.assertEqual(expected_raw["envelope"], identities.envelope_raw)
        self.assertEqual(expected_generation_id, identities.generation_id)
        repeated = mut.construct_generation_identity_objects(
            manifest, fixture_json("candidate", "fixture-index.json")["previous_pointer_sha256"]
        )
        self.assertEqual(expected_raw["manifest"], repeated.manifest_raw)
        self.assertEqual(expected_raw["receipt"], repeated.receipt_raw)
        self.assertEqual(expected_raw["envelope"], repeated.envelope_raw)
        self.assertEqual(expected_generation_id, repeated.generation_id)
        self.assertEqual(identities, repeated)
        self.assertEqual(set(ig.fixed_member_paths()) | {SOURCE_PATH}, set(fixed) | set(prepared.members))
        self.assertEqual(snapshot.sha256, prepared.registry_sha256)

    def test_exact_generation_zero_and_all_disagreement_classes(self):
        members = fixture_members("zero")
        manifest = fixture_json("zero", "manifest.json")
        attestation = fixture_json("zero", "attestation.json")
        snapshot = registry.validate_snapshot(
            members["registry/resources.json"],
            members["contracts/resource-registry.schema.json"],
        )
        identities = ig.verify_generation_zero(manifest, attestation, snapshot, members)
        self.assertEqual(ZERO_MANIFEST_ID, identities["zero_manifest_sha256"])
        self.assertEqual(ZERO_ATTESTATION_ID, identities["zero_attestation_sha256"])

        candidate_descriptor = copy.deepcopy(fixture_json("candidate", "manifest.json")["source_members"][0])
        cases = []
        nonzero_snapshot = snapshot_for([resource("resource:eligible", [locator("sources/eligible.md", b"eligible")])])
        cases.append((manifest, attestation, nonzero_snapshot, members))
        changed = copy.deepcopy(manifest); changed["source_members"] = [candidate_descriptor]
        cases.append((changed, attestation, snapshot, members))
        changed = copy.deepcopy(attestation); changed["source_members"] = [candidate_descriptor]
        cases.append((manifest, changed, snapshot, members))
        changed = copy.deepcopy(attestation); changed["mirrors"] = list(reversed(changed["mirrors"]))
        cases.append((manifest, changed, snapshot, members))
        changed_members = dict(members); changed_members[ig.fixed_member_paths()[0]] += b"x"
        cases.append((manifest, attestation, snapshot, changed_members))
        changed_members = dict(members); changed_members["extra.txt"] = b"extra"
        cases.append((manifest, attestation, snapshot, changed_members))
        changed_members = dict(members); changed_members.pop(ig.fixed_member_paths()[0])
        cases.append((manifest, attestation, snapshot, changed_members))
        self.assertEqual(7, len(cases))
        for number, args in enumerate(cases):
            with self.subTest(variant=number):
                self.refusal("zero_equality", lambda args=args: ig.verify_generation_zero(*args))

    def test_zero_one_many_exclusions_and_deterministic_ordering(self):
        self.assertEqual((), ig.prepare_source_members(snapshot_for([]), {}).descriptors)
        alpha, zeta = b"alpha", b"zeta"
        excluded = [
            locator("sources/inactive.md", b"inactive", status="stale"),
            locator("sources/remote.md", b"remote", surface="github"),
            locator("sources/direct.md", b"direct", access_mode="direct"),
            locator("sources/unhashed.md", b"unhashed", content_hash="git-blob:abc"),
        ]
        snapshot = snapshot_for([
            resource("resource:z", [*excluded, locator("sources/z.md", zeta)]),
            resource("resource:a", [locator("sources/a.md", alpha)]),
        ])
        prepared = ig.prepare_source_members(snapshot, {"sources/z.md": zeta, "sources/a.md": alpha})
        self.assertEqual(["resource:a", "resource:z"], [row["resource_id"] for row in prepared.descriptors])
        self.assertEqual(["sources/a.md", "sources/z.md"], list(prepared.members))
        reversed_prepared = ig.prepare_source_members(snapshot, {"sources/a.md": alpha, "sources/z.md": zeta})
        self.assertEqual(prepared.descriptors, reversed_prepared.descriptors)

    def test_missing_extra_duplicate_and_unsafe_sources_refuse(self):
        raw = b"one"
        one = snapshot_for([resource("resource:one", [locator("sources/one.md", raw)])])
        self.refusal("source_bijection", lambda: ig.prepare_source_members(one, {}))
        self.refusal("extra_member", lambda: ig.prepare_source_members(one, {"sources/one.md": raw, "extra.md": b"x"}))
        self.refusal("source_member", lambda: ig.prepare_source_members(one, {"sources/one.md": b"altered"}))

        duplicate_path = snapshot_for([
            resource("resource:a", [locator("sources/shared.md", raw)]),
            resource("resource:b", [locator("sources/shared.md", raw)]),
        ])
        self.refusal("source_bijection", lambda: ig.prepare_source_members(duplicate_path, {"sources/shared.md": raw}))
        duplicate_locator = snapshot_for([resource("resource:a", [locator("sources/a.md", raw), locator("sources/b.md", raw)])])
        self.refusal("source_bijection", lambda: ig.prepare_source_members(duplicate_locator, {"sources/a.md": raw, "sources/b.md": raw}))

        for path in ("../escape.md", "evidence/private.md", "manifest.json", "registry/resources.json", "sources//ambiguous.md"):
            with self.subTest(path=path):
                bad = snapshot_for([resource("resource:bad", [locator(path, raw)])])
                code = "source_path" if path not in {"../escape.md", "sources//ambiguous.md"} else "source_path"
                self.refusal(code, lambda bad=bad, path=path: ig.prepare_source_members(bad, {path: raw}))

    def test_descriptor_bijection_metadata_hash_length_and_registry_binding(self):
        fixed, snapshot, prepared, manifest, _ = candidate_objects()
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            for path in (*ig.fixed_member_paths(), SOURCE_PATH):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                raw = fixed[path] if path in fixed else prepared.members[path]
                target.write_bytes(raw)
            checked = ig.verify_source_bijection(manifest, snapshot, root, generation_id=CANDIDATE_ID)
            self.assertEqual(prepared.descriptors, checked.descriptors)
            for field, value, code in (
                ("member_path", "sources/moved.md", "source_bijection"),
                ("authority", "reviewed_copy", "source_bijection"),
                ("version_ref", "other", "source_bijection"),
                ("sha256", "0" * 64, "source_member"),
                ("bytes", 1, "source_member"),
            ):
                changed = copy.deepcopy(manifest)
                changed["source_members"][0][field] = value
                with self.subTest(field=field):
                    self.refusal(code, lambda changed=changed: ig.verify_source_bijection(changed, snapshot, root, generation_id=CANDIDATE_ID))

        registry_value = json.loads(snapshot.raw)
        registry_value["generated_at"] = "2026-11-30T00:00:00Z"
        altered_raw = ig.jcs(registry_value)
        altered_snapshot = registry.validate_snapshot(altered_raw, snapshot.schema_raw)
        altered_fixed = dict(fixed)
        altered_fixed["registry/resources.json"] = altered_raw
        altered_fixed["mirrors/registry/resources.json"] = altered_raw
        altered_fixed["registry/resources.sha256"] = (altered_snapshot.sha256 + "\n").encode("ascii")
        self.refusal(
            "member_identity",
            lambda: mut.construct_manifest_from_validated_snapshots(
                altered_fixed,
                altered_snapshot,
                prepared_sources=prepared,
            ),
        )

    def test_same_generation_h3_binding_and_no_cross_generation_fallback(self):
        _, snapshot, prepared, _, _ = candidate_objects()
        resource_value = next(
            resource for resource in snapshot.value["resources"]
            if resource["id"] == prepared.descriptors[0]["resource_id"]
        )
        descriptors = {prepared.descriptors[0]["resource_id"]: prepared.descriptors[0]}
        choices = h3._resource_locators(resource_value, descriptors)
        self.assertEqual(1, len(choices))
        source = prepared.members[SOURCE_PATH]
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            selected = pathlib.Path(first)
            target = selected / SOURCE_PATH
            target.parent.mkdir(parents=True)
            target.write_bytes(source)
            hydrated, unresolved, _, _ = h3._source_read(
                selected,
                resource_value,
                choices[0][0],
                choices[0][1],
                10000,
                None,
                prepared.descriptors[0],
            )
            self.assertIsNotNone(hydrated)
            self.assertEqual([], unresolved)
            external = pathlib.Path(second) / SOURCE_PATH
            external.parent.mkdir(parents=True)
            external.write_bytes(b"other-generation")
            with self.assertRaises(h3.H3Error) as caught:
                h3._source_read(
                    pathlib.Path(second),
                    resource_value,
                    choices[0][0],
                    choices[0][1],
                    10000,
                    None,
                    prepared.descriptors[0],
                )
            self.assertEqual("installed_input_invalid", caught.exception.code)

    def test_source_hash_changes_entire_acyclic_identity_chain(self):
        _, snapshot, prepared, manifest, identities = candidate_objects()
        registry_value = json.loads(snapshot.raw)
        changed_raw = b"changed source bytes"
        source_descriptor = prepared.descriptors[0]
        resource_value = next(
            resource for resource in registry_value["resources"]
            if resource["id"] == source_descriptor["resource_id"]
        )
        local = resource_value["locators"][source_descriptor["locator_ordinal"]]
        local["content_hash"] = hashlib.sha256(changed_raw).hexdigest()
        changed_snapshot = registry.validate_snapshot(ig.jcs(registry_value), snapshot.schema_raw)
        changed_prepared = ig.prepare_source_members(changed_snapshot, {SOURCE_PATH: changed_raw})
        self.assertNotEqual(prepared.descriptors, changed_prepared.descriptors)
        changed_manifest = copy.deepcopy(manifest)
        changed_manifest["source_members"] = [dict(changed_prepared.descriptors[0])]
        chain = mut.construct_generation_identity_objects(
            changed_manifest,
            fixture_json("candidate", "fixture-index.json")["previous_pointer_sha256"],
        )
        self.assertNotEqual(ig.sha256_bytes(identities.manifest_raw), ig.sha256_bytes(chain.manifest_raw))
        self.assertNotEqual(ig.sha256_bytes(identities.receipt_raw), ig.sha256_bytes(chain.receipt_raw))
        self.assertNotEqual(identities.generation_id, chain.generation_id)

    def test_explicit_prepared_sources_publish_and_reuse_byte_for_byte(self):
        source_raw = b"generation-contained source\n"
        source_path = "sources/example/source.md"
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_legacy_home(pathlib.Path(temp))
            layout = ig.GenerationLayout(home)
            registry_path = home / layout.registry["resources"]
            registry_value = json.loads(registry_path.read_bytes())
            registry_value["resources"][0]["locators"] = [locator(source_path, source_raw)]
            registry_raw = ig.jcs(registry_value)
            registry_hash = ig.sha256_bytes(registry_raw)
            registry_path.write_bytes(registry_raw)
            (home / layout.registry["digest"]).write_bytes((registry_hash + "\n").encode("ascii"))
            receipt_path = home / layout.registry["receipt"]
            receipt = json.loads(receipt_path.read_bytes())
            receipt["registry_sha256"] = registry_hash
            receipt_path.write_bytes(ig.jcs(receipt))
            (home / layout.mirrors["registry"]).write_bytes(registry_raw)
            rebind_home_index(home, registry_hash)

            fixed = members_at(home)
            snapshot = registry.validate_snapshot(
                fixed[layout.registry["resources"]],
                fixed[layout.registry["schema"]],
            )
            prepared = ig.prepare_source_members(snapshot, {source_path: source_raw})
            payload = {
                "schema": "gltch.active-generation/0.5.0",
                "layout": "legacy_fixed",
                "zero_manifest_path": "control/generation-zero-content-manifest.json",
                "zero_manifest_bytes": 1,
                "zero_manifest_sha256": "0" * 64,
                "zero_attestation_sha256": "1" * 64,
                "previous_pointer_sha256": None,
            }
            previous = {"payload": payload, "payload_sha256": ig.sha256_jcs(payload)}
            candidate = mut.construct_generation(fixed, previous, prepared_sources=prepared)
            first = mut.publish_generation(home, candidate)
            second = mut.publish_generation(home, candidate)
            self.assertEqual(first, second)
            self.assertEqual(source_raw, (first / source_path).read_bytes())
            self.assertEqual(
                set(mut.required_member_paths(prepared)) | {"manifest.json", "generation-receipt.json", "generation-envelope.json"},
                {path.relative_to(first).as_posix() for path in first.rglob("*") if path.is_file()},
            )


if __name__ == "__main__":
    unittest.main()

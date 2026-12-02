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
from tests.test_immutable_generation_v5r2r1 import locator, rebind_home_index, resource, snapshot_for


AUTHORITY_ENUM = (
    "original",
    "authoritative_mirror",
    "reviewed_copy",
    "derived",
    "pointer",
)
ELIGIBLE_AUTHORITIES = frozenset({"original", "authoritative_mirror"})
INELIGIBLE_AUTHORITIES = frozenset({"reviewed_copy", "derived", "pointer"})


class ImmutableGenerationV5R2R2Tests(unittest.TestCase):
    def refusal(self, code: str, callback):
        with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
            callback()
        self.assertEqual(code, caught.exception.code)
        self.assertLessEqual(
            set(caught.exception.diagnostic),
            {"code", "resource_id", "locator_ordinal", "generation_prefix"},
        )
        diagnostic = json.dumps(caught.exception.diagnostic, sort_keys=True)
        self.assertNotIn("sources/", diagnostic)
        self.assertLessEqual(len(diagnostic), 320)
        return caught.exception

    def test_complete_positive_authority_table_and_unknown_schema_refusal(self):
        self.assertEqual(ELIGIBLE_AUTHORITIES, ig.SOURCE_AUTHORITY_ALLOWLIST)
        raw = b"authority-bound source\n"
        path = "sources/authority/source.md"
        for authority in AUTHORITY_ENUM:
            with self.subTest(authority=authority):
                value = locator(path, raw, authority=authority)
                snapshot = snapshot_for([resource(f"resource:{authority}", [value])])
                if authority in ELIGIBLE_AUTHORITIES:
                    prepared = ig.prepare_source_members(snapshot, {path: raw})
                    self.assertEqual(1, len(prepared.descriptors))
                    self.assertEqual({path: raw}, dict(prepared.members))
                    self.assertEqual(authority, prepared.descriptors[0]["authority"])
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), prepared.descriptors[0]["sha256"])
                    choices = h3._resource_locators(snapshot.value["resources"][0], {f"resource:{authority}": prepared.descriptors[0]})
                    self.assertEqual(1, len(choices))
                else:
                    prepared = ig.prepare_source_members(snapshot, {})
                    self.assertEqual((), prepared.descriptors)
                    self.assertEqual({}, dict(prepared.members))
                    self.assertEqual(ig.fixed_member_paths(), mut.required_member_paths(prepared))
                    self.assertEqual([], h3._resource_locators(snapshot.value["resources"][0], {}))

        schema_raw = pathlib.Path(
            "tests/fixtures/v5r2r1/candidate/members/contracts/resource-registry.schema.json"
        ).read_bytes()
        unknown_value = {
            "schema": "gltch.resource-registry/0.2.0",
            "generated_at": "2026-11-30T00:00:00Z",
            "resources": [resource("resource:unknown", [locator(path, raw, authority="unknown_authority")])],
        }
        unknown_raw = ig.jcs(unknown_value)
        with self.assertRaises(registry.RegistrySchemaError):
            registry.validate_snapshot(unknown_raw, schema_raw)
        forged = registry.ValidatedSnapshot(
            unknown_raw,
            schema_raw,
            unknown_value,
            ig.sha256_bytes(unknown_raw),
            ig.sha256_bytes(schema_raw),
        )
        self.refusal("registry_schema", lambda: ig.prepare_source_members(forged, {}))

    def test_reviewed_copy_extra_coexistence_and_post_derivation_change(self):
        reviewed_raw = b"reviewed bytes\n"
        eligible_raw = b"eligible bytes\n"
        reviewed_path = "sources/authority/reviewed.md"
        eligible_path = "sources/authority/eligible.md"
        reviewed = snapshot_for([
            resource("resource:reviewed", [locator(reviewed_path, reviewed_raw, authority="reviewed_copy")]),
        ])
        self.refusal(
            "extra_member",
            lambda: ig.prepare_source_members(reviewed, {reviewed_path: reviewed_raw}),
        )

        combined = snapshot_for([
            resource(
                "resource:combined",
                [
                    locator(reviewed_path, reviewed_raw, authority="reviewed_copy"),
                    locator(eligible_path, eligible_raw, authority="authoritative_mirror"),
                ],
            ),
        ])
        prepared = ig.prepare_source_members(combined, {eligible_path: eligible_raw})
        self.assertEqual(1, len(prepared.descriptors))
        self.assertEqual(1, prepared.descriptors[0]["locator_ordinal"])
        self.assertEqual(eligible_path, prepared.descriptors[0]["member_path"])
        self.assertEqual("authoritative_mirror", prepared.descriptors[0]["authority"])

        registry_value = json.loads(combined.raw)
        registry_value["resources"][0]["locators"][1]["authority"] = "reviewed_copy"
        changed = registry.validate_snapshot(ig.jcs(registry_value), combined.schema_raw)
        fixed = {
            path: (pathlib.Path("tests/fixtures/v5r2r1/candidate/members") / path).read_bytes()
            for path in ig.fixed_member_paths()
        }
        changed_raw = changed.raw
        changed_hash = changed.sha256
        fixed["registry/resources.json"] = changed_raw
        fixed["mirrors/registry/resources.json"] = changed_raw
        fixed["registry/resources.sha256"] = (changed_hash + "\n").encode("ascii")
        receipt = json.loads(fixed["registry/install-receipt.json"])
        receipt["registry_sha256"] = changed_hash
        fixed["registry/install-receipt.json"] = ig.jcs(receipt)
        self.refusal(
            "member_identity",
            lambda: mut.construct_manifest_from_validated_snapshots(
                fixed,
                changed,
                prepared_sources=prepared,
            ),
        )

    def test_ineligible_authority_publishes_no_source_and_cannot_hydrate_h3(self):
        source_raw = b"reviewed-only source\n"
        source_path = "sources/authority/reviewed-only.md"
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_legacy_home(pathlib.Path(temp))
            layout = ig.GenerationLayout(home)
            registry_path = home / layout.registry["resources"]
            registry_value = json.loads(registry_path.read_bytes())
            registry_value["resources"][0]["locators"] = [
                locator(source_path, source_raw, authority="reviewed_copy")
            ]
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
            prepared = ig.prepare_source_members(snapshot, {})
            self.assertEqual((), prepared.descriptors)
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
            published = mut.publish_generation(home, candidate)
            self.assertFalse((published / source_path).exists())
            self.assertEqual([], h3._resource_locators(snapshot.value["resources"][0], {}))
            self.assertNotIn(source_path, {path.relative_to(published).as_posix() for path in published.rglob("*")})

    def test_original_and_authoritative_mirror_bind_distinct_identities(self):
        raw = b"same exact bytes\n"
        path = "sources/authority/same.md"
        descriptors = {}
        for authority in sorted(ELIGIBLE_AUTHORITIES):
            snapshot = snapshot_for([
                resource("resource:same", [locator(path, raw, authority=authority)]),
            ])
            prepared = ig.prepare_source_members(snapshot, {path: raw})
            descriptors[authority] = copy.deepcopy(dict(prepared.descriptors[0]))
        self.assertNotEqual(
            descriptors["original"]["locator_identity"],
            descriptors["authoritative_mirror"]["locator_identity"],
        )
        self.assertEqual("original", descriptors["original"]["authority"])
        self.assertEqual("authoritative_mirror", descriptors["authoritative_mirror"]["authority"])


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from daemon_vessel import access_index, crossing, h3, immutable_generation as ig, registry
from daemon_vessel import immutable_generation_mutation as mut
from tests.test_immutable_generation import INDEX_SCHEMA, RESOURCE_SCHEMA, _index_payload, _registry_payload


class InjectedInterruption(RuntimeError):
    pass


def _write(path: pathlib.Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def build_legacy_home(root: pathlib.Path) -> tuple[pathlib.Path, dict[str, pathlib.Path]]:
    home = root / "synthetic-continuity"
    sources = root / "synthetic-sources"
    sources.mkdir()
    paths = {
        "registry": sources / "resources.json",
        "registry_schema": sources / "resource-registry.schema.json",
        "index": sources / "access-index.json",
        "index_schema": sources / "access-index.schema.json",
    }
    paths["registry"].write_text(json.dumps(_registry_payload()), encoding="utf-8")
    paths["registry_schema"].write_text(json.dumps(RESOURCE_SCHEMA), encoding="utf-8")
    paths["index"].write_text(json.dumps(_index_payload()), encoding="utf-8")
    paths["index_schema"].write_text(json.dumps(INDEX_SCHEMA), encoding="utf-8")
    registry.install(
        source=paths["registry"], schema_source=paths["registry_schema"],
        expected_sha256=hashlib.sha256(paths["registry"].read_bytes()).hexdigest(), home=home,
    )
    access_index.install(
        source=paths["index"], schema_source=paths["index_schema"],
        expected_sha256=hashlib.sha256(paths["index"].read_bytes()).hexdigest(), home=home,
    )
    layout = ig.GenerationLayout(home)
    extras = {
        layout.mirrors["registry"]: (home / layout.registry["resources"]).read_bytes(),
        layout.mirrors["access_index"]: (home / layout.access_index["index"]).read_bytes(),
        layout.evidence["m2"]: b'{"evidence":"synthetic-m2"}',
        layout.evidence["m3"]: b'{"evidence":"synthetic-m3"}',
        "evidence/git-lineage.json": b'{"lineage":"synthetic-git"}',
        "evidence/materialization.json": b'{"lineage":"synthetic-materialization"}',
    }
    for relative, raw in extras.items():
        _write(home / relative, raw)
    return home, paths


def members_at(root: pathlib.Path) -> dict[str, bytes]:
    return {relative: (root / relative).read_bytes() for relative in mut.required_member_paths()}


def file_allowlist(root: pathlib.Path) -> tuple[str, ...]:
    return tuple(sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()))


def tree_snapshot(root: pathlib.Path) -> tuple[tuple[str, str, bytes | str | None], ...]:
    result: list[tuple[str, str, bytes | str | None]] = []
    for path in sorted(root.rglob("*"), key=lambda value: value.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result.append((relative, "symlink", os.readlink(path)))
        elif path.is_dir():
            result.append((relative, "directory", None))
        elif path.is_file():
            result.append((relative, "file", path.read_bytes()))
        else:
            result.append((relative, "other", None))
    return tuple(result)


def classify(home: pathlib.Path, previous: str | None, proposed: str | None) -> str:
    try:
        view = ig.resolve_generation_view(home)
    except ig.ImmutableGenerationRefusal:
        return "refusal"
    if view.generation_id == previous:
        return "previous"
    if view.generation_id == proposed:
        return "proposed"
    return "unexpected"


def recording_hook(events: list[str]):
    def record(boundary: str) -> None:
        events.append(boundary)
    return record


def interrupting_hook(target: str):
    def interrupt(boundary: str) -> None:
        if boundary == target:
            raise InjectedInterruption(boundary)
    return interrupt


class ImmutableGenerationPhaseBTests(unittest.TestCase):
    maxDiff = None

    def refusal(self, action, code: str | None = None) -> None:
        with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
            action()
        if code is not None:
            self.assertEqual(code, caught.exception.code)

    def migrated(self, root: pathlib.Path):
        home, sources = build_legacy_home(root)
        result = mut.migrate_legacy(home)
        return home, sources, result

    def later_candidate(self, home: pathlib.Path) -> mut.GenerationCandidate:
        view = ig.resolve_generation_view(home)
        generation = ig.GenerationLayout(home).generation(view.generation_id)
        return mut.prepare_later_generation(home, members_at(generation))

    def retained(self, home: pathlib.Path, layout_name: str) -> tuple[str, bytes]:
        layout = ig.GenerationLayout(home)
        for path in layout.pointer_history.iterdir():
            raw = path.read_bytes()
            if ig.parse_canonical_json(raw)["payload"]["layout"] == layout_name:
                return hashlib.sha256(raw).hexdigest(), raw
        raise AssertionError(f"missing {layout_name} retained pointer")

    def test_construction_determinism_allowlists_and_all_member_mutations(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_legacy_home(pathlib.Path(temp))
            plan = mut.prepare_generation_zero(home)
            members = members_at(home)
            first = mut.construct_generation(members, plan.legacy_pointer)
            second = mut.construct_generation(dict(reversed(list(members.items()))), plan.legacy_pointer)
            self.assertEqual(first, second)
            self.assertEqual(18, len(mut._candidate_files(first)))
            self.assertEqual(set(mut.required_member_paths()), set(first.members))
            for relative in mut.required_member_paths():
                for mutation in ("missing", "altered", "moved", "duplicated"):
                    with self.subTest(relative=relative, mutation=mutation):
                        changed = dict(members)
                        if mutation == "missing":
                            del changed[relative]
                        elif mutation == "altered":
                            changed[relative] += b"altered"
                        elif mutation == "moved":
                            changed[relative + ".moved"] = changed.pop(relative)
                        else:
                            changed[relative + ".duplicate"] = changed[relative]
                        if mutation == "altered":
                            try:
                                changed_candidate = mut.construct_generation(changed, plan.legacy_pointer)
                            except ig.ImmutableGenerationRefusal:
                                pass
                            else:
                                self.assertNotEqual(first.pointer_raw, changed_candidate.pointer_raw)
                        else:
                            self.refusal(lambda changed=changed: mut.construct_generation(changed, plan.legacy_pointer))
            extra = dict(members)
            extra["unexpected.bin"] = b"extra"
            self.refusal(lambda: mut.construct_generation(extra, plan.legacy_pointer), "member_identity")

    def test_every_candidate_file_missing_altered_duplicated_moved_or_extra_refuses(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            published = mut.publish_generation(home, candidate)
            for relative in mut._candidate_files(candidate):
                for mutation in ("missing", "altered", "duplicated", "moved"):
                    with self.subTest(relative=relative, mutation=mutation):
                        probe = root / "probe"
                        if probe.exists():
                            shutil.rmtree(probe)
                        shutil.copytree(published, probe)
                        path = probe / relative
                        if mutation == "missing":
                            path.unlink()
                        elif mutation == "altered":
                            path.write_bytes(path.read_bytes() + b"altered")
                        elif mutation == "duplicated":
                            duplicate = probe / (relative + ".duplicate")
                            duplicate.parent.mkdir(parents=True, exist_ok=True)
                            duplicate.write_bytes(path.read_bytes())
                        else:
                            moved = probe / (relative + ".moved")
                            moved.parent.mkdir(parents=True, exist_ok=True)
                            path.rename(moved)
                        self.refusal(lambda probe=probe: mut._validate_generation_directory(candidate, probe))
            probe = root / "probe-extra"
            shutil.copytree(published, probe)
            (probe / "extra.bin").write_bytes(b"extra")
            self.refusal(lambda: mut._validate_generation_directory(candidate, probe))

    def test_generation_zero_equivalence_and_legacy_bytes_never_rewritten(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_legacy_home(pathlib.Path(temp))
            before = {relative: (home / relative).read_bytes() for relative in mut.required_member_paths()}
            plan = mut.prepare_generation_zero(home)
            result = mut.migrate_legacy(home)
            after = {relative: (home / relative).read_bytes() for relative in mut.required_member_paths()}
            self.assertEqual(before, after)
            self.assertEqual(plan.manifest_raw, ig.GenerationLayout(home).zero_manifest.read_bytes())
            for descriptor in ig._manifest_descriptors(plan.manifest):
                self.assertEqual(before[descriptor["path"]], home.joinpath(descriptor["path"]).read_bytes())
            self.assertEqual("immutable", result.view.layout)

    def test_exact_collision_reuse_and_divergent_collision_refusal(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _ = build_legacy_home(pathlib.Path(temp))
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            first = mut.publish_generation(home, candidate)
            self.assertEqual(first, mut.publish_generation(home, candidate))
            member = first / mut.required_member_paths()[0]
            member.write_bytes(member.read_bytes() + b"divergent")
            self.refusal(lambda: mut.publish_generation(home, candidate))

    def test_first_migration_every_before_after_boundary_recovers(self):
        with tempfile.TemporaryDirectory() as discovery:
            home, _ = build_legacy_home(pathlib.Path(discovery))
            events: list[str] = []
            proposed = mut.migrate_legacy(home, fault=recording_hook(events)).generation_id
            self.assertEqual(len(events), len(set(events)))
            self.assertTrue(any(event.endswith(".before") for event in events))
            self.assertTrue(any(event.endswith(".after") for event in events))
            self.assertTrue(any(event.startswith("schema.") for event in events))
            self.assertTrue(any(event.startswith("generation.member.") for event in events))
        observed: set[str] = set()
        for boundary in events:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home, _ = build_legacy_home(pathlib.Path(temp))
                zero = mut.prepare_generation_zero(home)
                expected = mut.construct_generation(members_at(home), zero.legacy_pointer).generation_id
                with self.assertRaises(InjectedInterruption):
                    mut.migrate_legacy(home, fault=interrupting_hook(boundary))
                outcome = classify(home, None, expected)
                self.assertIn(outcome, {"previous", "refusal", "proposed"})
                observed.add(outcome)
                final = mut.migrate_legacy(home)
                self.assertEqual("proposed", classify(home, None, final.generation_id))
        self.assertIn("previous", observed)
        self.assertIn("refusal", observed)

    def test_later_activation_every_before_after_boundary(self):
        with tempfile.TemporaryDirectory() as discovery:
            home, _, first = self.migrated(pathlib.Path(discovery))
            candidate = self.later_candidate(home)
            events: list[str] = []
            second = mut.activate_generation(home, candidate, fault=recording_hook(events))
            self.assertNotEqual(first.generation_id, second.generation_id)
        outcomes: set[str] = set()
        for boundary in events:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home, _, first = self.migrated(pathlib.Path(temp))
                candidate = self.later_candidate(home)
                with self.assertRaises(InjectedInterruption):
                    mut.activate_generation(home, candidate, fault=interrupting_hook(boundary))
                outcome = classify(home, first.generation_id, candidate.generation_id)
                self.assertIn(outcome, {"previous", "proposed", "refusal"})
                outcomes.add(outcome)
                final = mut.recover(home, candidate=candidate)
                self.assertEqual(candidate.generation_id, final.generation_id)
        self.assertIn("previous", outcomes)
        self.assertIn("proposed", outcomes)

    def test_later_and_generation_zero_rollback_every_pointer_boundary(self):
        with tempfile.TemporaryDirectory() as discovery:
            home, _, first = self.migrated(pathlib.Path(discovery))
            second = mut.activate_generation(home, self.later_candidate(home))
            initial_hash, _ = self.retained(home, "immutable")
            events: list[str] = []
            rolled = mut.rollback(home, initial_hash, fault=recording_hook(events))
            self.assertEqual(first.generation_id, rolled.generation_id)
            self.assertNotEqual(first.generation_id, second.generation_id)
        outcomes: set[str] = set()
        for boundary in events:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home, _, first = self.migrated(pathlib.Path(temp))
                second = mut.activate_generation(home, self.later_candidate(home))
                initial_hash, _ = self.retained(home, "immutable")
                with self.assertRaises(InjectedInterruption):
                    mut.rollback(home, initial_hash, fault=interrupting_hook(boundary))
                outcome = classify(home, second.generation_id, first.generation_id)
                self.assertIn(outcome, {"previous", "proposed", "refusal"})
                outcomes.add(outcome)
                self.assertEqual(first.generation_id, mut.recover(home, retained_pointer_sha256=initial_hash).generation_id)
        self.assertTrue({"previous", "proposed"}.issubset(outcomes))
        self.assertTrue(outcomes.issubset({"previous", "proposed", "refusal"}))
        with tempfile.TemporaryDirectory() as temp:
            home, _, _ = self.migrated(pathlib.Path(temp))
            mut.activate_generation(home, self.later_candidate(home))
            legacy_hash, _ = self.retained(home, "legacy_fixed")
            zero = mut.rollback(home, legacy_hash)
            self.assertEqual(("legacy_fixed", None), (zero.layout, zero.generation_id))

    def test_candidate_corruption_pointer_loss_history_cycles_and_privacy(self):
        sentinel = "PRIVATE-SENTINEL-8f3d7a"
        with tempfile.TemporaryDirectory(prefix=sentinel) as temp:
            home, _, _ = self.migrated(pathlib.Path(temp))
            layout = ig.GenerationLayout(home)
            corruptions = (
                (layout.active_pointer, b"{}"),
                (layout.active_pointer, b'\xef\xbb\xbf{}'),
                (layout.active_pointer, layout.active_pointer.read_bytes() + b"\n"),
            )
            for path, raw in corruptions:
                with self.subTest(raw=raw[:8]):
                    original = path.read_bytes()
                    path.write_bytes(raw)
                    try:
                        with self.assertRaises(ig.ImmutableGenerationRefusal) as caught:
                            ig.resolve_generation_view(home)
                        self.assertNotIn(sentinel, str(caught.exception))
                        self.assertNotIn(str(home), str(caught.exception))
                    finally:
                        path.write_bytes(original)
            active = layout.active_pointer.read_bytes()
            layout.active_pointer.unlink()
            self.refusal(lambda: ig.resolve_generation_view(home))
            layout.active_pointer.write_bytes(active)
            history = next(layout.pointer_history.iterdir())
            original = history.read_bytes()
            history.write_bytes(b"altered")
            self.refusal(lambda: ig.resolve_generation_view(home), "pointer_identity")
            history.write_bytes(original)

    def test_installers_refuse_complete_or_partial_control_footprint_under_shared_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, sources = build_legacy_home(root)
            (home / "control" / ".tmp").mkdir(parents=True)
            self.refusal(lambda: registry.install(
                source=sources["registry"], schema_source=sources["registry_schema"],
                expected_sha256=hashlib.sha256(sources["registry"].read_bytes()).hexdigest(),
                home=home, replace=True,
            ), "control_footprint")
            self.refusal(lambda: access_index.install(
                source=sources["index"], schema_source=sources["index_schema"],
                expected_sha256=hashlib.sha256(sources["index"].read_bytes()).hexdigest(),
                home=home, replace=True,
            ), "control_footprint")
        with tempfile.TemporaryDirectory() as temp:
            home, sources, _ = self.migrated(pathlib.Path(temp))
            self.refusal(lambda: registry.install(
                source=sources["registry"], schema_source=sources["registry_schema"],
                expected_sha256=hashlib.sha256(sources["registry"].read_bytes()).hexdigest(),
                home=home, replace=True,
            ), "control_footprint")
            self.refusal(lambda: access_index.install(
                source=sources["index"], schema_source=sources["index_schema"],
                expected_sha256=hashlib.sha256(sources["index"].read_bytes()).hexdigest(),
                home=home, replace=True,
            ), "control_footprint")

    def test_missing_marker_or_pointer_with_residue_never_falls_back(self):
        for name in ("immutable-migration-marker.json", "active-generation.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                home, _, _ = self.migrated(pathlib.Path(temp))
                (home / "control" / name).unlink()
                self.refusal(lambda: ig.resolve_generation_view(home))
                self.refusal(lambda: ig.detect_footprint(home), "control_footprint")

    def test_recover_refuses_every_missing_or_altered_prior_control_without_writes(self):
        with tempfile.TemporaryDirectory() as discovery:
            home, _, _ = self.migrated(pathlib.Path(discovery))
            layout = ig.GenerationLayout(home)
            prior = tuple(
                (
                    "control/prior-pointers/*"
                    if path.parent == layout.pointer_history
                    else path.relative_to(home).as_posix()
                )
                for path in sorted(layout.control.rglob("*"))
                if path.is_file() and path != layout.active_pointer
            )
        self.assertTrue(any(path.endswith("immutable-migration-marker.json") for path in prior))
        self.assertTrue(any(path.endswith("catalog.json") for path in prior))
        self.assertTrue(any("prior-pointers/" in path for path in prior))
        for relative in prior:
            for mutation in ("missing", "altered"):
                with self.subTest(relative=relative, mutation=mutation), tempfile.TemporaryDirectory() as temp:
                    home, _, _ = self.migrated(pathlib.Path(temp))
                    if relative == "control/prior-pointers/*":
                        path = next(ig.GenerationLayout(home).pointer_history.iterdir())
                    else:
                        path = home / pathlib.PurePosixPath(relative)
                    if mutation == "missing":
                        path.unlink()
                    else:
                        path.write_bytes(path.read_bytes() + b"altered")
                    before = tree_snapshot(home)
                    self.refusal(lambda: mut.recover(home))
                    self.assertEqual(before, tree_snapshot(home))

    def test_rollback_prevalidates_every_target_member_and_predecessor(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _, first = self.migrated(pathlib.Path(temp))
            second = mut.activate_generation(home, self.later_candidate(home))
            layout = ig.GenerationLayout(home)
            target_hash, _ = self.retained(home, "immutable")
            target_root = layout.generation(first.generation_id)
            targets = tuple(path for path in sorted(target_root.rglob("*")) if path.is_file())
            predecessors = tuple(path for path in sorted(layout.pointer_history.iterdir()) if path.is_file())
            for path in (*targets, *predecessors):
                with self.subTest(path=path.relative_to(home).as_posix()):
                    active_before = layout.active_pointer.read_bytes()
                    rollback_before = layout.rollback_pointer.read_bytes()
                    original = path.read_bytes()
                    path.write_bytes(original + b"altered")
                    try:
                        self.refusal(lambda: mut.rollback(home, target_hash))
                        self.assertEqual(active_before, layout.active_pointer.read_bytes())
                        self.assertEqual(rollback_before, layout.rollback_pointer.read_bytes())
                    finally:
                        path.write_bytes(original)
                    self.assertEqual(second.generation_id, ig.resolve_generation_view(home).generation_id)

    def test_orphan_cleanup_protects_every_reachable_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _, first = self.migrated(pathlib.Path(temp))
            second = mut.activate_generation(home, self.later_candidate(home))
            layout = ig.GenerationLayout(home)
            orphan_name = "f" * 64
            orphan = home / "generations" / orphan_name
            shutil.copytree(layout.generation(first.generation_id), orphan)
            removed = mut.cleanup_unreachable_generations(home)
            self.assertEqual((orphan_name,), removed)
            self.assertTrue(layout.generation(first.generation_id).is_dir())
            self.assertTrue(layout.generation(second.generation_id).is_dir())
            self.assertEqual(second.generation_id, ig.resolve_generation_view(home).generation_id)

    def test_cleanup_before_after_boundaries_are_idempotent(self):
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home, _, first = self.migrated(pathlib.Path(temp))
                orphan_name = "e" * 64
                orphan = home / "generations" / orphan_name
                shutil.copytree(ig.GenerationLayout(home).generation(first.generation_id), orphan)
                target = f"cleanup.{orphan_name}.{boundary}"
                with self.assertRaises(InjectedInterruption):
                    mut.cleanup_unreachable_generations(home, fault=interrupting_hook(target))
                if boundary == "before":
                    self.assertTrue(orphan.exists())
                    self.assertEqual((orphan_name,), mut.cleanup_unreachable_generations(home))
                else:
                    self.assertFalse(orphan.exists())
                    self.assertEqual((), mut.cleanup_unreachable_generations(home))
                self.assertEqual(first.generation_id, ig.resolve_generation_view(home).generation_id)

    def test_reviewed_recovery_selects_exact_rollback_and_rejects_ambiguity(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _, first = self.migrated(pathlib.Path(temp))
            layout = ig.GenerationLayout(home)
            layout.active_pointer.unlink()
            recovered = mut.recover_active_from_rollback(home)
            self.assertEqual(("legacy_fixed", None), (recovered.layout, recovered.generation_id))
            remigrated = mut.migrate_legacy(home)
            self.assertEqual(first.generation_id, remigrated.generation_id)
        with tempfile.TemporaryDirectory() as temp:
            home, _, _ = self.migrated(pathlib.Path(temp))
            layout = ig.GenerationLayout(home)
            layout.active_pointer.unlink()
            retained = next(layout.pointer_history.iterdir())
            (layout.pointer_history / ("duplicate_" + retained.name)).write_bytes(retained.read_bytes())
            self.refusal(lambda: mut.recover_active_from_rollback(home), "pointer_identity")

    def test_synthetic_guard_and_baseline_final_allowlists(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            baseline = file_allowlist(home)
            self.assertEqual(set(mut.required_member_paths()), set(baseline))
            self.refusal(lambda: mut.migrate_legacy(home, real_home=home), "control_footprint")
            self.refusal(lambda: mut.migrate_legacy(home, real_home=home / "real"), "control_footprint")
            result = mut.migrate_legacy(home)
            final = file_allowlist(home)
            self.assertTrue(set(baseline).issubset(final))
            self.assertIn("control/active-generation.json", final)
            self.assertIn(f"generations/{result.generation_id}/manifest.json", final)

    def test_shared_lock_serializes_h3_installer_and_activation(self):
        with tempfile.TemporaryDirectory() as temp:
            home, sources, _ = self.migrated(pathlib.Path(temp))
            candidate = self.later_candidate(home)
            with crossing.serialization_lock(home / "context" / ".h3.lock"):
                with self.assertRaises(crossing.CrossingError):
                    h3.verify(home)
                with self.assertRaises(crossing.CrossingError):
                    mut.activate_generation(home, candidate)
                with self.assertRaises(crossing.CrossingError):
                    registry.install(
                        source=sources["registry"], schema_source=sources["registry_schema"],
                        expected_sha256=hashlib.sha256(sources["registry"].read_bytes()).hexdigest(),
                        home=home, replace=True,
                    )

    def test_registry_access_and_h3_share_one_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            home, _, result = self.migrated(pathlib.Path(temp))
            reg = registry.validate_installed_snapshot(home=home)
            idx = access_index.validate_installed_snapshot(reg, home=home)
            self.assertEqual(result.generation_id, reg.generation_id)
            self.assertEqual(result.generation_id, idx.generation_id)
            with self.assertRaises(Exception):
                access_index.validate_installed_snapshot(
                    registry.ValidatedSnapshot(reg.raw, reg.schema_raw, reg.value, reg.sha256, reg.schema_sha256, "0" * 64, reg.view_root),
                    home=home,
                )

    def test_control_and_generation_ancestor_substitution_refuse(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            attacked = False

            def swap_control(boundary: str) -> None:
                nonlocal attacked
                if not attacked and boundary.startswith("schema.") and boundary.endswith("temp.before"):
                    attacked = True
                    schemas = home / "control" / "schemas"
                    schemas.rename(home / "control" / "schemas-original")
                    schemas.mkdir()

            self.refusal(lambda: mut.migrate_legacy(home, fault=swap_control), "hard_refusal")
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            attacked = False

            def swap_staging(boundary: str) -> None:
                nonlocal attacked
                if not attacked and boundary.startswith("generation.member.") and boundary.endswith("write.before"):
                    attacked = True
                    staging = next((home / "generations").glob(".*.staging"))
                    staging.rename(staging.with_name(staging.name + ".original"))
                    staging.mkdir()

            self.refusal(lambda: mut.migrate_legacy(home, fault=swap_staging), "hard_refusal")

    @unittest.skipUnless(os.name == "posix", "POSIX descriptor publication probe unavailable on Windows")
    def test_posix_publication_is_parent_descriptor_anchored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            original = mut._posix_rename_no_replace
            with mock.patch.object(mut, "_posix_rename_no_replace", wraps=original) as rename:
                destination = mut.publish_generation(home, candidate)
            rename.assert_called_once()
            descriptor, source_name, destination_name = rename.call_args.args
            self.assertIsInstance(descriptor, int)
            self.assertGreaterEqual(descriptor, 0)
            self.assertNotEqual(-100, descriptor)
            self.assertEqual(f".{candidate.generation_id}.staging", source_name)
            self.assertEqual(candidate.generation_id, destination_name)
            self.assertTrue(destination.is_dir())
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            outside = root / "attacker-directory"
            outside.mkdir()
            (outside / "sentinel.bin").write_bytes(b"unchanged")
            outside_before = tree_snapshot(outside)
            displaced = root / "held-generation-parent"

            def substitute(boundary: str) -> None:
                if boundary == "generation.publish.before":
                    generations = home / "generations"
                    generations.rename(displaced)
                    outside.rename(generations)

            self.refusal(lambda: mut.publish_generation(home, candidate, fault=substitute), "hard_refusal")
            self.assertEqual(outside_before, tree_snapshot(home / "generations"))
            self.assertFalse((home / "generations" / candidate.generation_id).exists())
            self.assertTrue((displaced / f".{candidate.generation_id}.staging").is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows publication API probe unavailable off Windows")
    def test_windows_publication_uses_frozen_handle_api_contract(self):
        self.assertEqual(
            mut._WIN_FILE_FLAG_OPEN_REPARSE_POINT | mut._WIN_FILE_FLAG_BACKUP_SEMANTICS,
            mut._windows_create_file_flags(directory=True, writable=False),
        )
        self.assertEqual(
            mut._WIN_FILE_FLAG_OPEN_REPARSE_POINT | mut._WIN_FILE_FLAG_WRITE_THROUGH,
            mut._windows_create_file_flags(directory=False, writable=True),
        )
        self.assertEqual(mut._WIN_MOVEFILE_WRITE_THROUGH, mut._windows_move_flags(replace=False))
        self.assertEqual(
            mut._WIN_MOVEFILE_WRITE_THROUGH | mut._WIN_MOVEFILE_REPLACE_EXISTING,
            mut._windows_move_flags(replace=True),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            with (
                mock.patch.object(mut, "_windows_open_handle", wraps=mut._windows_open_handle) as opened,
                mock.patch.object(mut, "_windows_handle_identity", wraps=mut._windows_handle_identity) as identified,
                mock.patch.object(mut, "_windows_flush_handle", wraps=mut._windows_flush_handle) as flushed,
                mock.patch.object(mut, "_require_same_volume", wraps=mut._require_same_volume) as same_volume,
                mock.patch.object(mut, "_windows_move_no_replace", wraps=mut._windows_move_no_replace) as moved,
            ):
                mut.publish_generation(home, candidate)
                control = home / "control-probe"
                control.mkdir()
                mut._publish_file_new(control / "probe.json", b"{}", "probe", lambda _event: None)
            self.assertTrue(any(call.kwargs.get("directory") for call in opened.call_args_list))
            self.assertTrue(any(call.kwargs.get("writable") for call in opened.call_args_list))
            self.assertTrue(any(call.kwargs.get("create_new") for call in opened.call_args_list))
            self.assertGreater(identified.call_count, 0)
            self.assertGreater(flushed.call_count, 0)
            self.assertTrue(any(call.kwargs.get("directory") for call in same_volume.call_args_list))
            self.assertTrue(any(call.kwargs.get("directory") is False for call in same_volume.call_args_list))
            moved.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows publication identity probe unavailable off Windows")
    def test_windows_held_publication_parents_block_identity_substitution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            plan = mut.prepare_generation_zero(home)
            candidate = mut.construct_generation(members_at(home), plan.legacy_pointer)
            outside = root / "outside"
            outside.mkdir()
            (outside / "sentinel.bin").write_bytes(b"unchanged")
            before = tree_snapshot(outside)
            displaced = home / "generations-held"

            def attack_generation(boundary: str) -> None:
                if boundary == "generation.publish.before":
                    (home / "generations").rename(displaced)
                    outside.rename(home / "generations")

            self.refusal(
                lambda: mut.publish_generation(home, candidate, fault=attack_generation),
                "hard_refusal",
            )
            self.assertEqual(before, tree_snapshot(home / "generations"))
            self.assertTrue((displaced / f".{candidate.generation_id}.staging").is_dir())
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            parent = root / "control"
            parent.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "sentinel.bin").write_bytes(b"unchanged")
            before = tree_snapshot(outside)
            displaced = root / "control-held"

            def attack_control(boundary: str) -> None:
                if boundary == "probe.publish.before":
                    parent.rename(displaced)
                    outside.rename(parent)

            self.refusal(
                lambda: mut._publish_file_new(parent / "probe.json", b"{}", "probe", attack_control),
                "hard_refusal",
            )
            self.assertEqual(before, tree_snapshot(parent))
            self.assertTrue(next(displaced.glob(".probe.json.*.tmp")).is_file())

    @unittest.skipUnless(os.name == "nt", "Windows cross-volume probe unavailable off Windows")
    def test_windows_cross_volume_probe(self):
        drives = [pathlib.Path(f"{letter}:\\") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if pathlib.Path(f"{letter}:\\").exists()]
        if len(drives) < 2:
            self.skipTest("only one Windows filesystem volume is available")
        with tempfile.TemporaryDirectory(dir=drives[0]) as first, tempfile.TemporaryDirectory(dir=drives[1]) as second:
            home, _ = build_legacy_home(pathlib.Path(first))
            generations = home / "generations"
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(generations), str(pathlib.Path(second) / "cross-volume")],
                capture_output=True,
            )
            if result.returncode != 0:
                self.skipTest("cross-volume junction creation unavailable")
            self.refusal(lambda: mut.migrate_legacy(home))

    @unittest.skipUnless(os.name == "posix", "POSIX symlink probe unavailable on Windows")
    def test_posix_symlink_and_ancestor_substitution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            target = root / "target"
            home.rename(target)
            home.symlink_to(target, target_is_directory=True)
            self.refusal(lambda: mut.migrate_legacy(home), "control_footprint")

    @unittest.skipUnless(os.name == "nt", "Windows reparse probe unavailable off Windows")
    def test_windows_junction_and_ancestor_substitution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            home, _ = build_legacy_home(root)
            target = root / "junction-target"
            home.rename(target)
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(home), str(target)],
                capture_output=True,
            )
            if result.returncode != 0:
                self.skipTest("Windows junction creation unavailable in this environment")
            self.refusal(lambda: mut.migrate_legacy(home), "control_footprint")


if __name__ == "__main__":
    unittest.main()

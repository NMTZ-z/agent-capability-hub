from __future__ import annotations

import json
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ach.surfaces import DiscoveryLimits, discover_package, surface_map_from_json, surface_map_to_json
from ach.surfaces import discovery as discovery_module


class SurfaceDiscoveryTests(unittest.TestCase):
    def make_root(self) -> tempfile.TemporaryDirectory[str]:
        return tempfile.TemporaryDirectory()

    def test_extracts_knowledge_runtime_data_security_without_execution(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Planning\nRead files, call HTTP API, then write results.", encoding="utf-8")
            (root / "tool.py").write_text(
                "import subprocess\nfrom fastapi import FastAPI\napp = FastAPI()\n"
                "@app.get('/items')\ndef run(value: str):\n    return open(value).read()\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        kinds = {surface.identity.surface_kind for surface in result.surfaces}
        self.assertTrue({"knowledge", "runtime", "data", "security"} <= kinds)
        runtime = [surface for surface in result.surfaces if surface.identity.surface_kind == "runtime"]
        self.assertTrue(any(surface.payload.get("entry_kind") == "http_route" for surface in runtime))
        self.assertTrue(any(surface.payload.get("entry_kind") == "function" for surface in runtime))

    def test_bad_python_does_not_hide_document(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Guide\nResearch procedure", encoding="utf-8")
            (root / "bad.py").write_text("def broken(:\n", encoding="utf-8")
            result = discover_package(root)
        self.assertTrue(any(surface.identity.surface_kind == "knowledge" for surface in result.surfaces))
        self.assertTrue(any(error.code == "parse_error" for surface in result.surfaces for error in surface.errors))

    def test_dynamic_annotation_is_unknown_and_not_callable_claim(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "dynamic.py").write_text("def run(value: make_type()):\n    return value\n", encoding="utf-8")
            result = discover_package(root)
        surface = next(surface for surface in result.surfaces if surface.payload.get("entry_kind") == "function")
        self.assertEqual(surface.evidence[0].state, "unknown")
        self.assertEqual(surface.evidence[0].certainty, "unknown")
        self.assertNotIn("callable", str(surface.payload))

    def test_fifo_and_symlink_are_not_read(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Guide\nbody", encoding="utf-8")
            if hasattr(os, "mkfifo"):
                os.mkfifo(root / "blocked.txt")
            outside = root.parent / (root.name + "-outside")
            outside.write_text("secret", encoding="utf-8")
            try:
                (root / "link.txt").symlink_to(outside)
                result = discover_package(root)
            finally:
                outside.unlink(missing_ok=True)
        self.assertTrue(any(error.code == "boundary_error" for error in result.errors))
        self.assertFalse(any(surface.identity.source_path in {"blocked.txt", "link.txt"} for surface in result.surfaces))

    def test_credential_directory_and_nested_package_are_pruned_but_outer_body_remains(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Outer\nplanning", encoding="utf-8")
            (root / "credentials").mkdir()
            (root / "credentials" / "SKILL.md").write_text("do not read", encoding="utf-8")
            nested = root / "nested"
            nested.mkdir()
            (nested / "manifest.toml").write_text("id='nested'", encoding="utf-8")
            (nested / "PLAYBOOK.md").write_text("nested only", encoding="utf-8")
            result = discover_package(root)
        paths = {surface.identity.source_path for surface in result.surfaces}
        self.assertIn("SKILL.md", paths)
        self.assertNotIn("credentials/SKILL.md", paths)
        self.assertNotIn("nested/PLAYBOOK.md", paths)
        self.assertTrue(any(error.code == "boundary_error" for error in result.errors))

    def test_nested_body_markers_are_pruned_on_case_sensitive_filesystems(self) -> None:
        for marker in ("SKILL.md", "PLAYBOOK.md", "skill.md", "playbook.md"):
            for selected in (False, True):
                with self.subTest(marker=marker, selected=selected), self.make_root() as raw:
                    root = Path(raw).resolve()
                    (root / "SKILL.md").write_text("# Outer\nplanning", encoding="utf-8")
                    nested = root / "nested"
                    nested.mkdir()
                    (nested / marker).write_text("# Inner\nprivate body", encoding="utf-8")
                    (nested / "payload.py").write_text("def hidden(): pass\n", encoding="utf-8")
                    result = discover_package(
                        root,
                        selected_paths=["SKILL.md", f"nested/{marker}", "nested/payload.py"] if selected else None,
                    )
                    paths = {surface.identity.source_path for surface in result.surfaces}
                    self.assertIn("SKILL.md", paths)
                    self.assertFalse(any(path.startswith("nested/") for path in paths))
                    self.assertTrue(any(error.code == "boundary_error" for error in result.errors))

    def test_caps_make_provenance_partial_and_selection_does_not_claim_complete(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Guide\nbody", encoding="utf-8")
            (root / "extra.txt").write_text("x" * 20, encoding="utf-8")
            capped = discover_package(root, limits=DiscoveryLimits(max_total_bytes=20))
            selected = discover_package(root, selected_paths=["SKILL.md"])
        self.assertNotEqual(capped.surfaces[0].provenance.completeness, "complete")
        self.assertNotEqual(selected.surfaces[0].provenance.completeness, "complete")

    def test_json_is_byte_stable_and_report_revision_tampering_fails(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "README.md").write_text("# Review\nwrite a plan", encoding="utf-8")
            report = discover_package(root)
        first = surface_map_to_json(report)
        second = surface_map_to_json(surface_map_from_json(first))
        self.assertEqual(first, second)
        tampered = json.loads(first)
        tampered["report_revision"] = "0" * 64
        with self.assertRaises(ValueError):
            surface_map_from_json(json.dumps(tampered))
        for field in ("surfaces", "errors"):
            missing = json.loads(first)
            del missing[field]
            with self.assertRaises(ValueError):
                surface_map_from_json(json.dumps(missing))

    def test_no_source_import_or_network_is_performed(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "evil.py").write_text("import socket\nraise RuntimeError('must not execute')\n", encoding="utf-8")
            with patch("socket.socket", side_effect=AssertionError("network")):
                result = discover_package(root)
        self.assertTrue(result.surfaces)

    def test_selected_paths_keep_boundary_errors_structured_and_prune_nested_package(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Outer\nplanning", encoding="utf-8")
            nested = root / "nested"
            nested.mkdir()
            (nested / "PLAYBOOK.md").write_text("# Inner\nsecret", encoding="utf-8")
            result = discover_package(
                root,
                selected_paths=["SKILL.md", "../escape.py", "/tmp/outside.py", "nested/PLAYBOOK.md", r"nested\\x.py", "C:\\x.py", "./SKILL.md"],
            )
        self.assertIn("SKILL.md", {surface.identity.source_path for surface in result.surfaces})
        self.assertFalse(any("nested/PLAYBOOK.md" == surface.identity.source_path for surface in result.surfaces))
        self.assertGreaterEqual(len(result.errors), 6)
        self.assertTrue(all(error.code == "boundary_error" for error in result.errors))

    def test_payload_markdown_is_not_body_and_each_surface_binds_full_source_hash(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Outer\nplanning", encoding="utf-8")
            (root / "payload").mkdir()
            payload = root / "payload" / "README.md"
            payload.write_text("# Payload\nwrite", encoding="utf-8")
            result = discover_package(root)
        knowledge_paths = {surface.identity.source_path for surface in result.surfaces if surface.identity.surface_kind == "knowledge"}
        self.assertEqual(knowledge_paths, {"SKILL.md", "payload/README.md"})
        self.assertTrue(any(item.provenance.payload.relative_paths == ("payload/README.md",) for item in result.surfaces))
        self.assertTrue(all(len(item.evidence[0].descriptor["source_file_sha256"]) == 64 for item in result.surfaces))

    def test_symlink_root_returns_structured_error_map(self) -> None:
        with self.make_root() as raw:
            real = Path(raw).resolve()
            alias = real.parent / (real.name + "-alias")
            alias.symlink_to(real, target_is_directory=True)
            try:
                result = discover_package(alias)
            finally:
                alias.unlink(missing_ok=True)
        self.assertFalse(result.surfaces)
        self.assertTrue(any(error.code == "boundary_error" for error in result.errors))

    def test_short_reads_are_drained_before_hashing(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            content = b"# Guide\nplanning\n"
            (root / "SKILL.md").write_bytes(content)
            chunks = iter((content[:3], content[3:8], content[8:], b""))
            with patch("ach.surfaces.discovery.os.read", side_effect=lambda fd, size: next(chunks)):
                result = discover_package(root)
        surface = next(item for item in result.surfaces if item.identity.source_path == "SKILL.md")
        self.assertEqual(surface.evidence[0].descriptor["source_file_sha256"], hashlib.sha256(content).hexdigest())

    def test_runtime_requires_imported_framework_and_keeps_routes_unique(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "routes.py").write_text(
                "from fastapi import FastAPI\napp = FastAPI()\n"
                "@app.get('/one')\n@app.post('/two')\ndef same(x): pass\n"
                "fake = FastAPI()\nfake = object()\n@fake.get('/fake')\ndef unbound(): pass\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        routes = [item for item in result.surfaces if item.payload.get("entry_kind") == "http_route"]
        self.assertEqual(len({item.identity.surface_id for item in routes}), len(routes))
        self.assertEqual(sum(item.evidence[0].state == "discovered" for item in routes), 2)
        self.assertTrue(any(item.evidence[0].state == "unknown" for item in routes))

    def test_runtime_does_not_promote_arbitrary_command_or_cross_framework_receiver(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "fake.py").write_text(
                "import argparse\np = argparse.ArgumentParser()\np.add_argument(name_factory())\nobj.command()\n"
                "from fastapi import FastAPI\napi = FastAPI()\n@api.command()\ndef wrong(): pass\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        runtime = [item for item in result.surfaces if item.identity.surface_kind == "runtime"]
        self.assertTrue(any(item.payload.get("entry_kind") == "cli" and item.evidence[0].state == "unknown" for item in runtime))
        self.assertTrue(any(item.payload.get("entry_kind") == "cli" and item.payload.get("framework") == "unknown" and item.evidence[0].state == "unknown" for item in runtime))
        self.assertFalse(any(item.payload.get("entry_kind") == "cli" and item.payload.get("framework") == "fastapi" for item in runtime))

    def test_document_payload_is_knowledge_and_fenced_heading_is_ignored(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Real\nMemo and remindctl usage\n```md\n# Fake\n```\n", encoding="utf-8")
            (root / "payload").mkdir()
            (root / "payload" / "README.md").write_text("# Payload\nRead files with memo", encoding="utf-8")
            result = discover_package(root)
        knowledge = [item for item in result.surfaces if item.identity.surface_kind == "knowledge"]
        self.assertEqual({item.identity.source_path for item in knowledge}, {"SKILL.md", "payload/README.md"})
        self.assertTrue(all(item.identity.source_location.end_line is not None for item in knowledge))
        self.assertFalse(any(item.evidence[0].descriptor.get("heading") == "Fake" for item in knowledge))

    def test_metadata_declarations_include_field_pointers_and_parse_errors(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "manifest.json").write_text('{"expertType":"team","agents":[],"skills":[],"teamInfo":{"config":true}}', encoding="utf-8")
            (root / "broken.toml").write_text("[broken\n", encoding="utf-8")
            result = discover_package(root)
        declarations = [item for item in result.surfaces if item.identity.surface_kind in {"data", "security"}]
        self.assertTrue(any("/expertType" in item.evidence[0].descriptor.get("field_pointers", []) for item in declarations))
        self.assertTrue(any(error.code == "parse_error" and error.source_location.relative_path == "broken.toml" for error in result.errors))

    def test_unsupported_source_is_reported_but_lexical_security_is_retained(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "run.sh").write_text("#!/bin/sh\nsubprocess network install", encoding="utf-8")
            result = discover_package(root)
        self.assertTrue(any(error.code == "unsupported" for error in result.errors))
        self.assertTrue(any(item.identity.surface_kind == "security" for item in result.surfaces))

    def test_document_cli_mentions_stay_knowledge_and_declarations_use_source_locations(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text(
                "# Commands\nUse memo notes -a and remindctl add for reminders.\n"
                "Write files and call the network API.\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        self.assertFalse(any(item.identity.surface_kind == "runtime" for item in result.surfaces))
        knowledge = next(item for item in result.surfaces if item.identity.surface_kind == "knowledge")
        mentions = knowledge.payload["documented_cli_mentions"]
        self.assertEqual([item["name"] for item in mentions], ["memo", "remindctl"])
        self.assertEqual(mentions[0]["source_location"]["line"], 2)
        self.assertTrue(any(item.identity.surface_kind == "data" for item in result.surfaces))
        self.assertTrue(any(item.identity.surface_kind == "security" for item in result.surfaces))
        self.assertTrue(all(item.boundary.runtime_verification_required for item in result.surfaces))

    def test_document_resource_failure_isolated_to_one_document(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "bad.md").write_text("# Bad\nresource failure", encoding="utf-8")
            (root / "good.md").write_text("# Good\nplanning survives", encoding="utf-8")
            real_decode = discovery_module._decode

            def decode(file: object) -> str:
                if getattr(file, "path", None) == "bad.md":
                    raise MemoryError("document budget")
                return real_decode(file)  # type: ignore[arg-type]

            with patch.object(discovery_module, "_decode", side_effect=decode):
                result = discover_package(root)
        self.assertTrue(any(item.identity.source_path == "good.md" for item in result.surfaces))
        self.assertTrue(any(item.identity.source_path == "bad.md" and item.evidence[0].state == "error" for item in result.surfaces))
        self.assertTrue(any(error.code == "unknown" and error.source_location.relative_path == "bad.md" for error in result.errors))

    def test_nested_framework_bindings_do_not_pollute_module_decorators(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "nested.py").write_text(
                "from fastapi import FastAPI\n"
                "app = FastAPI()\n"
                "def factory():\n"
                "    from fastapi import FastAPI\n"
                "    app = FastAPI()\n"
                "    local = app\n"
                "    return local\n"
                "@app.get('/module')\n"
                "def module_route(): pass\n"
                "@local.get('/nested')\n"
                "def nested_route(): pass\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        routes = [item for item in result.surfaces if item.payload.get("entry_kind") == "http_route"]
        module_route = next(item for item in routes if item.payload.get("path") == "/module")
        nested_route = next(item for item in routes if item.payload.get("path") == "/nested")
        self.assertEqual(module_route.evidence[0].state, "discovered")
        self.assertEqual(module_route.payload.get("framework"), "fastapi")
        self.assertEqual(nested_route.evidence[0].state, "unknown")
        self.assertEqual(nested_route.payload.get("framework"), "unknown")
        self.assertTrue(any(item.payload.get("entry_kind") == "function" and item.payload.get("name") == "factory" for item in result.surfaces))

    def test_surface_id_and_evidence_invalidate_after_real_body_and_payload_changes(self) -> None:
        from ach.surfaces import is_evidence_current

        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "SKILL.md").write_text("# Stable\nplanning", encoding="utf-8")
            (root / "payload").mkdir()
            payload_path = root / "payload" / "README.md"
            payload_path.write_text("# Payload\nfirst", encoding="utf-8")
            before = discover_package(root)
            old_body = next(item for item in before.surfaces if item.identity.source_path == "SKILL.md" and item.identity.surface_kind == "knowledge")
            old_payload = next(item for item in before.surfaces if item.identity.source_path == "payload/README.md")

            (root / "SKILL.md").write_text("# Stable\nplanning changed", encoding="utf-8")
            after_body = discover_package(root)
            new_body = next(item for item in after_body.surfaces if item.identity.source_path == "SKILL.md" and item.identity.surface_kind == "knowledge")
            body_hashes = {"package": after_body.surfaces[0].provenance.package, "body": after_body.surfaces[0].provenance.body, "payload": after_body.surfaces[0].provenance.payload.hash}
            body_current = is_evidence_current(old_body, current_provenance=new_body.provenance, current_input_hashes=body_hashes)

            payload_path.write_text("# Payload\nsecond", encoding="utf-8")
            after_payload = discover_package(root)
            new_payload = next(item for item in after_payload.surfaces if item.identity.source_path == "payload/README.md")
            payload_hashes = {"package": after_payload.surfaces[0].provenance.package, "body": after_payload.surfaces[0].provenance.body, "payload": after_payload.surfaces[0].provenance.payload.hash}
            payload_current = is_evidence_current(old_payload, current_provenance=new_payload.provenance, current_input_hashes=payload_hashes)
        self.assertEqual(old_body.identity.surface_id, new_body.identity.surface_id)
        self.assertNotEqual(old_body.evidence[0].evidence_revision, new_body.evidence[0].evidence_revision)
        self.assertFalse(body_current)
        self.assertEqual(old_payload.identity.surface_id, new_payload.identity.surface_id)
        self.assertNotEqual(old_payload.evidence[0].evidence_revision, new_payload.evidence[0].evidence_revision)
        self.assertFalse(payload_current)

    def test_parser_resource_failure_isolated_to_one_python_file(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "bad.py").write_text("def bad(): pass\n", encoding="utf-8")
            (root / "good.py").write_text("def good(): pass\n", encoding="utf-8")
            real_parse = discovery_module.ast.parse

            def parse(text: str, *, filename: str = "<unknown>", **kwargs: object):
                if filename == "bad.py":
                    raise MemoryError("parser budget")
                return real_parse(text, filename=filename, **kwargs)

            with patch.object(discovery_module.ast, "parse", side_effect=parse):
                result = discover_package(root)
        self.assertTrue(any(item.identity.source_path == "good.py" and item.payload.get("entry_kind") == "function" for item in result.surfaces))
        self.assertTrue(any(error.code == "unknown" and error.source_location.relative_path == "bad.py" for error in result.errors))

    def test_metadata_visitor_resource_failure_keeps_other_document(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "manifest.json").write_text('{"network": true}', encoding="utf-8")
            (root / "README.md").write_text("# Safe\nplanning", encoding="utf-8")
            with patch.object(discovery_module, "_metadata_field_signals", side_effect=RecursionError("metadata depth")):
                result = discover_package(root)
        self.assertTrue(any(item.identity.surface_kind == "knowledge" for item in result.surfaces))
        self.assertTrue(any(error.code == "unknown" and error.source_location.relative_path == "manifest.json" for error in result.errors))

    def test_entry_limit_abandons_directory_and_boundary_is_scandir_order_stable(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            for name in ("a.txt", "b.txt", "c.txt"):
                (root / name).write_text(name, encoding="utf-8")
            limits = DiscoveryLimits(max_entries=2)
            normal = discover_package(root, limits=limits)
            real_scandir = discovery_module.os.scandir

            class ReverseScandir:
                def __init__(self, path: Path):
                    self.path = path
                    self.iterator = None

                def __enter__(self):
                    with real_scandir(self.path) as entries:
                        values = list(entries)
                    values.reverse()
                    self.iterator = iter(values)
                    return self.iterator

                def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
                    return None

            with patch.object(discovery_module.os, "scandir", side_effect=lambda path: ReverseScandir(path)):
                reversed_result = discover_package(root, limits=limits)
        self.assertEqual(surface_map_to_json(normal), surface_map_to_json(reversed_result))
        self.assertEqual(reversed_result.surfaces, ())
        self.assertTrue(any(error.code == "boundary_error" and "directory entry limit exceeded" in error.reason for error in reversed_result.errors))

    def test_runtime_preserves_imported_symbol_and_invalidates_module_rebind(self) -> None:
        with self.make_root() as raw:
            root = Path(raw).resolve()
            (root / "wrong.py").write_text(
                "from fastapi import Other as FastAPI\napp = FastAPI()\n"
                "@app.get('/')\ndef wrong(): pass\n",
                encoding="utf-8",
            )
            (root / "rebound.py").write_text(
                "import fastapi\nfastapi = fake\napp = fastapi.FastAPI()\n"
                "@app.get('/')\ndef rebound(): pass\n",
                encoding="utf-8",
            )
            (root / "good.py").write_text(
                "from fastapi import FastAPI as App\napp = App()\n"
                "@app.get('/')\ndef good(): pass\n",
                encoding="utf-8",
            )
            (root / "conflict.py").write_text(
                "from fastapi import FastAPI\nfrom unrelated import FastAPI\n"
                "app = FastAPI()\n@app.get('/')\ndef conflict(): pass\n",
                encoding="utf-8",
            )
            result = discover_package(root)
        routes = {item.identity.source_path: item for item in result.surfaces if item.payload.get("entry_kind") == "http_route"}
        self.assertEqual(routes["wrong.py"].evidence[0].state, "unknown")
        self.assertEqual(routes["rebound.py"].evidence[0].state, "unknown")
        self.assertEqual(routes["good.py"].evidence[0].state, "discovered")
        self.assertEqual(routes["conflict.py"].evidence[0].state, "unknown")


if __name__ == "__main__":
    unittest.main()

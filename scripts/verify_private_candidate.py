#!/usr/bin/env python3
"""Run the bounded private-candidate gate against an already installed wheel.

Invoke with the clean venv Python and -I. No source import fallback, downloads,
production roots, or third-party capability fixtures are used by this gate.
"""
from pathlib import Path
import argparse
import importlib.metadata
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest

MODULES = [
    "test_admission_lock", "test_private_candidate_contract", "test_package_review", "test_package_intake",
    "test_package_roles", "test_github_package", "test_reviewed_library",
    "test_recommended_start", "test_agent_admission_mcp", "test_batch_ingestion",
    "test_release_examples", "test_registry", "test_cli", "test_deployment",
    "test_surfaces_discovery", "test_surfaces_model", "test_public_isolation",
    "test_codex_adapter", "test_feedback", "test_governance", "test_importer",
    "test_importer_descriptions", "test_installer", "test_mcp_server", "test_planning",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-mcp", action="store_true", help="Require the SDK and a real two-process stdio journey")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if not sys.flags.isolated:
        parser.error("use python -I to forbid source/PYTHONPATH fallback")
    import ach
    repository = Path(__file__).resolve().parents[1]
    installed = Path(ach.__file__).resolve()
    if installed.is_relative_to(repository) or not installed.is_relative_to(Path(sys.prefix).resolve()):
        parser.error("ach must come from an installed wheel outside the source checkout")
    if sys.prefix == sys.base_prefix:
        parser.error("use a dedicated virtual environment")
    if args.require_mcp and importlib.util.find_spec("mcp") is None:
        parser.error("MCP gate requires the optional SDK installed in this environment")
    distribution = importlib.metadata.distribution("agent-capability-hub")
    forbidden = [str(p) for p in distribution.files or () if str(p).split('/')[0] in {"library", "staging", "sources", "tests"}]
    if forbidden:
        parser.error("distribution unexpectedly bundles capability assets or tests: " + str(forbidden))
    modules = MODULES + (["test_installed_mcp"] if args.require_mcp else [])
    with tempfile.TemporaryDirectory(prefix="ach-wheel-gate-") as temporary:
        isolated = Path(temporary)
        shutil.copytree(repository / "tests", isolated / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        # Source-authored demos and deployment/build metadata, not the working Library.
        for folder in ("examples", "deploy"):
            shutil.copytree(repository / folder, isolated / folder)
        shutil.copy2(repository / "pyproject.toml", isolated / "pyproject.toml")
        sys.path.insert(0, str(isolated))
        suite = unittest.defaultTestLoader.loadTestsFromNames(["tests." + name for name in modules])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    report = {"version": ach.__version__, "distribution_version": distribution.version,
              "installed_module": str(installed), "python": sys.version,
              "mcp_version": importlib.metadata.version("mcp") if importlib.util.find_spec("mcp") else None,
              "modules": modules, "tests_run": result.testsRun,
              "failures": [test.id() for test, _ in result.failures],
              "errors": [test.id() for test, _ in result.errors],
              "skips": [{"test": test.id(), "reason": reason} for test, reason in result.skipped],
              "successful": result.wasSuccessful() and not result.skipped,
              "scope": "private installed-wheel contract gate; not full historical suite or public release approval"}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["successful"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

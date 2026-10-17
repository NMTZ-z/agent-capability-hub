from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from . import __version__
from .adapters.codex import CodexAgentAdapter
from .adapters.hermes import HermesAgentAdapter
from .feedback import (
    VALID_ARTIFACT_VERIFICATIONS,
    VALID_ASSESSMENTS,
    VALID_BLOCKERS,
    VALID_OUTCOMES,
    VALID_USAGE_MODES,
    read_usage_metrics,
    record_usage_report,
)
from .governance import (
    PromotionError,
    promote_capability,
    promote_prompt_only_cohort,
    withdraw_capability,
)
from .importer.workbuddy import import_archive
from .installer import InstallError, install_skill, uninstall_skill
from .package_intake import PackageInbox
from .github_package import fetch_github_package
from .planning import resolve_task_response
from .registry.catalog import VALID_CATALOG_STATUSES, VALID_READINESS
from .registry.indexer import index_repository
from .registry.manifest import VALID_TRUST_LEVELS
from .registry.store import CapabilityStore
from .verification import FixtureVerificationError, verify_fixture


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ach", description="Agent Capability Hub registry tools")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("index", help="rebuild the SQLite index from library files")
    search = subparsers.add_parser("search", help="search capabilities")
    search.add_argument("query")
    search.add_argument("--type", dest="types", action="append", choices=["workflow", "expert", "skill", "recipe"])
    search.add_argument("--domain", dest="domains", action="append")
    search.add_argument("--status", dest="statuses", action="append", choices=sorted(VALID_CATALOG_STATUSES))
    search.add_argument("--readiness", action="append", choices=sorted(VALID_READINESS))
    search.add_argument("--limit", type=int, default=20)

    inspect = subparsers.add_parser("inspect", help="inspect one capability")
    inspect.add_argument("capability_id")
    inspect.add_argument("--type", dest="asset_type", choices=["workflow", "expert", "skill", "recipe"])

    card = subparsers.add_parser("card", help="inspect a body-free capability catalog card")
    card.add_argument("capability_id")
    card.add_argument("--type", dest="asset_type", choices=["workflow", "expert", "skill", "recipe"])

    fetch = subparsers.add_parser("fetch-github-package", help="fetch one public fixed-commit GitHub text skill directory")
    fetch.add_argument("url")
    fetch.add_argument("--destination", type=Path, required=True, help="new bundle directory; never overwritten")
    fetch.add_argument("--output", type=Path, help="save the same JSON receipt outside package content")
    intake = subparsers.add_parser("import-package", help="stage one or several complete packages without promotion")
    intake.add_argument("source", type=Path, nargs="+")
    request = subparsers.add_parser("review-request", help="export a complete staged package for trusted review")
    request.add_argument("package_id")
    review = subparsers.add_parser("review-package", help="consume an explicitly supplied trusted review record")
    review.add_argument("package_id")
    review.add_argument("--record", type=Path, required=True)
    read = subparsers.add_parser("read-package", help="read complete guidance under a current passing package review")
    read.add_argument("package_id")
    for command in (intake, request, review, read):
        command.add_argument("--output", type=Path, help="save the same JSON outside imported source content")
    for command in (intake, review, read):
        command.add_argument("--host", type=Path, help="caller-supplied dependency observations")
        command.add_argument("--action-permissions", type=Path, help="current scoped permission observations; never grants")

    report_usage = subparsers.add_parser(
        "report-usage", help="append one privacy-bounded capability usage report"
    )
    report_usage.add_argument("capability_id")
    report_usage.add_argument(
        "--type",
        dest="capability_type",
        required=True,
        choices=["workflow", "expert", "skill", "recipe"],
    )
    report_usage.add_argument("--agent", default=None)
    report_usage.add_argument("--usage-mode", choices=sorted(VALID_USAGE_MODES), required=True)
    report_usage.add_argument("--outcome", choices=sorted(VALID_OUTCOMES), required=True)
    report_usage.add_argument("--assessment", choices=sorted(VALID_ASSESSMENTS), default="not_rated")
    report_usage.add_argument(
        "--artifact-verification",
        choices=sorted(VALID_ARTIFACT_VERIFICATIONS),
        default="unknown",
    )
    report_usage.add_argument("--blocker", choices=sorted(VALID_BLOCKERS), default="none")
    report_usage.add_argument("--evidence-ref", default=None)
    report_usage.add_argument("--event-id", default=None)

    usage_metrics = subparsers.add_parser(
        "usage-metrics", help="read local usage metrics without changing capability state"
    )
    usage_metrics.add_argument("--capability-id", default=None)
    usage_metrics.add_argument(
        "--type",
        dest="capability_type",
        choices=["workflow", "expert", "skill", "recipe"],
        default=None,
    )
    usage_metrics.add_argument("--agent", default=None)
    usage_metrics.add_argument("--days", dest="window_days", type=int, default=30)

    promote = subparsers.add_parser(
        "promote", help="apply one explicit, audited catalog lifecycle promotion"
    )
    promote.add_argument("capability_id")
    promote.add_argument(
        "--type",
        dest="capability_type",
        required=True,
        choices=["workflow", "expert", "skill", "recipe"],
    )
    promote.add_argument(
        "--to",
        dest="target_status",
        required=True,
        choices=["candidate", "pilot", "enabled"],
    )
    promote.add_argument("--reason", required=True)
    promote.add_argument("--evidence-ref", action="append", required=True)
    promote.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that the Git-managed catalog sidecar may be changed",
    )

    cohort = subparsers.add_parser(
        "promote-prompt-only-cohort",
        help="enable a confirmed body-only prompt cohort with one audited catalog write",
    )
    cohort.add_argument("--cohort-id", required=True)
    cohort.add_argument(
        "--member",
        action="append",
        required=True,
        metavar="TYPE:ID",
        help="formal candidate member, repeat once per expert or skill",
    )
    cohort.add_argument("--reason", required=True)
    cohort.add_argument("--evidence-ref", action="append", required=True)
    cohort.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that the Git-managed catalog sidecar may be changed",
    )

    withdraw = subparsers.add_parser(
        "withdraw", help="move one active capability to an audited terminal status"
    )
    withdraw.add_argument("capability_id")
    withdraw.add_argument(
        "--type",
        dest="capability_type",
        required=True,
        choices=["workflow", "expert", "skill", "recipe"],
    )
    withdraw.add_argument(
        "--to",
        dest="target_status",
        required=True,
        choices=["suspended", "deprecated"],
    )
    withdraw.add_argument("--reason", required=True)
    withdraw.add_argument("--evidence-ref", action="append", required=True)
    withdraw.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that the Git-managed catalog sidecar may be changed",
    )

    resolve = subparsers.add_parser("resolve", help="build a deterministic capability plan for a task")
    resolve.add_argument("task_text")
    resolve.add_argument("--agent", default=None, help="optional target Agent, for example codex or hermes")
    resolve.add_argument(
        "--include-pilot",
        action="store_true",
        help="include formal reviewed/trusted pilot assets in this read-only plan",
    )
    resolve.add_argument("--codex-home", type=Path, default=None, help="Codex home override for testing")
    resolve.add_argument(
        "--hermes-skills-root",
        type=Path,
        default=None,
        help="Hermes Skill root override; defaults to HERMES_HOME/skills or ~/.hermes/skills",
    )

    verify = subparsers.add_parser(
        "verify", help="verify the resolver contract and generated offline HTML fixture"
    )
    verify.add_argument(
        "--agent",
        default="codex",
        help="target Agent used for the resolver check (default: codex)",
    )
    verify.add_argument(
        "--output",
        type=Path,
        default=None,
        help="HTML fixture path, relative to --root by default",
    )

    importer = subparsers.add_parser("import-workbuddy", help="stage a public WorkBuddy archive")
    importer.add_argument("source", type=Path)

    admit = subparsers.add_parser("admit-workbuddy", help="review a local archive once and enable qualifying text guidance")
    admit.add_argument("source", type=Path)
    admit.add_argument("--report", type=Path, required=True)
    admit.add_argument("--source-url", default="")
    admit.add_argument("--source-revision", default="")
    admit.add_argument("--adapt-text-sections", action="store_true",
                       help="also derive explicitly reduced profiles from complete independent source text sections")

    approve = subparsers.add_parser("approve", help="move a staged asset into the formal library")
    approve.add_argument("capability_id")
    approve.add_argument("--type", dest="asset_type", choices=["workflow", "expert", "skill", "recipe"])
    approve.add_argument("--trust", default="reviewed", choices=sorted(VALID_TRUST_LEVELS))

    install = subparsers.add_parser("install", help="install one reviewed Skill into an Agent directory")
    install.add_argument("skill_id")
    install.add_argument("--agent", default="generic")
    install.add_argument("--destination", type=Path, required=True, help="parent directory owned by the Agent")

    uninstall = subparsers.add_parser("uninstall", help="remove one ACH-managed Skill installation")
    uninstall.add_argument("skill_id")
    uninstall.add_argument("--destination", type=Path, required=True, help="parent directory owned by the Agent")

    subparsers.add_parser("doctor", help="check local Registry prerequisites")
    serve = subparsers.add_parser("serve", help="run the optional MCP adapter")
    serve.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1", help="HTTP bind host; default is localhost")
    serve.add_argument("--port", type=int, default=8000, help="HTTP bind port; default is 8000")
    serve.add_argument("--path", default="/mcp", help="Streamable HTTP endpoint path; default is /mcp")
    serve.add_argument("--codex-home", type=Path, default=None, help="Codex home override for testing")
    serve.add_argument(
        "--hermes-skills-root",
        type=Path,
        default=None,
        help="Hermes Skill root override; defaults to HERMES_HOME/skills or ~/.hermes/skills",
    )

    codex = subparsers.add_parser(
        "codex", help="inspect or explicitly manage the Codex Skill directory"
    )
    codex_subparsers = codex.add_subparsers(dest="codex_command", required=True)
    codex_status = codex_subparsers.add_parser("status", help="inspect the Codex Skill target")
    codex_status.add_argument("--home", type=Path, default=None, help="Codex home override for testing")

    codex_install = codex_subparsers.add_parser(
        "install", help="install one reviewed Skill into Codex after confirmation"
    )
    codex_install.add_argument("skill_id")
    codex_install.add_argument("--home", type=Path, default=None, help="Codex home override for testing")
    codex_install.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that Codex's Skill directory may be changed",
    )

    codex_uninstall = codex_subparsers.add_parser(
        "uninstall", help="remove one ACH-managed Skill from Codex after confirmation"
    )
    codex_uninstall.add_argument("skill_id")
    codex_uninstall.add_argument("--home", type=Path, default=None, help="Codex home override for testing")
    codex_uninstall.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that Codex's Skill directory may be changed",
    )

    hermes = subparsers.add_parser(
        "hermes", help="inspect or explicitly manage the Hermes Skill directory"
    )
    hermes_subparsers = hermes.add_subparsers(dest="hermes_command", required=True)
    hermes_status = hermes_subparsers.add_parser("status", help="inspect the Hermes Skill target")
    hermes_status.add_argument("--home", type=Path, default=None, help="user home override for testing")
    hermes_status.add_argument(
        "--skills-root",
        type=Path,
        default=None,
        help="Hermes Skill root override; defaults to HERMES_HOME/skills or ~/.hermes/skills",
    )

    hermes_install = hermes_subparsers.add_parser(
        "install", help="install one reviewed Skill into Hermes after confirmation"
    )
    hermes_install.add_argument("skill_id")
    hermes_install.add_argument("--home", type=Path, default=None, help="user home override for testing")
    hermes_install.add_argument("--skills-root", type=Path, default=None, help="Hermes Skill root override")
    hermes_install.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that Hermes's Skill directory may be changed",
    )

    hermes_uninstall = hermes_subparsers.add_parser(
        "uninstall", help="remove one ACH-managed Skill from Hermes after confirmation"
    )
    hermes_uninstall.add_argument("skill_id")
    hermes_uninstall.add_argument("--home", type=Path, default=None, help="user home override for testing")
    hermes_uninstall.add_argument("--skills-root", type=Path, default=None, help="Hermes Skill root override")
    hermes_uninstall.add_argument(
        "--confirm",
        action="store_true",
        help="confirm that Hermes's Skill directory may be changed",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    if args.command in {"fetch-github-package", "import-package", "review-request", "review-package", "read-package"}:
        try:
            inbox = PackageInbox(root)
            def control_json(path):
                if path is None:
                    return {}
                if path.resolve().is_relative_to(inbox.packages.resolve()):
                    raise ValueError("trusted control inputs must be outside imported packages")
                return json.loads(path.read_text(encoding="utf-8"))
            output_path = args.output
            if output_path is not None:
                forbidden = [inbox.packages]
                if args.command == "fetch-github-package":
                    forbidden.append(args.destination / "package")
                if args.command == "import-package":
                    forbidden.extend(args.source)
                if output_path.is_symlink() or any(output_path.resolve().is_relative_to(p.resolve()) for p in forbidden):
                    raise ValueError("controller output must be outside source and snapshot packages")
            options = ({} if args.command in {"review-request", "fetch-github-package"} else {
                "host": control_json(args.host), "action_permissions": control_json(args.action_permissions)})
            if args.command == "fetch-github-package":
                result = fetch_github_package(args.url, args.destination)
            elif args.command == "import-package":
                result = inbox.import_packages(args.source, **options)
            elif args.command == "review-request":
                result = inbox.review_request(args.package_id)
            elif args.command == "review-package":
                record = control_json(args.record)
                result = inbox.review_package(args.package_id, lambda packet: record, force=True, **options)
                result["semantic_provider"] = "supplied_review_record"
            else:
                result = inbox.read_package(args.package_id, **options)
            text = json.dumps(result, ensure_ascii=False, indent=2)
            if output_path is not None:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(text + "\n", encoding="utf-8")
            print(text)
            return 1 if args.command == "fetch-github-package" and result["status"] != "fetched" else 0
        except (OSError, ValueError) as error:
            print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
            return 1
    if args.command == "index":
        capabilities = index_repository(root)
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            count = store.rebuild(capabilities)
        print(
            json.dumps(
                {
                    "indexed": count,
                    "catalog_statuses": dict(sorted(Counter(item.catalog_status for item in capabilities).items())),
                    "readiness": dict(sorted(Counter(item.readiness for item in capabilities).items())),
                    "database": "registry/capabilities.db",
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.command == "search":
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            results = store.search(
                args.query,
                types=args.types,
                limit=args.limit,
                domains=args.domains,
                statuses=args.statuses,
                readiness=args.readiness,
            )
        print(json.dumps([item.to_dict() for item in results], ensure_ascii=False, indent=2))
        return 0
    if args.command == "inspect":
        try:
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                result = store.get(args.capability_id, args.asset_type)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if result is None:
            print(f"Capability not found: {args.capability_id}", file=sys.stderr)
            return 1
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "card":
        try:
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                result = store.get(args.capability_id, args.asset_type)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if result is None:
            print(f"Capability not found: {args.capability_id}", file=sys.stderr)
            return 1
        print(json.dumps(result.to_catalog_dict(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "report-usage":
        try:
            report = record_usage_report(
                root,
                capability_id=args.capability_id,
                capability_type=args.capability_type,
                agent=args.agent,
                usage_mode=args.usage_mode,
                outcome=args.outcome,
                assessment=args.assessment,
                artifact_verification=args.artifact_verification,
                blocker=args.blocker,
                evidence_ref=args.evidence_ref,
                event_id=args.event_id,
            )
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "usage-metrics":
        try:
            report = read_usage_metrics(
                root,
                capability_id=args.capability_id,
                capability_type=args.capability_type,
                agent=args.agent,
                window_days=args.window_days,
            )
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "promote":
        try:
            report = promote_capability(
                root,
                capability_id=args.capability_id,
                capability_type=args.capability_type,
                target_status=args.target_status,
                reason=args.reason,
                evidence_refs=args.evidence_ref,
                confirm=args.confirm,
                decision_source="cli",
            )
        except (OSError, PromotionError, ValueError) as exc:
            print(json.dumps({"ok": False, "status": "rejected", "changed": False, "reason": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1
    if args.command == "promote-prompt-only-cohort":
        try:
            report = promote_prompt_only_cohort(
                root,
                cohort_id=args.cohort_id,
                members=[_parse_cohort_member(value) for value in args.member],
                reason=args.reason,
                evidence_refs=args.evidence_ref,
                confirm=args.confirm,
                decision_source="cli",
            )
        except (OSError, PromotionError, ValueError) as exc:
            print(json.dumps({"ok": False, "status": "rejected", "changed": False, "reason": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1
    if args.command == "withdraw":
        try:
            report = withdraw_capability(
                root,
                capability_id=args.capability_id,
                capability_type=args.capability_type,
                target_status=args.target_status,
                reason=args.reason,
                evidence_refs=args.evidence_ref,
                confirm=args.confirm,
                decision_source="cli",
            )
        except (OSError, PromotionError, ValueError) as exc:
            print(json.dumps({"ok": False, "status": "rejected", "changed": False, "reason": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1
    if args.command == "resolve":
        try:
            response = resolve_task_response(
                root,
                args.task_text,
                agent=args.agent,
                include_pilot=args.include_pilot,
                codex_home=args.codex_home,
                hermes_skills_root=args.hermes_skills_root,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(response, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.command == "verify":
        try:
            report = verify_fixture(root, args.output, agent=args.agent)
        except (OSError, FixtureVerificationError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "admit-workbuddy":
        from .ingestion import admit_workbuddy

        try:
            report = admit_workbuddy(args.source, root, args.report,
                                    source_url=args.source_url, source_revision=args.source_revision,
                                    adapt_sections=args.adapt_text_sections)
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(report["summary"], ensure_ascii=False))
        return 0
    if args.command == "import-workbuddy":
        report = import_archive(args.source, root)
        print(json.dumps({"staged": report.staged, "skipped": report.skipped}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "approve":
        approved = approve_asset(root, args.capability_id, args.asset_type, args.trust)
        print(json.dumps(approved, ensure_ascii=False, indent=2))
        return 0
    if args.command == "install":
        try:
            installed = install_skill(root, args.skill_id, args.destination, agent=args.agent)
        except InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(installed, ensure_ascii=False, indent=2))
        return 0
    if args.command == "uninstall":
        try:
            removed = uninstall_skill(args.destination, args.skill_id)
        except InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(removed, ensure_ascii=False, indent=2))
        return 0
    if args.command == "doctor":
        return doctor(root)
    if args.command == "serve":
        from .server.mcp_server import run_server

        run_server(
            root,
            args.transport,
            host=args.host,
            port=args.port,
            path=args.path,
            codex_home=args.codex_home,
            hermes_skills_root=args.hermes_skills_root,
        )
        return 0
    if args.command == "codex":
        adapter = CodexAgentAdapter(args.home)
        try:
            if args.codex_command == "status":
                print(json.dumps(adapter.inspect_target(), ensure_ascii=False, indent=2))
                return 0
            if args.codex_command == "install":
                result = adapter.install(root, args.skill_id, confirmed=args.confirm)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.codex_command == "uninstall":
                result = adapter.uninstall(args.skill_id, confirmed=args.confirm)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
        except InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 2
    if args.command == "hermes":
        adapter = HermesAgentAdapter(home=args.home, skills_root=args.skills_root)
        try:
            if args.hermes_command == "status":
                print(json.dumps(adapter.inspect_target(), ensure_ascii=False, indent=2))
                return 0
            if args.hermes_command == "install":
                result = adapter.install(root, args.skill_id, confirmed=args.confirm)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.hermes_command == "uninstall":
                result = adapter.uninstall(args.skill_id, confirmed=args.confirm)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
        except InstallError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 2
    return 2


def approve_asset(root: Path, capability_id: str, asset_type: str | None, trust_level: str) -> dict[str, str]:
    candidates = []
    plural_by_type = {"workflow": "workflows", "expert": "experts", "skill": "skills", "recipe": "recipes"}
    types = [asset_type] if asset_type else list(plural_by_type)
    for kind in types:
        stage = root / "staging" / plural_by_type[kind] / capability_id
        if stage.is_dir():
            candidates.append((kind, stage))
    if len(candidates) != 1:
        raise ValueError(f"expected one staged asset for {capability_id!r}, found {len(candidates)}")
    kind, stage = candidates[0]
    destination = root / "library" / plural_by_type[kind] / capability_id
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"library asset already exists: {destination}")
    manifest_path = stage / "manifest.toml"
    text = manifest_path.read_text(encoding="utf-8")
    if "trust_level =" in text:
        import re

        text = re.sub(r'^trust_level\s*=\s*"[^"]*"$', f'trust_level = "{trust_level}"', text, flags=re.MULTILINE)
    else:
        text += f'\ntrust_level = "{trust_level}"\n'
    manifest_path.write_text(text, encoding="utf-8")
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage.rename(destination)
    return {"id": capability_id, "type": kind, "trust_level": trust_level, "path": str(destination.relative_to(root))}


def _parse_cohort_member(value: str) -> dict[str, str]:
    if not isinstance(value, str) or value.count(":") != 1:
        raise ValueError("cohort member must use TYPE:ID syntax")
    capability_type, capability_id = value.split(":", 1)
    return {"type": capability_type, "id": capability_id}


def doctor(root: Path) -> int:
    checks: dict[str, str] = {}
    checks["library"] = "ok" if (root / "library").is_dir() else "missing"
    checks["config"] = "ok" if (root / "config" / "ach.toml").is_file() else "missing"
    try:
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE VIRTUAL TABLE doctor_fts USING fts5(value)")
        connection.close()
        checks["fts5"] = "ok"
    except sqlite3.Error:
        checks["fts5"] = "missing"
    ok = all(value == "ok" for value in checks.values())
    print(json.dumps({"ok": ok, "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if ok else 1

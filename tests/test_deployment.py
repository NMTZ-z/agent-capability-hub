from __future__ import annotations

import plistlib
import importlib.metadata
import tomllib
import tempfile
import sysconfig
import unittest
from pathlib import Path
from unittest.mock import patch

from ach.server.mcp_server import run_server
from ach import __version__


ROOT = Path(__file__).resolve().parents[1]
PLIST = ROOT / "deploy" / "launchd" / "com.local.agent-capability-hub.mcp.plist.example"


class FakeRunningServer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def run(self, *, transport: str, **kwargs: object) -> None:
        self.calls.append((transport, kwargs))


class DeploymentConfigurationTests(unittest.TestCase):
    def test_build_and_installed_versions_follow_runtime_source(self) -> None:
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertIn("version", config["project"]["dynamic"])
        self.assertEqual(config["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "ach.__version__"})
        self.assertEqual(importlib.metadata.version("agent-capability-hub"), __version__)

    def test_framework_mit_license_is_declared_and_installed(self) -> None:
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(config["project"]["license"], "MIT")
        self.assertIn("LICENSE", config["project"]["license-files"])
        # Source-mode runs may expose build-generated .egg-info before site-packages.
        # This assertion is specifically about the installed wheel, not that metadata.
        distribution = next(d for d in importlib.metadata.distributions(
            path=[sysconfig.get_path("purelib")])
            if d.metadata["Name"] == "agent-capability-hub")
        self.assertEqual(distribution.metadata["License-Expression"], "MIT")
        notices = [p for p in distribution.files or ()
                   if str(p).endswith(".dist-info/licenses/LICENSE")]
        self.assertEqual(len(notices), 1)
        notice = distribution.locate_file(notices[0]).read_text()
        self.assertIn("Permission is hereby granted, free of charge", notice)
        self.assertIn("Copyright (c) 2026 nmtz", notice)

    def test_launchd_template_is_parseable_and_keeps_placeholders(self) -> None:
        payload = plistlib.loads(PLIST.read_bytes())

        self.assertEqual(payload["Label"], "com.local.agent-capability-hub.mcp")
        self.assertIn("__ACH_PYTHON__", payload["ProgramArguments"])
        self.assertEqual(payload["ProcessType"], "Interactive")
        self.assertEqual(payload["ProgramArguments"][1:3], ["-I", "-B"])
        self.assertEqual(payload["ProgramArguments"][payload["ProgramArguments"].index("--host") + 1], "127.0.0.1")
        self.assertEqual(payload["ProgramArguments"][payload["ProgramArguments"].index("--port") + 1], "9601")
        self.assertEqual(payload["ProgramArguments"][payload["ProgramArguments"].index("--path") + 1], "/mcp")

    def test_streamable_http_options_are_forwarded_without_starting_a_real_service(self) -> None:
        fake = FakeRunningServer()
        with tempfile.TemporaryDirectory() as temp:
            with patch("ach.server.mcp_server.create_server", return_value=fake) as create:
                run_server(
                    Path(temp),
                    "streamable-http",
                    host="127.0.0.1",
                    port=9601,
                    path="mcp",
                    hermes_skills_root=Path(temp) / "hermes-skills",
                )

        create.assert_called_once()
        self.assertEqual(fake.calls, [("streamable-http", {
            "host": "127.0.0.1",
            "port": 9601,
            "streamable_http_path": "/mcp",
        })])

    def test_streamable_http_rejects_invalid_port(self) -> None:
        with self.assertRaisesRegex(ValueError, "between 1 and 65535"):
            run_server(Path(tempfile.gettempdir()), "streamable-http", port=70000)


if __name__ == "__main__":
    unittest.main()

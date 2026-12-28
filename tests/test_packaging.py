"""Packaging metadata, runtime dependency, coverage config, and real aiohttp discovery tests."""

import ast
import asyncio
import base64
import configparser
import importlib.metadata
import re
import sys
import tomllib
import unittest
from pathlib import Path

from pyenvisalink.alarm_panel import EnvisalinkAlarmPanel
from pyenvisalink.const import PANEL_TYPE_DSC

REPO_ROOT = Path(__file__).resolve().parent.parent


def _third_party_imports(package_dir: Path) -> set[str]:
    """Return top-level non-stdlib, non-local imports across production package modules."""
    stdlib = sys.stdlib_module_names
    found: set[str] = set()
    for path in sorted(package_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in stdlib and top != package_dir.name:
                        found.add(top)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top not in stdlib and top != package_dir.name:
                    found.add(top)
    return found


def _normalize_req_name(spec: str) -> str:
    match = re.match(r"^\s*([A-Za-z0-9._-]+)", spec)
    assert match is not None, f"Could not parse requirement name from {spec!r}"
    return match.group(1).lower().replace("_", "-")


class PackagingMetadataTests(unittest.TestCase):
    def test_pyproject_declares_runtime_dependencies_matching_code(self):
        pyproject_path = REPO_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist")
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

        project = data["project"]
        self.assertEqual(project["name"], "pyenvisalink")

        declared = {_normalize_req_name(dep) for dep in project.get("dependencies", [])}
        self.assertIn("aiohttp", declared)

        imported = _third_party_imports(REPO_ROOT / "pyenvisalink")
        self.assertIn("aiohttp", imported)
        self.assertTrue(
            imported.issubset(declared),
            f"Undeclared runtime imports: {sorted(imported - declared)}",
        )

    def test_python_minimum_and_classifiers_are_consistent(self):
        pyproject_path = REPO_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist")
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

        project = data["project"]
        self.assertEqual(project.get("requires-python"), ">=3.11")

        classifiers = project.get("classifiers", [])
        for ver in ("3.11", "3.12", "3.13"):
            self.assertIn(f"Programming Language :: Python :: {ver}", classifiers)
        self.assertNotIn("Programming Language :: Python :: 3.10", classifiers)

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Python 3.11+", readme)

        sonar = (REPO_ROOT / "sonar-project.properties").read_text(encoding="utf-8")
        self.assertIn("sonar.python.version=3.11,3.12,3.13", sonar)

        workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("['3.11', '3.12', '3.13']", workflow)

    def test_installed_distribution_metadata_declares_aiohttp_and_python_minimum(self):
        dist = importlib.metadata.distribution("pyenvisalink")
        self.assertEqual(dist.metadata["Name"], "pyenvisalink")
        self.assertEqual(dist.metadata["Requires-Python"], ">=3.11")

        req_names = {_normalize_req_name(req) for req in (dist.requires or [])}
        self.assertIn("aiohttp", req_names)

        classifiers = dist.metadata.get_all("Classifier") or []
        for ver in ("3.11", "3.12", "3.13"):
            self.assertIn(f"Programming Language :: Python :: {ver}", classifiers)
        self.assertNotIn("Programming Language :: Python :: 3.10", classifiers)

    def test_coverage_config_enforces_floor_without_production_exclusions(self):
        cfg = configparser.ConfigParser()
        cfg.read(REPO_ROOT / "setup.cfg", encoding="utf-8")

        self.assertEqual(cfg.get("coverage:run", "source"), "pyenvisalink")
        self.assertTrue(cfg.getboolean("coverage:run", "relative_files"))
        omit_entries = [
            line.strip()
            for line in cfg.get("coverage:run", "omit", fallback="").splitlines()
            if line.strip()
        ]
        # Only manual test scripts may be omitted; never production modules.
        self.assertEqual(omit_entries, ["pyenvisalink/dsc_tests/*"])

        self.assertTrue(cfg.has_section("coverage:report"))
        self.assertEqual(cfg.getfloat("coverage:report", "fail_under"), 100.0)
        self.assertFalse(cfg.has_option("coverage:report", "exclude_lines"))
        self.assertFalse(cfg.has_option("coverage:report", "exclude_also"))

        # Ensure no production module uses pragma: no cover suppressions.
        for path in sorted((REPO_ROOT / "pyenvisalink").glob("*.py")):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("pragma: no cover", source, f"Suppression found in {path.name}")

    def test_ci_entrypoint_and_sonar_workflow_preserved(self):
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertRegex(makefile, r"(?m)^ci:")

        workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("make ci", workflow)
        self.assertIn("sonar:", workflow)
        self.assertIn("SonarSource/sonarqube-scan-action@", workflow)

        sonar = (REPO_ROOT / "sonar-project.properties").read_text(encoding="utf-8")
        self.assertIn("sonar.python.coverage.reportPaths=coverage.xml", sonar)


class RealAiohttpDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_auth_compatibility(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", userName="caf\u00e9", password="p\u00e4ss")
        expected = base64.b64encode("caf\u00e9:p\u00e4ss".encode("latin1")).decode("ascii")
        self.assertEqual(panel._basic_auth_headers(), {"Authorization": "Basic " + expected})
        for username, password in ((None, "p"), ("u", None), ("u:v", "p")):
            panel._username = username
            panel._password = password
            with self.assertRaises(ValueError):
                panel._basic_auth_headers()

    async def test_discover_and_details_with_real_aiohttp(self):
        seen_auth_headers: list[str] = []

        async def handle_http(reader, writer):
            request = await reader.read(4096)
            lines = request.decode("ascii", errors="replace").splitlines()
            first_line = lines[0]
            for line in lines[1:]:
                if line.lower().startswith("authorization:"):
                    seen_auth_headers.append(line.split(":", 1)[1].strip())
            if first_line.startswith("GET /3 "):
                body = "Firmware Version: 01.14.198 MAC: 001C2A00ABCD"
            elif first_line.startswith("GET /2 "):
                body = "<TITLE>Envisalink 4</TITLE><p>Security Subsystem - DSC</p>"
            else:
                body = ""
            body_bytes = body.encode("utf-8")
            response = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body_bytes)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii") + body_bytes
            writer.write(response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_http, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        panel = EnvisalinkAlarmPanel(
            "127.0.0.1", userName="admin", password="secret", httpPort=port, connectionTimeout=5
        )
        async with server:
            result = await panel.discover()

        expected_auth = "Basic " + base64.b64encode(b"admin:secret").decode("ascii")
        self.assertEqual(seen_auth_headers, [expected_auth, expected_auth])
        self.assertEqual(result, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)
        self.assertEqual(panel.firmware_version, "01.14.198")
        self.assertEqual(panel.mac_address, "001c2a00abcd")
        self.assertEqual(panel.envisalink_version, "4")
        self.assertEqual(panel.panel_type, PANEL_TYPE_DSC)


if __name__ == "__main__":
    unittest.main()

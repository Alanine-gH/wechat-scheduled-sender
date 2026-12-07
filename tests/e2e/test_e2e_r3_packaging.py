# -*- coding: utf-8 -*-
"""R3 Packaging & Release verification tests (non-destructive + opt-in dist/release hooks)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tests.e2e import FRONTEND_DIR, REPO_ROOT, VENDOR_PYTHON
from tests.e2e.harness import _scratch_base


class TestR3Packaging(unittest.TestCase):
    def test_r3_00_e2e_package_init_exists_and_not_gitignored(self) -> None:
        init_path = os.path.join(REPO_ROOT, "tests", "e2e", "__init__.py")
        self.assertTrue(os.path.isfile(init_path), f"Missing {init_path}")
        cp = subprocess.run(
            ["git", "check-ignore", "tests/e2e/__init__.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
        )
        self.assertNotEqual(
            cp.returncode,
            0,
            f"tests/e2e/__init__.py must NOT be ignored by .gitignore (stdout={cp.stdout!r})",
        )

    def test_r3_01_package_json_excludes_tests_and_runtime_data(self) -> None:
        pkg_path = os.path.join(REPO_ROOT, "package.json")
        with open(pkg_path, "r", encoding="utf-8") as f:
            pkg = json.load(f)

        build = pkg.get("build") or {}
        files = build.get("files") or []
        extra = build.get("extraResources") or []
        all_sources = list(files) + [str(e.get("from") or "") for e in extra if isinstance(e, dict)]

        for forbidden in ("tests", "tests/", "tests/**/*", "data", "logs", "shots", "cache"):
            self.assertNotIn(forbidden, all_sources, f"package.json must not bundle {forbidden}")

        extra_froms = {e.get("from"): e.get("to") for e in extra if isinstance(e, dict)}
        self.assertEqual(extra_froms.get("temp/protected-backend"), "backend")
        self.assertEqual(extra_froms.get("frontend"), "frontend")
        self.assertEqual(extra_froms.get("vendor/python"), "python")
        self.assertEqual(extra_froms.get("docs"), "docs")

        docs_entries = [e for e in extra if isinstance(e, dict) and e.get("from") == "docs"]
        self.assertEqual(len(docs_entries), 1)
        docs_filter = docs_entries[0].get("filter") or []
        self.assertIn("使用说明-给使用者.md", docs_filter)
        for pat in docs_filter:
            self.assertTrue(
                str(pat).startswith("使用说明-给使用者."),
                f"docs filter must only bundle 使用说明-给使用者.*, got {pat!r}",
            )
            self.assertNotIn("排查记录", str(pat))
            self.assertNotIn("设计文档", str(pat))

    def test_r3_02_github_workflow_is_manual_dispatch_only(self) -> None:
        wf_path = os.path.join(REPO_ROOT, ".github", "workflows", "build-release.yml")
        self.assertTrue(os.path.isfile(wf_path), "Missing .github/workflows/build-release.yml")
        with open(wf_path, "r", encoding="utf-8") as f:
            raw = f.read()

        self.assertIn("workflow_dispatch:", raw)
        # Ensure non-commented YAML lines do not enable tag/push triggers
        active_lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertFalse(
            any(ln.startswith("push:") or ln.startswith("tags:") for ln in active_lines),
            "CI workflow must remain manual workflow_dispatch only to avoid broken tag builds",
        )

    def test_r3_03_protect_backend_dry_run_and_boot_isolation(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wcs-r3-boot-", dir=_scratch_base())
        proc = None
        try:
            pkg_root = os.path.join(tmp, "pkg")
            out_backend = os.path.join(pkg_root, "backend")
            out_frontend = os.path.join(pkg_root, "frontend")
            data_root = os.path.join(tmp, "data_root")
            os.makedirs(out_backend, exist_ok=True)
            os.makedirs(data_root, exist_ok=True)
            shutil.copytree(FRONTEND_DIR, out_frontend)

            protect_script = os.path.join(REPO_ROOT, "tools", "protect_backend.py")
            backend_src = os.path.join(REPO_ROOT, "backend")
            cp = subprocess.run(
                [VENDOR_PYTHON, protect_script, "--src", backend_src, "--out", out_backend],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
            )
            self.assertEqual(cp.returncode, 0, f"protect_backend.py failed: {cp.stderr}\n{cp.stdout}")

            produced = sorted(os.listdir(out_backend))
            self.assertEqual(produced, ["_boot.pyc", "core.bin"], f"Unexpected files in protected out: {produced}")

            # Verify tests/e2e is NOT referenced in core.bin module table by booting _boot.pyc
            token = "r3-secret-token-check"
            env = dict(os.environ)
            env["WCS_DATA_ROOT"] = data_root
            env["USERPROFILE"] = os.path.join(tmp, "home")
            env["APPDATA"] = os.path.join(tmp, "appdata")
            env["LOCALAPPDATA"] = os.path.join(tmp, "localappdata")
            for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA"):
                os.makedirs(env[k], exist_ok=True)

            proc = subprocess.Popen(
                [
                    VENDOR_PYTHON,
                    os.path.join(out_backend, "_boot.pyc"),
                    "0",
                    "--token",
                    token,
                    "--quiet",
                    "--version",
                    "2.0.6",
                ],
                cwd=data_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            port = 0
            deadline = time.monotonic() + 12.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                ln = proc.stdout.readline()
                if not ln:
                    if proc.poll() is not None:
                        err = proc.stderr.read() if proc.stderr else ""
                        self.fail(f"_boot.pyc exited early ({proc.returncode}): {err}")
                    time.sleep(0.05)
                    continue
                ln = ln.strip()
                if ln.startswith("PORT="):
                    port = int(ln.split("=", 1)[1])
                    break
            self.assertGreater(port, 0, "Failed to receive PORT= from _boot.pyc")

            # 1) Unauthenticated /api/app must return 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/app", timeout=5.0)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # 2) Authenticated /api/app must return 200 with version 2.0.6 & isolated data_root
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/app",
                headers={"X-Token": token},
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                info = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(info.get("ok"))
            self.assertEqual(info.get("version"), "2.0.6")
            self.assertEqual(os.path.normcase(info.get("data_root", "")), os.path.normcase(data_root))

            # 3) Static frontend index.html served cleanly without token
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8", "replace")
            self.assertIn("微信定时群发控制台", html)
        finally:
            if proc is not None:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=5.0,
                    )
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            for _ in range(10):
                if not os.path.exists(tmp):
                    break
                shutil.rmtree(tmp, ignore_errors=True)
                time.sleep(0.1)

    @unittest.skipUnless(
        os.environ.get("WCS_E2E_VERIFY_DIST") == "1",
        "Set WCS_E2E_VERIFY_DIST=1 after M5 build to verify dist/ artifacts",
    )
    def test_r3_04_opt_in_dist_exe_and_unpacked_resources(self) -> None:
        ver = os.environ.get("WCS_E2E_VERSION", "2.3.0").lstrip("vV")
        exe_path = os.path.join(REPO_ROOT, "dist", f"WeChatSender-{ver}-x64.exe")
        self.assertTrue(os.path.isfile(exe_path), f"Missing built installer: {exe_path}")
        self.assertGreater(os.path.getsize(exe_path), 10 * 1024 * 1024)

        unpacked_res = os.path.join(REPO_ROOT, "dist", "win-unpacked", "resources")
        unpacked_backend = os.path.join(unpacked_res, "backend")
        if os.path.isdir(unpacked_backend):
            names = set(os.listdir(unpacked_backend))
            self.assertIn("core.bin", names)
            self.assertIn("_boot.pyc", names)
            self.assertFalse(any(n.endswith(".py") for n in names), f"Plaintext .py shipped: {names}")
            self.assertFalse(os.path.exists(os.path.join(unpacked_res, "tests")))
            unpacked_docs = os.path.join(unpacked_res, "docs")
            self.assertTrue(
                os.path.isfile(os.path.join(unpacked_docs, "使用说明-给使用者.md")),
                f"Missing bundled manual in {unpacked_docs}",
            )
            doc_names = os.listdir(unpacked_docs)
            self.assertFalse(
                any(("排查记录" in n or "设计文档" in n) for n in doc_names),
                f"Internal docs must not be shipped: {doc_names}",
            )

    @unittest.skipUnless(
        os.environ.get("WCS_E2E_VERIFY_RELEASE") == "1",
        "Set WCS_E2E_VERIFY_RELEASE=1 after M5 release to verify GitHub Release asset",
    )
    def test_r3_05_opt_in_github_release_contains_exe_asset(self) -> None:
        ver = os.environ.get("WCS_E2E_VERSION", "2.3.0").lstrip("vV")
        tag = f"v{ver}"
        cp = subprocess.run(
            ["gh", "release", "view", tag, "--json", "tagName,assets"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20.0,
        )
        self.assertEqual(cp.returncode, 0, f"gh release view {tag} failed: {cp.stderr}")
        data = json.loads(cp.stdout)
        self.assertEqual(data.get("tagName"), tag)
        asset_names = [a.get("name", "") for a in (data.get("assets") or [])]
        expected_exe = f"WeChatSender-{ver}-x64.exe"
        self.assertIn(expected_exe, asset_names, f"Missing {expected_exe} in release assets: {asset_names}")


if __name__ == "__main__":
    unittest.main()

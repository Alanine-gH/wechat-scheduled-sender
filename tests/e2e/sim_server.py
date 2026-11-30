# -*- coding: utf-8 -*-
"""Subprocess launcher that boots unmodified ``backend/server.py`` under full isolation.

Reads ``WCS_E2E_CONFIG`` JSON path from env, configures isolated env vars
(``WCS_DATA_ROOT``, ``USERPROFILE``, ``APPDATA``, ``LOCALAPPDATA``, ``TEMP``, ``TMP``,
``TMPDIR``), pre-seeds ``<APPDATA>/Tencent/xwechat/config/config.json`` if configured,
installs ``sim_os`` pre-import doubles, disables real drive/registry discovery, and
invokes ``server.main(...)``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def main() -> None:
    ap = argparse.ArgumentParser(description="E2E isolated backend server launcher")
    ap.add_argument("port", nargs="?", type=int, default=0)
    ap.add_argument("--token", default="")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--version", default="2.1.0")
    args = ap.parse_args()

    cfg_path = os.environ.get("WCS_E2E_CONFIG") or ""
    if not cfg_path or not os.path.isfile(cfg_path):
        raise RuntimeError(f"Missing WCS_E2E_CONFIG file: {cfg_path!r}")
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    # 1) Isolate data root & Windows user directories BEFORE importing userdata/wechatauto
    data_root = os.path.abspath(cfg["data_root"])
    home_dir = os.path.abspath(cfg["userprofile"])
    appdata = os.path.abspath(cfg["appdata"])
    localappdata = os.path.abspath(cfg["localappdata"])
    tmp_dir = os.path.join(data_root, "tmp")
    for d in (data_root, home_dir, appdata, localappdata, tmp_dir):
        os.makedirs(d, exist_ok=True)

    os.environ["WCS_DATA_ROOT"] = data_root
    os.environ["USERPROFILE"] = home_dir
    os.environ["HOME"] = home_dir
    os.environ["APPDATA"] = appdata
    os.environ["LOCALAPPDATA"] = localappdata
    os.environ["TEMP"] = tmp_dir
    os.environ["TMP"] = tmp_dir
    os.environ["TMPDIR"] = tmp_dir

    # Seed <APPDATA>/Tencent/xwechat/config/config.json -> mock_wxdir (unless intentionally omitted)
    wxdir_path = cfg.get("wxdir") or ""
    if wxdir_path and cfg.get("write_xwechat_config", True):
        xcfg_dir = os.path.join(appdata, "Tencent", "xwechat", "config")
        os.makedirs(xcfg_dir, exist_ok=True)
        with open(os.path.join(xcfg_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"dataDir": wxdir_path}, f, ensure_ascii=False)

    # 2) Ensure repo paths are on sys.path
    e2e_dir = os.path.dirname(os.path.abspath(__file__))
    tests_dir = os.path.dirname(e2e_dir)
    repo_root = os.path.dirname(tests_dir)
    backend_dir = os.path.join(repo_root, "backend")
    for p in (repo_root, backend_dir):
        if p not in sys.path:
            sys.path.insert(0, p)

    # 3) Install simulation doubles BEFORE importing backend modules
    from tests.e2e import sim_os

    sim_os.install(cfg)

    # Configure userdata first, then patch wxdir._drives before server imports contacts
    import userdata  # noqa: E402

    userdata.configure(data_root)
    sim_os.patch_wxdir_drives()

    # 4) Import and run unmodified backend/server.py
    import server  # noqa: E402

    sim_os.patch_wxdir_drives()
    server.main(
        host="127.0.0.1",
        port=args.port,
        token=args.token,
        quiet=args.quiet,
        version=args.version,
    )


if __name__ == "__main__":
    main()

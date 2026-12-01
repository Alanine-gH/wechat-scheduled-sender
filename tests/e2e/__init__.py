# -*- coding: utf-8 -*-
"""Opaque-box E2E test suite & isolated simulation harness for wechat-scheduled-sender."""
from __future__ import annotations

import os

E2E_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(E2E_DIR))
VENDOR_PYTHON = os.path.join(REPO_ROOT, "vendor", "python", "python.exe")
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
FRONTEND_DIR = os.path.join(REPO_ROOT, "frontend")

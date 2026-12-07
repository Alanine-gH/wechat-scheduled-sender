# -*- coding: utf-8 -*-
"""R2 单元测试：integer-second settings/migration, planner, scheduler, doctor."""
from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import doctor as doctor_mod  # noqa: E402
import planner as planner_mod  # noqa: E402
import scheduler as scheduler_mod  # noqa: E402
import settings as settings_mod  # noqa: E402


class _StubCampaign:
    def compose(self, _day):
        return "主文案测试内容"

    def hook(self, _day):
        return "钩子测试内容"

    def to_dict(self):
        return {"body": "主文案测试内容", "hooks": ["钩子测试内容"]}


class TestR2SettingsAndMigration(unittest.TestCase):
    def test_defaults_and_schema_use_integer_seconds_and_preserve_minute_features(self):
        self.assertEqual(settings_mod.DEFAULTS["interval_unit"], "seconds")
        self.assertIs(type(settings_mod.DEFAULTS["interval_min"]), int)
        self.assertIs(type(settings_mod.DEFAULTS["interval_max"]), int)
        self.assertEqual(settings_mod.DEFAULTS["interval_min"], 180)
        self.assertEqual(settings_mod.DEFAULTS["interval_max"], 300)

        # Unrelated minute settings remain untouched
        self.assertEqual(settings_mod.DEFAULTS["hook_delay_minutes"], 30.0)
        self.assertEqual(settings_mod.DEFAULTS["auto_grace_minutes"], 30)

        by_key = {s["key"]: s for s in settings_mod.SCHEMA}
        self.assertNotIn("interval_unit", by_key)
        for key in ("interval_min", "interval_max"):
            spec = by_key[key]
            self.assertIn("秒", spec["label"])
            self.assertEqual(spec["min"], 1)
            self.assertEqual(spec["max"], 36000)
            self.assertEqual(spec["step"], 1)
            self.assertTrue(spec["integer"])

    def test_strict_integer_coercion_accepts_ints_and_rejects_decimals_bools_and_oob(self):
        for raw, expected in (
            (1, 1),
            (180, 180),
            (36000, 36000),
            ("5", 5),
            (" 42 ", 42),
            ("+7", 7),
            (5.0, 5),
        ):
            ok, val, err = settings_mod.coerce("interval_min", raw)
            self.assertTrue(ok, f"Expected valid for {raw!r}, got err={err!r}")
            self.assertIs(type(val), int)
            self.assertEqual(val, expected)

        for bad in (
            True,
            False,
            None,
            0,
            -1,
            36001,
            3.5,
            0.1,
            float("nan"),
            float("inf"),
            float("-inf"),
            "3.5",
            "5.0",
            "1e2",
            "1E2",
            "",
            "abc",
            "0",
            "-5",
            "36001",
        ):
            ok, val, err = settings_mod.coerce("interval_min", bad)
            self.assertFalse(ok, f"Expected rejection for {bad!r}, got val={val!r}")
            self.assertIsNone(val)
            self.assertTrue(err)

    def test_legacy_minute_config_resets_to_seconds_defaults_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Legacy file without interval_unit
            path = os.path.join(tmp, settings_mod.SETTINGS_FILE)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "interval_min": 3.5,
                        "interval_max": 6.5,
                        "retry_times": 2,
                        "hook_delay_minutes": 45.0,
                    },
                    f,
                )
            loaded = settings_mod.load(tmp)
            self.assertEqual(loaded["interval_unit"], "seconds")
            self.assertEqual(loaded["interval_min"], 180)
            self.assertEqual(loaded["interval_max"], 300)
            self.assertEqual(loaded["retry_times"], 2)
            self.assertEqual(loaded["hook_delay_minutes"], 45.0)

            # 2) Legacy file with interval_unit="minutes" and integer minute values
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "interval_unit": "minutes",
                        "interval_min": 5,
                        "interval_max": 10,
                    },
                    f,
                )
            loaded2 = settings_mod.load(tmp)
            self.assertEqual(loaded2["interval_unit"], "seconds")
            self.assertEqual(loaded2["interval_min"], 180)
            self.assertEqual(loaded2["interval_max"], 300)

            # 3) Migrated file with interval_unit="seconds" preserves valid integer seconds
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "interval_unit": "seconds",
                        "interval_min": 12,
                        "interval_max": 25,
                    },
                    f,
                )
            loaded3 = settings_mod.load(tmp)
            self.assertEqual(loaded3["interval_unit"], "seconds")
            self.assertEqual(loaded3["interval_min"], 12)
            self.assertEqual(loaded3["interval_max"], 25)

            # 4) Corrupted values inside migrated config fall back & clamp safely
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "interval_unit": "seconds",
                        "interval_min": 500,
                        "interval_max": 3.5,
                    },
                    f,
                )
            loaded4 = settings_mod.load(tmp)
            self.assertEqual(loaded4["interval_min"], 500)
            self.assertEqual(loaded4["interval_max"], 500)

    def test_save_locks_interval_unit_and_does_not_write_disk_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, settings_mod.SETTINGS_FILE)

            # 1) Invalid save on empty dir must NOT create settings.json
            r_bad_init = settings_mod.save(tmp, {"interval_min": "3.5", "retry_times": 2})
            self.assertFalse(r_bad_init["ok"])
            self.assertEqual(r_bad_init["saved"], {})
            self.assertIn("interval_min", r_bad_init["errors"])
            self.assertFalse(os.path.exists(path))

            # 2) Valid save persists interval_unit="seconds"
            r_ok = settings_mod.save(tmp, {"interval_min": 15, "interval_max": 30})
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["errors"], {})
            with open(path, "r", encoding="utf-8") as f:
                before_raw = f.read()

            # 3) Attempt to overwrite interval_unit -> rejected, disk untouched
            r_unit = settings_mod.save(tmp, {"interval_unit": "minutes", "interval_min": 20})
            self.assertFalse(r_unit["ok"])
            self.assertEqual(r_unit["saved"], {})
            self.assertIn("interval_unit", r_unit["errors"])
            self.assertEqual(r_unit["settings"]["interval_unit"], "seconds")
            with open(path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), before_raw)

            # 4) Cross-field min > max -> rejected, disk untouched
            r_inv = settings_mod.save(tmp, {"interval_min": 60, "interval_max": 20})
            self.assertFalse(r_inv["ok"])
            self.assertEqual(r_inv["saved"], {})
            self.assertTrue(r_inv["errors"])
            with open(path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), before_raw)

            # Verify persisted values remain 15..30
            cur = settings_mod.load(tmp)
            self.assertEqual(cur["interval_min"], 15)
            self.assertEqual(cur["interval_max"], 30)
            self.assertEqual(cur["interval_unit"], "seconds")


class TestR2PlannerAndScheduler(unittest.TestCase):
    def test_planner_defaults_and_integer_second_calculation(self):
        self.assertEqual(planner_mod.DEFAULT_INTERVAL_MIN, 180)
        self.assertEqual(planner_mod.DEFAULT_INTERVAL_MAX, 300)
        self.assertEqual(scheduler_mod.DEFAULT_INTERVAL_MIN, 180)
        self.assertEqual(scheduler_mod.DEFAULT_INTERVAL_MAX, 300)

        plan = planner_mod.build_plan(
            messages=["消息1", "消息2", "消息3"],
            targets=["群A", "群B", "群C"],
            seed_date="2026-12-07",
            interval_min=2,
            interval_max=4,
        )
        pairs = plan["assignments"][0]["pairs"]
        self.assertEqual(pairs[0]["delay_seconds"], 0)
        self.assertIs(type(pairs[0]["delay_seconds"]), int)
        for p in pairs[1:]:
            self.assertIs(type(p["delay_seconds"]), int)
            self.assertIn(p["delay_seconds"], (2, 3, 4))

        expected_sum = sum(p["delay_seconds"] for p in pairs)
        self.assertIs(type(plan["estimated_seconds"]), int)
        self.assertEqual(plan["estimated_seconds"], expected_sum)
        self.assertIs(type(plan["round_plans"][0]["delay_seconds"]), int)
        self.assertEqual(plan["round_plans"][0]["delay_seconds"], expected_sum)

    def test_planner_and_scheduler_reject_invalid_intervals(self):
        for bad_min, bad_max in (
            (3.5, 5),
            (2, 3.5),
            ("5.0", 10),
            ("1e2", 200),
            (0, 5),
            (-1, 5),
            (1, 36001),
            (True, 5),
            (10, 5),
        ):
            with self.assertRaises(ValueError, msg=f"build_plan should reject {(bad_min, bad_max)!r}"):
                planner_mod.build_plan(
                    messages=["hi"],
                    targets=["群A"],
                    interval_min=bad_min,
                    interval_max=bad_max,
                )
            with self.assertRaises(ValueError, msg=f"build_campaign_plan should reject {(bad_min, bad_max)!r}"):
                planner_mod.build_campaign_plan(
                    targets=["群A"],
                    campaign_obj=_StubCampaign(),
                    day=_dt.date(2026, 12, 7),
                    now=_dt.datetime(2026, 12, 7, 8, 0, 0),
                    interval_min=bad_min,
                    interval_max=bad_max,
                )
            with self.assertRaises(ValueError, msg=f"build_events should reject {(bad_min, bad_max)!r}"):
                scheduler_mod.build_events(
                    targets=["群A"],
                    campaign=_StubCampaign(),
                    day=_dt.date(2026, 12, 7),
                    now=_dt.datetime(2026, 12, 7, 8, 0, 0),
                    interval_min=bad_min,
                    interval_max=bad_max,
                )

    def test_campaign_plan_and_scheduler_use_integer_seconds_and_keep_hook_delay_minutes(self):
        day = _dt.date(2026, 12, 7)
        now = _dt.datetime(2026, 12, 7, 8, 0, 0)
        cplan = planner_mod.build_campaign_plan(
            targets=["群1", "群2", "群3"],
            campaign_obj=_StubCampaign(),
            day=day,
            start_at="20:00",
            interval_min=2,
            interval_max=3,
            hook_delay_min=30.0,
            hook_days=["mon"],
            now=now,
        )
        mains = [e for e in cplan["events"] if e["kind"] == "main"]
        hooks = [e for e in cplan["events"] if e["kind"] == "hook"]
        self.assertEqual(len(mains), 3)
        self.assertEqual(len(hooks), 3)

        t0 = _dt.datetime.fromisoformat(mains[0]["at"])
        t1 = _dt.datetime.fromisoformat(mains[1]["at"])
        t2 = _dt.datetime.fromisoformat(mains[2]["at"])
        self.assertIn((t1 - t0).total_seconds(), (2, 3))
        self.assertIn((t2 - t1).total_seconds(), (2, 3))

        h0 = _dt.datetime.fromisoformat(hooks[0]["at"])
        self.assertEqual((h0 - t0).total_seconds(), 1800)

        self.assertIs(type(cplan["span_seconds"]), int)
        self.assertIs(type(cplan["estimated_seconds"]), int)
        self.assertEqual(cplan["span_seconds"], cplan["estimated_seconds"])


class TestR2DoctorSettingsCheck(unittest.TestCase):
    def test_doctor_checks_integer_seconds_and_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_mod.save(tmp, {"interval_min": 5, "interval_max": 10})
            res_ok = doctor_mod._check_settings(tmp)
            self.assertEqual(res_ok["status"], doctor_mod.OK)

        with mock.patch.object(
            settings_mod,
            "load",
            return_value={
                "interval_min": 3.5,
                "interval_max": 10,
                "send_window_start": "08:00",
                "send_window_end": "22:00",
                "enforce_window": False,
                "hook_days": ["tue"],
                "auto_enabled": False,
                "auto_check_seconds": 60,
            },
        ):
            res_bad = doctor_mod._check_settings("unused")
            self.assertEqual(res_bad["status"], doctor_mod.WARN)
            self.assertIn("秒", res_bad["detail"])


if __name__ == "__main__":
    unittest.main()

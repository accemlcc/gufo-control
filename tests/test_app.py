import importlib.util
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "app.py"
CONFIG_TEXT = (ROOT / "config.example.yaml").read_text(encoding="utf-8")


def load_app():
    spec = importlib.util.spec_from_file_location("gufo_control_app_under_test", APP_PATH)
    module = importlib.util.module_from_spec(spec)
    original_read_text = Path.read_text

    def read_text(path, *args, **kwargs):
        if path.name == "config.yaml":
            return CONFIG_TEXT
        return original_read_text(path, *args, **kwargs)

    with mock.patch.object(Path, "read_text", new=read_text):
        spec.loader.exec_module(module)
    return module


app = load_app()

GPU_EMPTY = {
    "vram_used_gib": None,
    "vram_total_gib": None,
    "vram_pct": None,
    "gtt_used_gib": None,
    "gtt_total_gib": None,
    "gtt_pct": None,
}


class GufoControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.saved = {
            name: getattr(app, name)
            for name in ("CFG", "LOG_PATH", "JOBS_DIR", "LAST_UNITS")
        }
        self.saved_jobs = app.JOBS.copy()
        self.saved_order = list(app.JOB_ORDER)
        self.saved_active = app.ACTIVE_TARGET.copy()
        self.saved_proposals = app.PROPOSALS.copy()

        app.JOBS.clear()
        app.JOB_ORDER.clear()
        app.ACTIVE_TARGET.clear()
        app.PROPOSALS.clear()
        app.CFG = {
            "app": {"port": 8788, "host": "127.0.0.1"},
            "gufo": {
                "state_dir": str(self.root / "state"),
                "models_dir": str(self.root / "models"),
            },
            "managed": [],
            "readonly": [],
            "resources": {},
        }
        app.LOG_PATH = self.root / "control.log"
        app.JOBS_DIR = self.root / "jobs"
        app.JOBS_DIR.mkdir()
        (self.root / "state").mkdir()
        (self.root / "models").mkdir()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(app, name, value)
        app.JOBS.clear()
        app.JOBS.update(self.saved_jobs)
        app.JOB_ORDER[:] = self.saved_order
        app.ACTIVE_TARGET.clear()
        app.ACTIVE_TARGET.update(self.saved_active)
        app.PROPOSALS.clear()
        app.PROPOSALS.update(self.saved_proposals)

    def _load_preflight(self, port_result):
        entry = {
            "id": "m",
            "label": "m",
            "unit": "gufo-m.service",
            "kind": "direct",
            "bin": "/bin/true",
            "args": [],
            "port": 8101,
            "script_stops": [],
            "side_effects": [],
            "resident_gib": 1,
            "resident_estimated": False,
        }
        with (
            mock.patch.object(app, "managed_by_id", return_value=entry),
            mock.patch.object(
                app,
                "unit_state",
                return_value={"LoadState": "loaded", "ActiveState": "inactive", "SubState": ""},
            ),
            mock.patch.object(app, "port_map", return_value=port_result),
            mock.patch.object(app, "_discovered_units", return_value=[]),
            mock.patch.object(app, "all_managed", return_value=[entry]),
            mock.patch.object(app, "_headroom_check", return_value=([], [])),
            mock.patch.object(app, "gpu_mem", return_value=GPU_EMPTY),
            mock.patch.object(app.os, "access", return_value=True),
        ):
            return app.preflight("load", "m")

    def _status(self, discovered, releases=None):
        caches = {
            "versions": ({}, False),
            "models": ({}, False),
            "extensions": ({}, False),
            "releases": (releases or {}, False),
            "disk": ({}, False),
            "discovered_units": (discovered, True),
        }
        with (
            mock.patch.object(app, "cached", side_effect=lambda key, ttl, fn: caches[key]),
            mock.patch.object(app, "all_managed", return_value=[]),
            mock.patch.object(app, "mem_info", return_value=None),
            mock.patch.object(app, "gpu_mem", return_value=GPU_EMPTY),
            mock.patch.object(app, "port_map", return_value=({}, None)),
            mock.patch.object(app, "gpu_busy_pct", return_value=(None, None)),
        ):
            return app.build_status()

    def _proposal(self, path, old, new):
        pid = "proposal"
        app.PROPOSALS[pid] = {
            "ts_epoch": time.time(),
            "kind": "config",
            "path": str(path),
            "old": old,
            "new": new,
            "reason": "",
            "used": False,
        }
        return pid

    def test_active_load_is_marked_noop(self):
        entry = {"id": "m", "unit": "gufo-m.service", "label": "m"}
        with (
            mock.patch.object(app, "managed_by_id", return_value=entry),
            mock.patch.object(
                app,
                "unit_state",
                return_value={"ActiveState": "active", "SubState": "running"},
            ),
            mock.patch.object(app, "port_map", return_value=({}, None)),
        ):
            pre = app.preflight("load", "m")
        self.assertTrue(pre["ok"])
        self.assertTrue(pre["noop"])

    def test_installed_model_is_marked_noop(self):
        rows = {"rows": [{"id": "m", "status": "installed"}]}
        with mock.patch.object(app, "cached", return_value=(rows, False)):
            pre = app.preflight("install_model", "m")
        self.assertTrue(pre["ok"])
        self.assertTrue(pre["noop"])

    def test_installed_extension_is_marked_noop(self):
        rows = {"rows": [{"name": "e", "installed": True, "version": "1.0"}]}
        with mock.patch.object(app, "cached", return_value=(rows, False)):
            pre = app.preflight("install_extension", "e")
        self.assertTrue(pre["ok"])
        self.assertTrue(pre["noop"])

    def test_noop_runner_does_not_execute_action(self):
        jid = "noop-job"
        app.JOBS[jid] = {
            "id": jid,
            "noop": True,
            "log": str(self.root / "noop.log"),
            "state": "queued",
        }
        app.ACTIVE_TARGET["target"] = jid
        with (
            mock.patch.object(app, "managed_by_id") as managed,
            mock.patch.object(app, "_step") as step,
        ):
            app._job_runner(jid, "load", "target")
        self.assertEqual(app.JOBS[jid]["state"], "done")
        managed.assert_not_called()
        step.assert_not_called()

    def test_port_with_unknown_pid_is_blocked(self):
        pre = self._load_preflight(({8101: {"pid": None, "proc": None}}, None))
        self.assertFalse(pre["ok"])
        self.assertIn("port", {item["code"] for item in pre["blocking"]})

    def test_port_scan_failure_is_blocked(self):
        pre = self._load_preflight(({}, "ss unavailable"))
        self.assertFalse(pre["ok"])
        self.assertIn("port-scan", {item["code"] for item in pre["blocking"]})

    def test_status_handles_initial_discovered_units_cache(self):
        status = self._status(None)
        self.assertEqual(status["units"], [])

    def test_status_exposes_release_error(self):
        status = self._status([], {"error": "offline", "releases": []})
        self.assertEqual(status["gufo"]["release_error"], "offline")

    def test_invalid_config_proposal_is_rejected_without_write(self):
        path = self.root / "config.yaml"
        original = "resources:\n  headroom_factor: 1.2\n"
        path.write_text(original, encoding="utf-8")
        pid = self._proposal(path, "headroom_factor: 1.2", 'headroom_factor: "abc"')
        with mock.patch.object(app, "reload_config") as reload_config:
            result = app.apply_proposal(pid, "en")
        self.assertFalse(result["ok"])
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        reload_config.assert_not_called()

    def test_valid_config_proposal_is_applied_with_backup(self):
        path = self.root / "config.yaml"
        original = "resources:\n  headroom_factor: 1.2\n"
        updated = "resources:\n  headroom_factor: 1.3\n"
        path.write_text(original, encoding="utf-8")
        pid = self._proposal(path, "headroom_factor: 1.2", "headroom_factor: 1.3")
        with mock.patch.object(app, "reload_config"), mock.patch.object(app, "log"):
            result = app.apply_proposal(pid, "en")
        self.assertTrue(result["ok"])
        self.assertEqual(path.read_text(encoding="utf-8"), updated)
        self.assertEqual(len(list(self.root.glob("config.yaml.bak-*"))), 1)

    def test_reload_config_does_not_partially_apply_invalid_values(self):
        old_cfg = app.CFG
        with mock.patch.object(
            app, "load_config", return_value={"resources": {"headroom_factor": "abc"}}
        ):
            with self.assertRaises(ValueError):
                app.reload_config()
        self.assertIs(app.CFG, old_cfg)

    def test_tail_returns_requested_lines_from_large_file(self):
        path = self.root / "large.log"
        path.write_text("".join(f"line-{i}\n" for i in range(2000)), encoding="utf-8")
        self.assertEqual(
            app._tail(str(path), 3),
            "line-1997\nline-1998\nline-1999\n",
        )


if __name__ == "__main__":
    unittest.main()

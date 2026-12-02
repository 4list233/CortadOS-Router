"""#82: the S1 token rotation covers every place the token is read, on throwaway homes only (no launchctl, no ssh)."""
from __future__ import annotations

import importlib.util
import io
import plistlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rotate_s1_token.py"
OLD, NEW, OTHER = "old-" + "a" * 40, "new-" + "b" * 40, "gate-" + "c" * 40


def load():
    spec = importlib.util.spec_from_file_location("rotate_s1_token", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RotationBase(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.agents = self.home / "Library/LaunchAgents"
        self.conf = self.home / ".config/cortados"
        self.train = self.home / "cortados/train/data/train-config.env"
        self.provider_env = self.home / ".cortados/provider.env"
        for d in (self.agents, self.conf, self.train.parent, self.provider_env.parent):
            d.mkdir(parents=True)
        self.new_file = self.put(Path(tmp.name) / "new-token", NEW + "\n")
        self.old_file = self.put(Path(tmp.name) / "old-token", OLD + "\n")

    def put(self, path, text):
        path.write_text(text)
        path.chmod(0o600)
        return path

    def plist(self, label, token=OLD, key="CORTADOS_S1_TOKEN"):
        env = {"CORTADOS_S1_URL": "http://192.0.2.1:8431"}
        if token:
            env[key] = token
        path = self.agents / f"{label}.plist"
        path.write_bytes(plistlib.dumps({"Label": label, "EnvironmentVariables": env}))
        path.chmod(0o600)
        return path

    def studio(self):
        self.scorer = self.plist("com.cortados.s1-scorer")
        self.continuous = self.plist("com.cortados.s1-continuous")
        self.put(self.train, f"# teacher\nCORTADOS_S1_RUN=x\nexport CORTADOS_S1_TOKEN='{OLD}'\nA=b\n")

    def air(self):
        self.put(self.provider_env, f"A=1\nCORTADOS_S1_TOKEN={OLD}\nB=2\n")

    def run_main(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                rc = self.mod.main([*map(str, args), "--home", str(self.home)])
            except SystemExit as exc:
                rc = exc.code
        text = out.getvalue()
        for secret in (OLD, NEW, OTHER):
            self.assertNotIn(secret, text, "a token reached the output")
        return rc, text

    def snapshot(self):
        return {p: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                for p in self.home.rglob("*") if p.is_file()}

    def apply(self, host, *extra):
        return self.run_main(host, "--new-token-file", self.new_file, "--apply", "--owner-present", *extra)

    def token(self, path):
        return plistlib.loads(path.read_bytes())["EnvironmentVariables"]["CORTADOS_S1_TOKEN"]


class Coverage(RotationBase):
    def test_dry_run_lists_every_place_and_changes_nothing(self):
        self.studio()
        self.put(self.conf / "local-gate-token", OTHER)
        before = self.snapshot()
        rc, out = self.run_main("studio")
        self.assertEqual(rc, 0, out)
        for name in ("com.cortados.s1-scorer.plist", "com.cortados.s1-continuous.plist", "train-config.env",
                     "provider.env", "local-gate-token"):
            self.assertIn(name, out)
        self.assertIn("dry run", out)
        self.assertEqual(self.snapshot(), before)

    def test_apply_studio_covers_both_plists_and_train_config(self):
        self.studio()
        rc, out = self.apply("studio")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.token(self.scorer), NEW)
        self.assertEqual(self.token(self.continuous), NEW)
        self.assertEqual(self.train.read_text(),
                         f"# teacher\nCORTADOS_S1_RUN=x\nexport CORTADOS_S1_TOKEN='{NEW}'\nA=b\n")
        self.assertEqual(self.scorer.stat().st_mode & 0o777, 0o600)

    def test_apply_air_provider_env_and_rerun_is_idempotent(self):
        self.air()
        self.assertEqual(self.apply("air")[0], 0)
        self.assertEqual(self.provider_env.read_text(), f"A=1\nCORTADOS_S1_TOKEN={NEW}\nB=2\n")
        before = self.snapshot()
        rc, out = self.apply("air", "--old-token-file", self.old_file)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.snapshot(), before)

    def test_gate_file_changes_only_when_it_holds_the_s1_token(self):
        self.air()
        same = self.put(self.conf / "local-gate-token", OLD + "\n")
        other = self.put(self.conf / "pc-gate-token", OTHER + "\n")
        self.assertEqual(self.apply("air")[0], 0)
        self.assertEqual(same.read_text(), NEW + "\n")
        self.assertEqual(other.read_text(), OTHER + "\n")

    def test_legacy_name_is_covered(self):
        self.studio()
        p = self.plist("com.cortados.provider", key="WANGCAI_S1_TOKEN")
        self.assertEqual(self.apply("studio")[0], 0)
        self.assertEqual(plistlib.loads(p.read_bytes())["EnvironmentVariables"]["WANGCAI_S1_TOKEN"], NEW)

    def test_pro_needs_the_old_token_named(self):
        self.put(self.conf / "local-gate-token", OLD + "\n")
        self.assertEqual(self.apply("pro")[0], 2)
        rc, out = self.apply("pro", "--old-token-file", self.old_file)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.conf / "local-gate-token").read_text(), NEW + "\n")


class Refusals(RotationBase):
    def refused(self, host="studio", *extra):
        before = self.snapshot()
        rc, out = self.apply(host, *extra)
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.snapshot(), before)
        return out

    def test_missing_continuous_plist_refuses(self):
        self.studio()
        self.continuous.unlink()
        self.assertIn("s1-continuous", self.refused())

    def test_missing_train_config_refuses(self):
        self.studio()
        self.train.unlink()
        self.assertIn("train-config.env", self.refused())

    def test_continuous_plist_on_another_token_refuses(self):
        self.studio()
        self.plist("com.cortados.s1-continuous", token=OTHER)
        self.assertIn("different", self.refused())

    def test_unlisted_holder_refuses(self):
        self.studio()
        p = self.agents / "com.example.unlisted.plist"
        p.write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": ["run", f"--t={OLD}"]}))
        self.assertIn("com.example.unlisted.plist", self.refused())

    def test_backups_are_reported_not_changed(self):
        self.air()
        bak = self.put(self.provider_env.with_name("provider.env.bak-2026"), f"CORTADOS_S1_TOKEN={OLD}\n")
        rc, out = self.apply("air")
        self.assertEqual(rc, 0, out)
        self.assertIn("provider.env.bak-2026", out)
        self.assertIn(OLD, bak.read_text())

    def test_bad_env_lines_refuse(self):
        for text in (f"CORTADOS_S1_TOKEN={OLD}\nCORTADOS_S1_TOKEN={OLD}\n", "CORTADOS_S1_TOKEN=$(cat x)\n",
                     f"A=1; CORTADOS_S1_TOKEN={OLD}\n"):
            with self.subTest(text=text.replace(OLD, "T")):
                self.put(self.provider_env, text)
                self.refused("air")

    def test_symlink_refuses(self):
        self.air()
        real = self.provider_env.rename(self.provider_env.with_name("real.env"))
        self.provider_env.symlink_to(real)
        self.refused("air")

    def test_apply_needs_owner_and_a_private_strong_new_token(self):
        self.air()
        self.assertEqual(self.run_main("air", "--new-token-file", self.new_file, "--apply")[0], 2)
        self.assertEqual(self.run_main("air", "--apply", "--owner-present")[0], 2)
        self.new_file.chmod(0o644)
        self.refused("air")
        self.put(self.new_file, "short")
        self.refused("air")
        self.put(self.new_file, OLD)
        self.refused("air")

    def test_failed_write_restores_every_place(self):
        self.studio()
        before = {p: v[0] for p, v in self.snapshot().items()}
        real, calls = self.mod.write_private, []

        def failing(path, data, *mode):
            calls.append(path)
            if len(calls) == 3:
                raise OSError("disk full")
            return real(path, data, *mode)
        with mock.patch.object(self.mod, "write_private", failing):
            rc, out = self.apply("studio")
        self.assertEqual(rc, 1, out)
        self.assertEqual({p: v[0] for p, v in self.snapshot().items()}, before)

    def test_concurrent_edit_is_never_overwritten(self):
        self.studio()
        real = self.mod.write_private

        def racing(path, data, *mode):
            if Path(path) == self.scorer and not self.train.read_text().endswith("X=1\n"):
                self.put(self.train, self.train.read_text() + "X=1\n")
            return real(path, data, *mode)
        with mock.patch.object(self.mod, "write_private", racing):
            rc, _ = self.apply("studio")
        self.assertEqual(rc, 1)
        self.assertEqual(self.token(self.scorer), OLD)
        self.assertTrue(self.train.read_text().endswith("X=1\n"))


if __name__ == "__main__":
    unittest.main()

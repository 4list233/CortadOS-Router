"""#52: provider log rotation, router.db sync and the read-only leftovers audit. Temp dirs and a fake rsync only."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import plistlib
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("air_housekeeping", ROOT / "scripts" / "air_housekeeping.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = self.mod.main([str(a) for a in args])
        return rc, out.getvalue()


class RotateLog(Base):
    def setUp(self):
        super().setUp()
        self.log = self.dir / "provider.out"

    def rotate(self, *extra):
        return self.main("rotate-log", "--log", self.log, "--max-bytes", 10, "--keep", 2, *extra)

    def test_dry_run_and_small_log_change_nothing(self):
        self.log.write_text("x" * 50)
        rc, out = self.rotate()
        self.assertEqual((rc, self.log.stat().st_size, len(list(self.dir.iterdir()))), (0, 50, 1))
        self.assertIn("dry run", out)
        self.log.write_text("small")
        self.assertEqual(self.rotate("--apply")[0], 0)
        self.assertEqual(self.log.read_text(), "small")

    def test_a_live_append_writer_keeps_writing_to_the_same_file(self):
        with open(self.log, "ab", buffering=0) as writer:            # launchd opens StandardOutPath O_APPEND
            for n in (b"1", b"2", b"3"):
                writer.write(n * 20)
                self.assertEqual(self.rotate("--apply")[0], 0)
            writer.write(b"after")
        self.assertEqual(self.log.read_bytes(), b"after")
        self.assertEqual(Path(f"{self.log}.1").read_bytes(), b"3" * 20)
        self.assertEqual(Path(f"{self.log}.2").read_bytes(), b"2" * 20)
        self.assertFalse(Path(f"{self.log}.3").exists())
        self.assertEqual(Path(f"{self.log}.1").stat().st_mode & 0o777, 0o600)

    def test_lines_written_during_the_copy_are_kept(self):
        self.log.write_bytes(b"a" * 30)
        real = os.fsync

        def late(fd):
            real(fd)
            if not getattr(self, "done", False):
                self.done = True
                with open(self.log, "ab") as f:
                    f.write(b"late line")
        with mock.patch.object(self.mod.os, "fsync", late):
            self.assertEqual(self.rotate("--apply")[0], 0)
        self.assertEqual(Path(f"{self.log}.1").read_bytes(), b"a" * 30 + b"late line")

    def test_failed_copy_leaves_the_log_and_archives(self):
        self.log.write_bytes(b"a" * 30)
        Path(f"{self.log}.1").write_text("older")
        with mock.patch.object(self.mod.os, "fsync", side_effect=OSError("disk full")):
            self.assertEqual(self.rotate("--apply")[0], 1)
        self.assertEqual(self.log.read_bytes(), b"a" * 30)
        self.assertEqual(Path(f"{self.log}.1").read_text(), "older")
        self.assertEqual(len(list(self.dir.iterdir())), 2)

    def test_symlink_missing_and_bad_limits_refused(self):
        real = self.dir / "real"
        real.write_bytes(b"a" * 30)
        self.log.symlink_to(real)
        self.assertEqual(self.rotate("--apply")[0], 1)
        self.assertEqual(real.stat().st_size, 30)
        self.log.unlink()
        self.assertEqual(self.rotate("--apply")[0], 1)
        for bad in (["--keep", 0], ["--max-bytes", 0]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.mod.main(["rotate-log", "--log", str(self.log), *map(str, bad)])


class SyncDb(Base):
    def setUp(self):
        super().setUp()
        self.db, self.snap = self.dir / "router.db", self.dir / "snap.db"
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("create table routes (id integer)")
            c.execute("insert into routes values (7)")
            c.commit()

    def sync(self, *extra, dest="studio:cortados/air-router.db"):
        return self.main("sync-db", "--source", self.db, "--snapshot", self.snap, "--dest", dest, *extra)

    def test_dry_run_runs_nothing(self):
        with mock.patch.object(self.mod.subprocess, "run") as run:
            self.assertEqual(self.sync()[0], 0)
        run.assert_not_called()
        self.assertFalse(self.snap.exists())

    def test_apply_sends_a_consistent_private_snapshot(self):
        def fake(argv, **kw):
            with contextlib.closing(sqlite3.connect(argv[-2])) as c:
                self.assertEqual(c.execute("select id from routes").fetchall(), [(7,)])
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(self.mod.subprocess, "run", side_effect=fake) as run:
            rc, out = self.sync("--apply")
        self.assertEqual(rc, 0, out)
        argv = run.call_args.args[0]
        self.assertEqual((argv[0], argv[-1]), ("/usr/bin/rsync", "studio:cortados/air-router.db"))
        self.assertIn("BatchMode=yes", " ".join(argv))
        self.assertNotIn("--inplace", argv)
        self.assertTrue(run.call_args.kwargs["timeout"])
        self.assertEqual(self.snap.stat().st_mode & 0o777, 0o600)

    def test_failures_are_loud_and_send_nothing_wrong(self):
        with mock.patch.object(self.mod.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 23, "", "x")):
            self.assertEqual(self.sync("--apply")[0], 1)
        with mock.patch.object(self.mod.subprocess, "run") as run:
            self.db.write_bytes(b"not a database" * 100)
            self.assertEqual(self.sync("--apply")[0], 1)
            self.db.unlink()
            self.assertEqual(self.sync("--apply")[0], 1)
            run.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_unsafe_destination_refused(self):
        for dest in ("-oProxyCommand=x:y", "studio", "studio:../x", "studio:a b", "studio:$(x)", "studio:x;y"):
            with self.subTest(dest=dest), mock.patch.object(self.mod.subprocess, "run") as run:
                with self.assertRaises(SystemExit):
                    self.main("sync-db", "--source", self.db, "--snapshot", self.snap, f"--dest={dest}", "--apply")
                run.assert_not_called()

    def test_snapshot_never_overwrites_the_source(self):
        before = self.db.read_bytes()
        self.snap = self.db
        self.assertEqual(self.sync("--apply")[0], 1)
        self.assertEqual(self.db.read_bytes(), before)


class AuditAndJobs(Base):
    def test_audit_names_leftovers_and_deletes_nothing(self):
        cache = self.dir / ".cache/huggingface"
        cache.mkdir(parents=True)
        (cache / "blob").write_bytes(b"x" * 10)
        (self.dir / "cortados-router/.venv-mlx").mkdir(parents=True)
        rc, out = self.main("audit", "--home", self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("huggingface", out)
        self.assertIn(".venv-mlx", out)
        self.assertTrue((cache / "blob").exists())

    def test_audit_clean(self):
        self.assertEqual(self.main("audit", "--home", self.dir)[0], 0)

    def test_templates_call_real_subcommands_on_a_schedule(self):
        for label, sub in (("provider-log-rotate", "rotate-log"), ("router-db-sync", "sync-db")):
            p = plistlib.loads((ROOT / f"integrations/launchd/com.cortados.{label}.plist").read_bytes())
            args = p["ProgramArguments"]
            self.assertEqual(p["Label"], f"com.cortados.{label}")
            self.assertTrue(args[2].endswith("/scripts/air_housekeeping.py"))
            self.assertEqual(args[3], sub)
            self.assertIn("--apply", args)
            self.assertTrue(p.get("StartInterval") or p.get("StartCalendarInterval"))
            self.mod.parser().parse_args([a.replace("__STUDIO_DEST__", "studio:air.db") for a in args[3:]])


if __name__ == "__main__":
    unittest.main()

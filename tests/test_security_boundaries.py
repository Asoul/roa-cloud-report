import errno
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import tower
import tower_agent as agent
import tower_security as security
import tower_unpack as unpack


class SecurityBoundaries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def archive(self, *items):
        path = self.root / "fixture.tar"
        with tarfile.open(path, "w") as archive:
            for member, data in items:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return path

    def test_debian_hardlinks_use_a_regular_staged_source(self):
        root = self.root / "debs"
        link = tarfile.TarInfo("usr/bin/other")
        link.type, link.linkname = tarfile.LNKTYPE, "bin/tool"
        fixture = self.archive((tarfile.TarInfo("bin/tool"), b"tool"), (link, b""))
        popen = subprocess.Popen
        with mock.patch.object(subprocess, "Popen", side_effect=lambda argv, **kw: popen(["/bin/cat", str(fixture)], **kw)):
            unpack.deb(fixture, root, unpack.Budget())
            self.assertTrue((root / "usr/bin/tool").samefile(root / "usr/bin/other"))
            (root / "usr/bin/alias").symlink_to("tool")
            link.linkname = "bin/alias"
            self.archive((link, b""))
            with self.assertRaises(tarfile.TarError):
                unpack.deb(fixture, root, unpack.Budget())

    def test_only_bwrap_binds_the_merged_usr(self):
        tools = self.root / "tools" / "kit"
        (tools / "debs/usr").mkdir(parents=True)
        (tools / ".merged-usr").mkdir()
        repo = self.root / "work/job/src/project"
        repo.mkdir(parents=True)
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(os, "access", return_value=True):
            cmd, _ = security.job_command(self.root, repo, ["/bin/true"], {}, tools)
        before, after = cmd[:cmd.index("/usr/bin/bwrap")], cmd[cmd.index("/usr/bin/bwrap"):]
        merged = str(tools / ".merged-usr")
        self.assertIn(merged, before)
        self.assertIn('"$1" && shift 2', before[before.index("-c") + 1])
        self.assertIn(["--ro-bind", merged, "/usr"], [after[i:i+3] for i in range(len(after))])
        fixture = self.archive((tarfile.TarInfo("python/bin/python"), b""), (tarfile.TarInfo("sibling"), b""))
        with self.assertRaises(OSError):
            unpack.runtime(fixture, tools, "python", unpack.Budget())
        self.assertFalse((tools / "sibling").exists())

    @unittest.skipUnless(sys.platform == "linux" and os.access("/usr/bin/bwrap", os.X_OK), "requires Linux mount namespaces and bubblewrap")
    def test_linux_job_reads_the_merged_usr(self):
        home = self.root
        tools = home / "tools/kit"
        lower = tools / "debs/usr/share"
        lower.mkdir(parents=True)
        (tools / ".merged-usr").mkdir()
        name = "tower-fixture-" + home.name
        (lower / name).write_text("ready")
        repo = home / "work/job/src/project"
        repo.mkdir(parents=True)
        cmd, env = security.job_command(home, repo, ["/bin/cat", f"/usr/share/{name}"], {}, tools)
        self.assertEqual(b"ready", subprocess.check_output(cmd, env=env, timeout=20))
        self.assertFalse((Path("/usr/share") / name).exists())

    def test_completion_preserves_the_ticket_seen_before_locking(self):
        first = {"id": "one", "lease": "first", "attempt": 1}
        for changed in ({"id": "two"}, {"lease": "second"}, {"attempt": 2}):
            with self.subTest(changed=changed), mock.patch.object(agent, "T", tower), \
                    mock.patch.object(agent, "agent_current", side_effect=[first, {**first, **changed}]), \
                    mock.patch.object(agent, "agent_dir", return_value=self.root), mock.patch.object(tower, "submit") as submit:
                self.assertEqual(1, agent.agent_done(["--gave-up", "old reason"]))
                submit.assert_not_called()

    def test_output_budget_and_oversized_handoff(self):
        cmd = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'example')"]
        self.assertEqual(b"example", security.bounded_run(cmd, limit=7, timeout=5).stdout)
        self.assertEqual("example", security.bounded_run(cmd, limit=7, timeout=5, text=True).stdout)
        with self.assertRaises(security.OutputLimit):
            security.bounded_run(cmd, limit=6, timeout=5)
        cur = {"id": "one", "lease": "first", "kind": "code", "repo": str(self.root)}
        with mock.patch.object(agent, "T", tower), mock.patch.object(agent, "agent_dir", return_value=self.root), \
                mock.patch.object(agent, "agent_current", return_value=cur), mock.patch.object(tower, "log"), \
                mock.patch.object(agent, "_pack_code", side_effect=security.OutputLimit("limit")), \
                mock.patch.object(agent, "save_current") as save, mock.patch.object(tower, "submit") as submit:
            self.assertFalse(agent.handoff_before_expiry(cur))
            save.assert_called_once_with({"handoff_at": None}, cur)
            submit.assert_not_called()

    def test_lease_renews_while_handoff_is_busy(self):
        cur = {"id": "one", "lease": "first", "claimed_at": time.time(), "handoff_at": time.time() - 1}
        renewed = threading.Event()

        def heartbeat(*args, **kwargs):
            if threading.current_thread() is not threading.main_thread():
                renewed.set()
            return 200, {"lease_until": time.time() + 30}

        def handoff(ticket):
            self.assertTrue(renewed.wait(3))
            return True

        with mock.patch.object(agent, "T", tower), mock.patch.object(agent, "agent_dir", return_value=self.root), \
                mock.patch.object(agent, "agent_current", return_value=cur), mock.patch.object(agent, "save_current"), \
                mock.patch.object(agent, "halted"), mock.patch.object(tower, "call_json", side_effect=heartbeat), \
                mock.patch.object(tower, "HEARTBEAT_SECONDS", .01), mock.patch.object(agent, "handoff_before_expiry", handoff):
            self.assertEqual(0, agent.agent_beat())

    def test_staging_lock_is_shared_across_preparations(self):
        started, acquired = threading.Event(), threading.Event()

        def stage():
            started.set()
            with unpack.staging_lock():
                acquired.set()

        with unpack.staging_lock():
            thread = threading.Thread(target=stage)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(acquired.wait(.05))
        thread.join(2)
        self.assertTrue(acquired.is_set())

    def test_download_child_gets_the_physical_file_limit(self):
        cmd = [sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])"]
        self.assertEqual(b"128", subprocess.check_output(unpack.limited_download(cmd, 128)).strip())

    def test_tar_and_wheel_charge_missing_ancestors(self):
        name = "one/two/file"
        fixture = self.archive((tarfile.TarInfo(name), b"x"))
        wheel = self.root / "demo.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(name, "x")
        for kind in ("tar", "wheel"):
            for limit in (2, 3):
                with self.subTest(kind=kind, limit=limit), mock.patch.object(unpack, "UNPACK_FILES", limit):
                    dest = self.root / f"{kind}-{limit}"
                    dest.mkdir()
                    budget = unpack.Budget()
                    def extract():
                        if kind == "tar":
                            unpack.snapshot(fixture, dest, budget, ValueError)
                        else:
                            unpack.wheel(wheel, dest, budget)
                    if limit == 3:
                        extract()
                        self.assertEqual(b"x", (dest / name).read_bytes())
                    else:
                        with self.assertRaises((ValueError, unpack.UnpackLimit)):
                            extract()
                        self.assertEqual([], list(dest.iterdir()))

    def test_sparse_file_accounts_for_its_logical_size(self):
        member = tarfile.TarInfo("sparse")
        member.pax_headers = {"GNU.sparse.map": "4,3", "GNU.sparse.size": "9"}
        fixture = self.archive((member, b"abc"))
        dest = self.root / "out"
        budget = unpack.Budget()
        unpack.snapshot(fixture, dest, budget, ValueError)
        self.assertEqual(b"\0" * 4 + b"abc\0\0", (dest / "sparse").read_bytes())
        self.assertEqual(unpack.UNPACK_BYTES - 9, budget.bytes)

    def test_reserve_checked_before_creating_an_archive_file(self):
        fixture = self.archive((tarfile.TarInfo("item"), b"x" * 8192))
        dest = self.root / "out"
        dest.mkdir()
        with mock.patch.object(unpack.shutil, "disk_usage", return_value=mock.Mock(free=unpack.DISK_FREE + 4096)):
            with self.assertRaises(OSError) as caught:
                unpack.snapshot(fixture, dest, unpack.Budget(), ValueError)
        self.assertEqual(errno.ENOSPC, caught.exception.errno)
        self.assertFalse((dest / "item").exists())


if __name__ == "__main__":
    unittest.main()

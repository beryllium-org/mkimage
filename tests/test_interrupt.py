import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKER_EXIT = 23


_CHILD_WORKER = textwrap.dedent(
    r"""
    import json
    import os
    import signal
    import sys
    import tempfile
    from pathlib import Path
    from unittest import mock

    from mkimg.runtime import Runtime, RuntimeInterrupted

    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        config, work, out = base / "config", base / "work", base / "out"
        config.mkdir()
        work.mkdir(mode=0o700)
        out.mkdir(mode=0o700)
        pid_file = base / "child.pid"
        child_code = (
            "import os, signal, subprocess, sys, time; from pathlib import Path; "
            "descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()) + ' ' + str(descendant.pid)); "
            "signal.signal(signal.SIGTERM, lambda *_: (descendant.wait(), sys.exit(0))); "
            "print('CHILD_PID=' + str(os.getpid()) + ' DESCENDANT_PID=' + str(descendant.pid), flush=True); "
            "time.sleep(60)"
        )
        ctx = None
        try:
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                with Runtime(config, work, out, object(), "2026-01-01") as ctx:
                    run_dir = ctx.run_dir
                    ctx.run([sys.executable, "-c", child_code])
        except RuntimeInterrupted as interrupted:
            process_ids = [int(value) for value in pid_file.read_text().split()]
            process_states = []
            for process_id in process_ids:
                try:
                    os.kill(process_id, 0)
                    process_states.append(True)
                except ProcessLookupError:
                    process_states.append(False)
            result = {
                "signum": interrupted.signum,
                "child_alive": process_states[0],
                "descendant_alive": process_states[1],
                "poisoned": ctx.poisoned,
                "run_dir_retained": run_dir.exists(),
                "published_entries": sorted(path.name for path in out.iterdir()),
            }
            print("RESULT " + json.dumps(result), flush=True)
            sys.exit(23)
        raise SystemExit("child command returned without an interruption")
    """
)


_MOUNT_WORKER = textwrap.dedent(
    r"""
    import json
    import os
    import signal
    import subprocess
    import sys
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    from unittest import mock

    import mkimg.runtime as runtime_module
    from mkimg.runtime import Runtime, RuntimeInterrupted

    class FakeVolume:
        def __init__(self, name, fd, events):
            self.name = name
            self.fd = fd
            self.events = events

        def close(self):
            if self.fd >= 0:
                os.close(self.fd)
                self.fd = -1
                self.events.append("close:" + self.name)

    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        config, work, out = base / "config", base / "work", base / "out"
        config.mkdir()
        work.mkdir(mode=0o700)
        out.mkdir(mode=0o700)
        pid_file = base / "mount-child.pid"
        events = []
        records = []
        profile = SimpleNamespace(fs="ext4", boot_fs="vfat")
        real_popen = subprocess.Popen

        def fake_popen(command, **kwargs):
            if command[0] == "mount":
                target = Path(command[-1])
                records.append(runtime_module.MountInfo(
                    mount_id=42, parent_id=41, device="0:42", root=Path("/"),
                    mountpoint=target, options="rw", filesystem="vfat",
                    source="/dev/mock-boot", super_options="rw",
                ))
                events.append("mount-start:42")
                child_code = (
                    "import os, signal, subprocess, sys, time; from pathlib import Path; "
                    "descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                    f"Path({str(pid_file)!r}).write_text(str(os.getpid()) + ' ' + str(descendant.pid)); "
                    "signal.signal(signal.SIGTERM, lambda *_: (descendant.wait(), sys.exit(0))); "
                    "print('CHILD_PID=' + str(os.getpid()) + ' DESCENDANT_PID=' + str(descendant.pid), flush=True); "
                    "time.sleep(60)"
                )
                return real_popen([sys.executable, "-c", child_code], **kwargs)
            if command[0] == "umount":
                target = Path(command[-1])
                matches = [record for record in records if record.mountpoint == target]
                if len(matches) != 1:
                    raise AssertionError("mock umount did not match one registered mount")
                record = matches[0]
                records.remove(record)
                events.append("unmount:" + str(record.mount_id))
                return real_popen([sys.executable, "-c", "pass"], **kwargs)
            raise AssertionError("unexpected runtime command: " + repr(command))

        ctx = None
        run_dir = None
        try:
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                ctx = Runtime(config, work, out, profile, "2026-01-01")
                with (
                    mock.patch.object(ctx, "_read_mountinfo", side_effect=lambda: tuple(records)),
                    mock.patch.object(ctx, "device", side_effect=lambda role: "/dev/mock-" + role),
                    mock.patch.object(runtime_module.subprocess, "Popen", side_effect=fake_popen),
                ):
                    with ctx:
                        run_dir = ctx.run_dir
                        foreign_mount = runtime_module.MountInfo(
                            mount_id=6, parent_id=1, device="0:6", root=Path("/"),
                            mountpoint=base / "unrelated-mount", options="rw",
                            filesystem="ext4", source="mock-foreign", super_options="rw",
                        )
                        root_mount = runtime_module.MountInfo(
                            mount_id=41, parent_id=1, device="0:41", root=Path("/"),
                            mountpoint=ctx.root, options="rw", filesystem="ext4",
                            source="/dev/mock-root", super_options="rw",
                        )
                        records.extend((foreign_mount, root_mount))
                        ctx._mount_records.append(root_mount)
                        for name in ("root", "boot"):
                            volume_path = base / (name + ".volume")
                            volume_path.write_bytes(b"mock-only")
                            fd = os.open(volume_path, os.O_RDONLY)
                            ctx.volumes[name] = FakeVolume(name, fd, events)
                        import stat
                        real_stat = os.fstat
                        boot = ctx.volumes["boot"]
                        boot.verify = mock.Mock()
                        def fake_stat(fd):
                            if fd == boot.fd:
                                return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(0, 42))
                            return real_stat(fd)
                        with mock.patch.object(os, "fstat", side_effect=fake_stat):
                            ctx.mount("boot", "boot")
        except RuntimeInterrupted as interrupted:
            process_ids = [int(value) for value in pid_file.read_text().split()]
            process_states = []
            for process_id in process_ids:
                try:
                    os.kill(process_id, 0)
                    process_states.append(True)
                except ProcessLookupError:
                    process_states.append(False)
            result = {
                "signum": interrupted.signum,
                "child_alive": process_states[0],
                "descendant_alive": process_states[1],
                "poisoned": ctx.poisoned,
                "run_dir_retained": run_dir.exists(),
                "remaining_mount_ids": [record.mount_id for record in records],
                "tracked_mount_ids": [record.mount_id for record in ctx._mount_records],
                "events": events,
                "published_entries": sorted(path.name for path in out.iterdir()),
            }
            print("RESULT " + json.dumps(result), flush=True)
            sys.exit(23)
        raise SystemExit("mock mount returned without an interruption")
    """
)


class InterruptTests(unittest.TestCase):
    def _readline(self, process, timeout=10):
        ready, _, _ = select.select([process.stdout], [], [], timeout)
        if not ready:
            self.fail("isolated worker did not report its running child")
        line = process.stdout.readline()
        if not line:
            self.fail(f"isolated worker exited early with status {process.poll()}")
        return line.rstrip("\n")

    def _interrupt_worker(self, source, signum):
        worker = subprocess.Popen(
            [sys.executable, "-c", source],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        child_pid = None
        try:
            ready = self._readline(worker)
            self.assertTrue(ready.startswith("CHILD_PID="), ready)
            self.assertIn(" DESCENDANT_PID=", ready)
            child_pid = int(ready.split()[0].partition("=")[2])
            os.kill(worker.pid, signum)
            result_line = self._readline(worker)
            self.assertTrue(result_line.startswith("RESULT "), result_line)
            result = json.loads(result_line.removeprefix("RESULT "))
            remaining, _ = worker.communicate(timeout=10)
            returncode = worker.returncode
            self.assertEqual(remaining, "")
            return result, returncode, child_pid
        finally:
            if worker.poll() is None:
                try:
                    os.kill(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                worker.wait(timeout=10)
            if child_pid is not None:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if worker.stdout is not None:
                worker.stdout.close()

    def test_sigint_and_sigterm_stop_a_running_child_process(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signal.Signals(signum).name):
                result, returncode, _child_pid = self._interrupt_worker(
                    _CHILD_WORKER, signum
                )
                self.assertEqual(returncode, _WORKER_EXIT)
                self.assertEqual(result["signum"], signum)
                self.assertFalse(result["child_alive"])
                self.assertFalse(result["descendant_alive"])
                self.assertTrue(result["poisoned"])
                self.assertTrue(result["run_dir_retained"])
                self.assertEqual(result["published_entries"], [])

    def test_sigint_and_sigterm_during_mount_registration_teardown_only_owned_resources(
        self,
    ):
        expected_events = [
            "mount-start:42",
            "unmount:42",
            "unmount:41",
            "close:boot",
            "close:root",
        ]
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signal.Signals(signum).name):
                result, returncode, _child_pid = self._interrupt_worker(
                    _MOUNT_WORKER, signum
                )
                self.assertEqual(returncode, _WORKER_EXIT)
                self.assertEqual(result["signum"], signum)
                self.assertFalse(result["child_alive"])
                self.assertFalse(result["descendant_alive"])
                self.assertTrue(result["poisoned"])
                self.assertTrue(result["run_dir_retained"])
                self.assertEqual(result["remaining_mount_ids"], [6])
                self.assertEqual(result["tracked_mount_ids"], [])
                self.assertEqual(result["events"], expected_events)
                self.assertEqual(result["published_entries"], [])


if __name__ == "__main__":
    unittest.main()

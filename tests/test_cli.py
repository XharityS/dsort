import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


BIN = Path(__file__).resolve().parents[1] / "dsort"


def wait_for(check):
    deadline = time.monotonic() + 4
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for filesystem change")
        time.sleep(.02)


class Sorter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b = self.root / "a", self.root / "b"
        self.a.mkdir()
        self.b.mkdir()
        self.config = self.root / "sort.toml"
        self.configure()

    def configure(self, mode="rename", target="Photos", delay=0):
        roots = json.dumps([str(self.a), str(self.b)])
        self.config.write_text(f'watch={roots}\ndelay_seconds={delay}\ncollision="{mode}"\nignore=["*.part"]\n'
                               f'[rules]\n"*cat*"="Cats"\n"*.jpg"={json.dumps(target)}\n')

    def run_cli(self, *args, **kw):
        return subprocess.run([BIN, "-c", self.config, *args], capture_output=True,
                              text=True, timeout=5, **kw)

    def test_scan(self):
        for name in ("cat.jpg", "dog.jpg", "plain", "in.part"):
            (self.a / name).write_text(name)
        (self.a / "link.jpg").symlink_to(self.a / "plain")
        self.run_cli("-sn", check=True)
        self.assertFalse((self.a / "Photos").exists())
        for mode in ("skip", "rename", "overwrite"):
            self.configure(mode)
            (self.a / "dog.jpg").write_text(mode)
            dest = self.a / "Photos/dog.jpg"
            dest.parent.mkdir(exist_ok=True)
            dest.write_text("existing")
            self.run_cli("-s", check=True)
            self.assertEqual(dest.read_text(), "overwrite" if mode == "overwrite" else "existing")
            if mode == "skip":
                self.assertTrue((self.a / "dog.jpg").exists())
            if mode == "rename":
                self.assertEqual((dest.parent / "dog(1).jpg").read_text(), mode)
        self.assertTrue((self.a / "Cats/cat.jpg").is_file())
        self.assertTrue((self.a / "Other/plain").is_file())
        self.assertTrue((self.a / "in.part").is_file())
        self.assertTrue((self.a / "link.jpg").is_symlink())

    def test_events(self):
        old = self.a / "same.jpg"
        old.touch()
        log = self.root / "watch.log"
        with log.open("w") as output, subprocess.Popen([BIN, "-c", self.config], stderr=output) as proc:
            try:
                wait_for(lambda: "Watching" in log.read_text())
                with (self.b / "same.jpg").open("w") as writer:
                    writer.write("second")
                    writer.flush()
                    self.assertTrue((self.b / "same.jpg").exists())
                wait_for((self.b / "Photos/same.jpg").exists)
                self.assertTrue(old.exists())
                self.configure(target="Updated")
                proc.send_signal(signal.SIGHUP)
                wait_for(lambda: "Reloaded" in log.read_text())
                self.config.write_text("broken = [")
                proc.send_signal(signal.SIGHUP)
                wait_for(lambda: "Reload failed" in log.read_text())
                src = self.root / "import.jpg"
                src.touch()
                src.rename(self.a / src.name)
                wait_for((self.a / "Updated/import.jpg").exists)
                proc.terminate()
                self.assertEqual(proc.wait(3), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_daemon(self):
        env = dict(os.environ, XDG_RUNTIME_DIR=str(self.root))
        self.run_cli("-d", env=env, check=True)
        pidfile = self.root / "dsort/dsort.pid"
        pid = int(pidfile.read_text())
        try:
            self.assertNotEqual(self.run_cli("-d", env=env).returncode, 0)
            (self.b / "live.jpg").touch()
            wait_for((self.b / "Photos/live.jpg").exists)
        finally:
            os.kill(pid, signal.SIGTERM)
            wait_for(lambda: not pidfile.read_text())

    def test_delayed_arrival_and_write(self):
        self.configure(delay=1)
        src = self.root / "old.jpg"
        src.touch()
        os.utime(src, (1, 1))
        dest = self.a / src.name
        log = self.root / "watch.log"
        with log.open("w") as output, subprocess.Popen([BIN, "-c", self.config], stderr=output) as proc:
            try:
                wait_for(lambda: "Watching" in log.read_text())
                src.rename(dest)
                self.run_cli("-s", check=True)
                time.sleep(.55)
                with dest.open("a") as writer:
                    writer.write("more")
                    writer.flush()
                    time.sleep(.65)
                    self.assertTrue(dest.exists())
                time.sleep(.5)
                self.assertTrue(dest.exists())
                wait_for((self.a / "Photos/old.jpg").exists)
            finally:
                proc.terminate()

    def test_delay_restart_and_reload(self):
        self.configure(delay=1800)
        src = self.b / "existing.jpg"
        src.touch()
        log = self.root / "watch.log"
        with log.open("w") as output, subprocess.Popen([BIN, "-c", self.config], stderr=output) as proc:
            try:
                wait_for(lambda: "Watching" in log.read_text())
                self.assertTrue(src.exists())
                self.configure(delay=0)
                proc.send_signal(signal.SIGHUP)
                wait_for((self.b / "Photos/existing.jpg").exists)
            finally:
                proc.terminate()

    def test_rule_delays_scan(self):
        self.config.write_text(f'watch=[{json.dumps(str(self.a))}]\ndelay_seconds=1800\n'
                               'default={target="Other", delay_seconds=0}\n[rules]\n'
                               '"*wallhaven*"={target="Walls", delay_seconds=0}\n'
                               '"*.jpg"="Photos"\n')
        for name in ("wallhaven-test.jpg", "other.jpg", "note"):
            (self.a / name).touch()
        self.run_cli("-s", check=True)
        self.assertTrue((self.a / "Walls/wallhaven-test.jpg").exists())
        self.assertTrue((self.a / "other.jpg").exists())
        self.assertTrue((self.a / "Other/note").exists())

    def test_rule_delay_watch_and_reload(self):
        config = (f'watch=[{json.dumps(str(self.a))}]\n[rules]\n'
                  '"*.zip"={target="Archives", delay_seconds=1800}\n')
        self.config.write_text(config)
        log = self.root / "watch.log"
        with log.open("w") as output, subprocess.Popen([BIN, "-c", self.config], stderr=output) as proc:
            try:
                wait_for(lambda: "Watching" in log.read_text())
                archive = self.a / "test.zip"
                archive.touch()
                (self.a / "note").touch()
                wait_for((self.a / "Other/note").exists)
                self.assertTrue(archive.exists())
                self.config.write_text(config.replace("1800", "1"))
                proc.send_signal(signal.SIGHUP)
                wait_for((self.a / "Archives/test.zip").exists)
            finally:
                proc.terminate()

    def test_invalid(self):
        for text in ("watch=[", 'watch=["/nonexistent-dsort"]', "watch=[]"):
            self.config.write_text(text)
            self.assertNotEqual(self.run_cli("-s").returncode, 0)

    def test_cross_filesystem(self):
        if not os.access("/dev/shm", os.W_OK) or os.stat("/dev/shm").st_dev == self.a.stat().st_dev:
            self.skipTest("needs a writable second filesystem")
        with tempfile.TemporaryDirectory(dir="/dev/shm") as target:
            self.configure(target=target)
            (self.a / "cross.jpg").write_bytes(b"payload")
            self.run_cli("-s", check=True)
            self.assertEqual((Path(target) / "cross.jpg").read_bytes(), b"payload")
            self.assertFalse((self.a / "cross.jpg").exists())

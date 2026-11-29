#!/usr/bin/env python3
"""Sort completed files on Linux using ordered TOML rules and inotify."""

import argparse
from dataclasses import dataclass
import ctypes
import errno
import fcntl
import fnmatch
import heapq
import logging
import logging.handlers
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import struct
import sys
import tempfile
import time
import tomllib


def checked_delay(value):
    if type(value) is not int or not 0 <= value <= 2147483647:
        raise ValueError("delay_seconds must be a nonnegative 32-bit integer")
    return value


@dataclass(frozen=True)
class Rule:
    target: str
    delay: int

    @classmethod
    def parse(cls, value, inherited_delay):
        if isinstance(value, str):
            return cls(value, inherited_delay)
        if not isinstance(value, dict) or value.keys() - {"target", "delay_seconds"}:
            raise ValueError("expected a destination string or a table with target and optional delay_seconds")
        if not isinstance(value.get("target"), str):
            raise ValueError("rule target must be a string")
        return cls(value["target"], checked_delay(value.get("delay_seconds", inherited_delay)))


class Config:
    def __init__(self, path):
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        unknown = data.keys() - {"watch", "default", "collision", "ignore", "log_level", "rules", "delay_seconds"}
        if unknown:
            raise ValueError(f"unknown configuration keys: {', '.join(sorted(unknown))}")

        def strings(key):
            values = data.get(key, [])
            if not isinstance(values, list) or not all(isinstance(x, str) and x for x in values):
                raise ValueError(f"{key} requires an array of non-empty strings")
            return values

        self.roots = list(dict.fromkeys(Path(x).expanduser().resolve(strict=True) for x in strings("watch")))
        if not self.roots or not all(p.is_dir() for p in self.roots):
            raise ValueError("watch requires at least one directory and all must exist")
        self.delay = checked_delay(data.get("delay_seconds", 0))
        self.ignore = strings("ignore")
        self.default = Rule.parse(data.get("default", "Other"), self.delay)
        rules = data.get("rules", {})
        if not isinstance(rules, dict):
            raise ValueError("expected a rules table")
        self.rules = {pattern: Rule.parse(value, self.delay) for pattern, value in rules.items()}
        self.has_timers = any(rule.delay for rule in [self.default, *self.rules.values()])
        self.collision = data.get("collision", "rename")
        if self.collision not in ("rename", "skip", "overwrite"):
            raise ValueError("collision must be rename, skip or overwrite")
        self.level = data.get("log_level", "normal")
        if self.level not in ("normal", "quiet", "verbose"):
            raise ValueError("log_level must be normal, quiet or verbose")
        for rule in [self.default, *self.rules.values()]:
            value = rule.target
            if not value:
                continue
            for root in self.roots:
                target = (root / Path(value).expanduser()).resolve()
                if target != root and target in self.roots:
                    raise ValueError(f"destination is another watched directory: {target}")
        self.path = path.resolve()

    def match(self, src):
        if src == self.path or any(fnmatch.fnmatchcase(src.name, p) for p in self.ignore):
            return None
        return next((v for k, v in self.rules.items() if fnmatch.fnmatchcase(src.name, k)), self.default)


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def move(src, dest, mode, dry):
    """Publish an entire file atomically. Only explicit overwrite may replace a name."""
    original = src.lstat()
    if not stat.S_ISREG(original.st_mode):
        return
    if not dry:
        dest.parent.mkdir(parents=True, exist_ok=True)
    candidate = dest
    staged = None
    index = 0
    try:
        while True:
            try:
                if dry:
                    if mode != "overwrite" and os.path.lexists(candidate):
                        raise FileExistsError
                elif mode == "overwrite":
                    os.replace(staged or src, candidate)
                else:
                    rename_noreplace(staged or src, candidate)
                break
            except FileExistsError:
                if mode == "skip":
                    logging.info("Skipped collision: %s", src)
                    return
                index += 1
                candidate = dest.with_name(f"{dest.stem}({index}){dest.suffix}")
            except OSError as exc:
                if exc.errno != errno.EXDEV or staged:
                    raise
                with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".dsort-stage-", delete=False) as tmp:
                    staged = Path(tmp.name)
                shutil.copy2(src, staged)
                if signature(src.lstat()) != signature(original):
                    raise OSError(f"source changed during copy: {src}")
        if staged:
            staged = None  # temporary name was atomically renamed
            if signature(src.lstat()) != signature(original):
                raise OSError(f"source changed after copy, retained: {src}")
            src.unlink()
        logging.info("%s%s -> %s", "[dry run] " if dry else "", src, candidate)
    finally:
        if staged:
            staged.unlink(missing_ok=True)


libc = ctypes.CDLL(None, use_errno=True)


def checked(result):
    if result == -1:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return result


def rename_noreplace(src, dest):
    # Linux renameat2(AT_FDCWD, src, AT_FDCWD, dest, RENAME_NOREPLACE)
    checked(libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dest), 1))


class Timers:
    def __init__(self):
        self.pending = {}
        self.deadlines = []

    def schedule(self, src, start, delay):
        self.pending[src] = start
        heapq.heappush(self.deadlines, (start + delay, start, src))

    def timeout(self):
        if self.deadlines:
            return min(86400, max(0, self.deadlines[0][0] - time.monotonic()))
        return None

    def expire(self, config, dry):
        while self.deadlines and self.deadlines[0][0] <= time.monotonic():
            _, start, src = heapq.heappop(self.deadlines)
            if self.pending.get(src) == start:
                del self.pending[src]
                consider(config, src, dry, self)

    def reload(self, config):
        previous = self.pending
        self.pending = {}
        self.deadlines.clear()
        for src, start in previous.items():
            if src.parent in config.roots:
                rule = config.match(src)
                if rule and rule.target:
                    self.schedule(src, start, rule.delay)


def consider(config, src, dry, timers=None, arrival=False, startup=False):
    try:
        info = src.lstat()
        if not stat.S_ISREG(info.st_mode) or src.name.startswith(".dsort-stage-"):
            return True
        rule = config.match(src)
        if not rule or not rule.target:
            logging.debug("Ignored: %s", src)
            return True
        if startup and not (config.delay or rule.delay):
            return True
        directory = (src.parent / Path(rule.target).expanduser()).resolve()
        if directory in config.roots:
            return True
        if rule.delay:
            age = 0 if arrival else max(0, time.time() - info.st_ctime)
            if age < rule.delay:
                if timers is not None:
                    timers.schedule(src, time.monotonic() - age, rule.delay)
                return True
        move(src, directory / src.name, config.collision, dry)
    except FileNotFoundError as exc:
        if os.path.lexists(src):
            logging.error("%s: %s", src, exc)
            return False
    except (OSError, RuntimeError, ValueError) as exc:
        logging.error("%s: %s", src, exc)
        return False
    return True

def scan(config, dry, timers=None, startup=False):
    success = True
    for root in config.roots:
        for src in sorted(root.iterdir()):
            if not consider(config, src, dry, timers, startup=startup):
                success = False
    return success


MODIFY, MOVED_FROM, DELETE = 0x2, 0x40, 0x200
CLOSE_WRITE, MOVED_TO = 0x8, 0x80
DELETE_SELF, MOVE_SELF, OVERFLOW, IGNORED = 0x400, 0x800, 0x4000, 0x8000
IS_DIR = 0x40000000
EVENT = struct.Struct("iIII")


class Watches:
    def __init__(self, config):
        self.fd = checked(libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC))
        self.roots = {}
        try:
            changes = MODIFY | MOVED_FROM | DELETE if config.has_timers else 0
            for root in config.roots:
                wd = checked(libc.inotify_add_watch(self.fd, os.fsencode(root),
                                                    CLOSE_WRITE | MOVED_TO | DELETE_SELF | MOVE_SELF | changes))
                self.roots[wd] = root
        except BaseException:
            os.close(self.fd)
            raise

    def process(self, config, dry, timers):
        data = os.read(self.fd, 65536)
        offset = 0
        while offset < len(data):
            wd, mask, _, size = EVENT.unpack_from(data, offset)
            offset += EVENT.size
            name = os.fsdecode(data[offset:offset + size].split(b"\0", 1)[0])
            offset += size
            if mask & OVERFLOW:
                logging.warning("inotify queue overflow, rescanning")
                scan(config, dry, timers)
            elif mask & (DELETE_SELF | MOVE_SELF | IGNORED):
                raise OSError(f"lost watch on {self.roots.get(wd)}")
            elif name and not mask & IS_DIR:
                src = self.roots[wd] / name
                if mask & (MODIFY | MOVED_FROM | DELETE):
                    timers.pending.pop(src, None)
                else:
                    consider(config, src, dry, timers, arrival=True)


def watch(args, config, ready=None):
    timers = Timers()
    watches = Watches(config)
    read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        signal.set_wakeup_fd(write_fd)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: None)
        with selectors.DefaultSelector() as selector:
            selector.register(read_fd, selectors.EVENT_READ)
            selector.register(watches.fd, selectors.EVENT_READ)
            if config.has_timers:
                scan(config, args.dry_run, timers, startup=True)
            logging.info("Watching %s", ", ".join(map(str, config.roots)))
            if ready is not None:
                os.write(ready, b"1")
                os.close(ready)
            while True:
                for key, _ in selector.select(timers.timeout()):
                    if key.fd != read_fd:
                        if key.fd == watches.fd:
                            watches.process(config, args.dry_run, timers)
                        continue
                    signals = os.read(read_fd, 4096)
                    if signal.SIGTERM in signals or signal.SIGINT in signals:
                        return
                    if signal.SIGHUP in signals:
                        try:
                            updated = Config(args.config)
                            replacement = Watches(updated)
                        except (OSError, ValueError, RuntimeError) as exc:
                            logging.error("Reload failed: %s", exc)
                            continue
                        selector.unregister(watches.fd)
                        os.close(watches.fd)
                        watches, config = replacement, updated
                        selector.register(watches.fd, selectors.EVENT_READ)
                        timers.reload(config)
                        set_level(config)
                        logging.info("Reloaded %s", args.config)
                timers.expire(config, args.dry_run)
    finally:
        signal.set_wakeup_fd(-1)
        os.close(read_fd)
        os.close(write_fd)
        os.close(watches.fd)


def set_level(config):
    logging.getLogger().setLevel({"quiet": logging.WARNING, "normal": logging.INFO, "verbose": logging.DEBUG}[config.level])


def daemon(args, config):
    # Lock the PID file for the daemon lifetime, including startup.
    state = Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".local/state") / "dsort"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "dsort.pid").open("a+") as pidfile:
        fcntl.flock(pidfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        read_fd, ready = os.pipe()
        pid = os.fork()
        if pid:
            os.close(ready)
            result = os.read(read_fd, 1)
            os.close(read_fd)
            os.waitpid(pid, 0)
            if result != b"1":
                raise OSError(f"daemon startup failed, see {state}/dsort.log")
            return
        os.close(read_fd)
        os.setsid()
        if os.fork():
            os._exit(0)
        with open(os.devnull, "r+") as null:
            for fd in (0, 1, 2):
                os.dup2(null.fileno(), fd)
        handler = logging.handlers.RotatingFileHandler(state / "dsort.log", maxBytes=1048576, backupCount=1)
        logging.getLogger().handlers = [handler]
        try:
            pidfile.seek(0)
            pidfile.truncate()
            print(os.getpid(), file=pidfile, flush=True)
            watch(args, config, ready)
        except Exception:
            logging.exception("daemon stopped")
            return 1
        finally:
            pidfile.seek(0)
            pidfile.truncate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-s", "--scan", action="store_true", help="sort existing files and exit")
    mode.add_argument("-d", "--daemon", action="store_true", help="watch in the background")
    parser.add_argument("-n", "--dry-run", action="store_true", help="preview moves")
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    parser.add_argument("-c", "--config", type=Path, default=base / "dsort/config.toml")
    args = parser.parse_args()
    logging.basicConfig(format="%(message)s")
    try:
        args.config = args.config.expanduser().absolute()
        config = Config(args.config)
        set_level(config)
        if args.scan:
            return int(not scan(config, args.dry_run))
        if args.daemon:
            return daemon(args, config)
        watch(args, config)
    except (OSError, RuntimeError, ValueError) as exc:
        logging.error("dsort: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())

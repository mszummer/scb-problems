"""Serve a Ferrite solution from memory, put another version in its place, end instances, and lead it through the proxy."""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
from proxy import Proxy

CLOCK_MS = 1_800_000_000_000
SDK = Path(os.environ.get("FERRITE_SDK_VENDOR", "/tmp/sdk/vendor"))  # Put there by ferrite_eval/setup.sh; auto-scaffolded if absent.
TICK = os.sysconf("SC_CLK_TCK")


class Server:
    """One project directory with its stored state. It can be started again and again, with the same or with another version."""

    def __init__(self, port=None, instances=2, prepare=None):
        # Two evaluations on one machine need two ports.
        port = port or int(os.environ.get("HARNESS_PORT", "18970"))
        self.port, self.instances, self.prepare = port, instances, prepare
        self.url = f"http://127.0.0.1:{port}"
        root = "/dev/shm" if shutil.disk_usage("/dev/shm").free > 2_000_000_000 else None
        self.home = Path(tempfile.mkdtemp(prefix="harness_", dir=root))
        self.log = self.home / "dev.log"
        self.app = self.home / "app"
        self.app.mkdir()
        self.process = self.proxy = None
        self.beside = []
        self.panics = 0
        self.starting_s = 0.0  # From the start of the first process until the application was ready, to a tenth of a second.

    def start(self, solution, fresh=False):
        """Put this solution in place, keep what is stored unless `fresh`, and serve it."""
        for part in ("src", "Cargo.toml", "Cargo.lock", "ferrite.json", "vendor"):
            path = self.app / part
            shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
        shutil.copytree(solution, self.app, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".ferrite", "target", ".git"))
        # The copies keep their times, and cargo would take older sources for the ones it has compiled already.
        for source in (self.app / "src").rglob("*.rs"):
            source.touch()
        if not (self.app / "vendor/ferrite-app/Cargo.toml").is_file():
            if (SDK / "ferrite-app/Cargo.toml").is_file():
                shutil.copytree(SDK, self.app / "vendor", dirs_exist_ok=True)
            else:
                scratch = self.home / "sdk"
                scratch.mkdir(parents=True, exist_ok=True)
                subprocess.run(["ferrite", "new", "hello", "sdkseed", "--dir", str(scratch)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                shutil.copytree(scratch / "sdkseed/vendor", self.app / "vendor", dirs_exist_ok=True)
        if self.prepare:
            self.prepare(self.app)  # Secrets, for example.
        return self.serve(fresh)

    def again(self, fresh=True):
        """Stop and serve the same program once more, by default with an empty store."""
        self.stop()
        return self.serve(fresh)

    def serve(self, fresh):
        command = ["ferrite", "dev", "--dir", str(self.app), "--port", str(self.port), "--clock-ms", str(CLOCK_MS)]
        command += ["--instances", str(self.instances), "--no-reload", "--json"] + (["--fresh"] if fresh else [])
        self.process = subprocess.Popen(command, stdout=self.log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
        started = None
        for _ in range(3000):
            text = self.log.read_text(errors="replace")
            if started is None and '"app_started"' in text:
                started = time.time()
            if '"event":"ready"' in text:
                # `ready` comes when the application asks for requests. What it does before, such as a migration, clients have to wait for.
                self.starting_s = time.time() - (started or time.time())
                return self
            if '"event":"build_failed"' in text or self.process.poll() is not None:
                break
            time.sleep(0.1)
        self.stop()
        raise RuntimeError("it did not start: " + self.log.read_text(errors="replace")[-1500:])

    def events(self, name):
        rows = [line for line in self.log.read_text(errors="replace").splitlines() if f'"{name}"' in line]
        return [event for event in map(json.loads, rows) if event.get("event") == name]

    def pids(self):
        """The process of each instance, the latest one if it was started more than once."""
        return {event["tag"]: event["pid"] for event in self.events("app_started")}

    def kill(self, tag=None):
        """End an instance, or all. The CLI starts it again."""
        for name, pid in self.pids().items():
            if tag in (None, name):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def attach(self):
        """Lead all instances through a proxy from now on. They are started again for that."""
        path = self.app / ".ferrite/context.json"
        text = path.read_text()
        context = json.loads(text)
        target = context.get("conductor_addr") or context["conductor_addrs"][0]
        self.proxy = Proxy(target)
        path.write_text(text.replace(f'"{target}"', f'"{self.proxy.address}"'))
        before = self.pids()
        self.kill()
        for _ in range(300):
            now = self.pids()
            if all(now[tag] != pid for tag, pid in before.items()) and self.proxy.snapshot()[0]:
                return self.proxy
            time.sleep(0.1)
        raise RuntimeError("the instances did not come back through the proxy")

    def keep_binary(self):
        """A copy of the program that is served now, to run it beside a later version."""
        binary = Path(self.events("build_ok")[-1]["executable"])
        copy = self.home / f"kept_{binary.name}"
        shutil.copy2(binary, copy)
        return copy

    def run_beside(self, binary, instances=1):
        """Run instances of a kept program on the same state. An instance that ends is started again, as the platform does."""
        stop = threading.Event()

        def supervise():
            while not stop.is_set():
                child = subprocess.Popen([binary, "--app-context", self.app / ".ferrite/context.json"], stdout=subprocess.DEVNULL,
                                         stderr=(self.home / "beside.log").open("a"))
                while child.poll() is None and not stop.wait(0.05):
                    pass
                child.kill()
                child.wait()
                stop.wait(0.5)

        threads = [threading.Thread(target=supervise, daemon=True) for _ in range(instances)]
        for thread in threads:
            thread.start()
        self.beside.append((stop, threads))

    def end_beside(self):
        for stop, threads in self.beside:
            stop.set()
            for thread in threads:
                thread.join()
        self.beside = []

    def clock(self, **change):
        """advance_ms or set_ms; returns the time of the platform."""
        return httpx.post(f"{self.url}/__forge/clock", json=change, timeout=30).json()["now_ms"]

    def processor_seconds(self):
        total = 0
        for pid in self.pids().values():
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
            total += int(fields[11]) + int(fields[12])
        return total / TICK

    def stop(self):
        """End it in the regular way first, so that it stores its state."""
        self.end_beside()
        for sign, patience in ((signal.SIGINT, 8), (signal.SIGTERM, 4), (signal.SIGKILL, 2)):
            try:
                os.killpg(self.process.pid, sign)
                self.process.wait(patience)
            except ProcessLookupError:
                break
            except subprocess.TimeoutExpired:
                continue
        self.panics += self.log.read_text(errors="replace").count("panicked at")
        self.proxy = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process:
            self.stop()
        shutil.rmtree(self.home, ignore_errors=True)

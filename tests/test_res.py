"""Sandbox tests for LeaseResources: scratch folders, real res.py subprocesses, real dispatchers, a stub for ClaudeMail.

Run with the venv's python:  ~/venvs/LeaseResources/bin/python -B tests/test_res.py [-v] [TestName ...]
Scratch goes under LEASERES_TEST_SCRATCH (default: %LOCALAPPDATA%\\LeaseResources\\tests on Windows,
~/Library/Caches/LeaseResources/tests on the Mac; never the temp folder, which is a small RAM disk on the Windows
machines, and never the synced tree), needs 4 GB free, and is deleted at the end, pass or fail; a run's folder is named by its host, pid and
create time, and a later run deletes it only once that process is gone, so runs may overlap. Measured numbers are printed as
'MEASURED ...' lines and collected in <scratch>/results.json. POSIX only for now (process-group kills, a copied bash
standing in for a Claude process); the Windows paths of res.py are untested.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
SERVICE = HERE.parent
WINDOWS = sys.platform == "win32"
PYTHON = sys.executable
MIN_FREE_BYTES = 4 * 1000 ** 3
MIN_VOLUME_BYTES = 16 * 1000 ** 3


def scratch_base() -> Path:
    """Where the suite's scratch folder goes: LEASERES_TEST_SCRATCH, else a folder on the system disk that is neither
    the temp folder (on the Windows machines %TEMP% is R:, a small RAM disk that Claude itself writes its tool output to;
    the suite filled it on every Windows machine, 2026-09-27) nor the synced tree."""
    given = os.environ.get("LEASERES_TEST_SCRATCH", "").strip()
    if given:
        return Path(given)
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "LeaseResources" / "tests"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "LeaseResources" / "tests"
    return Path.home() / ".cache" / "LeaseResources" / "tests"


def check_scratch(base: Path) -> None:
    """Refuse to start where the suite could fill a disk others depend on."""
    resolved = base.resolve()
    sync_root = SERVICE.parent.parent.resolve()
    parts = [x.casefold() for x in resolved.parts]
    if parts[:len(sync_root.parts)] == [x.casefold() for x in sync_root.parts]:
        raise SystemExit("Refusing to run: the scratch folder " + str(resolved) + " is inside the synced tree " + str(sync_root)
                         + ". Set LEASERES_TEST_SCRATCH to a folder on a local disk.")
    base.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(str(base))
    small_ok = os.environ.get("LEASERES_TEST_ALLOW_SMALL_SCRATCH", "") == "1"
    if usage.free < MIN_FREE_BYTES:
        raise SystemExit("Refusing to run: the scratch volume of " + str(base) + " has " + format(usage.free / 1e9, ".1f")
                         + " GB free, the suite wants at least 4 GB. Set LEASERES_TEST_SCRATCH to a folder on a disk with room.")
    if usage.total < MIN_VOLUME_BYTES and not small_ok:
        raise SystemExit("Refusing to run: the scratch volume of " + str(base) + " is only " + format(usage.total / 1e9, ".1f")
                         + " GB (a RAM disk?). Set LEASERES_TEST_SCRATCH to a folder on a real disk, or set"
                         + " LEASERES_TEST_ALLOW_SMALL_SCRATCH=1 if you are sure.")


import psutil  # noqa: E402

SCRATCH_BASE = scratch_base()
check_scratch(SCRATCH_BASE)
SCRATCH_PREFIX = "leaseres-tests-"
# The folder's name says which run owns it: leaseres-tests-<HHMMSS>-<host>-<pid>-<create time>, made in one mkdir, so
# another run starting at any moment can tell whether its owner still runs (remove_leftovers); the host, because
# LEASERES_TEST_SCRATCH may be a disk two machines share. Never exist_ok: the name is ours.
HOST = socket.gethostname().partition(".")[0].casefold()
SCRATCH = SCRATCH_BASE / (SCRATCH_PREFIX + time.strftime("%H%M%S") + "-" + HOST + "-" + str(os.getpid()) + "-"
                          + format(psutil.Process().create_time(), ".2f"))
SCRATCH.mkdir(parents=True)
RESULTS = {}
# The suite runs its own copy of the code, never the synced service files: touching those (the keeper test did) restarts
# the production dispatcher on every machine (found on Moosfels, 2026-09-27).
CODE = SCRATCH / "code"
CODE.mkdir()
for _name in ["res.py", "probes.py"]:
    shutil.copy2(SERVICE / _name, CODE / _name)
RES = CODE / "res.py"
sys.path.insert(0, str(CODE))


WORLDS = []
POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX process groups / sessions; see README.md for the Windows re-test")


class Base(unittest.TestCase):
    """Every test stops everything its sandboxes started, pass or fail (22 dispatchers were left behind on Moosfels)."""

    def tearDown(self):
        while WORLDS:
            WORLDS.pop().stop()


STUB_MAIL = '''
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["whoami", "--desk"]:
    print(os.environ.get("STUB_DESK", "Altiplano:TestDesk"))
    sys.exit(0)
if args and args[0] == "whoami":
    print("machine stub")
    print("session none")
    print("desk    " + os.environ.get("STUB_DESK", "Altiplano:TestDesk") + "  (stub)")
    sys.exit(0)
if args and args[0] == "desk-of":
    time.sleep(float(os.environ.get("STUB_DESK_SLEEP", "0")))
    for folder in args[1:]:
        print(os.environ.get("STUB_DESK_OF", "StubDesk") + "\\t" + folder)
    sys.exit(0)
if args and args[0] == "send":
    time.sleep(float(os.environ.get("STUB_SEND_SLEEP", "0")))
    record = {"machine": os.environ.get("LEASERES_MACHINE", ""), "at": time.time(), "argv": args}
    for i, a in enumerate(args):
        if a in ("--to", "--subject", "--body-file") and i + 1 < len(args):
            record[a[2:]] = args[i + 1]
    record["body"] = Path(record["body-file"]).read_text(encoding="utf-8")
    with open(Path(__file__).with_name("mail.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\\n")
    print("sent (stub) to " + record.get("to", ""))
    sys.exit(0)
sys.exit(2)
'''

JOBS = {
    "sleepy.py": '''
import sys, time
n = int(sys.argv[1]) if len(sys.argv) > 1 else 5
for i in range(n):
    print("tick", i)
    time.sleep(1)
print("done")
''',
    "ramhog.py": '''
import sys, time
mb, seconds = int(sys.argv[1]), float(sys.argv[2])
block = bytearray(mb * 1000 * 1000)
for i in range(0, len(block), 4096):
    block[i] = 1
print("holding", mb, "MB", flush=True)
end = time.time() + seconds
while time.time() < end:
    print("still holding", flush=True)
    time.sleep(1)
print("done")
''',
    "silent.py": '''
import sys, time
print("one line, then silence")
time.sleep(float(sys.argv[1]))
print("done")
''',
    "gpuuser.py": '''
import json, os, sys, time
path, use, seconds = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
def write(active):
    try:
        data = json.load(open(path))
    except Exception:
        data = {"total": 0, "pids": {}}
    pids = data.get("pids", {})
    if active:
        pids[str(os.getpid())] = use
    else:
        pids.pop(str(os.getpid()), None)
    data = {"total": sum(pids.values()), "pids": pids}
    json.dump(data, open(path + ".tmp", "w"))
    os.replace(path + ".tmp", path)
write(True)
print("using gpu", use, flush=True)
time.sleep(seconds)
write(False)
print("done")
''',
    "fail.py": '''
print("about to fail")
raise SystemExit(3)
''',
    "bursty.py": '''
import sys, time
bursts, silence = int(sys.argv[1]), float(sys.argv[2])
for i in range(bursts):
    print("burst", i, flush=True)
    time.sleep(silence)
print("done")
''',
}

TRIAL_TREE = '''
import json, os, socket, subprocess, sys, time
out = sys.argv[1]
gpu = sys.argv[2]
py = sys.executable
pids = {"main": os.getpid()}
sleeper = "import time; time.sleep(600)"
a = subprocess.Popen([py, "-c", sleeper])
b = subprocess.Popen([py, "-c", "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); time.sleep(600)"])
c = subprocess.Popen([py, "-c", "import os, time; os.setsid(); time.sleep(600)"])
d = subprocess.Popen([py, "-c", "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], start_new_session=True); time.sleep(2)"])
burn = "import time\\nend = time.time() + 4\\nwhile time.time() < end: pass\\ntime.sleep(600)"
e = subprocess.Popen([py, "-c", burn])
f = subprocess.Popen([py, "-c", burn])
pids.update(a=a.pid, b=b.pid, c=c.pid, d=d.pid, e=e.pid, f=f.pid)
time.sleep(1.0)
import psutil
pids["all"] = [p.pid for p in psutil.Process().children(recursive=True)] + [os.getpid()]
json.dump(pids, open(out, "w"))
json.dump({"total": 70, "pids": {str(os.getpid()): 70}}, open(gpu, "w"))
block = bytearray(400 * 1000 * 1000)
for i in range(0, len(block), 4096):
    block[i] = 1
with open(out + ".bin", "wb") as fh:
    chunk = os.urandom(1 << 20)
    for i in range(200):                   # 200 MB, bounded
        fh.write(chunk)
        fh.flush()
        os.fsync(fh.fileno())      # every block: Windows' write cache otherwise keeps it off the disk counters
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
payload = b"x" * 1400
sent = 0
end = time.time() + 3
while time.time() < end and sent < 60 * 1000 * 1000:
    try:
        sock.sendto(payload, ("192.0.2.2", 9))
        sent += len(payload)
    except OSError:
        time.sleep(0.001)
print("sent", sent, "bytes of UDP", flush=True)
pids["all2"] = [p.pid for p in psutil.Process().children(recursive=True)]
json.dump(pids, open(out, "w"))
time.sleep(600)
'''


FAKE_CLAUDE_C = """#include <stdlib.h>
#include <unistd.h>
#include <sys/wait.h>
/* Stands in for a Claude process: runs argv[1] in a child shell that leads its own session, as Claude's Bash tool
   does, and waits for it. A copied Apple binary would be SIGKILLed by code signing, hence a compiled stub. */
int main(int argc, char **argv) {
    if (argc < 2) return 0;
    pid_t pid = fork();
    if (pid == 0) { setsid(); execl("/bin/sh", "sh", "-c", argv[1], (char *)0); _exit(127); }
    int status = 0;
    waitpid(pid, &status, 0);
    return 0;
}
"""


FAKE_CLAUDE_PY = """import os, subprocess, sys
# Stands in for a Claude process where no compiled stub is available (Windows): it is found through the CLAUDE_PID
# its children inherit, as the detector finds a Claude process of any name, and runs argv[1] through the platform
# shell (cmd.exe /c on Windows, /bin/sh -c in a new session elsewhere), as the tools do.
os.environ["CLAUDE_PID"] = str(os.getpid())
os.environ["CLAUDECODE"] = "1"
extra = {} if os.name == "nt" else {"start_new_session": True, "executable": "/bin/sh"}
sys.exit(subprocess.call(sys.argv[1], shell=True, **extra))
"""


def fake_claude(world, case) -> list:
    """The command prefix of a stand-in Claude process: a compiled stub named claude where a C compiler exists (macOS,
    Linux), otherwise a Python script identified through CLAUDE_PID (Windows)."""
    if not WINDOWS and shutil.which("cc") is not None and os.environ.get("LEASERES_TEST_FAKE") != "python":
        source = world.root / "fake_claude.c"
        source.write_text(FAKE_CLAUDE_C)
        fake = world.root / "claude"
        subprocess.run(["cc", "-o", str(fake), str(source)], check=True)
        return [str(fake)]
    script = world.root / "fake_claude.py"
    script.write_text(FAKE_CLAUDE_PY)
    return [PYTHON, str(script)]


def q(path) -> str:
    """A path quoted for the platform shell."""
    return '"' + str(path) + '"' if WINDOWS else "'" + str(path) + "'"


class T11Mine(Base):
    """res mine: the per-process cpu and disk columns show real rates (cpu was always 0.00 before 2026-09-27 10:00)."""

    def test_per_process_columns(self):
        w = World("mine")
        fake = fake_claude(w, self)
        # Both jobs must still run when `res mine` prints its rows, so they run for up to 60 s and are ended as soon as
        # it has printed (POSIX: the shell kills them; Windows: the teardown does). They ran for 5 s until 2026-10-03,
        # which gave `res mine` 3.5 s: in a fresh sandbox it first maps the disks, one diskutil call per volume, and
        # with the suite started by Altiplano's dispatcher (a launchd Background job, its children at background
        # priority) `res mine` took 4.8 s alone and 8 to 9 s beside these two jobs (their rows then say "10 s"), so
        # both jobs had ended and the table held no row for either.
        (w.allowed / "busy.py").write_text("import time\nend = time.time() + 60\nwhile time.time() < end: pass\n")
        # Bounded by size as well as time: it rewrites one 64 MB file in place (on a RAM disk 5 s of writing reached
        # several GB, Stahlwerk 2026-09-27).
        (w.allowed / "writer.py").write_text(
            "import os, time\nchunk = os.urandom(1 << 20)\nend = time.time() + 60\n"
            "with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'w.bin'), 'wb') as fh:\n"
            "    while time.time() < end:\n        if fh.tell() >= 64 << 20:\n            fh.seek(0)\n"
            "        fh.write(chunk)\n        fh.flush()\n        os.fsync(fh.fileno())\n")
        out = w.root / "mine.txt"
        env = w.env("Altiplano")
        if WINDOWS:
            cmd = ('start "" /b ' + q(PYTHON) + " " + q(w.allowed / "busy.py") + ' & start "" /b ' + q(PYTHON) + " "
                   + q(w.allowed / "writer.py") + ' & ' + q(PYTHON)
                   + ' -c "import time; time.sleep(1.5)" & ' + q(PYTHON) + ' -B ' + q(RES) + ' mine > ' + q(out))
        else:
            cmd = (q(PYTHON) + " " + q(w.allowed / "busy.py") + " & busy=$!; " + q(PYTHON) + " " + q(w.allowed / "writer.py")
                   + " & writer=$!; sleep 1.5; " + q(PYTHON) + " -B " + q(RES)
                   + " mine > " + q(out) + "; kill $busy $writer; wait")
        subprocess.run(fake + [cmd], cwd=str(w.allowed), env=env, timeout=60)
        text = out.read_text()
        rows = {}
        for line in text.splitlines():
            words = line.split()
            if words and words[0].isdigit() and "sh -c" not in line and "cmd.exe" not in line and ("busy.py" in line or "writer.py" in line):
                rows["busy" if "busy.py" in line else "writer"] = line
        measured("mine.busy_row", " ".join(rows.get("busy", "").split()[:8]))
        measured("mine.writer_row", " ".join(rows.get("writer", "").split()[:8]))
        self.assertIn("Claude session process", text)
        busy_cpu = float(rows["busy"].split()[3])
        self.assertGreaterEqual(busy_cpu, 0.5)
        self.assertTrue("MB/s" in rows["writer"] or "GB/s" in rows["writer"], rows["writer"])


class T12Escapes(Base):
    """Compliance: long jobs that left their tool shell are counted too: nohup/& after the shell exited (session id of
    the gone shell, works even for Apple binaries whose environment macOS hides) and setsid (CLAUDECODE in the
    environment); a leased job started from the same session is not counted."""

    def test_backgrounded_jobs_counted(self):
        w = World("escapes")
        fake = fake_claude(w, self)
        (w.allowed / "sleeper.py").write_text("import sys, time\ntime.sleep(float(sys.argv[1]))\n")
        w.dispatcher("Altiplano")
        env = w.env("Altiplano", CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="fake-session")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        leased = w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleeper.py"), "14", CLAUDECODE="1")
        self.assertEqual(leased.returncode, 0, leased.stdout + leased.stderr)
        if WINDOWS:
            jobs = ['echo shell-snapshots-fake >nul & start "" /b ' + q(PYTHON) + ' sleeper.py 15']
        else:
            jobs = [
                "true shell-snapshots-fake; nohup " + PYTHON + " sleeper.py 15 >/dev/null 2>&1 &",
                "true shell-snapshots-fake; nohup /bin/sleep 17 >/dev/null 2>&1 & sleep 3",
                "true shell-snapshots-fake; " + PYTHON + " -c 'import os, time; os.setsid(); time.sleep(16)' >/dev/null 2>&1 &",
            ]
        jobs_started = time.time()
        for job in jobs:
            subprocess.Popen(fake + [job], cwd=str(w.allowed), env=env)

        def rows():
            path = w.state("Altiplano", "unleased.jsonl")
            if not path.exists():
                return []
            return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]

        def find(text):
            return [r for r in rows() if r["event"] == "seen" and any(text in c for c in r.get("commands", []))]

        def own(text):
            """The job's own record, not one of its tool shell, which names the job among its commands too. The second
            job's shell lives 3 s, the sandbox's threshold, plus what starting and ending it costs, so it is recorded as
            a long command itself: after the job when the scans miss it at that age, before the job when one meets it
            (Altiplano 2026-10-03, suite started by the dispatcher: the first record with "sleep 17" was the shell's)."""
            return [r for r in find(text) if r["how"] != "tool shell"]
        overdue = []

        def waited(text, what):
            """A record is due about 5 s after the jobs start (threshold 3 s, a scan every 2 s). The first one still
            missing 10 s after the start has the processes of all the jobs noted for the failure message, while they
            still run (they live 15 to 17 s); each wait lasts 25 s in all, as before."""
            first = max(0.5, jobs_started + 10 - time.time())
            try:
                return w.wait(lambda: own(text), first, what)
            except AssertionError:
                if not overdue:
                    overdue.append("  the jobs' processes " + format(time.time() - jobs_started, ".0f") + " s after their start:\n"
                                   + w.process_evidence(["sleeper.py 15", "sleep 17", "time.sleep(16)"], jobs_started - 1))
            return w.wait(lambda: own(text), 25 - first, what + " (25 s in all)",
                          evidence=lambda: overdue[0] + "\n" + w.unleased_evidence("Altiplano"))
        nohup_py = waited("sleeper.py 15", "nohup python job")
        if WINDOWS:
            measured("escapes.detached_python_windows", {k: nohup_py[0][k] for k in ("how", "desk", "age", "session")})
            self.assertEqual(nohup_py[0]["how"], "left the Claude tree (environment marker)")
            time.sleep(3)
            self.assertFalse(find("sleeper.py 14"), "a leased job must not count as unleased")
            w.stop()
            return
        nohup_sleep = waited("sleep 17", "nohup /bin/sleep job")
        setsid_py = waited("time.sleep(16)", "setsid python job")
        measured("escapes.nohup_python", {k: nohup_py[0][k] for k in ("how", "desk", "age", "session")})
        measured("escapes.nohup_apple_sleep", {k: nohup_sleep[0][k] for k in ("how", "desk", "age")})
        measured("escapes.setsid_python", {k: setsid_py[0][k] for k in ("how", "desk", "age", "session")})
        measured("escapes.records_with_sleep_17", [[r["how"], r["age"], r.get("note", "")] for r in find("sleep 17")])
        self.assertEqual(nohup_sleep[0]["how"], "backgrounded, its tool shell gone")
        self.assertEqual(setsid_py[0]["how"], "left the Claude tree (environment marker)")
        self.assertEqual(setsid_py[0]["session"], "fake-session")
        time.sleep(3)
        self.assertFalse(find("sleeper.py 14"), "a leased job must not count as unleased")
        measured("escapes.leased_counted", len(find("sleeper.py 14")))
        w.wait(lambda: len([r for r in rows() if r["event"] == "ended"]) >= 3, 30, "ended records")
        w.stop()


def measured(key, value):
    RESULTS[key] = value
    print("MEASURED " + key + " = " + json.dumps(value), flush=True)


class World:
    """One sandbox: a data folder (the synced leases/ and logs/), a config folder, per-machine local folders, an
    allowed root with job scripts, a folder outside it, and a ClaudeMail stub."""

    def __init__(self, name: str, extra: dict = None):
        self.root = SCRATCH / name
        if self.root.exists():
            shutil.rmtree(self.root)
        self.data = self.root / "data"
        self.config = self.root / "config"
        self.allowed = self.root / "allowed"
        self.outside = self.root / "outside"
        for folder in [self.data, self.config, self.allowed, self.outside]:
            folder.mkdir(parents=True)
        (self.root / "mail.py").write_text(STUB_MAIL, encoding="utf-8")
        for name_, text in JOBS.items():
            (self.allowed / name_).write_text(text, encoding="utf-8")
        (self.outside / "evil.py").write_text("print('should never run')\n", encoding="utf-8")
        with open(SERVICE / "config" / "defaults.json", encoding="utf-8") as fh:
            config = json.load(fh)
        config.update({"mail_script": str(self.root / "mail.py"), "allowed_roots": [str(self.allowed)], "notify": False,
                       "tick_seconds": 0.5, "sample_seconds": 1, "smoothing_seconds": 3, "overrun_samples": 2,
                       "unleased_check_seconds": 2, "unleased_after_seconds": 3, "answer_wait_seconds": 8,
                       "reports_via": "files",         # "postman" would publish into this machine's real spool
                       "headroom_by_dimension": {}})   # the admission tests count on 0.85 everywhere; the defaults' own
                                                       # per-dimension values are tested in test_default_headroom
        config.update(extra or {})
        (self.config / "defaults.json").write_text(json.dumps(config, indent=1), encoding="utf-8")
        self.procs = []
        WORLDS.append(self)

    def env(self, machine: str, **extra) -> dict:
        # Nothing of the session or the lease the suite itself runs under. No Claude variables: a registered session id
        # made the detector use that session's real desk (Mistral 2026-09-28). No LeaseResources variables: run as a
        # leased job, as the house rule asks, every process of the suite inherited the runner's LEASERES_LEASE, and the
        # detector rightly passes over a leased job's processes, so T12's detached job was never recorded (Stahlwerk and
        # Moosfels 2026-10-03; Moosfels' pass of 2026-09-27 was a run without a lease). Tests set what they need through
        # **extra.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "LEASERES_"))}
        env.update({"LEASERES_DATA": str(self.data), "LEASERES_CONFIG": str(self.config), "LEASERES_MACHINE": machine,
                    "LEASERES_LOCAL": str(self.root / ("local-" + machine))})
        env.update(extra)
        return env

    def res(self, machine: str, *args, cwd=None, timeout=60, **env):
        # A request is made as a Claude session unless the test says otherwise: since 2026-12-03 a lease that names no
        # requesting session is a program's, and its notices are logged, not mailed. Only the request records it.
        if args[0] == "request" and "CLAUDE_CODE_SESSION_ID" not in env:
            env["CLAUDE_CODE_SESSION_ID"] = "test-session"
        run = subprocess.run([PYTHON, "-B", str(RES)] + list(args), capture_output=True, text=True, timeout=timeout,
                             cwd=str(cwd or self.allowed), env=self.env(machine, **env))
        return run

    def dispatcher(self, machine: str, **env) -> subprocess.Popen:
        out = open(self.root / ("dispatcher-" + machine + ".out"), "ab")
        self.files = getattr(self, "files", []) + [out]
        proc = subprocess.Popen([PYTHON, "-B", str(RES), "dispatch"], stdout=out, stderr=subprocess.STDOUT,
                                env=self.env(machine, **env), cwd=str(SERVICE))
        self.procs.append(proc)
        self.wait(lambda: list((self.data / "leases" / machine / "reports").glob("*.json")), 20, "dispatcher report")
        return proc

    def stop(self):
        """Kill every process this sandbox started: the dispatchers and keepers it launched with their trees, and
        anything whose command line names the sandbox folder (detached runners, their jobs, stand-in Claude processes)."""
        victims = {}
        for proc in self.procs:
            try:
                root = psutil.Process(proc.pid)
                for p in [root] + root.children(recursive=True):
                    victims[p.pid] = p
            except psutil.Error:
                pass
        victims.update(processes_in(self.root))
        for p in victims.values():
            try:
                p.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(list(victims.values()), timeout=5)
        for proc in self.procs:
            try:
                proc.wait(1)
            except (subprocess.TimeoutExpired, OSError):
                pass
        for fh in getattr(self, "files", []):
            fh.close()

    def mails(self) -> list:
        path = self.root / "mail.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def mail_matching(self, text: str) -> list:
        return [m for m in self.mails() if text in m.get("subject", "")]

    def state(self, machine: str, name: str) -> Path:
        """A file in that machine's local lease state (not synced since 2026-09-28)."""
        return self.root / ("local-" + machine) / "leases" / name

    def joblog(self, ident: str) -> Path:
        return self.data / "logs" / "leases" / (ident + ".log")

    def lease(self, machine: str, ident: str) -> dict:
        try:
            return json.loads(self.state(machine, ident + ".json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def logtext(self, machine: str) -> str:
        return "".join(p.read_text(encoding="utf-8") for p in sorted((self.data / "logs").glob("leaseresources." + machine.casefold() + ".*")))

    @staticmethod
    def process_evidence(texts: list, since: float) -> str:
        """The live processes started after `since` whose command line holds one of `texts`, with the environment
        markers the unleased detector goes by. For a compliance test whose record is overdue, taken while the job still
        runs: command line and parent are read only of the young processes, because on Moosfels with 400 processes
        (2026-10-03) a pass asking every process's parent took 3.4 to 6 s and every command line another 1.5 s, longer
        than the job had left to live (Windows takes a snapshot of the whole table for each parent asked)."""
        lines = []
        for proc in psutil.process_iter(["pid", "create_time"]):
            if float(proc.info.get("create_time") or 0) < since or proc.info["pid"] == os.getpid():
                continue
            try:
                cmd = " ".join(proc.cmdline())
                parent = proc.ppid()
            except (psutil.Error, OSError):
                continue
            if not any(text in cmd for text in texts):
                continue
            try:
                env = proc.environ()
                marks = json.dumps({k: env[k] for k in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "LEASERES_LEASE")
                                    if k in env})
            except (psutil.Error, OSError) as exc:
                marks = "environment unreadable: " + type(exc).__name__
            lines.append("    " + str(proc.info["pid"]) + " <" + str(parent) + "> age "
                         + format(time.time() - float(proc.info.get("create_time") or 0), ".0f") + " s " + marks + " :: " + cmd[-100:])
        return "\n".join(lines or ["    no live process with any of " + json.dumps(texts) + " in its command line"])

    def unleased_evidence(self, machine: str) -> str:
        """The last compliance records and the dispatcher's last log lines, short enough to arrive in the mailed log
        tail when the suite runs on another machine."""
        path = self.state(machine, "unleased.jsonl")
        rows = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines = ["  " + str(len(rows)) + " compliance records, the last:"] + ["    " + row[:240] for row in rows[-4:]]
        lines.append("  dispatcher log, last lines:")
        lines.extend("    " + line[:240] for line in self.logtext(machine).splitlines()[-5:])
        return "\n".join(lines)

    @staticmethod
    def wait(cond, timeout, what="condition", step=0.25, evidence=None):
        """`evidence`, a function returning text, is called when the wait times out and its text added to the failure."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = cond()
            if value:
                return value
            time.sleep(step)
        raise AssertionError("timed out after " + str(timeout) + " s waiting for " + what
                             + ("\n" + evidence() if evidence is not None else ""))


def lease_id(output: str) -> str:
    for word in output.replace(":", " ").replace("`", " ").split():      # the unknown-desk warning quotes the id in backticks
        if word.startswith("L") and "-" in word and word[1:7].isdigit():
            return word
    raise AssertionError("no lease id in: " + output)


def pid_alive(pid: int) -> bool:
    try:
        p = psutil.Process(pid)
        return p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


class T1TrialKill(Base):
    """R1 and the process-tree kill: a runaway command with children, a grandchild, a setsid child and an orphaned
    new-session grandchild is killed at 10 s, and the profile shows its peaks on cpu, ram, disk, net and a simulated GPU."""

    def test_runaway_tree(self):
        w = World("trial", {"file_dimensions": {}})
        gpu = w.root / "gpu.json"
        cfg = json.loads((w.config / "defaults.json").read_text())
        cfg["file_dimensions"] = {"gpu:9": {"capacity": 100, "file": str(gpu), "label": "simulated GPU"}}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        script = w.outside / "tree.py"
        script.write_text(TRIAL_TREE, encoding="utf-8")
        pids_file = w.root / "pids.json"
        t0 = time.monotonic()
        run = w.res("Altiplano", "trial", "--json", "--", PYTHON, str(script), str(pids_file), str(gpu), cwd=w.root, timeout=60)
        wall = time.monotonic() - t0
        self.assertEqual(run.returncode, 3, run.stderr)          # cut off: lease needed
        record = json.loads(run.stdout)
        pids = json.loads(pids_file.read_text())
        everyone = set(pids["all"]) | set(pids.get("all2", [])) | {pids[k] for k in "abcdef"} | {pids["main"]}
        time.sleep(0.5)
        alive = [p for p in everyone if pid_alive(p)]
        measured("R1.trial_seconds", record["seconds"])
        measured("R1.wall_seconds", round(wall, 2))
        measured("R1.processes_in_tree", len(everyone))
        measured("R1.killed_reported", len(record["killed"]))
        measured("R1.alive_after", alive)
        prof = {d: round(v["peak"], 1) for d, v in record["profile"].items()}
        measured("R1.peaks", prof)
        self.assertFalse(record["finished"])
        self.assertGreaterEqual(record["seconds"], 9.9)
        self.assertLess(record["seconds"], 11.5)
        self.assertEqual(alive, [], "processes survived the trial")
        self.assertGreaterEqual(record["profile"]["cpu"]["peak"], 1.5)
        self.assertGreaterEqual(record["profile"]["ram"]["peak"], 400e6)
        disks = {d: v["peak"] for d, v in record["profile"].items() if d.startswith("disk:")}
        self.assertGreaterEqual(max(disks.values()), 30e6, disks)
        nets = {d: v["peak"] for d, v in record["profile"].items() if d.startswith("net:")}
        self.assertGreaterEqual(max(nets.values()), 3e6, nets)
        self.assertEqual(record["profile"]["gpu:9"]["peak"], 70)
        w.stop()

    def test_quick_command_finishes(self):
        w = World("trial-quick", {"file_dimensions": {"gpu:VeryLongSimulatedName0": {"capacity": 100, "file": "/nonexistent.json"}}})
        run = w.res("Altiplano", "trial", "--", PYTHON, "-c", "print('quick')")
        self.assertEqual(run.returncode, 0, run.stderr)
        long_line = [l for l in run.stdout.splitlines() if "gpu:VeryLongSimulatedName0" in l][0]
        self.assertIn("gpu:VeryLongSimulatedName0  ", long_line, "a long dimension name must not run into its value")
        self.assertIn("no lease needed", run.stdout)
        self.assertIn("quick", run.stdout)
        first = run.stdout.splitlines()[0]
        measured("R1.quick_trial_line", first)


class T3Queue(Base):
    """R3: two GPU-heavy leases (GPU simulated as a file dimension gpu:9, beside any real GPU): the second queues on gpu:9 and its owner gets mail
    when it is granted; no overtaking on a dimension a lease ahead needs (D-261113-1); a queued run order starts on grant;
    refusal names the dimension."""

    def test_gpu_queue(self):
        w = World("queue")
        gpu = w.root / "gpu.json"
        cfg = json.loads((w.config / "defaults.json").read_text())
        cfg["file_dimensions"] = {"gpu:9": {"capacity": 100, "file": str(gpu), "label": "simulated GPU"}}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")
        t = time.monotonic()
        a = w.res("Altiplano", "request", "--need", "gpu:9=60,cpu=0.5", "--for", "2m", "--desk", "Altiplano:DeskA")
        answer_a = time.monotonic() - t
        self.assertIn("granted", a.stdout, a.stdout + a.stderr)
        la = lease_id(a.stdout)
        measured("R3.first_answer_seconds", round(answer_a, 2))
        run_a = w.res("Altiplano", "run", "--lease", la, "--", PYTHON, str(w.allowed / "gpuuser.py"), str(gpu), "60", "8")
        self.assertEqual(run_a.returncode, 0, run_a.stdout + run_a.stderr)
        b = w.res("Altiplano", "request", "--need", "gpu:9=60", "--for", "2m", "--desk", "Altiplano:DeskB")
        self.assertIn("queued", b.stdout, b.stdout + b.stderr)
        self.assertIn("gpu:9", b.stdout)
        lb = lease_id(b.stdout)
        c = w.res("Altiplano", "request", "--need", "gpu:9=50", "--for", "2m", "--desk", "Altiplano:DeskC")
        self.assertIn("queued", c.stdout)
        lc = lease_id(c.stdout)
        run_c = w.res("Altiplano", "run", "--lease", lc, "--", PYTHON, str(w.allowed / "sleepy.py"), "2")
        self.assertIn("Run order written", run_c.stdout, run_c.stdout + run_c.stderr)
        measured("R3.second_answer", b.stdout.splitlines()[0])
        w.wait(lambda: w.lease("Altiplano", lb).get("state") == "granted", 40, "B granted after A ends")
        a_end = w.lease("Altiplano", la).get("ended")
        b_granted = w.lease("Altiplano", lb).get("granted")
        grant_mail = w.wait(lambda: [m for m in w.mail_matching("granted") if m["to"] == "Altiplano:DeskB"], 10, "grant mail to DeskB")
        measured("R3.A_ended_B_granted", [a_end, b_granted])
        measured("R3.grant_mail_subject", grant_mail[0]["subject"])
        self.assertEqual(w.lease("Altiplano", lc).get("state"), "queued", "C must not overtake while B holds gpu")
        rel = w.res("Altiplano", "release", lb)
        self.assertIn("released", rel.stdout, rel.stdout + rel.stderr)
        w.wait(lambda: w.lease("Altiplano", lc).get("state") in ("running", "finished"), 20, "C started after B released")
        w.wait(lambda: w.mail_matching("finished") and any(m["to"] == "Altiplano:DeskC" for m in w.mail_matching("finished")), 20, "C finished mail")
        started_mail = [m for m in w.mail_matching("started") if m["to"] == "Altiplano:DeskC"]
        self.assertTrue(started_mail, "queued run order should mail when it starts")
        finished_a = [m for m in w.mail_matching("finished") if m["to"] == "Altiplano:DeskA"]
        self.assertTrue(finished_a)
        self.assertIn("done", finished_a[0]["body"])
        big = w.res("Altiplano", "request", "--need", "ram=10T", "--for", "1m", "--desk", "Altiplano:DeskA")
        self.assertIn("refused", big.stdout)
        self.assertIn("ram", big.stdout)
        measured("R3.refusal", big.stdout.splitlines()[0])
        nogpu = w.res("Altiplano", "request", "--need", "tpu=1", "--for", "1m", "--desk", "Altiplano:DeskA")
        measured("R3.no_such_kind", nogpu.stdout.splitlines()[0])
        self.assertIn("refused", nogpu.stdout)
        w.stop()


class T23Overtake(Base):
    """D-261113-1: a request that fits with every queued lease ahead of it counted as granted overtakes a blocked queue
    head, both when it is asked and when the queue is served; on the head's blocked dimension nothing overtakes, even a
    request that would fit beside the granted leases alone. Two simulated GPUs (gpu:9, gpu:8; limit 85 each)."""

    def test_overtake_with_reservation(self):
        w = World("overtake")
        cfg = json.loads((w.config / "defaults.json").read_text())
        cfg["file_dimensions"] = {}
        for dim in ["gpu:9", "gpu:8"]:
            path = w.root / (dim.replace(":", "") + ".json")
            path.write_text(json.dumps({"total": 0, "pids": {}}))
            cfg["file_dimensions"][dim] = {"capacity": 100, "file": str(path), "label": "simulated " + dim}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")

        def ask(need, desk):
            out = w.res("Altiplano", "request", "--need", need, "--for", "5m", "--desk", "Altiplano:" + desk)
            return out.stdout + out.stderr, lease_id(out.stdout)

        def state(ident):
            return w.lease("Altiplano", ident).get("state")

        a_out, la = ask("gpu:9=60", "DeskA")                  # granted, never started: planned on gpu:9
        self.assertIn("granted", a_out)
        a2_out, la2 = ask("gpu:8=60", "DeskA2")               # the same on gpu:8
        self.assertIn("granted", a2_out)
        b_out, lb = ask("gpu:9=70", "DeskB")                  # the head: 60 + 70 > 85 on gpu:9
        self.assertIn("queued at position 1", b_out)
        self.assertEqual(w.lease("Altiplano", lb).get("waits_for"), "gpu:9")
        c_out, lc = ask("cpu=0.25", "DeskC")                  # shares nothing with the head: overtakes when asked
        self.assertIn("granted", c_out, "a cpu-only request must overtake a head blocked on gpu:9")
        d_out, ld = ask("gpu:9=20", "DeskD")                  # 60 + 20 fits beside A alone, but not with B reserved
        self.assertIn("queued at position 2", d_out)
        self.assertIn("queued ahead", d_out)
        e_out, le = ask("gpu:8=60", "DeskE")                  # waits for A2 on gpu:8, behind B and D
        self.assertIn("queued at position 3", e_out)
        measured("D-261113-1.overtake_answer", [l for l in c_out.splitlines() if l.startswith("granted")][0])
        measured("D-261113-1.reserved_answer", [l for l in d_out.splitlines() if l.startswith("queued")][0])

        rel = w.res("Altiplano", "release", la2)
        self.assertIn("released", rel.stdout, rel.stdout + rel.stderr)
        w.wait(lambda: state(le) == "granted", 20, "E granted past the blocked B and D once gpu:8 is free")
        self.assertEqual(state(lb), "queued", "B must stay queued while A holds gpu:9")
        self.assertEqual(state(ld), "queued", "D must not take gpu:9 room that B, ahead of it, needs")

        rel = w.res("Altiplano", "release", la)
        self.assertIn("released", rel.stdout, rel.stdout + rel.stderr)
        w.wait(lambda: state(lb) == "granted", 20, "B granted once A is gone")
        time.sleep(3)                                         # a few dispatcher ticks: D must count B, granted in that pass
        self.assertEqual(state(ld), "queued", "D (20) must not fit beside B (70), granted in the same pass")
        rel = w.res("Altiplano", "release", lb)
        self.assertIn("released", rel.stdout, rel.stdout + rel.stderr)
        w.wait(lambda: state(ld) == "granted", 20, "D granted once B is gone")
        for ident in [lc, ld, le]:
            w.res("Altiplano", "release", ident)
        w.stop()

    def test_extend_tests_only_what_it_raises(self):
        """`res extend --need` changes only the dimensions it names, and only a raise is tested against what is free:
        on Mistral on 2026-11-13 a lease holding 180 of 186.3 MB/s on PhysicalDrive6, with 13.1 MB/s unleased there,
        was refused more of PhysicalDrive2 because PhysicalDrive6 was tested again (L261113-141333440). Here gpu:9 is
        held at 80 of 85 with 20 unleased, and gpu:8 is raised."""
        w = World("extendraise")
        cfg = json.loads((w.config / "defaults.json").read_text())
        cfg["file_dimensions"] = {}
        files = {}
        for dim in ["gpu:9", "gpu:8"]:
            files[dim] = w.root / (dim.replace(":", "") + ".json")
            files[dim].write_text(json.dumps({"total": 0, "pids": {}}))
            cfg["file_dimensions"][dim] = {"capacity": 100, "file": str(files[dim]), "label": "simulated " + dim}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")
        a = w.res("Altiplano", "request", "--need", "gpu:9=80,gpu:8=10", "--for", "5m", "--desk", "Altiplano:DeskA")
        self.assertIn("granted", a.stdout, a.stdout + a.stderr)
        la = lease_id(a.stdout)
        files["gpu:9"].write_text(json.dumps({"total": 20, "pids": {}}))   # someone else's 20 on gpu:9
        time.sleep(4)                                     # past smoothing_seconds (3): the window holds only the 20

        def extend(need):
            out = w.res("Altiplano", "extend", la, "--need", need)
            return out.stdout + out.stderr

        other = extend("gpu:8=50")
        measured("extend.raise_beside_a_full_dimension", other.strip())
        self.assertIn("need now", other, "gpu:9, not named, must not be tested again")
        self.assertEqual(w.lease("Altiplano", la)["need"].get("gpu:8"), 50.0)
        self.assertEqual(w.lease("Altiplano", la)["need"].get("gpu:9"), 80.0)
        more = extend("gpu:9=90")                         # 20 + 90 > 85: a raise is still tested
        measured("extend.raise_refused", more.strip())
        self.assertIn("refused", more)
        self.assertIn("gpu:9: unleased 20", more)
        self.assertEqual(w.lease("Altiplano", la)["need"].get("gpu:9"), 80.0)
        less = extend("gpu:9=70")                         # a cut always fits, although 20 + 70 > 85
        self.assertIn("need now", less)
        self.assertEqual(w.lease("Altiplano", la)["need"].get("gpu:9"), 70.0)
        w.res("Altiplano", "release", la)
        w.stop()

    def test_disk_need_capped_not_refused(self):
        """D-261114-1: a disk need above the limit is cut to the limit and granted, not refused (a disk-bound job's
        trial peak x 1.25 always exceeded capacity x 0.85); a capped lease is held to the capacity itself, so traffic
        nobody leased does not keep it waiting; cpu and ram above the limit stay refused. disk:sim, capacity 100."""
        w = World("diskcap")
        cfg = json.loads((w.config / "defaults.json").read_text())
        path = w.root / "disksim.json"
        path.write_text(json.dumps({"total": 0, "pids": {}}))
        cfg["file_dimensions"] = {"disk:sim": {"capacity": 100, "file": str(path), "label": "simulated disk"}}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")

        def ask(need, desk):
            out = w.res("Altiplano", "request", "--need", need, "--for", "5m", "--desk", "Altiplano:" + desk)
            return out.stdout + out.stderr

        a_out = ask("disk:sim=150", "DeskA")
        measured("D-261114-1.capped_answer", [l for l in a_out.splitlines() if l.startswith("granted")][0])
        self.assertIn("granted", a_out)
        self.assertIn("disk:sim capped at 85", a_out)
        la = lease_id(a_out)
        self.assertEqual(w.lease("Altiplano", la)["need"]["disk:sim"], 85.0)
        self.assertEqual(w.lease("Altiplano", la)["capped"], ["disk:sim"])
        same = w.res("Altiplano", "extend", la, "--need", "disk:sim=85")
        self.assertIn("need now", same.stdout + same.stderr)
        self.assertEqual(w.lease("Altiplano", la)["capped"], ["disk:sim"], "an unchanged amount keeps the cap")
        older = w.state("Altiplano", la + ".json")           # a lease written before 2026-11-14 has no 'capped'
        record = json.loads(older.read_text())
        del record["capped"]
        older.write_text(json.dumps(record))
        more = w.res("Altiplano", "extend", la, "--need", "cpu=0.5")
        self.assertIn("need now", more.stdout + more.stderr, "an older lease can still be extended")
        b_out = ask("disk:sim=10", "DeskB")                  # 85 leased + 10 > 85 allowed
        self.assertIn("queued", b_out)
        lb = lease_id(b_out)
        refused = ask("ram=10T", "DeskC")
        self.assertIn("refused", refused)
        w.res("Altiplano", "release", lb)
        w.res("Altiplano", "release", la)
        path.write_text(json.dumps({"total": 10, "pids": {}}))   # 10 that nobody leased
        time.sleep(4)                                        # past smoothing_seconds (3)
        d_out = ask("disk:sim=200", "DeskD")                 # capped at 85: 10 + 85 fits under the capacity of 100
        self.assertIn("granted", d_out, "a capped need must not wait for unleased traffic to fall to zero")
        w.res("Altiplano", "release", lease_id(d_out))
        w.stop()

    def test_default_headroom(self):
        """2026-11-18: the shipped headroom_by_dimension lets a lease take a whole disk or GPU (1.0), and a machine's
        own headroom_by_dimension is merged into it key by key instead of replacing it. disk:sim and gpu:9, capacity 100."""
        with open(SERVICE / "config" / "defaults.json", encoding="utf-8") as fh:
            shipped = json.load(fh)["headroom_by_dimension"]
        self.assertEqual(shipped["disk"], 1.0)
        w = World("headroomdefault", {"headroom_by_dimension": shipped})
        cfg = json.loads((w.config / "defaults.json").read_text())
        disk, gpu = w.root / "disksim.json", w.root / "gpu9.json"
        for path in (disk, gpu):
            path.write_text(json.dumps({"total": 0, "pids": {}}))
        cfg["file_dimensions"] = {"disk:sim": {"capacity": 100, "file": str(disk), "label": "simulated disk"},
                                  "gpu:9": {"capacity": 100, "file": str(gpu), "label": "simulated gpu:9"}}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        (w.config / "altiplano.json").write_text(json.dumps({"headroom_by_dimension": {"vram": 0.95}}))
        w.dispatcher("Altiplano")

        def ask(need, desk):
            out = w.res("Altiplano", "request", "--need", need, "--for", "5m", "--desk", "Altiplano:" + desk)
            return out.stdout + out.stderr

        now = w.res("Altiplano", "now").stdout
        self.assertIn("disk 1.0", now, "the machine's vram entry must not drop the default disk entry")
        self.assertIn("vram 0.95", now)
        whole = ask("disk:sim=100,gpu:9=100", "DeskA")
        self.assertIn("granted", whole, "a whole disk and a whole GPU can be leased")
        self.assertNotIn("capped", whole)
        w.res("Altiplano", "release", lease_id(whole))
        over = ask("disk:sim=150", "DeskB")
        self.assertIn("disk:sim capped at 100", over)
        w.res("Altiplano", "release", lease_id(over))
        self.assertIn("refused", ask("gpu:9=101", "DeskC"), "a GPU need above its capacity is still refused")
        w.stop()

    def test_queued_notice(self):
        """D-261113-2: a lease still queued queue_notice_minutes after its answer gets one notice naming what blocks it
        and how to give it back; the report carries waits_for."""
        w = World("queuenotice")
        cfg = json.loads((w.config / "defaults.json").read_text())
        path = w.root / "gpu9.json"
        path.write_text(json.dumps({"total": 0, "pids": {}}))
        cfg["file_dimensions"] = {"gpu:9": {"capacity": 100, "file": str(path), "label": "simulated gpu:9"}}
        cfg["queue_notice_minutes"] = 0.05                    # 3 seconds
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")
        a = w.res("Altiplano", "request", "--need", "gpu:9=60", "--for", "5m", "--desk", "Altiplano:DeskA")
        self.assertIn("granted", a.stdout, a.stdout + a.stderr)
        b = w.res("Altiplano", "request", "--need", "gpu:9=60", "--for", "5m", "--desk", "Altiplano:DeskB",
                  "--why", "blocked on purpose")
        self.assertIn("queued", b.stdout, b.stdout + b.stderr)
        lb = lease_id(b.stdout)
        mails = w.wait(lambda: [m for m in w.mail_matching("still queued") if m["to"] == "Altiplano:DeskB"], 20,
                       "the queued notice to DeskB")
        body = mails[0]["body"]
        measured("D-261113-2.notice_subject", mails[0]["subject"])
        for part in ["gpu:9", "blocked on purpose", "res release " + lb, "position 1"]:
            self.assertIn(part, body)
        self.assertIn("queued", w.lease("Altiplano", lb).get("notices", {}))
        time.sleep(3)                                         # more ticks: still one notice
        self.assertEqual(len([m for m in w.mail_matching("still queued") if m["to"] == "Altiplano:DeskB"]), 1)
        record = w.lease("Altiplano", lb)
        self.assertEqual(record.get("waits_for"), "gpu:9")
        self.assertIn("leased 60 %", record.get("waiting", ""), record)
        status = w.res("Altiplano", "status", lb)
        self.assertIn("waiting", status.stdout, status.stdout + status.stderr)
        self.assertIn("leased 60 %", status.stdout)
        w.res("Altiplano", "release", lb)
        w.res("Altiplano", "release", lease_id(a.stdout))
        w.stop()


class T24ChainedRuns(Base):
    """A queue of short run orders on one dimension moves on within about a tick of each job's end, not at the next
    sample: starts and ends are watched every tick, while metering stays on sample_seconds (5 here, as in production).
    Before 2026-11-20 a chain of 1-second moves on Mistral idled up to 5 s between jobs."""

    def test_next_granted_within_a_tick(self):
        w = World("chain", {"sample_seconds": 5, "tick_seconds": 0.5})
        gpu = w.root / "gpu.json"
        gpu.write_text(json.dumps({"total": 0, "pids": {}}), encoding="utf-8")
        cfg = json.loads((w.config / "defaults.json").read_text())
        cfg["file_dimensions"] = {"gpu:9": {"capacity": 100, "file": str(gpu), "label": "simulated GPU"}}
        (w.config / "defaults.json").write_text(json.dumps(cfg))
        w.dispatcher("Altiplano")
        ids = []
        for n in range(4):
            r = w.res("Altiplano", "request", "--need", "gpu:9=60", "--for", "2m", "--desk", "Altiplano:Chain")
            self.assertIn("queued" if n else "granted", r.stdout, r.stdout + r.stderr)
            ids.append(lease_id(r.stdout))
        for ident in ids[1:]:
            order = w.res("Altiplano", "run", "--lease", ident, "--", PYTHON, str(w.allowed / "sleepy.py"), "1")
            self.assertIn("Run order written", order.stdout, order.stdout + order.stderr)
        first = w.res("Altiplano", "run", "--lease", ids[0], "--", PYTHON, str(w.allowed / "sleepy.py"), "1")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        w.wait(lambda: w.lease("Altiplano", ids[-1]).get("state") == "finished", 60, "the last of the chain finished",
               evidence=lambda: w.logtext("Altiplano")[-3000:])
        gaps = []
        for before, after in zip(ids, ids[1:]):
            ended = res_time(w.lease("Altiplano", before)["ended"])
            granted = res_time(w.lease("Altiplano", after)["granted"])
            gaps.append(granted - ended)
        measured("chain.end_to_next_grant_seconds", gaps)
        self.assertLessEqual(max(gaps), 2.0, "grant gaps " + str(gaps) + " (the stamps have whole seconds)")
        w.stop()


def res_time(stamp: str) -> float:
    import datetime
    return datetime.datetime.fromisoformat(stamp).timestamp()


class T4Overrun(Base):
    """R4: a lease that exceeds its declared RAM produces mail to its owner and is not killed; completion mail carries
    the log tail. Also stall and past-duration mail."""

    def test_ram_overrun(self):
        w = World("overrun")
        w.dispatcher("Altiplano")
        req = w.res("Altiplano", "request", "--need", "ram=100M,cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner")
        lid = lease_id(req.stdout)
        run = w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "ramhog.py"), "600", "15")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        t0 = time.monotonic()
        mail = w.wait(lambda: w.mail_matching("uses more ram"), 30, "overrun mail")
        after = time.monotonic() - t0
        pid = w.lease("Altiplano", lid).get("pid")
        measured("R4.overrun_mail_after_seconds", round(after, 1))
        measured("R4.overrun_mail_first_line", mail[0]["body"].splitlines()[0])
        self.assertTrue(pid and pid_alive(pid), "the job must keep running after the overrun mail")
        self.assertEqual(mail[0]["to"], "Altiplano:Owner")
        fin = w.wait(lambda: w.mail_matching("finished"), 40, "completion mail")
        self.assertIn("still holding", fin[0]["body"])
        self.assertIn("done", fin[0]["body"])
        measured("R4.completion_subject", fin[0]["subject"])
        peak = w.lease("Altiplano", lid).get("peak", {})
        measured("R4.recorded_peaks", {d: round(v) for d, v in peak.items()})
        self.assertGreaterEqual(peak.get("ram", 0), 600e6)
        peak_line = [l for l in fin[0]["body"].splitlines() if l.startswith("Peak use")][0]
        measured("R4.completion_peak_line", peak_line)
        self.assertNotIn("ram 0 B", peak_line)
        measured("R4.overrun_mails", len(w.mail_matching("uses more ram")))
        w.stop()

    def test_stall_and_duration(self):
        w = World("stall", {"stall_minutes": 0.1})
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "3s", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "silent.py"), "20")
        t0 = time.monotonic()
        dur = w.wait(lambda: w.mail_matching("ran past its duration"), 20, "duration mail")
        t_dur = time.monotonic() - t0
        stall = w.wait(lambda: w.mail_matching("looks stalled"), 30, "stall mail")
        t_stall = time.monotonic() - t0
        measured("R4.duration_mail_after_seconds", round(t_dur, 1))
        measured("R4.stall_mail_after_seconds", round(t_stall, 1))
        self.assertTrue(pid_alive(w.lease("Altiplano", lid).get("pid")))
        w.wait(lambda: w.mail_matching("finished"), 30, "completion")
        w.stop()


class T25QuietNotices(Base):
    """Notices that woke sessions with nothing to do (review of 2026-11-19 to 12-03): a stall notice is mailed once per
    lease, and again only after an extension; a lease no Claude session requested (a program's) mails nobody."""

    def test_stall_mailed_once_until_extended(self):
        w = World("stall-once", {"stall_minutes": 0.1})
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "bursty.py"), "4", "10")
        w.wait(lambda: w.mail_matching("looks stalled"), 20, "first stall mail")
        w.wait(lambda: "stalled again " + lid in w.logtext("Altiplano"), 25, "second stall, logged")
        self.assertEqual(len(w.mail_matching("looks stalled")), 1, "the second stall must not be mailed")
        ext = w.res("Altiplano", "extend", lid, "--for", "6m")
        self.assertEqual(ext.returncode, 0, ext.stdout + ext.stderr)
        w.wait(lambda: len(w.mail_matching("looks stalled")) == 2, 25, "stall mail after the extension")
        fin = w.wait(lambda: w.mail_matching("finished"), 40, "completion mail")
        stalls = [l for l in fin[0]["body"].splitlines() if l.startswith("Stalls:")]
        measured("T25.stall_mails", len(w.mail_matching("looks stalled")))
        measured("T25.completion_stall_line", stalls)
        self.assertEqual(len(w.mail_matching("looks stalled")), 2)
        self.assertEqual(len(stalls), 1, fin[0]["body"])
        self.assertIn("4 times, 2 of them as a notice", stalls[0])
        self.assertEqual(w.lease("Altiplano", lid)["notices"]["stall"]["count"], 4)

    def test_restart_keeps_a_stall(self):
        """A dispatcher restart (new code arriving) is not log growth: a job stalled before it stays one stall. The stall
        record is put back in the shape the code before 2026-12-03 wrote, as a lease running at the deploy has it."""
        w = World("stall-restart", {"stall_minutes": 0.1})
        disp = w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "silent.py"), "30")
        w.wait(lambda: w.mail_matching("looks stalled"), 20, "stall mail")
        disp.terminate()
        disp.wait(5)
        path = w.state("Altiplano", lid + ".json")
        lease = json.loads(path.read_text(encoding="utf-8"))
        lease["notices"]["stall"] = {k: lease["notices"]["stall"][k] for k in ("at", "log_bytes")}
        path.write_text(json.dumps(lease), encoding="utf-8")
        w.dispatcher("Altiplano")
        fin = w.wait(lambda: w.mail_matching("finished"), 40, "completion mail")
        text = w.logtext("Altiplano")
        measured("T25.restart_stall_line", [l for l in fin[0]["body"].splitlines() if l.startswith("Stalls:")])
        self.assertEqual(len(w.mail_matching("looks stalled")), 1)
        self.assertNotIn("stalled again " + lid, text)
        self.assertIn("Stalls: no output for 6 s or more, 1 time\n", fin[0]["body"])
        self.assertEqual(w.lease("Altiplano", lid)["notices"]["stall"]["count"], 1)

    def test_program_lease_mails_nobody(self):
        w = World("program-lease")
        w.dispatcher("Altiplano")
        ok = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner",
                            CLAUDE_CODE_SESSION_ID="").stdout)
        run = w.res("Altiplano", "run", "--lease", ok, "--", PYTHON, str(w.allowed / "sleepy.py"), "2")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("mails nobody", run.stdout)
        bad = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner",
                             CLAUDE_CODE_SESSION_ID="").stdout)
        w.res("Altiplano", "run", "--lease", bad, "--", PYTHON, str(w.allowed / "fail.py"))
        w.wait(lambda: w.lease("Altiplano", ok).get("state") == "finished" and w.lease("Altiplano", bad).get("state") == "failed",
               30, "both program leases ended")
        time.sleep(2)
        text = w.logtext("Altiplano")
        measured("T25.program_lease_mails", [m["subject"] for m in w.mails()])
        self.assertEqual(w.mails(), [])
        self.assertIn("not mailed, the lease names no requesting session (a program's): Leased job " + ok + " finished", text)
        self.assertIn("notified: LeaseResources: Leased job " + bad + " failed", text)
        self.assertNotIn("notified: LeaseResources: Leased job " + ok, text)


@POSIX_ONLY
class T5Survive(Base):
    """R5 as far as possible here: a leased job survives the kill of the shell and process group that started it (what an
    interrupted turn does), and a dispatcher restart; a killed runner is reported as lost; failures are reported."""

    def test_survives_group_kill_and_dispatcher_restart(self):
        w = World("survive")
        disp = w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        env = w.env("Altiplano")
        shell = subprocess.Popen(["/bin/bash", "-c", '"$0" -B "$1" run --lease "$2" -- "$0" "$3" 12; sleep 60',
                                  PYTHON, str(RES), lid, str(w.allowed / "sleepy.py")], env=env, cwd=str(w.allowed),
                                 start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "running", 20, "job running")
        job_pid = w.lease("Altiplano", lid)["pid"]
        os.killpg(shell.pid, signal.SIGINT)
        for later in [signal.SIGHUP, signal.SIGKILL]:
            try:
                os.killpg(shell.pid, later)
            except (ProcessLookupError, PermissionError):
                # Nobody left to signal: the group has died of the signal before. macOS answers EPERM, not ESRCH, as
                # long as the group's dead members are not reaped (Altiplano 2026-10-03: SIGKILL refused in 2 of 30
                # back-to-back triples below the dispatcher, SIGHUP in 30 of 30 with 2 ms between the signals).
                break
        shell.wait(5)
        time.sleep(1)
        survived_group_kill = pid_alive(job_pid)
        measured("R5.job_alive_after_group_kill", survived_group_kill)
        self.assertTrue(survived_group_kill)
        disp.terminate()
        disp.wait(5)
        time.sleep(2)
        w.dispatcher("Altiplano")
        fin = w.wait(lambda: w.mail_matching("finished"), 40, "completion after dispatcher restart")
        body = fin[0]["body"]
        ticks = sum(1 for line in body.splitlines() if line.startswith("tick"))
        measured("R5.ticks_in_mail_tail", ticks)
        self.assertIn("tick 11", body)
        self.assertIn("exit code 0", body)
        w.stop()

    def test_lost_and_failed(self):
        w = World("lost")
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleepy.py"), "60")
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "running", 20, "running")
        run = json.loads(w.state("Altiplano", lid + ".run.json").read_text())
        os.kill(run["runner_pid"], signal.SIGKILL)
        os.kill(run["pid"], signal.SIGKILL)
        lost = w.wait(lambda: w.mail_matching(" lost "), 20, "lost mail")
        measured("R5.lost_subject", lost[0]["subject"])
        lid2 = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid2, "--", PYTHON, str(w.allowed / "fail.py"))
        failed = w.wait(lambda: w.mail_matching("failed"), 20, "failed mail")
        self.assertIn("exit code 3", failed[0]["body"])
        self.assertIn("about to fail", failed[0]["body"])
        measured("R5.failed_subject", failed[0]["subject"])
        w.stop()


class T6CrossMachine(Base):
    """R6 with two machine folders: a request made as Altiplano with --on Mistral is granted by Mistral's dispatcher, the
    answer mail goes to the Altiplano desk, and a run ordered from Altiplano starts on Mistral and reports back."""

    def test_on_other_machine(self):
        w = World("cross")
        w.dispatcher("Altiplano")
        w.dispatcher("Mistral")
        t0 = time.monotonic()
        req = w.res("Altiplano", "request", "--need", "cpu=1", "--for", "2m", "--on", "Mistral", "--desk", "Altiplano:Asker")
        self.assertIn("Sent request", req.stdout, req.stdout + req.stderr)
        lid = lease_id(req.stdout)
        answer = w.wait(lambda: [m for m in w.mail_matching("granted") if m["to"] == "Altiplano:Asker"], 20, "grant mail")
        measured("R6.grant_mail_after_seconds", round(time.monotonic() - t0, 1))
        self.assertEqual(answer[0]["machine"], "Mistral", "the answer must come from Mistral's dispatcher")
        self.assertTrue(w.lease("Mistral", lid))
        self.assertFalse(w.state("Altiplano", lid + ".json").exists())
        synced = sorted(str(p.relative_to(w.data)) for p in (w.data / "leases").rglob("*") if p.is_file())
        measured("R6.synced_files_after", synced)
        self.assertTrue(all(s.replace(chr(92), "/").split("/")[2] in ("reports", "beats") for s in synced), synced)  # requests/asks taken
        run = w.res("Altiplano", "run", "--lease", lid, "--on", "Mistral", "--", PYTHON, str(w.allowed / "sleepy.py"), "3")
        self.assertIn("Run order written", run.stdout, run.stdout + run.stderr)
        fin = w.wait(lambda: [m for m in w.mail_matching("finished") if m["to"] == "Altiplano:Asker"], 30, "finished mail")
        self.assertEqual(fin[0]["machine"], "Mistral")
        log = w.joblog(lid).read_text()
        self.assertIn("starting on Mistral", log)
        measured("R6.finished_subject", fin[0]["subject"])
        status = w.res("Altiplano", "status", lid, "--on", "Mistral")
        self.assertIn("finished", status.stdout)
        w.stop()

    def test_run_order_names_the_desk(self):
        """A run order given right after the request, before the target's report lists the lease, still says which desk
        gets the mail (it printed "and mails  when it starts and ends", Moosfels 2026-10-03). No dispatcher runs here,
        so the report never has the lease: the desk comes from the request while it lies in the target's inbox, and
        once that is gone too the sentence does without a name."""
        w = World("crossdesk")
        req = w.res("Altiplano", "request", "--need", "cpu=1", "--for", "2m", "--on", "Mistral", "--desk", "Altiplano:Asker")
        lid = lease_id(req.stdout)
        program = [PYTHON, str(w.allowed / "sleepy.py"), "1"]
        run = w.res("Altiplano", "run", "--lease", lid, "--on", "Mistral", "--", *program, CLAUDE_CODE_SESSION_ID="test-session")
        self.assertIn("and mails Altiplano:Asker when it starts and ends", run.stdout, run.stdout + run.stderr)
        (w.data / "leases" / "Mistral" / "requests" / (lid + ".json")).unlink()
        run = w.res("Altiplano", "run", "--lease", lid, "--on", "Mistral", "--", *program, CLAUDE_CODE_SESSION_ID="test-session")
        self.assertIn("and mails the lease's desk when it starts and ends", run.stdout, run.stdout + run.stderr)
        run = w.res("Altiplano", "run", "--lease", lid, "--on", "Mistral", "--", *program, CLAUDE_CODE_SESSION_ID="")
        self.assertIn("nobody is mailed when it starts and ends", run.stdout, run.stdout + run.stderr)
        w.stop()


class T8Safety(Base):
    """R8 after D-260927-7: a session's direct local run may use any program; anything that arrives through the synced
    folder (orders from another machine, and files planted there claiming to be local) keeps the program rule in full,
    is refused and logged, and never runs."""

    def test_local_bypass_and_synced_refusals(self):
        w = World("safety")
        w.dispatcher("Altiplano")
        w.dispatcher("Mistral")
        # A link from the allowed root to a script outside it must not help. POSIX: a file symlink. Windows: symlinks
        # need admin rights or Developer Mode, so a directory junction (no privilege needed) tests the same escape.
        if WINDOWS:
            subprocess.run(["cmd", "/c", "mklink", "/J", str(w.allowed / "linkdir"), str(w.outside)], check=True, capture_output=True)
            linked = w.allowed / "linkdir" / "evil.py"
        else:
            (w.allowed / "link.py").symlink_to(w.outside / "evil.py")
            linked = w.allowed / "link.py"
        marker = w.root / "marker-local.txt"
        shell = (["cmd", "/c", "echo local-ok& echo ran> " + str(marker)] if WINDOWS
                 else ["/bin/sh", "-c", "echo local-ok; echo ran > " + str(marker)])
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        run = w.res("Altiplano", "run", "--lease", lid, "--", *shell)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "finished", 20, "local shell run finished")
        self.assertTrue(marker.exists())
        self.assertIn("local-ok", w.joblog(lid).read_text())
        self.assertIn("program rule not applied", w.logtext("Altiplano"))
        measured("R8.local_nonpython_run", w.lease("Altiplano", lid).get("state"))

        cases = {
            "shell": (["cmd", "/c", "echo remote> " + str(w.root / "marker-remote.txt")] if WINDOWS
                      else ["/bin/sh", "-c", "echo remote > " + str(w.root / "marker-remote.txt")]),
            "outside": [PYTHON, str(w.outside / "evil.py")],
            "inline": [PYTHON, "-c", "print(1)"],
            "module": [PYTHON, "-m", "http.server"],
            "link": [PYTHON, str(linked)],
        }
        remote = {}
        rids = []
        for name, argv in cases.items():
            rid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--on", "Mistral", "--desk", "Altiplano:Owner").stdout)
            # The order may arrive before the grant or while the lease queues behind a busy machine; either way the
            # dispatcher starts it only once granted, and then refuses it.
            w.res("Altiplano", "run", "--lease", rid, "--on", "Mistral", "--", *argv)
            w.wait(lambda: w.lease("Mistral", rid).get("state") == "refused", 45, "remote refusal " + name)
            self.assertFalse(w.state("Mistral", rid + ".run.json").exists(), name)
            remote[name] = w.lease("Mistral", rid).get("answer", "")[:100]
            rids.append(rid)
        self.assertFalse((w.root / "marker-remote.txt").exists())
        measured("R8.remote_answers", remote)
        self.assertEqual(w.logtext("Mistral").count("REFUSED"), len(cases), w.logtext("Mistral"))
        self.assertEqual(len(set(rids)), len(cases), rids)          # five requests, five distinct lease ids
        w.wait(lambda: len([m for m in w.mail_matching("refused") if m["machine"] == "Mistral"]) == len(cases), 10, "refusal mails")
        measured("R8.remote_refusals", remote)

        spoof_marker = w.root / "marker-spoof.txt"
        spoofs = {}
        for start in ["res", "dispatcher"]:
            sid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
            order = {"lease": sid, "argv": ["/bin/sh", "-c", "echo spoof > " + str(spoof_marker)], "cwd": str(w.allowed),
                     "from_machine": "Altiplano", "ordered": time.strftime("%Y-%m-%dT%H:%M:%S-05:00"), "start": start,
                     "desk": "Altiplano:Owner"}
            planted = w.data / "leases" / "Altiplano" / "asks" / (sid + ".order.260928-000000-000.json")
            planted.parent.mkdir(parents=True, exist_ok=True)
            planted.write_text(json.dumps(order))       # the synced folder is the only place another machine can reach
            spoofs[start] = sid
        # Whatever it claims ("start": "res" included), an order from the synced folder is started by the dispatcher under
        # the program rule, so both are refused.
        w.wait(lambda: all(w.lease("Altiplano", s).get("state") == "refused" for s in spoofs.values()), 15, "planted orders refused")
        time.sleep(2)
        self.assertFalse(spoof_marker.exists(), "a planted order must never run")
        for s in spoofs.values():
            self.assertIn("REFUSED run of " + s, w.logtext("Altiplano"))
        measured("R8.planted_orders", {k: w.lease("Altiplano", v).get("state") for k, v in spoofs.items()})

        qid = None
        blocker = lease_id(w.res("Altiplano", "request", "--need", "ram=20G", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        qid = lease_id(w.res("Altiplano", "request", "--need", "ram=20G", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        if w.lease("Altiplano", qid).get("state") == "queued":
            q = w.res("Altiplano", "run", "--lease", qid, "--", *shell)
            self.assertNotEqual(q.returncode, 0)
            self.assertIn("Refused", q.stdout + q.stderr)
            measured("R8.queued_local_shell", "refused at once")
        w.stop()


class T9HistoryAndCompliance(Base):
    """Duration history per command, and the compliance record: a long command of a (fake) Claude session without a
    lease is recorded with its desk and lifetime; leased runs and res itself are not."""

    def test_history(self):
        w = World("history")
        w.dispatcher("Altiplano")
        for i in range(2):
            lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1h", "--desk", "Altiplano:Owner").stdout)
            run = w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleepy.py"), "2")
            w.wait(lambda: w.lease("Altiplano", lid).get("state") == "finished", 20, "finished")
        measured("R-history.second_run_output", run.stdout.splitlines()[0])
        self.assertIn("previous runs of this command took", run.stdout)
        self.assertIn("far from that", run.stdout)
        fin = w.wait(lambda: [m for m in w.mail_matching("finished") if lid in m["subject"]], 15, "second run's mail")
        self.assertIn("Earlier runs", fin[-1]["body"])
        short_peak = w.lease("Altiplano", lid).get("peak", {})
        measured("R-history.short_job_peaks", {d: round(v) for d, v in short_peak.items()})
        self.assertGreater(short_peak.get("ram", 0), 1e6, "a 2-second job must still have its RAM peak recorded")
        w.stop()

    def test_unleased_detection(self):
        w = World("compliance")
        fake = fake_claude(w, self)
        w.dispatcher("Altiplano")
        if WINDOWS:
            long_cmd = "echo shell-snapshots-fake >nul & " + q(PYTHON) + ' -c "import time; time.sleep(20)"'
            short_cmd = "echo shell-snapshots-fake >nul & " + q(PYTHON) + ' -c "import time; time.sleep(1)"'
            expect = "time.sleep(20)"
        else:
            long_cmd, short_cmd, expect = ("/bin/zsh -c 'sleep 20; true' shell-snapshots-fake",
                                           "/bin/zsh -c 'sleep 1; true' shell-snapshots-fake", "sleep 20")
        # w.env drops CLAUDE_CODE_SESSION_ID: a session id inherited from the Claude session running the suite made the
        # detector take that session's real desk (Moosfels, round 3)
        claude = subprocess.Popen(fake + [long_cmd], cwd=str(w.allowed), env=w.env("Altiplano"))
        quick = subprocess.Popen(fake + [short_cmd], cwd=str(w.allowed), env=w.env("Altiplano"))

        def rows():
            path = w.state("Altiplano", "unleased.jsonl")
            if not path.exists():
                return []
            return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
        def mentions(r, text):
            return any(text in c for c in r.get("commands", [])) or text in r.get("shell", "")
        seen = w.wait(lambda: [r for r in rows() if r["event"] == "seen" and mentions(r, expect)], 45, "unleased record")
        self.assertEqual(seen[0]["desk"], "Altiplano:StubDesk")
        self.assertTrue(any(expect in c for c in seen[0]["commands"]) or expect in seen[0]["shell"], seen[0])
        claude.wait(45)
        ended = w.wait(lambda: [r for r in rows() if r["event"] == "ended" and r["key"] == seen[0]["key"]], 15, "ended record")
        measured("R-compliance.seen", {k: seen[0][k] for k in ("age", "desk", "commands")})
        measured("R-compliance.lifetime", ended[0]["lifetime"])
        short_text = "time.sleep(1)" if WINDOWS else "sleep 1;"
        self.assertFalse([r for r in rows() if mentions(r, short_text)], "a 1 s command is not a long command")
        comp = w.res("Altiplano", "compliance", "--days", "1")
        self.assertIn("without a lease: ", comp.stdout)
        measured("R-compliance.report", comp.stdout.strip().splitlines())
        w.stop()


class T10Keeper(Base):
    """The keeper (res.py watch) restarts the dispatcher onto new code when res.py or probes.py change."""

    def test_restart_on_code_change(self):
        w = World("keeper")
        out = open(w.root / "watch.out", "ab")
        keeper = subprocess.Popen([PYTHON, "-B", str(RES), "watch"], stdout=out, stderr=subprocess.STDOUT,
                                  env=w.env("Altiplano"), cwd=str(SERVICE))
        try:
            w.wait(lambda: w.logtext("Altiplano").count("dispatcher started") == 1, 20, "first dispatcher")
            t0 = time.monotonic()
            os.utime(CODE / "probes.py")                # the sandbox copy, never the synced file
            w.wait(lambda: w.logtext("Altiplano").count("dispatcher started") == 2, 20, "restarted dispatcher")
            measured("keeper.restart_seconds", round(time.monotonic() - t0, 1))
            self.assertIn("code changed; dispatcher restarting", w.logtext("Altiplano"))
            stacks = list((w.data / "logs").glob("stack-altiplano-*.txt"))     # the one that left cleanly removed its own
            self.assertEqual(len(stacks), 1, stacks)
        finally:
            for child in psutil.Process(keeper.pid).children(recursive=True):
                child.terminate()
            keeper.terminate()
            keeper.wait(5)
            out.close()

    def test_kills_a_hung_dispatcher(self):
        """A dispatcher whose main loop stops writing its heartbeat is killed by the keeper and replaced (Mistral
        2026-11-12: hung for 11 hours in a thread start that could never return, while its compliance thread logged on).
        Suspending the dispatcher stands in for the hang: like that process, it can no longer end itself. A leased job
        running meanwhile is not touched and is reported by the new dispatcher when it finishes."""
        w = World("keeper-hang", {"dispatcher_stall_seconds": 12})
        out = open(w.root / "watch.out", "ab")
        keeper = subprocess.Popen([PYTHON, "-B", str(RES), "watch"], stdout=out, stderr=subprocess.STDOUT,
                                  env=w.env("Altiplano"), cwd=str(SERVICE))
        beat = w.root / "local-Altiplano" / "dispatcher.json"
        hung = None
        try:
            w.wait(lambda: w.logtext("Altiplano").count("dispatcher started") == 1, 30, "first dispatcher")
            lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
            w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleepy.py"), "45")
            w.wait(lambda: w.lease("Altiplano", lid).get("state") == "running", 20, "job running")
            run = json.loads(w.state("Altiplano", lid + ".run.json").read_text(encoding="utf-8"))
            time.sleep(15)                                   # longer than the stall limit: a healthy one is left alone
            self.assertEqual(w.logtext("Altiplano").count("dispatcher started"), 1, w.logtext("Altiplano"))
            hung = psutil.Process(json.loads(beat.read_text(encoding="utf-8"))["pid"])
            hung.suspend()
            t0 = time.monotonic()
            w.wait(lambda: w.logtext("Altiplano").count("dispatcher started") == 2, 60, "replacement dispatcher",
                   evidence=lambda: w.logtext("Altiplano")[-2000:])
            measured("keeper.hang_replaced_seconds", round(time.monotonic() - t0, 1))
            self.assertIn("WARN dispatcher pid " + str(hung.pid) + " wrote no heartbeat for ", w.logtext("Altiplano"))
            if WINDOWS:                                       # a full memory dump of the hung one, for WinDbg (Teppich 2026-11-21)
                dump = w.data / "logs" / ("stack-altiplano-" + str(hung.pid) + ".dmp")
                self.assertIn("memory dump: " + str(dump), w.logtext("Altiplano"))
                with open(dump, "rb") as fh:
                    self.assertEqual(fh.read(4), b"MDMP")
                measured("keeper.memory_dump_mb", round(dump.stat().st_size / 1e6, 1))
            self.assertFalse(pid_alive(hung.pid))
            self.assertNotEqual(json.loads(beat.read_text(encoding="utf-8"))["pid"], hung.pid)
            self.assertTrue(pid_alive(run["runner_pid"]) and pid_alive(run["pid"]), "the leased job was killed with the dispatcher")
            fin = w.wait(lambda: w.mail_matching("finished"), 60, "completion reported by the new dispatcher")
            self.assertIn("exit code 0", fin[0]["body"])
        finally:
            if hung is not None and pid_alive(hung.pid):
                hung.kill()
            for child in psutil.Process(keeper.pid).children(recursive=True):
                child.terminate()
            keeper.terminate()
            keeper.wait(5)
            out.close()

    def test_hang_leaves_a_stack(self):
        """A dispatcher whose main loop hangs leaves the stacks of its threads, and the keeper names the file when it
        kills it (Stahlwerk 2026-11-11 hung 7.5 hours and left nothing that showed where). The hang here is a mail call
        that does not return (the stub sleeps), so unlike a suspended process the dispatcher's other threads run on, as
        they did in both real hangs; the stacks must show the main thread inside send_mail."""
        w = World("keeper-stack", {"dispatcher_stall_seconds": 12})
        out = open(w.root / "watch.out", "ab")
        keeper = subprocess.Popen([PYTHON, "-B", str(RES), "watch"], stdout=out, stderr=subprocess.STDOUT,
                                  env=w.env("Altiplano", STUB_SEND_SLEEP="40"), cwd=str(SERVICE))
        beat = w.root / "local-Altiplano" / "dispatcher.json"
        try:
            w.wait(lambda: w.logtext("Altiplano").count("dispatcher started") == 1, 30, "first dispatcher")
            first = json.loads(beat.read_text(encoding="utf-8"))["pid"]
            stack = w.data / "logs" / ("stack-altiplano-" + str(first) + ".txt")
            self.assertTrue(stack.exists(), "no stack file at " + str(stack))
            time.sleep(5)                                   # longer than the 3 s after which a pass is overdue; a slow
            self.assertNotIn("in send_mail", stack.read_text(encoding="utf-8"))   # pass may dump (T14 tests none)
            lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
            w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleepy.py"), "1")   # no waiter: mailed
            w.wait(lambda: "WARN dispatcher pid " + str(first) + " wrote no heartbeat" in w.logtext("Altiplano"), 60,
                   "the keeper's kill", evidence=lambda: w.logtext("Altiplano")[-2000:])
            self.assertIn("its stack dumps: " + str(stack), w.logtext("Altiplano"))
            w.wait(lambda: not pid_alive(first), 10, "the hung dispatcher's end")    # the keeper logs, then kills
            text = stack.read_text(encoding="utf-8")
            measured("keeper.stack_dumps", text.count("main loop overdue"))
            self.assertGreaterEqual(text.count("main loop overdue"), 2, text)
            self.assertIn("in send_mail", text)
            self.assertIn("in compliance_loop", text)       # the other thread, still running
        finally:
            for child in psutil.Process(keeper.pid).children(recursive=True):
                child.terminate()
            keeper.terminate()
            keeper.wait(5)
            out.close()


class T13TrialWatchdog(Base):
    """The 10-second kill does not depend on the sampling loop: with one sample every 30 s (standing in for a probe
    call that hangs, as psutil's open_files did on Windows) a 60-second tree still dies at 10 s and res returns."""

    def test_watchdog_kills_when_sampling_stalls(self):
        w = World("watchdog", {"trial_sample_seconds": 30})
        script = w.outside / "tree2.py"
        script.write_text("import subprocess, sys, time\n"
                          "kids = [subprocess.Popen([sys.executable, '-c', 'import subprocess, sys, time; "
                          "subprocess.Popen([sys.executable, \\'-c\\', \\'import time; time.sleep(60)\\']); time.sleep(60)']) "
                          "for i in range(2)]\n"
                          "open(sys.argv[1], 'w').write(' '.join(str(k.pid) for k in kids))\ntime.sleep(60)\n")
        pids_file = w.root / "pids2.txt"
        t0 = time.monotonic()
        run = w.res("Altiplano", "trial", "--json", "--", PYTHON, str(script), str(pids_file), cwd=w.root, timeout=40)
        wall = time.monotonic() - t0
        self.assertEqual(run.returncode, 3, run.stderr)          # cut off: lease needed
        record = json.loads(run.stdout)
        time.sleep(0.5)
        survivors = [p for p in psutil.process_iter(["cmdline"]) if "time.sleep(60)" in " ".join(p.info.get("cmdline") or [])
                     and str(w.root) in " ".join(p.info.get("cmdline") or []) + str(script)]
        kids = [int(x) for x in pids_file.read_text().split()] if pids_file.exists() else []
        alive = [k for k in kids if pid_alive(k)]
        measured("watchdog.trial_seconds", record["seconds"])
        measured("watchdog.wall_seconds", round(wall, 1))
        measured("watchdog.killed", len(record["killed"]))
        self.assertFalse(record["finished"])
        # The kill itself is held to the trial's own clock, as in T1. The wall time also holds what `res trial` needs
        # to start and to end, 1.6 s on Stahlwerk and 3.5 to 7 s below the dispatcher of a Mac (Altiplano 2026-10-03:
        # 13.6 to 14.3 s in four runs, 16.6 to 17.0 s in four more while the machine was busy, against the 16 this
        # bound was), so it is only held below the 30 s before which a kill that waited for the sampling loop could
        # not come.
        self.assertLess(record["seconds"], 11.5)
        self.assertLess(wall, 25)
        self.assertEqual(alive, [])


class T14Units(Base):
    """In-process checks of the pieces written for Windows, runnable on any platform: retried replace and read, the
    disk attribution cap, the virtual-interface filter, and the unleased detector on a Windows-shaped process table."""

    def load(self, w):
        for key, value in w.env("Altiplano").items():
            if key.startswith("LEASERES_"):
                os.environ[key] = value
        import importlib.util
        spec = importlib.util.spec_from_file_location("res_under_test", RES)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_stack_watch_dumps_only_when_overdue(self):
        """The stack watch dumps nothing while the main loop passes, however long that lasts, and dumps every thread
        once a pass is overdue, again every period while it stays overdue (faulthandler's own watchdog dumped every
        period regardless, without the GIL, and crashed the Windows dispatchers every few hours, 2026-11-14 and 15)."""
        w = World("stackwatch")
        res = self.load(w)
        res.LOG_DIR.mkdir(parents=True, exist_ok=True)
        watch = res.StackWatch("Altiplano", 0.5)
        start = watch.last_dump
        t0 = time.monotonic()
        while time.monotonic() - t0 < 3:                   # six periods of healthy passes
            watch.passed()
            time.sleep(0.1)
        self.assertEqual(watch.last_dump, start)
        self.assertEqual(watch.path.read_bytes(), b"")
        time.sleep(1.8)                                     # overdue from 0.5 s on: dumps near 0.5, 1.0 and 1.5 s
        text = watch.path.read_text(encoding="utf-8")
        measured("stackwatch.dumps", text.count("main loop overdue"))
        self.assertGreaterEqual(text.count("main loop overdue"), 2, text)
        self.assertIn("in test_stack_watch_dumps_only_when_overdue", text)
        self.assertIn("in watch", text)                     # the watch thread itself
        watch.passed()
        self.assertEqual(watch.path.read_bytes(), b"")
        watch.close()
        self.assertFalse(watch.path.exists())

    def test_disk_drained_from_cache_counts_as_leased(self):
        """A lease's disk is credited with the disk's traffic up to the lease's need, even when its processes moved no
        bytes in that sample: a writer fills the page cache at once and the disk drains it later, while the writer waits
        in fsync (every move to K: on Mistral counted as unleased, 2026-11-20). Beyond the need, and on cpu, only what the
        processes were seen moving counts; net stays credited by need alone."""
        res = self.load(World("units-measured"))
        system = {"disk:PhysicalDrive4": 210e6, "disk:PhysicalDrive0": 50e6, "cpu": 3.0, "net:eth0": 90e6}
        idle = {"L1": {"disk:PhysicalDrive4": 0.0, "disk:PhysicalDrive0": 0.0, "cpu": 0.1}}
        need = {"disk:PhysicalDrive4": 250e6, "cpu": 2.0, "net:eth0": 40e6}
        only = {"net:eth0"}
        self.assertEqual(res.measured_use("disk:PhysicalDrive4", system, idle, need, only), 210e6)
        self.assertEqual(res.measured_use("disk:PhysicalDrive4", system, idle, {"disk:PhysicalDrive4": 170e6}, only), 170e6)
        self.assertEqual(res.measured_use("disk:PhysicalDrive0", system, idle, need, only), 0.0)
        self.assertEqual(res.measured_use("cpu", system, idle, need, only), 0.1)
        self.assertEqual(res.measured_use("net:eth0", system, idle, need, only), 40e6)
        busy = {"L1": {"disk:PhysicalDrive0": 30e6}}
        self.assertEqual(res.measured_use("disk:PhysicalDrive0", system, busy, {}, only), 30e6)

    def test_ids_unique_in_one_millisecond(self):
        """Ids made at once with the clock standing still are all different, for leases and trials, and a claim older
        than a day is pruned (four requests in one millisecond got three ids on Mistral, 2026-11-19)."""
        import datetime
        import threading
        w = World("ids")
        res = self.load(w)
        frozen = datetime.datetime(2026, 11, 19, 17, 30, 43, 401000)

        class Frozen(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen

        res.datetime = type("clock", (), {"datetime": Frozen})
        folder = w.root / "lease-folder"
        folder.mkdir()
        (folder / "L261119-173043401-Mistral.json").write_text("{}", encoding="utf-8")   # an existing lease is skipped
        stale = res.LOCAL_DIR / "ids" / "L200101-000000000-Mistral"
        stale.mkdir(parents=True)
        os.utime(stale, (time.time() - 2 * 86400, time.time() - 2 * 86400))
        got = []
        start = threading.Barrier(8)

        def make(prefix):
            start.wait()
            for _ in range(25):
                got.append(res.new_id(prefix, "Mistral", folder))

        threads = [threading.Thread(target=make, args=("LT"[i % 2],)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(got), 200)
        self.assertEqual(len(set(got)), 200)
        self.assertNotIn("L261119-173043401-Mistral", got)
        self.assertIn("T261119-173043401-Mistral", got)
        self.assertFalse(stale.exists())

    def test_clock_correction_does_not_lose_a_runner(self):
        """psutil 7.1+ on macOS moves create times by however far the boot time has moved since it was imported. A
        dispatcher that has run for days must still recognise a runner that recorded its own create time a moment ago
        (four running jobs were reported lost on Altiplano, 2026-10-07 and -08)."""
        platform = psutil._psplatform
        if not hasattr(platform, "adjust_proc_create_time") or not getattr(platform, "INIT_BOOT_TIME", 0):
            self.skipTest("this psutil does not shift create times")
        res = self.load(World("units-clock"))
        me = psutil.Process()
        recorded = res.created(me)                        # what a runner writes at its start
        me.create_time()                                  # psutil keeps this reading in the object
        real = platform.INIT_BOOT_TIME
        platform.INIT_BOOT_TIME = real - 2                # as if the clock had been corrected by 2 s since the import
        try:
            self.assertAlmostEqual(psutil.Process().create_time() - recorded, 2.0, places=3)   # psutil alone disagrees
            self.assertAlmostEqual(res.created(me), recorded, places=3)             # also through a Process made before
            self.assertIsNotNone(res.process(me.pid, recorded))
            self.assertIsNone(res.process(me.pid, recorded - 5))                    # another process with this pid
        finally:
            platform.INIT_BOOT_TIME = real
        measured("units.clock_shift_undone", 2.0)

    def test_clock_correction_does_not_split_an_unleased_record(self):
        """The compliance scan keys a process by pid and create time, and a restarted dispatcher takes back the open
        records by those keys. With psutil's create time in the key, a dispatcher that read 2 s ahead and its successor
        that reads 0 s ahead disagreed, and a long-lived unleased process was ended and recorded a second time at the
        restart (pid 77102 on Altiplano, 2026-10-08 16:31:31, there at 1 s). A real process, a scan over a table of
        that process alone, psutil's remembered boot time moved as in the test above."""
        platform = psutil._psplatform
        if not hasattr(platform, "adjust_proc_create_time") or not getattr(platform, "INIT_BOOT_TIME", 0):
            self.skipTest("this psutil does not shift create times")
        w = World("units-clock-scan")
        res = self.load(w)
        child = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(600)"], cwd=str(w.allowed), start_new_session=True,
                                 env=w.env("Altiplano", CLAUDECODE="1"), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        w.procs.append(child)
        path = w.state("Altiplano", "unleased.jsonl")

        def rows(event):
            if not path.exists():
                return []
            return [r for r in (json.loads(l) for l in path.read_text().splitlines() if l.strip()) if r["event"] == event]

        def dispatcher():
            d = res.Dispatcher(res.load_config())
            d.config = dict(d.config, unleased_after_seconds=1)
            return d

        def scan(d, procs):
            def table(attrs=None):                        # as process_iter: the same objects, read anew in every scan
                for p in procs:
                    p.info = p.as_dict(attrs=attrs)
                return list(procs)
            res.psutil.process_iter = table
            d.check_unleased()
        time.sleep(4)                                     # older than the threshold of 1 s, also when read 2 s ahead
        kernel = res.created(psutil.Process(child.pid))
        real = platform.INIT_BOOT_TIME
        saved = res.psutil.process_iter
        try:
            platform.INIT_BOOT_TIME = real - 2            # the old dispatcher reads every create time 2 s ahead
            old = dispatcher()
            first = psutil.Process(child.pid)
            scan(old, [first])
            self.assertEqual(len(rows("seen")), 1, "the scan did not record the test's process")
            platform.INIT_BOOT_TIME = real                # the shift changes while the Process object keeps its reading
            scan(old, [first])
            self.assertEqual([len(rows("seen")), len(rows("ended"))], [1, 0])
            new = dispatcher()                            # the restart: nothing in memory, new Process objects, no shift
            new.restore_unleased()
            second = psutil.Process(child.pid)
            scan(new, [second])
            self.assertEqual([len(rows("seen")), len(rows("ended"))], [1, 0], "recorded a second time after the restart")
            key = rows("seen")[0]["key"]
            self.assertEqual(key, str(child.pid) + "-" + format(kernel, ".2f"))     # the kernel's time, not psutil's
            platform.INIT_BOOT_TIME = real - 2            # and the other way round: read without a shift, then 2 s ahead
            scan(new, [second])
            scan(new, [psutil.Process(child.pid)])        # also when psutil hands out a new object for the process
            self.assertEqual([len(rows("seen")), len(rows("ended"))], [1, 0])
            platform.INIT_BOOT_TIME = real
            # A record of the code before this change: its key holds the create time 2 s ahead. It is taken back as the
            # same process, and ends under the key it was written with, which is what `res compliance` pairs it by.
            for ahead in [1, 2]:
                was = str(child.pid) + "-" + format(kernel + ahead, ".2f")
                path.write_text(json.dumps(dict(rows("seen")[0], key=was)) + "\n", encoding="utf-8")
                third = dispatcher()
                third.restore_unleased()
                scan(third, [psutil.Process(child.pid)])
                self.assertEqual([[r["key"] for r in rows("seen")], len(rows("ended"))], [[was], 0])
            child.kill()
            child.wait()
            scan(third, [])
            self.assertEqual([[r["key"] for r in rows("seen")], [r["key"] for r in rows("ended")]], [[was], [was]])
            self.assertIsInstance(rows("ended")[0]["lifetime"], int)
            # Another process under the same pid, started a minute apart, is still not taken for the recorded one.
            me = psutil.Process()
            other = str(me.pid) + "-" + format(res.created(me) - 60, ".2f")
            path.write_text(json.dumps(dict(rows("seen")[0], key=other)) + "\n", encoding="utf-8")
            fourth = dispatcher()
            fourth.restore_unleased()
            self.assertEqual(fourth.unleased_seen, {})
            self.assertEqual([r.get("note") for r in rows("ended")], ["ended while the dispatcher was down"])
            # So is a key that holds no time at all: it ends the record and does not stop the dispatcher's start.
            path.write_text(json.dumps(dict(rows("seen")[0], key=str(me.pid) + "-abc")) + "\n", encoding="utf-8")
            fifth = dispatcher()
            fifth.restore_unleased()
            self.assertEqual([fifth.unleased_seen, len(rows("ended"))], [{}, 1])
            # The kernel's time is remembered per Process object, not per pid: a new object under a known pid is read
            # anew (here two stand-ins for processes that are gone, so each keeps the reading it came with).
            class Gone:
                pid = 9000001
            one, two = Gone(), Gone()
            self.assertEqual([fifth.created_in_scan(one, 100.0), fifth.created_in_scan(two, 200.0),
                              fifth.created_in_scan(two, 300.0), fifth.created_in_scan(one, 100.0)], [100.0, 200.0, 200.0, 100.0])
        finally:
            platform.INIT_BOOT_TIME = real
            res.psutil.process_iter = saved
        measured("units.clock_shift_scan_key", key)

    def test_replace_and_read_retry(self):
        import probes
        w = World("units-io")
        target = w.root / "x.json"
        real = os.replace
        calls = {"n": 0}

        def flaky(a, b):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise PermissionError(5, "Access is denied")
            return real(a, b)
        probes.os.replace = flaky
        try:
            probes.write_json(target, {"a": 1})
        finally:
            probes.os.replace = real
        self.assertEqual(probes.read_json(target), {"a": 1})
        measured("units.replace_attempts", calls["n"])
        (w.root / "half.json").write_text('{"a": ')
        self.assertEqual(probes.read_json(w.root / "half.json"), {})
        self.assertEqual(probes.read_json(w.root / "missing.json"), {})

    def test_disk_attribution_by_open_files(self):
        """Each process's bytes go to the disks it has files open on, never to disks other programs keep busy (Mistral,
        2026-10-25 and -26: a verify reading only F: was blamed for C: at 146.5 MB/s, G: at 20.1 MB/s and E: at 132.1
        MB/s, and a copy from H: to F: for G:). The figures are those of that afternoon."""
        import probes
        probe = probes.DiskProbe.__new__(probes.DiskProbe)
        letters = {"PhysicalDrive0": ["G:"], "PhysicalDrive2": ["E:"], "PhysicalDrive3": ["C:", "I:"],
                   "PhysicalDrive5": ["F:"], "PhysicalDrive6": ["H:"]}
        probe.mounts = {"disk:" + d: m for d, m in letters.items()}
        probe.dims = {d: {"capacity": 250e6} for d in probe.mounts}
        system = {"disk:PhysicalDrive0": 20.1e6, "disk:PhysicalDrive2": 132.1e6, "disk:PhysicalDrive3": 146.5e6,
                  "disk:PhysicalDrive5": 139e6, "disk:PhysicalDrive6": 0.0}
        verify, runner, copy, talker = (probes.Reading(n) for n in range(4))
        verify.disk_rate, verify.paths = 150e6, ["F:\\annas.iso"]        # page-cache reads counted too
        runner.disk_rate, runner.paths = 0.2e6, ["C:\\Users\\goocy\\AppData\\Local\\LeaseResources\\logs\\leases\\L.log"]
        talker.disk_rate, talker.paths = 50e6, []                        # network or pipe I/O, no file open
        alone = probe.tree([verify, runner, talker], 5.0, system)
        copy.disk_rate, copy.paths = 360e6, ["H:\\a.iso", "F:\\b.iso"]
        both = probe.tree([copy], 5.0, dict(system, **{"disk:PhysicalDrive5": 180e6, "disk:PhysicalDrive6": 180e6}))
        measured("units.disk_attribution", {"verify": {d: round(v / 1e6, 1) for d, v in alone.items()},
                                            "copy": {d: round(v / 1e6, 1) for d, v in both.items()}})
        self.assertEqual(alone["disk:PhysicalDrive5"], 139e6, "capped at what F: moved")
        self.assertAlmostEqual(alone["disk:PhysicalDrive3"], 0.2e6, delta=1, msg="only the runner's log writes are on C:")
        self.assertEqual([alone["disk:PhysicalDrive" + n] for n in "026"], [0.0, 0.0, 0.0])
        self.assertEqual(both["disk:PhysicalDrive5"], 180e6)
        self.assertEqual(both["disk:PhysicalDrive6"], 180e6)
        self.assertEqual([both["disk:PhysicalDrive" + n] for n in "023"], [0.0, 0.0, 0.0])

    def test_hot_swapped_disk_becomes_a_dimension(self):
        """A disk plugged in after the probe was made is a dimension from the next sample on, under Windows' own number,
        and one pulled out is gone; the disk map is asked again only when the disks or mounts change, and a new meter
        (res trial) gets the new map from disks.json (Mistral, 2026-10-25: F: and H:, plugged into the hot-swap bays
        after the dispatcher started, were 'no such disk here' for every request for two days)."""
        import probes
        from collections import namedtuple
        from types import SimpleNamespace
        Part = namedtuple("Part", "device mountpoint fstype opts")
        Io = namedtuple("Io", "read_bytes write_bytes read_time write_time")
        letters = {"G": 0, "D": 1, "E": 2, "C": 3, "I": 3, "K": 4}
        calls = []

        def powershell(argv, **options):
            if argv[-1] == probes.WINDOWS_PARTITIONS:    # the map calls; the serial query (D-261114-1) gets no serials here
                calls.append(argv)
            return SimpleNamespace(stdout="".join(l + " " + str(n) + "\n" for l, n in letters.items()))
        saved = (probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters)
        probes.sys = SimpleNamespace(platform="win32")
        probes.subprocess = SimpleNamespace(run=powershell)
        probes.psutil.disk_partitions = lambda all=False: [Part(l + ":\\", l + ":\\", "NTFS", "rw,fixed") for l in letters]
        probes.psutil.disk_io_counters = lambda perdisk=False: {"PhysicalDrive" + str(n): Io(1, 1, 0, 0) for n in letters.values()}
        try:
            folder = Path(tempfile.mkdtemp(dir=str(SCRATCH)))
            probe = probes.DiskProbe({"disk_skip_mounts": []}, folder)
            probe.start()
            first, asked_first = sorted(probe.dims), len(calls)
            probe.system(5.0)
            asked_quiet = len(calls)
            letters.update(F=5, H=6)
            use = probe.system(5.0)
            added, asked_added, f_aliases = sorted(probe.dims), len(calls), probe.dims["disk:PhysicalDrive5"]["aliases"]
            fresh_probe = probes.DiskProbe({"disk_skip_mounts": []}, folder)
            fresh_probe.start()
            fresh = sorted(fresh_probe.dims)
            asked_fresh = len(calls)
            del letters["H"]
            probe.system(5.0)
            pulled = sorted(probe.dims)
        finally:
            probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters = saved
        measured("units.hot_swap", {"first": first, "added": added, "pulled": pulled, "powershell_calls": len(calls)})
        self.assertEqual(first, ["disk:PhysicalDrive" + n for n in "01234"])
        self.assertEqual([asked_first, asked_quiet], [1, 1], "no new map while nothing changes")
        self.assertEqual(added, ["disk:PhysicalDrive" + n for n in "0123456"])
        self.assertEqual(f_aliases, ["PhysicalDrive5", "F:", "F"], "a request for disk:F resolves to it")
        self.assertEqual(use["disk:PhysicalDrive5"], 0.0, "no rate before its second sample")
        self.assertEqual(asked_added, 2)
        self.assertEqual([fresh, asked_fresh], [added, 2], "a new meter is served the new map from disks.json")
        self.assertEqual(pulled, ["disk:PhysicalDrive" + n for n in "012345"])

    def test_unreadable_files_and_failing_probe(self):
        """A process whose open files may not be read (elevated, or another user's: 143 of 290 on Mistral) keeps its cpu
        and ram reading and counts on no disk; a probe that raises is reported in Meter.errors instead of vanishing (a
        failed disk map would otherwise read as zero disk use, unseen)."""
        import probes
        config = {"disk_skip_mounts": ["/Library/Developer/CoreSimulator", "/System/Volumes/"], "disk_paths_seconds": 1}
        meter = probes.Meter(config, Path(tempfile.mkdtemp(dir=str(SCRATCH))))
        me = psutil.Process()

        def denied():
            raise psutil.AccessDenied(me.pid)
        me.open_files = denied
        disk = [p for p in meter.probes if isinstance(p, probes.DiskProbe)][0]

        def broken(dt):
            raise subprocess.CalledProcessError(1, "powershell.exe")
        meter.sample({"t": [me]})
        quiet_errors = list(meter.errors)
        disk.system = broken
        use = meter.sample({"t": [me]})[1]["t"]
        measured("units.unreadable_and_failing", {"ram": use.get("ram"), "errors": meter.errors})
        self.assertEqual(quiet_errors, [])
        self.assertEqual(probes.process_paths(me), [], "no known disk")
        self.assertGreater(use["ram"], 1e6, "the process is still metered")
        self.assertEqual([e.partition(":")[0] for e in meter.errors], ["DiskProbe.system", "DiskProbe.tree"])

    def test_open_files_of_a_reader(self):
        """process_paths finds the file a reader holds open, on Windows too (not read there from 2026-09-27 to
        2026-10-26), and leaves out the Windows folder's resource files that every process holds."""
        import probes
        target = SCRATCH / "held-open.bin"
        target.write_bytes(b"x" * 4096)
        holder = subprocess.Popen([PYTHON, "-c", "import sys, time\nf = open(sys.argv[1], 'rb')\ntime.sleep(60)", str(target)])
        wanted = os.path.normcase(os.path.realpath(str(target)))
        found, took = [], 0.0
        try:
            proc = psutil.Process(holder.pid)
            deadline = time.time() + 10
            while time.time() < deadline and wanted not in found:
                started = time.perf_counter()               # the venv's python.exe on Windows runs the base one as a child
                found = [os.path.normcase(os.path.realpath(p)) for q in [proc] + proc.children(recursive=True)
                         for p in probes.process_paths(q)]
                took = time.perf_counter() - started
                time.sleep(0.2)
        finally:
            holder.kill()
            holder.wait()
        measured("units.open_files", {"paths": found, "seconds": round(took, 3)})
        self.assertIn(wanted, found)
        if WINDOWS:
            system = os.path.normcase(os.environ["SystemRoot"])
            self.assertEqual([p for p in found if p.startswith(system)], [])

    def test_gpu_attribution(self):
        """GPU use belongs to a tree only through its own compute processes; WDDM's [N/A] memory included."""
        import probes
        probe = probes.NvidiaProbe.__new__(probes.NvidiaProbe)
        probe.exe = "nvidia-smi"
        rows = {"gpu": [["0", "GPU-1", "NVIDIA GeForce RTX 3060", "84", "10185", "12288"]],
                "apps": [["GPU-1", "111", "[N/A]"]]}
        probe._run = lambda args: rows["gpu"] if "--query-gpu" in args[0] else rows["apps"]
        probe.dims, probe.gpus, probe.apps, probe.users, probe.vram_per_process = {}, {}, {}, {}, True
        probe._query()
        other, ollama = probes.Reading(222), probes.Reading(111)
        quiet = probe.tree([other], 1.0, {})
        busy = probe.tree([ollama], 1.0, {})
        measured("units.gpu_attribution", {"trial_without_gpu": quiet, "tree_holding_ollama": {k: round(v) for k, v in busy.items()}})
        self.assertEqual(quiet, {"vram:0": 0.0, "gpu:0": 0.0})
        self.assertEqual(round(busy["gpu:0"]), 84)
        self.assertGreater(busy["vram:0"], 10e9)

    def test_disk_capacity_from_benchmark(self):
        """D-261114-1: a disk's capacity is the outer-track read of its newest benchmark in the archive, matched by the
        serial Get-PhysicalDisk gives (short and long SAS serials both match); MB in the reports means MiB."""
        from types import SimpleNamespace
        import probes
        root = Path(tempfile.mkdtemp(dir=str(SCRATCH)))
        drivebench = root / "SEAGATE STMFSND2CLAR4000 ZC19TEST"
        drivebench.mkdir()
        (drivebench / "Benchmark 261111.txt").write_text(
            "DriveBench raw-sector benchmark\nSerial       ZC19TEST\n\n"
            "Read average   155.78 MB/s   outer  207.48 MB/s   inner  103.62 MB/s   (5/5 locations, 5.00 GB total)\n")
        (drivebench / "Surface health 261029.txt").write_text("Read average 1.00 MB/s outer 1.00 MB/s\n")
        old = root / "Seagate ST6000NM0034 S4D1ABCD"
        old.mkdir()
        (old / "Benchmark 250503.txt").write_text(
            "Write completed in 5.48 seconds (186.98 MB/s).\nRead completed in 4.96 seconds (206.60 MB/s).\n"
            "Read completed in 6.20 seconds (165.00 MB/s).\nGrand Average Read Speed: 185.80 MB/s\n")
        (root / "Unlabelled disk").mkdir()
        speed, source = probes.benchmarked_capacity(root, "ZC19TEST")
        self.assertAlmostEqual(speed, 207.48 * 1024 * 1024)
        self.assertIn("SEAGATE STMFSND2CLAR4000 ZC19TEST/Benchmark 261111.txt", source)
        speed, source = probes.benchmarked_capacity(root, "S4D1ABCD0000K0000XYZ")
        self.assertAlmostEqual(speed, 206.60 * 1024 * 1024)
        self.assertIn("fastest of 2 read locations", source)
        self.assertEqual(probes.benchmarked_capacity(root, "ZC19OTHER"), (None, ""))
        saved = probes.sys, probes.subprocess
        probes.sys = SimpleNamespace(platform="win32")
        probes.subprocess = SimpleNamespace(run=lambda *a, **k: SimpleNamespace(stdout="0 ZC19 TEST \n1 \n2 S4D1ABCD0000K0000XYZ\n"))
        try:
            serials = probes.disk_serials(Path(tempfile.mkdtemp(dir=str(SCRATCH))), ["sig"])
        finally:
            probes.sys, probes.subprocess = saved
        self.assertEqual(serials, {"PhysicalDrive0": "ZC19TEST", "PhysicalDrive2": "S4D1ABCD0000K0000XYZ"})
        measured("units.disk_benchmark", {"ZC19TEST": round(probes.benchmarked_capacity(root, "ZC19TEST")[0] / 1e6, 1)})

    def test_gpu_probe_failure_reported(self):
        """An nvidia-smi that fails is reported (Meter.errors, which the dispatcher logs as WARN probe failed), never
        read as no GPU; a probe whose first call failed gets its dimensions once a later call succeeds, and a failed
        call leaves no stale figures for the trees. A stand-in nvidia-smi fails while a file `fail` exists beside it."""
        import probes
        folder = SCRATCH / "fake-smi"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "fake_smi.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "if (Path(__file__).parent / 'fail').exists():\n    sys.exit(1)\n"
            "if any(a.startswith('--query-gpu') for a in sys.argv[1:]):\n    print('0, GPU-1, Fake GPU, 50, 1000, 12288')\n",
            encoding="utf-8")
        if WINDOWS:
            exe = folder / "nvidia-smi.cmd"
            exe.write_text('@"' + PYTHON + '" "%~dp0fake_smi.py" %*\r\n', encoding="utf-8")
        else:
            exe = folder / "nvidia-smi"
            exe.write_text('#!/bin/sh\nexec "' + PYTHON + '" "$(dirname "$0")/fake_smi.py" "$@"\n', encoding="utf-8")
            exe.chmod(0o755)
        fail = folder / "fail"
        fail.write_text("", encoding="utf-8")
        which, kinds = probes.shutil.which, probes.PROBES
        probes.shutil.which = lambda name, *a, **k: str(exe) if name == "nvidia-smi" else which(name, *a, **k)
        probes.PROBES = [probes.NvidiaProbe]
        try:
            meter = probes.Meter({"disk_paths_seconds": 1}, folder)
            start_errors, start_dims = list(meter.errors), sorted(meter.dimensions())
            fail.unlink()
            healed, _ = meter.sample({})
            healed_dims, healed_errors = sorted(meter.dimensions()), list(meter.errors)
            fail.write_text("", encoding="utf-8")
            broken, trees = meter.sample({"job": [psutil.Process()]})
            broken_errors = list(meter.errors)
        finally:
            probes.shutil.which, probes.PROBES = which, kinds
        measured("units.gpu_probe_failure", {"start": start_errors, "healed": healed, "broken": broken_errors})
        self.assertEqual([e.partition(":")[0] for e in start_errors], ["NvidiaProbe.start"])
        self.assertIn("CalledProcessError", start_errors[0])
        self.assertEqual(start_dims, [])
        self.assertEqual(healed_dims, ["gpu:0", "vram:0"])
        self.assertEqual(healed_errors, [])
        self.assertEqual(healed["gpu:0"], 50.0)
        self.assertEqual([e.partition(":")[0] for e in broken_errors], ["NvidiaProbe.system"])
        self.assertNotIn("gpu:0", broken)
        self.assertEqual(trees["job"], {})

    def test_disk_cap(self):
        import probes
        probe = probes.DiskProbe.__new__(probes.DiskProbe)
        probe.dims = {"disk:PhysicalDrive0": {"capacity": 150e6}, "disk:PhysicalDrive1": {"capacity": 150e6}}
        probe.mounts = {"disk:PhysicalDrive0": ["C:"], "disk:PhysicalDrive1": ["F:"]}
        r = probes.Reading(1)
        r.disk_rate, r.paths = 355e6, ["C:\\cached.bin"]
        use = probe.tree([r], 1.0, {"disk:PhysicalDrive0": 1.6e6, "disk:PhysicalDrive1": 0.0})
        measured("units.disk_cap", {d: round(v) for d, v in use.items()})
        self.assertLessEqual(sum(use.values()), 1.6e6 + 1)

    def test_virtual_interfaces(self):
        import probes
        from collections import namedtuple
        Stat = namedtuple("Stat", "isup speed")
        Addr = namedtuple("Addr", "family address")
        Io = namedtuple("Io", "bytes_sent bytes_recv")
        stats = {"Ethernet": Stat(True, 1000), "vEthernet (WSL)": Stat(True, 4294), "Tailscale": Stat(True, 4294),
                 "VMware Network Adapter VMnet8": Stat(True, 100), "Wi-Fi": Stat(True, 4294),
                 "OpenVPN TAP-Windows6": Stat(True, 4294), "WireGuard Tunnel": Stat(True, 4294)}
        addrs = {name: [Addr(socket.AF_INET, "192.0.2." + str(i + 10))] for i, name in enumerate(stats)}
        saved = (probes.psutil.net_if_stats, probes.psutil.net_if_addrs, probes.psutil.net_io_counters)
        probes.psutil.net_if_stats = lambda: stats
        probes.psutil.net_if_addrs = lambda: addrs
        probes.psutil.net_io_counters = lambda pernic=False: {n: Io(0, 0) for n in stats}
        try:
            with open(SERVICE / "config" / "defaults.json") as fh:
                config = json.load(fh)
            probe = probes.NetProbe(config, Path(tempfile.mkdtemp()))
        finally:
            probes.psutil.net_if_stats, probes.psutil.net_if_addrs, probes.psutil.net_io_counters = saved
        caps = {d: probe.dims[d]["capacity"] for d in probe.dims}
        measured("units.net_dimensions", caps)
        self.assertEqual(sorted(caps), ["net:Ethernet", "net:Wi-Fi"])
        self.assertEqual(caps["net:Ethernet"], 125e6)
        self.assertEqual(caps["net:Wi-Fi"], 125e6, "a 4294 Mbit/s link speed is ignored")

    def test_disk_map_asks_only_about_kept_mounts(self):
        """A Mac's volumes, faked: diskutil is asked about the mounts disk_skip_mounts keeps and no others (until
        2026-10-03 about all of them, 12 calls for 1 kept mount on Altiplano), and the disk dimensions are the ones a
        map of every mount gives. A disks.json without the signature of the disks it was made for (written before
        2026-10-26) is rebuilt once and gives the same dimensions."""
        import probes
        from collections import namedtuple
        from types import SimpleNamespace
        Part = namedtuple("Part", "device mountpoint fstype")
        Io = namedtuple("Io", "read_bytes write_bytes read_time write_time")
        physical = {"/": "disk0", "/System/Volumes/VM": "disk0", "/System/Volumes/Preboot": "disk0",
                    "/System/Volumes/Data": "disk0", "/Library/Developer/CoreSimulator/Volumes/iOS_23A343": "disk5",
                    "/Volumes/Recovery": "disk0", "/Volumes/Archive": "disk8"}
        skip = ["/Library/Developer/CoreSimulator", "/System/Volumes/", "/Volumes/Recovery"]
        config = {"disk_skip_mounts": skip}
        asked = []

        def physical_disk(mountpoint):
            asked.append(mountpoint)
            return physical[mountpoint]

        def dimensions(folder):
            probe = probes.DiskProbe(config, folder)
            probe.start()
            return {"dims": probe.dims, "mounts": probe.mounts, "learnable": sorted(probe.learnable)}
        def powershell(argv, **options):
            return SimpleNamespace(stdout="C 0\nD 1\nE 1\n")
        saved = (probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters,
                 probes._mac_physical_disk)
        # sys and subprocess: this module's names only, not the interpreter's modules
        probes.sys = SimpleNamespace(platform="darwin")
        probes.subprocess = SimpleNamespace(run=powershell, SubprocessError=subprocess.SubprocessError)
        probes.psutil.disk_partitions = lambda all=False: [Part("/dev/x", m, "apfs") for m in physical]
        probes.psutil.disk_io_counters = lambda perdisk=False: {d: Io(0, 0, 0, 0) for d in sorted(set(physical.values()))}
        probes._mac_physical_disk = physical_disk
        try:
            fresh, older, every, windows, linux = (Path(tempfile.mkdtemp(dir=str(SCRATCH))) for _ in range(5))
            new = dimensions(fresh)
            asked_fresh = list(asked)
            self.assertEqual(asked_fresh, ["/", "/Volumes/Archive"])
            written = probes.read_json(fresh / "disks.json")
            del asked[:]
            new_again = dimensions(fresh)
            asked_cached = list(asked)
            signature = written["signature"]
            full = probes.disk_map(every, signature)     # no skip list: every mount, as the older code mapped them
            asked_full = list(asked)
            del asked[:]
            probes.write_json(older / "disks.json", {"host": socket.gethostname(), "at": time.time(), "map": full, "skip": []})
            old = dimensions(older)
            asked_older = list(asked)
            narrower = probes.disk_map(fresh, signature, skip=skip[:1])  # a list that no longer covers the cached map
            asked_narrower = list(asked)
            probes.sys.platform = "win32"                # the other two branches leave the same mounts out
            letters = probes.disk_map(windows, signature, skip=["D:"])
            probes.sys.platform = "linux"
            mounted = probes.disk_map(linux, signature, skip=skip)
        finally:
            (probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters,
             probes._mac_physical_disk) = saved
        measured("units.disk_map", {"asked": asked_fresh, "asked_without_skip": len(asked_full), "dims": sorted(new["dims"]),
                                    "map": written.get("map"), "windows": letters, "linux": mounted})
        self.assertEqual(letters, {"PhysicalDrive0": ["C:"], "PhysicalDrive1": ["E:"]})
        self.assertEqual(mounted, {"x": ["/", "/Volumes/Archive"]})
        self.assertEqual(written.get("map"), {"disk0": ["/"], "disk8": ["/Volumes/Archive"]})
        self.assertEqual(written.get("skip"), sorted(skip))
        self.assertEqual(asked_cached, [], "the second probe in the folder is served from disks.json")
        self.assertEqual(sorted(asked_full), sorted(physical))
        self.assertEqual(sorted(full), ["disk0", "disk5", "disk8"])
        self.assertEqual(new["mounts"], {"disk:disk0": ["/"], "disk:disk8": ["/Volumes/Archive"]})
        self.assertEqual(new_again, new)
        self.assertEqual(asked_older, ["/", "/Volumes/Archive"], "a disks.json without a signature is rebuilt")
        self.assertEqual(old, new, "the same dimensions, labels and aliases as from a map of every mount")
        self.assertIn("/System/Volumes/Data", asked_narrower)
        self.assertEqual(narrower["disk0"], ["/", "/System/Volumes/VM", "/System/Volumes/Preboot", "/System/Volumes/Data",
                                             "/Volumes/Recovery"])

    def test_disk_map_failure_is_asked_again(self):
        """Sandbank, 2026-11-10: overloaded, `diskutil info /` ran past its timeout at 14:47 and at the 16:27 boot; the
        mount was left out of the map without a word, the map without disk0 was cached, and with the disks and mounts
        unchanged the dispatcher never asked again, so it refused every lease naming disk:disk0 for hours. Faked Mac,
        the real _mac_physical_disk: a failed first map is reported and the probe kept, no incomplete map is cached, the
        next sample maps the disks with nothing else changed; a failed re-map keeps the dimensions it had and is asked
        again; and the counters move on through a failed sample, so the next rate is one sample's."""
        import plistlib
        import probes
        from collections import namedtuple
        from types import SimpleNamespace
        Part = namedtuple("Part", "device mountpoint fstype")
        Io = namedtuple("Io", "read_bytes write_bytes read_time write_time")
        physical = {"/": "disk0", "/Volumes/MarkViewer": "disk2", "/Volumes/Archive": "disk8"}
        mounted = ["/", "/Volumes/MarkViewer"]
        moved = {"disk0": 0, "disk2": 0, "disk8": 0}
        failing = {"/": 1}
        asked = []

        def diskutil(argv, **options):
            mount = argv[-1]
            asked.append(mount)
            self.assertTrue(options.get("check"), "a failing diskutil must raise")
            if failing.get(mount, 0) > 0:
                failing[mount] -= 1
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            return SimpleNamespace(stdout=plistlib.dumps({"APFSPhysicalStores": [{"APFSPhysicalStore": physical[mount] + "s2"}]}))
        saved = (probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters, probes.PROBES)
        probes.sys = SimpleNamespace(platform="darwin", stderr=sys.stderr)
        probes.subprocess = SimpleNamespace(run=diskutil)
        probes.psutil.disk_partitions = lambda all=False: [Part("/dev/x", m, "apfs") for m in mounted]
        probes.psutil.disk_io_counters = lambda perdisk=False: {physical[m]: Io(moved[physical[m]], 0, 0, 0) for m in mounted}
        probes.PROBES = [probes.DiskProbe]
        try:
            folder = Path(tempfile.mkdtemp(dir=str(SCRATCH)))
            meter = probes.Meter({"disk_skip_mounts": [], "disk_paths_seconds": 1}, folder)
            disk = meter.probes[0]
            start_errors, start_dims = list(meter.errors), sorted(meter.dimensions())
            cached_after_failure = (folder / "disks.json").exists()
            asked_before = len(asked)
            meter.sample({})                                 # inside the retry interval: the error again, no diskutil call
            waiting_errors, asked_waiting = list(meter.errors), len(asked) - asked_before
            disk.failed = (disk.failed[0] - disk.retry_seconds, disk.failed[1])
            meter.sample({})
            healed, healed_errors = sorted(meter.dimensions()), list(meter.errors)
            mounted.append("/Volumes/Archive")               # a change, and diskutil times out again on /
            failing["/"] = 1
            moved["disk0"] += 100e6
            meter.sample({})
            failed_dims, failed_errors = sorted(meter.dimensions()), list(meter.errors)
            cached_map = probes.read_json(folder / "disks.json")["map"]
            moved["disk0"] += 100e6
            disk.failed = (disk.failed[0] - disk.retry_seconds, disk.failed[1])
            rate = disk.system(1.0)["disk:disk0"]
            after = sorted(meter.dimensions())
        finally:
            probes.sys, probes.subprocess, probes.psutil.disk_partitions, probes.psutil.disk_io_counters, probes.PROBES = saved
        measured("units.disk_map_failure", {"start_errors": start_errors, "healed": healed, "failed_errors": failed_errors,
                                            "after": after, "rate_after_failed_sample": rate, "asked": asked})
        self.assertEqual([e.partition(":")[0] for e in start_errors], ["DiskProbe.start"])
        self.assertIn("TimeoutExpired", start_errors[0])
        self.assertEqual(start_dims, [], "no dimension from a map that failed")
        self.assertFalse(cached_after_failure, "an incomplete map is never cached")
        self.assertEqual(asked_waiting, 0, "no diskutil call within the retry interval")
        self.assertEqual([e.partition(":")[0] for e in waiting_errors], ["DiskProbe.system"])
        self.assertIn("TimeoutExpired", waiting_errors[0])
        self.assertEqual(healed, ["disk:disk0", "disk:disk2"], "asked again after the interval, with nothing changed")
        self.assertEqual(healed_errors, [])
        self.assertEqual([e.partition(":")[0] for e in failed_errors], ["DiskProbe.system"])
        self.assertEqual(failed_dims, ["disk:disk0", "disk:disk2"], "a failed re-map keeps the dimensions it had")
        self.assertEqual(cached_map, {"disk0": ["/"], "disk2": ["/Volumes/MarkViewer"]}, "the good map stays cached")
        self.assertEqual(after, ["disk:disk0", "disk:disk2", "disk:disk8"])
        self.assertEqual(rate, 100e6, "one sample's bytes, not two")

    def test_detector_windows_shape(self):
        w = World("units-detector")
        res = self.load(w)
        now = time.time()
        base = 9000000

        class Fake:
            def __init__(self, pid, ppid, name, cmd, age, env=None):
                self.pid = pid
                self.info = {"pid": pid, "ppid": ppid, "name": name, "create_time": now - age, "cmdline": cmd, "username": None}
                self.env = env or {}

            def environ(self):
                return self.env

            def cwd(self):
                return str(w.allowed)
        mark = {"CLAUDECODE": "1", "CLAUDE_PID": str(base + 1), "CLAUDE_CODE_SESSION_ID": "sess-1"}
        mark2 = {"CLAUDECODE": "1", "CLAUDE_PID": str(base + 200)}
        ps_wrapper = ["C:/WINDOWS/system32/cmd.exe", "/d", "/s", "/c",
                      "chcp 65001 >nul & powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command $__claudeCodeScript"]
        ps_host = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "$__claudeCodeScript = ..."]
        git_bash = ["C:/Program Files/Git/usr/bin/bash.exe", "--login", "-i", "C:/Users/goocy/.claude/shell-snapshots/snapshot-bash-1.sh"]
        first = [
            Fake(base + 1, 4, "claude.exe", ["claude.exe"], 3000),
            # a persistent PowerShell host reading from stdin (hypothetical shape), with CLAUDECODE
            Fake(base + 101, base + 1, "powershell.exe", ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "-"], 3000, mark),
            Fake(base + 102, base + 101, "python.exe", ["python.exe", "long.py"], 300, mark),
            Fake(base + 103, base + 101, "conhost.exe", ["conhost.exe", "0x4"], 3000, mark),
            Fake(base + 109, base + 101, "python.exe", ["python.exe", "quick.py"], 10, mark),
            Fake(base + 203, base + 101, "powershell.exe", ["powershell.exe", "-File", "x.ps1"], 400, mark),
            Fake(base + 104, base + 1, "bash.exe", ["bash.exe", "--login", "-i", "shell-snapshots/snap.sh"], 3000, mark),
            Fake(base + 105, 999, "python.exe", ["python.exe", "-m", "pymobiledevice3", "usbmux", "forward"], 900, mark),
            Fake(base + 106, 999, "python.exe", ["python.exe", "job.py"], 900, dict(mark, LEASERES_LEASE="L1")),
            Fake(base + 107, base + 1, "bash.exe", ["bash.exe", "-c", "source shell-snapshots/snap.sh; sleep 200"], 300, mark),
            Fake(base + 108, base + 107, "sleep.exe", ["sleep.exe", "200"], 300, mark),
            Fake(base + 110, base + 1, "node.exe", ["node.exe", "mcp-server.js"], 3000, mark),
            Fake(base + 111, base + 110, "python.exe", ["python.exe", "helper.py"], 3000, mark),
            Fake(base + 112, base + 1, "cmd.exe", ["cmd.exe", "/c", "npx", "some-mcp-server"], 3000, mark),
            Fake(base + 200, 4, "node.exe", ["node.exe", "cli.js"], 3000),
            Fake(base + 201, base + 200, "pwsh.exe", ["pwsh.exe", "-NoLogo"], 3000, mark2),
            Fake(base + 202, base + 201, "python.exe", ["python.exe", "train.py"], 400, mark2),
            # the PowerShell tool as seen on Moosfels: cmd /c -> powershell $__claudeCodeScript -> python
            Fake(base + 301, base + 1, "cmd.exe", ps_wrapper, 300, mark),
            Fake(base + 302, base + 301, "powershell.exe", ps_host, 300, mark),
            Fake(base + 303, base + 302, "python.exe", ["python.exe", "-c", "import time; time.sleep(150)"], 290, mark),
            Fake(base + 304, base + 302, "conhost.exe", ["conhost.exe", "0x4"], 300, mark),
            # a long Start-Sleep: the pair alone
            Fake(base + 311, base + 1, "cmd.exe", ps_wrapper, 300, mark),
            Fake(base + 312, base + 311, "powershell.exe", ps_host, 300, dict(mark, CLAUDE_CODE_SHELL_LAUNCHER_SCRIPT="Start-Sleep  150")),
            # Git Bash kept by the Bash tool, its parent chain not reaching claude.exe; an MSYS fork of bash, then
            # sleep.exe whose environment cannot be read
            Fake(base + 401, 77, "bash.exe", git_bash, 3000, mark),
            Fake(base + 402, base + 401, "bash.exe", git_bash, 200, mark),
            Fake(base + 403, base + 402, "sleep.exe", ["/usr/bin/sleep", "150"], 200, {}),
            # the same without a marker in the command line, known by CLAUDECODE
            Fake(base + 501, 78, "bash.exe", ["bash.exe", "--login", "-i"], 3000, mark),
            Fake(base + 502, base + 501, "bash.exe", ["bash.exe", "--login", "-i"], 200, mark),
            Fake(base + 503, base + 502, "sleep.exe", ["/usr/bin/sleep", "150"], 200, {}),
            # a background Bash command: its per-command shell still alive in this scan, gone in the next
            Fake(base + 600, base + 1, "bash.exe", ["bash.exe", "-c", "source shell-snapshots/snap.sh; sleep 150 &"], 250, mark),
            Fake(base + 601, base + 600, "sleep.exe", ["/usr/bin/sleep", "150"], 200, {}),
            # Git Bash as seen on Moosfels (round 3): the tool's bash under claude.exe with the command in eval '...',
            # the MSYS bash below it, and sleep.exe orphaned by the fork/exec with only MSYSTEM in its environment
            Fake(base + 801, base + 1, "bash.exe", ["C:/Program Files/Git/bin/bash.exe", "-c",
                 "source /c/Users/goocy/.claude/shell-snapshots/snapshot-bash-1.sh 2>/dev/null || true && eval 'date +%T; sleep 150; date +%T' < /dev/null && pwd -P >| /c/x-cwd"], 200, mark),
            Fake(base + 802, base + 801, "bash.exe", ["C:/Program Files/Git/usr/bin/bash.exe", "-c",
                 "source /c/Users/goocy/.claude/shell-snapshots/snapshot-bash-1.sh 2>/dev/null || true && eval 'date +%T; sleep 150; date +%T' < /dev/null && pwd -P >| /c/x-cwd"], 200, mark),
            Fake(base + 803, 12345, "sleep.exe", ["C:/Program Files/Git/usr/bin/sleep.exe", "150"], 199, {"MSYSTEM": "MINGW64"}),
            # just under the threshold now, gone at the next scan after having lived past it
            Fake(base + 701, 999, "python.exe", ["python.exe", "short.py"], 119, mark),
        ]
        second = [f for f in first if f.pid not in (base + 600, base + 701)]
        for f in second:
            if f.pid == base + 601:
                f.info["ppid"] = base + 600            # the dead parent's pid stays, as on Windows
        saved = res.psutil.process_iter
        try:
            d = res.Dispatcher(res.load_config())
            d.config = dict(d.config, unleased_after_seconds=120)
            shift = time.time() - now                 # rebase the fake ages to this moment
            for f in first:
                f.info["create_time"] += shift
            res.psutil.process_iter = lambda attrs=None: list(first)
            d.check_unleased()
            time.sleep(1.5)
            res.psutil.process_iter = lambda attrs=None: list(second)
            d.check_unleased()
        finally:
            res.psutil.process_iter = saved
        rows = [json.loads(l) for l in (w.state("Altiplano", "unleased.jsonl")).read_text().splitlines() if l.strip()]
        seen = {int(r["key"].partition("-")[0]) - base: r for r in rows if r["event"] == "seen"}
        measured("units.detector_recorded", {str(k): r["how"] + " | " + (r["commands"][0][:40] if r["commands"] else "") for k, r in sorted(seen.items())})
        self.assertEqual(sorted(seen), [102, 105, 107, 202, 203, 301, 311, 402, 502, 600, 601, 701, 801])
        self.assertIn("time.sleep(150)", seen[301]["commands"][0])
        self.assertEqual(seen[301]["session"], "sess-1")
        self.assertIn("sleep 150", " ".join(seen[402]["commands"]))
        self.assertEqual(seen[402]["how"], "command of a persistent tool shell")
        self.assertEqual(seen[601]["how"], "backgrounded, its tool shell gone")
        self.assertEqual(seen[801]["commands"][0], "date +%T; sleep 150; date +%T")
        self.assertEqual(seen[311]["commands"][0], "Start-Sleep 150")   # from CLAUDE_CODE_SHELL_LAUNCHER_SCRIPT
        self.assertIn("ended between two scans", seen[701].get("note", ""))
        ended = [r for r in rows if r["event"] == "ended"]
        self.assertTrue(ended and all(r.get("session") is not None for r in ended))
        self.assertEqual([r["session"] for r in ended if r["key"] == seen[701]["key"]], ["sess-1"])
        d2 = res.Dispatcher(res.load_config())
        d2.restore_unleased()                         # the fake processes do not exist: all end, lifetime unknown
        comp = w.res("Altiplano", "compliance", "--days", "1")
        self.assertEqual(comp.returncode, 0, comp.stderr)
        self.assertIn("without a lease: 13", comp.stdout)

    def test_refused_command_line_asked_once(self):
        """Windows: psutil keeps no command line between scans and spends about 12 ms on each refusal (Moosfels: 152
        processes of services, 1.8 s of every scan). A process that shows neither owner nor command line is asked once
        while it lives; one that shows its owner is asked in every scan, a readable command line is read anew, a
        process that has ended is left out and a zombie is kept without a command line, as process_iter does both."""
        w = World("units-cmdline")
        res = self.load(w)

        class Fake:
            def __init__(self, answer):
                self.answer, self.asked = answer, 0

            def cmdline(self):
                self.asked += 1
                if isinstance(self.answer, Exception):
                    raise self.answer
                return list(self.answer)
        service = Fake(res.psutil.AccessDenied(4488))
        own = Fake(res.psutil.AccessDenied(700))
        readable = Fake(["python.exe", "job.py"])
        ended = Fake(res.psutil.NoSuchProcess(900))
        zombie = Fake(res.psutil.ZombieProcess(950))
        rows = [(service, {"pid": 4488, "create_time": 100.0, "username": None}, True, None),
                (own, {"pid": 700, "create_time": 100.0, "username": "goocy"}, True, None),
                (readable, {"pid": 800, "create_time": 100.0, "username": None}, True, ["python.exe", "job.py"]),
                (ended, {"pid": 900, "create_time": 100.0, "username": None}, False, None),
                (zombie, {"pid": 950, "create_time": 100.0, "username": None}, True, None)]
        d = res.Dispatcher(res.load_config())
        for _scan in range(3):
            for proc, data, alive, expected in rows:
                data = dict(data)
                self.assertEqual(d.read_cmdline(proc, data), alive)
                if alive:
                    self.assertEqual(data["cmdline"], expected)
        asked = [service.asked, own.asked, readable.asked, ended.asked, zombie.asked]
        measured("units.cmdline_asked_in_3_scans", asked)
        self.assertEqual(asked, [1, 3, 3, 3, 3])
        self.assertEqual(d.cmdline_refused, {"4488-100.00"})
        saved = res.psutil.process_iter
        try:
            res.psutil.process_iter = lambda attrs=None: []
            d.check_unleased()                        # the process is gone from the table: its refusal is forgotten
        finally:
            res.psutil.process_iter = saved
        self.assertEqual(d.cmdline_refused, set())


class T15ScanDoesNotBlock(Base):
    """A slow compliance scan (every desk lookup taking 3 s, and long tool shells on the machine to record: at least the
    one running this suite) must not delay lease answers (Moosfels round 3: grant mails timed out, and a local run
    found its lease still unanswered and was refused as a queued run)."""

    def test_request_answered_while_scan_is_slow(self):
        w = World("noblock", {"unleased_after_seconds": 1})
        fake = fake_claude(w, self)
        long_cmd = ("echo shell-snapshots-fake >nul & " + q(PYTHON) + ' -c "import time; time.sleep(40)"' if WINDOWS
                    else "/bin/zsh -c 'sleep 40; true' shell-snapshots-fake")
        subprocess.Popen(fake + [long_cmd], cwd=str(w.allowed), env=w.env("Altiplano"))   # no session: a desk lookup
        time.sleep(2)
        w.dispatcher("Altiplano", STUB_DESK_SLEEP="10")
        time.sleep(2)                                   # the scan is now busy with desk lookups
        t0 = time.monotonic()
        req = w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner")
        answer = time.monotonic() - t0
        measured("noblock.answer_seconds", round(answer, 2))
        self.assertIn("granted", req.stdout, req.stdout + req.stderr)
        self.assertLess(answer, 6)                   # a scan in the request path would take 10 s per desk lookup
        lid = lease_id(req.stdout)
        shell = ["cmd", "/c", "echo ok"] if WINDOWS else ["/bin/sh", "-c", "echo ok"]
        run = w.res("Altiplano", "run", "--lease", lid, "--", *shell)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


class T16StableRecords(Base):
    """A long tool command that keeps spawning and reaping short children, some of which are res.py, is one record
    for its whole life: one "seen", one "ended"."""

    def test_child_churn_keeps_one_record(self):
        w = World("churn", {"unleased_after_seconds": 3})
        fake = fake_claude(w, self)
        (w.allowed / "res.py").write_text("import time\ntime.sleep(0.8)\n")          # an ignored name, short-lived
        (w.allowed / "churn.py").write_text(
            "import subprocess, sys, time\nend = time.time() + 16\nwhile time.time() < end:\n"
            "    subprocess.call([sys.executable, 'res.py'])\n    subprocess.call([sys.executable, '-c', 'pass'])\n"
            "    time.sleep(0.3)\n")
        w.dispatcher("Altiplano")
        cmd = ("echo shell-snapshots-fake >nul & " + q(PYTHON) + " churn.py" if WINDOWS
               else "true shell-snapshots-fake; " + q(PYTHON) + " churn.py")
        shell = subprocess.Popen(fake + [cmd], cwd=str(w.allowed), env=w.env("Altiplano"))
        shell.wait(40)

        def rows():
            path = w.state("Altiplano", "unleased.jsonl")
            return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []
        mine = lambda: [r for r in rows() if any("churn.py" in c for c in r.get("commands", [])) or "churn.py" in r.get("shell", "")]
        seen = w.wait(lambda: [r for r in mine() if r["event"] == "seen"], 10, "seen record")
        keys = {r["key"] for r in seen}
        w.wait(lambda: [r for r in rows() if r["event"] == "ended" and r["key"] in keys], 15, "ended record")
        ended = [r for r in rows() if r["event"] == "ended" and r["key"] in keys]
        measured("churn.records", {"seen": len(seen), "ended": len(ended), "lifetime": ended[0].get("lifetime")})
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(len(ended), 1, ended)
        self.assertGreaterEqual(ended[0]["lifetime"], 14)


class T17Teppich(Base):
    """Teppich's notes: no start-up burst in the dispatcher's rates, learned capacities rising in a running meter."""

    def test_first_sample_rates(self):
        import probes
        # The meters before the burner: a meter built in an empty folder maps the disks first, one diskutil call per
        # volume. Built after the burner's start, the two were ready 5.9 s after it on Altiplano with the suite started
        # by the dispatcher (2026-10-03), the burner had ended at 5.4 s, and both modes read 0: no reading at all, which
        # the first assertion took for the 0.0 it wants.
        config = {"disk_skip_mounts": ["/Library/Developer/CoreSimulator", "/System/Volumes/"], "disk_paths_seconds": 1}
        quiet = probes.Meter(config, Path(tempfile.mkdtemp()), first_sample_rates=False)
        eager = probes.Meter(config, Path(tempfile.mkdtemp()))
        burner = subprocess.Popen([PYTHON, "-c", "import time\nend = time.time() + 0.4\nwhile time.time() < end: pass\ntime.sleep(60)"])
        try:
            time.sleep(0.6)
            proc = psutil.Process(burner.pid)
            quiet.last_wall = eager.last_wall = time.time() - 10.0      # the burner was born after the 'last sample'
            tree = [proc] + proc.children(recursive=True)
            q = quiet.sample({"t": tree})[1]["t"]["cpu"]
            e = eager.sample({"t": tree})[1]["t"]["cpu"]
            measured("teppich.first_sample_cpu", {"dispatcher": round(q, 2), "trial": round(e, 2)})
            self.assertIsNone(burner.poll(), "the burner ended before it was metered")
            self.assertEqual(q, 0.0)
            self.assertGreater(e, 0.05)                  # its life's average: 0.4 s of cpu over its age
        finally:
            burner.kill()
            burner.wait()

    def test_learned_capacity_rises_in_a_running_meter(self):
        import probes
        config = {"disk_skip_mounts": ["/Library/Developer/CoreSimulator", "/System/Volumes/"], "disk_default_bytes_per_s": 150e6,
                  "disk_paths_seconds": 1}
        meter = probes.Meter(config, Path(tempfile.mkdtemp()), first_sample_rates=False)
        disks = [d for d in meter.dimensions() if d.startswith("disk:")]
        if not disks:
            self.skipTest("no disk dimension here")
        raised = meter.raise_learned({disks[0]: 322e6})
        measured("teppich.learned_raise", {disks[0]: meter.dimensions()[disks[0]]["capacity"]})
        self.assertEqual(raised, [disks[0]])
        self.assertEqual(meter.dimensions()[disks[0]]["capacity"], 322e6)

    def test_rate_spans_each_process_own_reading(self):
        """A process's rates divide by the time between its own two readings, not between two sample starts: reading
        the open files of each process that moved bytes takes up to 0.4 s on Windows, so the last of 32 pool workers
        was read seconds later in a sample than in the one before, and a 32-thread machine read 43.5 and 114.7 cores
        for one lease (Mistral, L261113-141333440). Four fake processes, each one core busy, behind 0.3 s of open-files."""
        import contextlib
        import probes
        t0 = time.monotonic()

        class Times:
            def __init__(self, user):
                self.user, self.system = user, 0.0

        class Fake:
            def __init__(self, pid):
                self.pid = pid

            def oneshot(self):
                return contextlib.nullcontext()

            def create_time(self):
                return 1000.0 + self.pid

            def cpu_times(self):
                return Times(time.monotonic() - t0)       # one core, all the time

            def memory_info(self):
                return Rss()

        class Rss:
            rss = 0

        def slow_paths(proc):
            time.sleep(0.3)
            return []                                    # none known: read again at the next sample

        saved = probes.disk_bytes, probes.process_paths
        probes.disk_bytes = lambda proc: int((time.monotonic() - t0) * 1e6)
        probes.process_paths = slow_paths
        try:
            meter = probes.Meter({"disk_skip_mounts": [], "disk_paths_seconds": 1}, Path(tempfile.mkdtemp()),
                                 first_sample_rates=False)
            procs = [Fake(900001 + n) for n in range(4)]
            meter.sample({"t": procs})                   # first readings, no rates yet, so no open files read: fast
            time.sleep(0.3)
            second = meter.sample({"t": procs})[1]["t"]["cpu"]   # each process now waits for the open files of those before it
            time.sleep(0.3)
            third = meter.sample({"t": procs})[1]["t"]["cpu"]
            time.sleep(0.3)
            # A process in two trees (a leased job's own `res run`) is read once and counted in the first: a second read
            # milliseconds later would divide one 15.6 ms cpu_times step on Windows by almost nothing.
            twice = meter.sample({"t": procs, "inner": procs[:1]})[1]
        finally:
            probes.disk_bytes, probes.process_paths = saved
        measured("units.cpu_of_four_one_core_processes", {"second": round(second, 2), "third": round(third, 2)})
        self.assertAlmostEqual(second, 4.0, delta=0.4)
        self.assertAlmostEqual(third, 4.0, delta=0.4)
        self.assertAlmostEqual(twice["t"]["cpu"], 4.0, delta=0.4)
        self.assertEqual(twice["inner"]["cpu"], 0.0)


class T18OutputCaps(Base):
    """No output can grow without bound: a trial keeps at most trial_output_max_bytes, a leased job's log rotates at
    lease_log_max_bytes (keeping the newest output), the compliance record rotates at compliance_log_max_bytes."""

    def test_caps(self):
        w = World("caps", {"trial_output_max_bytes": 500000, "lease_log_max_bytes": 1000000, "compliance_log_max_bytes": 20000})
        spew = w.allowed / "spew.py"
        spew.write_text("import sys\nline = 'x' * 999 + '\\n'\nfor i in range(int(sys.argv[1])):\n    sys.stdout.write(line)\n"
                        "sys.stdout.flush()\nprint('done spewing')\n")
        trial = w.res("Altiplano", "trial", "--json", "--", PYTHON, str(spew), "30000", cwd=w.root)   # 30 MB of output
        self.assertEqual(trial.returncode, 0, trial.stderr)
        out = Path(json.loads(trial.stdout)["output"])
        trial_size = out.stat().st_size
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(spew), "5000")               # 5 MB of output
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "finished", 30, "spewing job finished")
        log = w.joblog(lid)
        older = log.with_name(log.name + ".1")
        sizes = {"trial_output": trial_size, "lease_log": log.stat().st_size, "lease_log_1": older.stat().st_size if older.exists() else 0}
        fin = w.wait(lambda: w.mail_matching("finished"), 15, "completion mail")
        measured("caps.sizes", sizes)
        self.assertLess(trial_size, 600000)
        self.assertIn("output cut at", out.read_text())
        self.assertLess(sizes["lease_log"], 1100000)
        self.assertLess(sizes["lease_log_1"], 1100000)
        self.assertIn("done spewing", fin[0]["body"], "the newest output survives rotation")
        import importlib.util
        for key, value in w.env("Altiplano").items():
            if key.startswith("LEASERES_"):
                os.environ[key] = value
        spec = importlib.util.spec_from_file_location("res_caps", RES)
        res = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(res)
        d = res.Dispatcher(res.load_config())
        for i in range(400):
            d.append_unleased({"event": "seen", "at": "x", "key": str(i), "pad": "y" * 100})
        current, rotated = w.state("Altiplano", "unleased.jsonl"), w.state("Altiplano", "unleased.1.jsonl")
        measured("caps.compliance_files", {"current": current.stat().st_size, "rotated": rotated.stat().st_size})
        self.assertLess(current.stat().st_size, 21000)
        self.assertLess(rotated.stat().st_size, 21000)
        self.assertEqual(len(res.iter_unleased("Altiplano")) > 100, True)


class T19WaitDetach(Base):
    """`res run --wait` streams the log, but the job's runner has no live ancestor in the caller's tree: killing the
    whole process tree of the waiting `res run` (what stopping a Claude tool task does) leaves the job running
    (Stahlwerk lost two leases this way before the double spawn)."""

    def test_killing_the_waiter_tree_spares_the_job(self):
        w = World("waitdetach")
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "2m", "--desk", "Altiplano:Owner").stdout)
        waiter = subprocess.Popen([PYTHON, "-B", str(RES), "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "sleepy.py"), "10"],
                                  cwd=str(w.allowed), env=w.env("Altiplano"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "running", 20, "job running")
        job = w.lease("Altiplano", lid)["pid"]
        root = psutil.Process(waiter.pid)
        tree = [root] + root.children(recursive=True)
        in_tree = job in [p.pid for p in tree]
        for p in tree:
            try:
                p.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(tree, timeout=5)
        time.sleep(1)
        measured("waitdetach", {"job_in_waiter_tree": in_tree, "job_alive_after_kill": pid_alive(job)})
        self.assertFalse(in_tree, "the job must not be a descendant of the waiting res run")
        self.assertTrue(pid_alive(job))
        fin = w.wait(lambda: w.mail_matching("finished"), 30, "completion mail")
        self.assertIn("tick 9", fin[0]["body"])


class T20Waiter(Base):
    """A notice goes to the process waiting on the lease (`res run --wait`, `res wait`) while one is alive, and by mail
    only otherwise; never both, never neither (lease mail to a desk was taken by sibling sessions, 2026-09-30)."""

    def waiter(self, w, name, *args, **env):
        """A waiting res process with its output in a file: (process, output path)."""
        out = w.root / (name + ".out")
        fh = open(out, "wb")
        w.files = getattr(w, "files", []) + [fh]
        proc = subprocess.Popen([PYTHON, "-B", str(RES)] + list(args), cwd=str(w.allowed), env=w.env("Altiplano", **env),
                                stdout=fh, stderr=subprocess.STDOUT)
        w.procs.append(proc)
        return proc, out

    def leftovers(self, w, lid) -> list:
        local = w.root / "local-Altiplano"
        found = [str(p) for p in (local / "notices" / lid).glob("*")] if (local / "notices" / lid).is_dir() else []
        return found + [str(p) for p in (local / "attached").glob(lid + "*")]

    def test_overrun_stops_the_waiter_and_wait_reattaches(self):
        w = World("waiter-overrun")
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "ram=100M,cpu=0.5", "--for", "5m", "--desk", "Altiplano:Owner").stdout)
        t0 = time.monotonic()
        first, out1 = self.waiter(w, "first", "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "ramhog.py"), "600", "14")
        code = first.wait(40)
        text = out1.read_text()
        measured("waiter.overrun_exit", {"code": code, "after_seconds": round(time.monotonic() - t0, 1)})
        self.assertEqual(code, 75, text)
        self.assertIn("[res] Leased job " + lid + " uses more ram than declared", text)
        self.assertIn("STILL RUNNING", text)
        self.assertIn("wait " + lid, text)
        self.assertTrue(pid_alive(w.lease("Altiplano", lid).get("pid")), "the job must keep running after the notice")
        second, out2 = self.waiter(w, "second", "wait", lid)
        code = second.wait(40)
        text = out2.read_text()
        self.assertEqual(code, 0, text)
        self.assertEqual(text.count("[res] Leased job " + lid + " finished on Altiplano"), 1, text)
        self.assertIn("Peak use vs declared", text)
        self.assertIn("Ended with exit code 0", text)
        time.sleep(3)
        measured("waiter.mail_subjects_after_overrun_run", [m["subject"] for m in w.mails()])
        self.assertEqual(w.mail_matching("uses more ram"), [])
        self.assertEqual(w.mail_matching("finished"), [])
        self.assertEqual(self.leftovers(w, lid), [])

    def test_duration_and_stall_are_each_delivered_once(self):
        w = World("waiter-stall", {"stall_minutes": 0.1})
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "3s", "--desk", "Altiplano:Owner").stdout)
        proc, out = self.waiter(w, "wait0", "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "silent.py"), "20")
        codes, texts = [], []
        for attempt in range(1, 6):
            codes.append(proc.wait(40))
            texts.append(out.read_text())
            if codes[-1] != 75:
                break
            self.assertIn("STILL RUNNING", texts[-1])
            self.assertTrue(pid_alive(w.lease("Altiplano", lid).get("pid")), "the job must keep running after the notice")
            proc, out = self.waiter(w, "wait" + str(attempt), "wait", lid)
        self.assertEqual(codes[0], 75, texts[0])
        self.assertEqual(codes[-1], 0, texts[-1])
        time.sleep(3)
        split = {}
        for subject in ["ran past its duration", "looks stalled", "finished on Altiplano"]:
            shown = sum(text.count("[res] Leased job " + lid + " " + subject) for text in texts)
            mailed = len(w.mail_matching(subject))
            split[subject] = {"shown": shown, "mailed": mailed}
            self.assertEqual(shown + mailed, 1, subject + ": " + json.dumps(split) + "\n" + "\n-----\n".join(texts))
        measured("waiter.stall_run", {"exit_codes": codes, "deliveries": split})
        self.assertEqual(split["ran past its duration"]["shown"], 1)
        self.assertEqual(split["finished on Altiplano"]["shown"], 1)

    def test_without_a_waiter_mail_goes_out(self):
        w = World("waiter-none")
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        run = w.res("Altiplano", "run", "--lease", lid, "--", PYTHON, str(w.allowed / "sleepy.py"), "3")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("The dispatcher mails Altiplano:Owner", run.stdout)
        self.assertIn("--wait", run.stdout, "the plain run must recommend the waiting form")
        self.assertIn("wait " + lid, run.stdout)
        fin = w.wait(lambda: w.mail_matching("finished"), 30, "completion mail")
        self.assertEqual(fin[0]["to"], "Altiplano:Owner")
        self.assertIn("tick 2", fin[0]["body"])
        time.sleep(2)
        self.assertEqual(len(w.mail_matching("finished")), 1)
        self.assertEqual(self.leftovers(w, lid), [])

    @POSIX_ONLY
    def test_notice_of_a_dead_waiter_is_mailed(self):
        """The waiter is frozen (alive, but takes nothing), so the notice of the end is written for it; then it is
        killed. The dispatcher, restarted in between, mails that notice from the file, to the requesting session."""
        w = World("waiter-dead")
        disp = w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner",
                             CLAUDE_CODE_SESSION_ID="session-of-the-waiter").stdout)
        proc, out = self.waiter(w, "frozen", "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "sleepy.py"), "3")
        w.wait(lambda: w.lease("Altiplano", lid).get("state") == "running", 20, "job running")
        os.kill(proc.pid, signal.SIGSTOP)
        refused = w.res("Altiplano", "wait", lid)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already has a waiting process", refused.stdout + refused.stderr)
        notices = w.root / "local-Altiplano" / "notices" / lid
        files = w.wait(lambda: sorted(notices.glob("*.json")) if notices.is_dir() else [], 30, "a notice file for the frozen waiter")
        notice = json.loads(files[0].read_text())
        measured("waiter.notice_keys", sorted(notice))
        self.assertEqual(notice["event"], "finished")
        self.assertEqual(w.mails(), [], "nothing is mailed while the waiter lives")
        disp.terminate()
        disp.wait(5)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(5)
        self.assertEqual(w.mails(), [])
        w.dispatcher("Altiplano")
        fin = w.wait(lambda: w.mail_matching("finished"), 20, "the dead waiter's notice as mail")
        self.assertEqual(fin[0]["to"], "Altiplano:Owner")
        self.assertEqual(fin[0]["subject"], notice["subject"])
        self.assertIn("tick 2", fin[0]["body"])
        self.assertIn("From the LeaseResources dispatcher", fin[0]["body"])
        argv = fin[0]["argv"]
        self.assertEqual(argv[argv.index("--for-session") + 1], "session-of-the-waiter")
        w.wait(lambda: not notices.exists(), 10, "the notice folder gone")
        time.sleep(2)
        self.assertEqual(len(w.mails()), 1, [m["subject"] for m in w.mails()])
        self.assertNotIn("finished on Altiplano", out.read_text())

    def test_end_of_a_waited_run_is_delivered_once(self):
        w = World("waiter-end")
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        proc, out = self.waiter(w, "good", "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "sleepy.py"), "3")
        code = proc.wait(40)
        text = out.read_text()
        self.assertEqual(code, 0, text)
        self.assertIn("tick 2", text)
        self.assertEqual(text.count("[res] Leased job " + lid + " finished on Altiplano"), 1, text)
        self.assertIn("Peak use vs declared", text)
        self.assertNotIn("The dispatcher mails", text)
        lid2 = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        proc, out = self.waiter(w, "bad", "run", "--lease", lid2, "--wait", "--", PYTHON, str(w.allowed / "fail.py"))
        code = proc.wait(40)
        text = out.read_text()
        self.assertEqual(code, 3, text)
        self.assertEqual(text.count("[res] Leased job " + lid2 + " failed on Altiplano"), 1, text)
        time.sleep(3)
        self.assertEqual(w.mails(), [], "a waited run must not be mailed as well")
        self.assertEqual(self.leftovers(w, lid) + self.leftovers(w, lid2), [])

    def test_waiter_leaves_when_the_dispatcher_is_down(self):
        w = World("waiter-nodispatcher")
        disp = w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        disp.terminate()
        disp.wait(5)
        t0 = time.monotonic()
        proc, out = self.waiter(w, "alone", "run", "--lease", lid, "--wait", "--", PYTHON, str(w.allowed / "sleepy.py"), "2")
        code = proc.wait(40)
        text = out.read_text()
        measured("waiter.no_dispatcher_exit_after_seconds", round(time.monotonic() - t0, 1))
        self.assertEqual(code, 0, text)
        self.assertIn("Ended with exit code 0", text)
        self.assertIn("no notice of the end", text)
        self.assertEqual(w.mails(), [])
        w.dispatcher("Altiplano")
        w.wait(lambda: w.mail_matching("finished"), 20, "completion mail once the dispatcher runs again")
        time.sleep(2)
        self.assertEqual(len(w.mails()), 1, [m["subject"] for m in w.mails()])


ODD_JOB = '''
import sys
out = sys.stdout.buffer
out.write(b"STR" + bytes([0xC5]) + b"NG written as cp1252" + bytes([10]))
out.write(b"arrow and kanji " + bytes([0xE2, 0x86, 0x92, 0x20, 0xE6, 0x97, 0xA5, 0xE6, 0x9C, 0xAC, 10]))
out.write(b"plain last line" + bytes([10]))
out.flush()
'''


class T21EchoEncoding(Base):
    """Echoed job output never raises on a character the output stream cannot encode. A job's output is decoded as
    UTF-8 with replacement, so a line a child wrote in cp1252 holds U+FFFD, and a UTF-8 line can hold anything; on a
    Windows console or pipe (cp1252) printing either raised UnicodeEncodeError in the middle of `res trial`'s
    report, after the command had finished with exit code 0, and hid the profile (Moosfels 2026-10-03). The stream is
    forced to strict cp1252 here, so the test means the same on the Macs."""

    ESC = chr(92)
    ODD = "STR" + ESC + "ufffdNG written as cp1252"
    WIDE = "arrow and kanji " + ESC + "u2192 " + ESC + "u65e5" + ESC + "u672c"

    def job(self, w) -> Path:
        path = w.allowed / "odd.py"
        path.write_text(ODD_JOB, encoding="utf-8")
        return path

    def res_cp1252(self, w, *args, timeout=60):
        """res with strict cp1252 output streams: (exit code, stdout, stderr)."""
        run = subprocess.run([PYTHON, "-B", str(RES)] + list(args), capture_output=True, timeout=timeout, cwd=str(w.allowed),
                             env=w.env("Altiplano", PYTHONIOENCODING="cp1252"))
        return run.returncode, run.stdout.decode("cp1252"), run.stderr.decode("cp1252", "replace")

    def test_trial_tail(self):
        w = World("echo-trial")
        code, out, err = self.res_cp1252(w, "trial", "--", PYTHON, str(self.job(w)))
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("UnicodeEncodeError", err)
        self.assertIn("no lease needed", out)
        self.assertIn("  | " + self.ODD, out)
        self.assertIn("  | " + self.WIDE, out)
        self.assertIn("  | plain last line", out)
        self.assertIn("Profile T", out.partition("plain last line")[2], "the profile must follow the output tail")

    def test_waiter_stream_notice_and_status_tail(self):
        w = World("echo-wait")
        job = self.job(w)
        w.dispatcher("Altiplano")
        lid = lease_id(w.res("Altiplano", "request", "--need", "cpu=0.5", "--for", "1m", "--desk", "Altiplano:Owner").stdout)
        code, out, err = self.res_cp1252(w, "run", "--lease", lid, "--wait", "--", PYTHON, str(job))
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("UnicodeEncodeError", err)
        self.assertIn("[res] Leased job " + lid + " finished on Altiplano", out)
        measured("echo.waiter_odd_lines", {"odd": out.count(self.ODD), "wide": out.count(self.WIDE)})
        self.assertGreaterEqual(out.count(self.ODD), 2, "once in the streamed log, once in the notice's log tail\n" + out)
        self.assertGreaterEqual(out.count(self.WIDE), 2, out)
        self.assertIn("Ended with exit code 0", out)
        code, out, err = self.res_cp1252(w, "status", lid)
        self.assertEqual(code, 0, out + err)
        self.assertIn("  | " + self.ODD, out)
        self.assertIn("  | " + self.WIDE, out)


def processes_in(folder: Path) -> dict:
    """Every process (but this one) whose command line names the folder or whose working folder lies inside it."""
    marker = str(folder)
    me = os.getpid()
    found = {}
    for p in psutil.process_iter(["cmdline"]):
        if p.pid == me:
            continue
        try:
            inside = marker in " ".join(p.info.get("cmdline") or [])
            if not inside:
                try:
                    inside = p.cwd().startswith(marker)
                except (psutil.Error, OSError):
                    inside = False
            if inside:
                found[p.pid] = p
        except psutil.Error:
            continue
    return found


class T22QuietPublishing(Base):
    """Since 2026-10-31 (the I/O audit of that day): a lease record is parsed again only when it changed, the compliance
    record is read only past what was taken from it, and a report goes out only when its content changed, with a small
    beat every REPORT_SECONDS by which other machines see the dispatcher run."""

    load = T14Units.load

    def test_leases_parsed_only_when_changed(self):
        w = World("quiet-leases")
        res = self.load(w)
        folder = res.machine_dir("Altiplano")
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            res.write_json(folder / ("L" + str(i) + ".json"), {"id": "L" + str(i), "state": "granted", "requested": str(i)})
        (folder / "L0.run.json").write_text("{}", encoding="utf-8")               # a side file, never a lease
        parsed = []
        real = res.read_json
        res.read_json = lambda path: parsed.append(Path(path).name) or real(path)
        ids = lambda: [l["id"] for l in res.all_leases("Altiplano")]
        self.assertEqual(ids(), ["L0", "L1", "L2", "L3", "L4"])
        self.assertEqual(len(parsed), 5)
        leases = res.all_leases("Altiplano")
        self.assertEqual(len(parsed), 5, "an unchanged lease is not parsed again")
        leases[0]["state"] = "changed in memory only"
        self.assertEqual(res.all_leases("Altiplano")[0]["state"], "granted", "callers get copies")
        res.write_json(folder / "L1.json", {"id": "L1", "state": "running", "requested": "1"})    # the same size
        self.assertEqual(res.all_leases("Altiplano")[1]["state"], "running")
        self.assertEqual(parsed[5:], ["L1.json"])
        (folder / "L4.json").unlink()
        self.assertEqual(ids(), ["L0", "L1", "L2", "L3"])
        (folder / "L5.json").write_text("{half a rec", encoding="utf-8")           # unreadable: read again next time
        ids()
        ids()
        self.assertEqual(parsed[6:], ["L5.json", "L5.json"])
        measured("quiet.lease_parses", {"first": 5, "unchanged": 0, "one_changed": 1})

    def test_compliance_record_read_only_past_what_was_taken(self):
        w = World("quiet-unleased", {"compliance_log_max_bytes": 20000})
        res = self.load(w)
        d = res.Dispatcher(res.load_config())
        path, rotated = w.state("Altiplano", "unleased.jsonl"), w.state("Altiplano", "unleased.1.jsonl")
        chunks = []
        real = res.jsonl_rows
        res.jsonl_rows = lambda data: chunks.append(len(data)) or real(data)

        def append(n):
            for i in range(n):
                d.append_unleased({"event": ["seen", "ended"][i % 2], "at": res.now_iso(), "key": str(i // 2),
                                   "desk": "Altiplano:Test", "lifetime": i, "shell": "y" * 100})

        def expected():
            rows = []
            for f in [rotated, path]:
                if f.exists():
                    rows += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
            return [{k: r[k] for k in res.COUNTED if k in r} for r in rows]

        append(40)
        self.assertEqual(res.unleased_counted("Altiplano"), expected())
        self.assertEqual(chunks, [path.stat().st_size])
        res.unleased_counted("Altiplano")
        self.assertEqual(chunks[1:], [0], "nothing new, nothing read")
        before = path.stat().st_size
        append(6)
        self.assertEqual(res.unleased_counted("Altiplano"), expected())
        self.assertEqual(chunks[2:], [path.stat().st_size - before], "only the appended bytes")
        line = json.dumps({"event": "seen", "at": res.now_iso(), "key": "half", "desk": "Altiplano:Test"}) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line[:20])
        self.assertEqual(len(res.unleased_counted("Altiplano")), 46, "a line still being written waits")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line[20:])
        self.assertEqual(res.unleased_counted("Altiplano")[-1]["key"], "half")
        self.assertFalse(rotated.exists())
        taken, last = len(chunks), path.stat().st_size
        append(120)                                       # past compliance_log_max_bytes: the record rotates once
        self.assertTrue(rotated.exists())
        self.assertEqual(res.unleased_counted("Altiplano"), expected())
        self.assertEqual(sum(chunks[taken:]), rotated.stat().st_size - last + path.stat().st_size,
                         "the rotated file is read on from where it was, not again from its start")
        self.assertEqual(len(res.UNLEASED_TAKEN), 2)
        lines = res.compliance_lines("Altiplano", 7)
        self.assertIn("long commands of Claude sessions without a lease: " + str(len([r for r in expected()
                      if r["event"] == "seen"])), "\n".join(lines))
        measured("quiet.unleased_bytes", {"first": chunks[0], "unchanged": chunks[1], "after_rotation": sum(chunks[taken:]),
                                          "files_now": rotated.stat().st_size + path.stat().st_size})

    def test_report_only_on_change_and_a_beat(self):
        w = World("quiet-report")
        res = self.load(w)
        d = res.Dispatcher(res.load_config())
        written = []
        real = res.write_report
        res.write_report = lambda machine, kind, report: written.append(kind) or real(machine, kind, report)
        d.report()
        self.assertEqual(sorted(written), ["beats", "reports"])
        for _ in range(3):
            d.report()
        self.assertEqual(len(written), 2, "nothing changed, nothing written")
        d.beat_at -= res.REPORT_SECONDS + 1
        d.report()
        self.assertEqual(written[2:], ["beats"])
        res.write_json(res.lease_path("Altiplano", "L1"), {"id": "L1", "state": "queued", "requested": res.now_iso(),
                                                           "need": {"cpu": 0.5}})
        d.report()
        self.assertEqual(written[3:], ["reports"])
        published = res.read_published("Altiplano")
        self.assertEqual(published["queue"], ["L1"])
        self.assertTrue(published["compliance"][0].startswith("Compliance on Altiplano"), published["compliance"])
        beats = sorted((w.data / "leases" / "Altiplano" / "beats").glob("*.json"))
        self.assertEqual(len(beats), 2)
        self.assertLess(beats[-1].stat().st_size, 2000)
        config = res.load_config()
        stale = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - res.FRESH_SECONDS - 60))
        real("Mistral", "reports", {"updated": stale, "pid": 1, "queue": []})
        self.assertFalse(res.dispatcher_state("Mistral", config)[0])
        real("Mistral", "beats", {"updated": res.now_iso(), "pid": 1, "compliance": ["from the beat"]})
        fresh, report = res.dispatcher_state("Mistral", config)
        self.assertTrue(fresh)
        self.assertEqual(report["compliance"], ["from the beat"])
        real("Stahlwerk", "reports", {"updated": res.now_iso(), "pid": 2, "compliance": ["a report from before beats"]})
        fresh, report = res.dispatcher_state("Stahlwerk", config)
        self.assertTrue(fresh)
        self.assertEqual(report["compliance"], ["a report from before beats"])
        measured("quiet.writes", written)


def remove_scratch(folder: Path) -> str:
    """Kill whatever still runs from a scratch tree, then delete it (retrying: Windows holds files of dying processes)."""
    for p in processes_in(folder).values():
        try:
            p.kill()
        except psutil.Error:
            pass
    for attempt in range(5):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return "removed"
        time.sleep(1)
    return "NOT fully removed: " + str(folder)


def owner_alive(pid: int, created: float) -> bool:
    """Whether the run that made a scratch folder still goes on: its pid exists, is no zombie, and started when the
    folder's name says (a reused pid starts later). Both create times are read moments after psutil was imported, the
    owner's for its folder name and this one now, so neither carries the shift psutil 7.1+ adds on the Macs as the boot
    time moves (res.py, clock_shift)."""
    try:
        proc = psutil.Process(pid)
        return abs(proc.create_time() - created) <= 1.0 and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def remove_leftovers() -> None:
    """Delete the scratch folders of earlier runs that ended without deleting their own (killed, or the machine went
    down), with whatever still runs from them. A folder whose run still goes on is left alone: each run used to delete
    every leaseres-tests-* folder when it started, and a 10-second trial of one test class broke a full run in 19 tests
    (Altiplano, 2026-11-14)."""
    for folder in sorted(SCRATCH_BASE.glob(SCRATCH_PREFIX + "*")):
        if folder == SCRATCH:
            continue
        parts = folder.name[len(SCRATCH_PREFIX):].split("-")
        if len(parts) == 1:
            print("left alone: " + str(folder) + " (named by a suite from before 2026-11-14, which recorded no owner;"
                  + " delete it by hand when no suite runs from it)", flush=True)
            continue
        assert len(parts) >= 4 and parts[0].isdigit() and parts[-2].isdigit(), "not a scratch folder name this suite makes: " + str(folder)
        host, pid, created = "-".join(parts[1:-2]), int(parts[-2]), float(parts[-1])
        if host != HOST:
            print("left alone: " + str(folder) + " (made on " + host + "; only a run there can tell whether it still goes on)", flush=True)
            continue
        if owner_alive(pid, created):
            print("left alone: " + str(folder) + " (its run, pid " + str(pid) + ", still goes on)", flush=True)
            continue
        print("leftover " + str(folder) + ": " + remove_scratch(folder), flush=True)


def main():
    remove_leftovers()
    print("scratch: " + str(SCRATCH) + " (" + format(shutil.disk_usage(str(SCRATCH)).free / 1e9, ".0f") + " GB free)", flush=True)
    try:
        socket.create_connection(("192.0.2.2", 445), timeout=2).close()
    except OSError:
        print("note: 192.0.2.2 not reachable; the network peak in R1 may be missing", flush=True)
    ok = False
    try:
        program = unittest.main(exit=False, verbosity=2)
        ok = program.result.wasSuccessful()
    finally:
        while WORLDS:
            WORLDS.pop().stop()
        results = SCRATCH_BASE / "last-results.json"
        results.write_text(json.dumps(RESULTS, indent=1))
        print("results: " + str(results))
        print("scratch " + remove_scratch(SCRATCH))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

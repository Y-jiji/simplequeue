"""Tests for sq. Run with: python3 -m unittest discover -s tests -v

The end-to-end tests start an unprivileged daemon in a temporary directory, so
they exercise everything except switching to other users."""

import importlib.machinery
import importlib.util
import os
import resource
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest

SQ = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sq")
H = 3600


def load_sq():
    loader = importlib.machinery.SourceFileLoader("sq_module", SQ)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("sq_module", loader))
    loader.exec_module(module)
    return module


sq = load_sq()


def job(id, uid, gpu=0, cpu=0):
    return types.SimpleNamespace(id=id, uid=uid, gpu=gpu, cpu=cpu)


class PlanTest(unittest.TestCase):
    def plan(self, running, pending, balances, cap=24 * H):
        start, waiting, refills = sq.plan(running, pending, balances, 1 * H, 1 * H, cap)
        return [j.id for j in start], {k: v.id for k, v in waiting.items()}, refills

    def test_non_perf_jobs_never_block_each_other(self):
        running = [job(1, 1, gpu=1), job(2, 2, cpu=1)]
        pending = [job(3, 1, gpu=1), job(4, 2, gpu=1, cpu=1), job(5, 3, cpu=1)]
        start, waiting, _ = self.plan(running, pending, {1: 5 * H, 2: 5 * H, 3: 5 * H})
        self.assertEqual((start, waiting), ([3, 4, 5], {}))

    def test_gpu_perf_and_cpu_perf_do_not_block_each_other(self):
        start, waiting, _ = self.plan([job(1, 1, gpu=2)], [job(2, 2, cpu=2), job(3, 3, cpu=1)],
                                      {1: 5 * H, 2: 5 * H, 3: 5 * H})
        self.assertEqual((start, waiting), ([2], {3: 2}))

    def test_perf_job_waits_for_shared_users_of_its_resource_only(self):
        start, waiting, _ = self.plan([job(1, 1, gpu=1)], [job(2, 2, gpu=2), job(3, 3, cpu=1)],
                                      {1: 5 * H, 2: 5 * H, 3: 5 * H})
        self.assertEqual((start, waiting), ([3], {2: 1}))

    def test_waiting_perf_job_keeps_later_jobs_out(self):
        start, waiting, _ = self.plan([job(1, 1, gpu=1)], [job(2, 2, gpu=2), job(3, 3, gpu=1)],
                                      {1: 5 * H, 2: 5 * H, 3: 5 * H})
        self.assertEqual((start, waiting), ([], {2: 1, 3: 2}))

    def test_gpu_cpu_perf_blocks_everything(self):
        start, waiting, _ = self.plan([job(1, 1, gpu=2, cpu=2)], [job(2, 2, gpu=1), job(3, 3, cpu=1)],
                                      {1: 5 * H, 2: 5 * H, 3: 5 * H})
        self.assertEqual((start, waiting), ([], {2: 1, 3: 1}))

    def test_fifo_among_users_with_quota(self):
        start, waiting, refills = self.plan([job(9, 9, gpu=1)], [job(1, 1, gpu=2), job(2, 2, gpu=2)],
                                            {1: 5 * H, 2: 5 * H, 9: 5 * H})
        self.assertEqual((start, waiting, refills), ([], {1: 9, 2: 1}, 0))

    def test_first_job_whose_user_has_quota_is_picked_first(self):
        # User 1 queued first but is at 0.5h; user 2's later job goes ahead of it.
        balances = {1: 0.5 * H, 2: 3 * H, 9: 5 * H}
        start, waiting, refills = self.plan([job(9, 9, gpu=1)], [job(1, 1, gpu=2), job(2, 2, gpu=2)], balances)
        self.assertEqual(waiting, {2: 9, 1: 2})
        # ...after which nobody left in the queue qualifies: +1h for every user.
        self.assertEqual(refills, 1)
        self.assertEqual(balances, {1: 1.5 * H, 2: 4 * H, 9: 6 * H})

    def test_refills_until_someone_qualifies(self):
        balances = {1: -2.5 * H, 2: 0}
        start, _, refills = self.plan([], [job(1, 1, cpu=2)], balances)
        self.assertEqual((start, refills), ([1], 4))
        self.assertEqual(balances, {1: 1.5 * H, 2: 4 * H})

    def test_quota_above_one_hour_is_required(self):
        balances = {1: 1 * H}  # exactly 1h is not "> 1h"
        _, _, refills = self.plan([], [job(1, 1, gpu=2)], balances)
        self.assertEqual((refills, balances), (1, {1: 2 * H}))

    def test_refill_respects_cap(self):
        balances = {1: 0, 2: 23.5 * H}
        self.plan([], [job(1, 1, cpu=1)], balances)
        self.assertEqual(balances, {1: 2 * H, 2: 24 * H})

    def test_no_cap(self):
        balances = {1: 0, 2: 23.5 * H}
        self.plan([], [job(1, 1, cpu=1)], balances, cap=0)
        self.assertEqual(balances, {1: 2 * H, 2: 25.5 * H})


class ChargeTest(unittest.TestCase):
    def test_shared_time_is_split_evenly_across_users(self):
        balances = {1: 0, 2: 0}
        # user 1 runs two jobs but still gets one share
        sq.charge_usage([job(1, 1, gpu=1), job(2, 1, gpu=1), job(3, 2, gpu=1)], 60, balances)
        self.assertEqual(balances, {1: -30, 2: -30})

    def test_each_resource_is_billed(self):
        balances = {1: 0, 2: 0}
        sq.charge_usage([job(1, 1, gpu=2, cpu=2)], 60, balances)
        sq.charge_usage([job(2, 2, gpu=2)], 60, balances)
        self.assertEqual(balances, {1: -120, 2: -60})


class PmonTest(unittest.TestCase):
    def test_parse(self):
        out = ("# gpu         pid   type     sm    mem    enc    dec    jpg    ofa     fb   ccpm    command\n"
               "# Idx           #    C/G      %      %      %      %      %      %     MB     MB    name\n"
               "    0       1622     G      -      -      -      -      -      -    637      0    niri\n"
               "    0       2600     C     87     40      -      -      -      -    504      0    python\n")
        self.assertEqual(sq.parse_pmon(out), [(1622, 0.0), (2600, 87.0)])


TIMED = """
import sys, time
t0 = time.time()
time.sleep(float(sys.argv[2]))
open(sys.argv[1], "w").write(f"{t0} {time.time()}")
"""


class DaemonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sqtest.")
        # AF_UNIX socket paths are limited to 108 bytes; keep the socket somewhere short
        cls.rundir = tempfile.mkdtemp(prefix="sq.", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
        conf = os.path.join(cls.tmp, "sq.conf")
        with open(conf, "w") as f:
            f.write("monitor_interval = 0.5\nkill_wait = 3\ncpu_heavy_cores = 0.5\n")
        cls.env = dict(os.environ, SQ_SOCKET=os.path.join(cls.rundir, "sock"), SQ_CONFIG=conf,
                       SQ_STATE_DIR=os.path.join(cls.tmp, "state"), SQ_LOG_DIR=os.path.join(cls.tmp, "log"))
        cls.daemon_log = open(os.path.join(cls.tmp, "daemon.log"), "w")
        cls.daemon = subprocess.Popen([SQ, "daemon"], env=cls.env, stderr=cls.daemon_log)
        deadline = time.time() + 10
        while not os.path.exists(cls.env["SQ_SOCKET"]):
            assert time.time() < deadline and cls.daemon.poll() is None, "daemon did not start"
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.daemon.terminate()
        cls.daemon.wait(30)
        cls.daemon_log.close()
        shutil.rmtree(cls.tmp)
        shutil.rmtree(cls.rundir)

    def tearDown(self):
        self.sq("cancel", "-a")
        deadline = time.time() + 15
        while self.sq("ls").stdout.count("\n") > 1 and time.time() < deadline:
            time.sleep(0.2)

    def sq(self, *args, **kw):
        return subprocess.run([SQ, *args], env=self.env, capture_output=True, text=True, timeout=60, **kw)

    def submit(self, *resources, cmd):
        r = self.sq("-b", "-q", *resources, "--", *cmd)
        self.assertEqual(r.returncode, 0, r.stderr)
        return int(r.stdout)

    def timed(self, name, seconds):
        return [sys.executable, "-c", TIMED, os.path.join(self.tmp, name), str(seconds)]

    @staticmethod
    def read(path):
        with open(path) as f:
            return f.read()

    def interval(self, name):
        with open(os.path.join(self.tmp, name)) as f:
            return tuple(map(float, f.read().split()))

    def wait(self, *ids):
        return self.sq("wait", *map(str, ids))

    def state(self, jid):
        for line in self.sq("info", str(jid)).stdout.splitlines():
            if line.startswith("job:"):
                return line.split()[2]

    def wait_state(self, jid, state, timeout=10):
        deadline = time.time() + timeout
        while self.state(jid) != state:
            self.assertLess(time.time(), deadline, f"job {jid} never reached {state}")
            time.sleep(0.1)

    def assertOverlap(self, a, b):
        self.assertLess(max(a[0], b[0]), min(a[1], b[1]), f"{a} and {b} should overlap")

    def assertDisjoint(self, a, b):
        self.assertGreaterEqual(max(a[0], b[0]), min(a[1], b[1]), f"{a} and {b} should not overlap")

    # ------------------------------------------------------------------ transparency

    def test_foreground_job_runs_like_the_command_itself(self):
        workdir = os.path.join(self.tmp, "work dir")
        os.mkdir(workdir)

        def limits():
            os.umask(0o027)
            resource.setrlimit(resource.RLIMIT_NOFILE, (777, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))

        script = 'pwd; echo "$FOO"; umask; ulimit -n; id -u; cat; echo oops >&2; exit 5'
        r = subprocess.run([SQ, "cpu", "--", "sh", "-c", script], env=dict(self.env, FOO="bar baz", PWD=workdir),
                           cwd=workdir, input="from stdin\n", capture_output=True, text=True, timeout=30,
                           preexec_fn=limits)
        self.assertEqual(r.returncode, 5)
        self.assertEqual(r.stdout.splitlines(), [workdir, "bar baz", "0027", "777", str(os.getuid()), "from stdin"])
        self.assertEqual(r.stderr, "oops\n")

    def test_command_not_found(self):
        r = self.sq("gpu", "--", "no-such-command-xyz")
        self.assertEqual(r.returncode, 127)
        self.assertIn("no-such-command-xyz", r.stderr)

    def test_background_job_log(self):
        jid = self.submit("gpu", cmd=["sh", "-c", "echo hello; echo world >&2; exit 2"])
        self.assertEqual(self.wait(jid).returncode, 2)
        self.assertEqual(self.sq("log", str(jid)).stdout, "hello\nworld\n")

    # ------------------------------------------------------------------ blocking rules

    def test_non_perf_jobs_run_together(self):
        a = self.submit("gpu", cmd=self.timed("a", 1.5))
        b = self.submit("gpu", cmd=self.timed("b", 1.5))
        c = self.submit("gpu", "cpu", cmd=self.timed("c", 1.5))
        self.wait(a, b, c)
        self.assertOverlap(self.interval("a"), self.interval("b"))
        self.assertOverlap(self.interval("a"), self.interval("c"))

    def test_gpu_perf_is_exclusive_on_the_gpu_and_not_starved(self):
        a = self.submit("gpu", cmd=self.timed("a", 1.5))
        p = self.submit("gpu", "perf", cmd=self.timed("p", 1))
        b = self.submit("gpu", cmd=self.timed("b", 1))  # must not jump ahead of the perf job
        c = self.submit("cpu", cmd=self.timed("c", 3))  # does not touch the GPU: runs right away
        self.wait(a, p, b, c)
        self.assertDisjoint(self.interval("a"), self.interval("p"))
        self.assertGreaterEqual(self.interval("b")[0], self.interval("p")[1])
        self.assertOverlap(self.interval("a"), self.interval("c"))
        self.assertOverlap(self.interval("p"), self.interval("c"))

    def test_cpu_perf_and_gpu_perf_do_not_block_each_other(self):
        g = self.submit("gpu", "perf", cmd=self.timed("g", 1.5))
        c = self.submit("cpu", "perf", cmd=self.timed("c", 1.5))
        s = self.submit("gpu", cmd=self.timed("s", 1))  # waits for the gpu perf job only
        self.wait(g, c, s)
        self.assertOverlap(self.interval("g"), self.interval("c"))
        self.assertGreaterEqual(self.interval("s")[0], self.interval("g")[1])

    def test_gpu_cpu_perf_runs_alone(self):
        a = self.submit("gpu", cmd=self.timed("a", 1))
        b = self.submit("cpu", cmd=self.timed("b", 1))
        x = self.submit("gpu", "cpu", "perf", cmd=self.timed("x", 1))
        c = self.submit("cpu", cmd=self.timed("c", 1))
        self.wait(a, b, x, c)
        for other in "abc":
            self.assertDisjoint(self.interval("x"), self.interval(other))

    # ------------------------------------------------------------------ control

    def test_cancel_queued_and_running_jobs(self):
        p1 = self.submit("gpu", "perf", cmd=["sleep", "30"])
        p2 = self.submit("gpu", "perf", cmd=["sleep", "30"])
        self.wait_state(p1, "RUNNING")
        self.assertEqual(self.state(p2), "PENDING")
        t0 = time.time()
        self.assertEqual(self.sq("cancel", str(p1), str(p2)).returncode, 0)
        self.wait(p1, p2)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual((self.state(p1), self.state(p2)), ("CANCELLED", "CANCELLED"))

    def test_ctrl_c_reaches_the_foreground_job(self):
        code = ("import signal, sys, time\n"
                "signal.signal(signal.SIGINT, lambda *a: (print('got SIGINT', flush=True), sys.exit(42)))\n"
                "print('ready', flush=True)\n"
                "time.sleep(30)\n")
        client = subprocess.Popen([SQ, "gpu", "--", sys.executable, "-c", code], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(client.stdout.readline(), "ready\n")
        client.send_signal(signal.SIGINT)
        out, _ = client.communicate(timeout=10)
        self.assertEqual((client.returncode, out), (42, "got SIGINT\n"))

    def test_job_dies_with_its_foreground_client(self):
        client = subprocess.Popen([SQ, "cpu", "--", "sleep", "30"], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while "RUNNING" not in self.sq("ls").stdout:
            self.assertLess(time.time(), deadline)
            time.sleep(0.1)
        jid = int(self.sq("ls").stdout.splitlines()[1].split()[0])
        client.kill()
        client.wait()
        self.wait(jid)
        self.assertEqual(self.state(jid), "CANCELLED")

    def test_processes_left_behind_are_killed(self):
        pidfile = os.path.join(self.tmp, "orphan.pid")
        jid = self.submit("cpu", cmd=["sh", "-c", f"sleep 60 & echo $! > {pidfile}"])
        self.wait(jid)
        with open(pidfile) as f:
            pid = int(f.read())
        time.sleep(0.2)
        self.assertFalse(os.path.exists(f"/proc/{pid}") and sq.proc_ident(pid), "leftover process survived")

    def test_quota_lists_the_user(self):
        self.wait(self.submit("cpu", cmd=["true"]))
        self.assertIn(sq.user_name(os.getuid()), self.sq("quota").stdout)

    # ------------------------------------------------------------------ interference

    def test_heavy_process_outside_sq_is_reported_and_shamed(self):
        perf = self.submit("cpu", "perf", cmd=["sleep", "6"])
        inside = self.submit("gpu", cmd=[sys.executable, "-c", "while True: pass", "inside-sq-marker"])
        self.wait_state(perf, "RUNNING")
        outside = subprocess.Popen([sys.executable, "-c", "while True: pass", "outside-sq-marker"])
        try:
            shame = os.path.join(self.env["SQ_LOG_DIR"], "pillarofshame.log")
            deadline = time.time() + 5
            while not (os.path.exists(shame) and "outside-sq-marker" in self.read(shame)):
                self.assertLess(time.time(), deadline, "the outside process was never reported")
                time.sleep(0.1)
        finally:
            outside.kill()
            outside.wait()
        user = sq.user_name(os.getuid())
        entries = self.sq("shame").stdout
        self.assertIn(f"user={user}", entries)
        self.assertIn(f"disturbed=job {perf}", entries)
        self.assertNotIn("inside-sq-marker", entries)  # sq jobs are never shamed
        with open(os.path.join(self.env["SQ_LOG_DIR"], "alerts.log")) as f:
            self.assertIn("outside-sq-marker", f.read())
        self.sq("cancel", str(inside))
        self.assertIn("disturbed", self.wait(perf, inside).stdout.splitlines()[0])
        self.assertIn("ALERT", self.sq("log", str(perf)).stdout)
        # the disturbed job's own record says so, with who and what disturbed it
        info = self.sq("info", str(perf)).stdout
        disturbed = [line for line in info.splitlines() if line.startswith("disturbed:")]
        self.assertTrue(any(f"by {user}" in line and "outside-sq-marker" in line for line in disturbed), info)
        self.assertFalse(any("inside-sq-marker" in line for line in disturbed), info)
        row = next(line for line in self.sq("ls", "-a").stdout.splitlines() if line.split()[0] == str(perf))
        self.assertIn("disturbed", row)

        # the job's owner can see what disturbed it, and dismiss the list
        blame = self.sq("blame").stdout
        self.assertIn(f"job {perf} (cpu perf): sleep 6", blame)
        self.assertIn("outside-sq-marker", blame)
        self.assertNotIn("inside-sq-marker", blame)
        self.assertIn("Cleared", self.sq("blame", "clear").stdout)
        self.assertEqual(self.sq("blame").stdout, "Nothing has disturbed your perf jobs.\n")
        # ...which neither erases the job's record nor the pillar of shame
        self.assertIn("outside-sq-marker", self.sq("info", str(perf)).stdout)
        self.assertIn("outside-sq-marker", self.sq("shame").stdout)


if __name__ == "__main__":
    unittest.main()

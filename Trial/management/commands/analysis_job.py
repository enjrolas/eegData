"""
Background analysis job started by an upload in the admin (Analysis/runner.py).

    python manage.py analysis_job 163

Runs `manage.py analysis --trialId 163` with these safeguards:
  * one analysis at a time (file lock) — the server is short of memory;
  * waits (up to 10 min) for MEMORY_NEEDED_MB of free memory before starting;
  * if the kernel kills the analysis for lack of memory, waits and tries once more;
  * if it still fails without writing a result, records the error on the trial
    so the admin shows it instead of waiting forever.
Its run time is recorded so the next estimate is better.  The job file is
removed at the end, which is what tells the admin page the analysis is done.
"""
import fcntl
import os
import subprocess
import time

from django.core.management.base import BaseCommand

from Analysis import runner
from Trial.models import Trial

MEMORY_NEEDED_MB = 600
MEMORY_WAIT_MAX_S = 600


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError):
        pass
    return None


class Command(BaseCommand):
    help = "Run one trial's analysis in the background (used by admin uploads)"

    def add_arguments(self, parser):
        parser.add_argument("pk", type=int)

    def handle(self, *args, **opts):
        pk = opts["pk"]
        path = runner.job_path(pk)
        job = runner.read_json(path) or {"pk": pk, "queued_at": time.time(), "est_s": 30.0,
                                          "rec_s": None}
        job["pid"] = os.getpid()
        runner.write_json(path, job)
        try:
            with open(runner.LOCK, "a") as lock:
                try:
                    os.chmod(runner.LOCK, 0o666)
                except OSError:
                    pass
                fcntl.flock(lock, fcntl.LOCK_EX)      # wait for any analysis ahead of us
                self.run(pk, path, job)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def wait_for_memory(self):
        t0 = time.time()
        while time.time() - t0 < MEMORY_WAIT_MAX_S:
            m = mem_available_mb()
            if m is None or m >= MEMORY_NEEDED_MB:
                return
            print("waiting for memory (%.0f MB free)" % m, flush=True)
            time.sleep(10)

    def run(self, pk, path, job):
        print("%s trial #%d: starting" % (time.strftime("%Y-%m-%d %H:%M:%S"), pk), flush=True)
        ok, tail = False, ""
        for attempt in (1, 2):
            self.wait_for_memory()
            # re-estimate now that the jobs ahead have finished (the history moved on)
            job.update(started_at=time.time(), est_s=round(runner.estimate_seconds(job.get("rec_s")), 1),
                       attempt=attempt)
            runner.write_json(path, job)
            try:
                p = subprocess.run([runner._python(), os.path.join(runner.BASE_DIR, "manage.py"),
                                    "analysis", "--trialId", str(pk)],
                                   cwd=runner.BASE_DIR, env=runner._env(), capture_output=True,
                                   text=True, timeout=runner.TIMEOUT_S)
                out = (p.stdout + p.stderr).strip()
                ok = p.returncode == 0
                killed = p.returncode in (-9, 137)
                tail = "\n".join(out.splitlines()[-15:])
            except subprocess.TimeoutExpired:
                ok, killed, tail = False, False, "took longer than %d s and was stopped" % runner.TIMEOUT_S
            run_s = time.time() - job["started_at"]
            print(tail, flush=True)
            runner.record_run(pk, job.get("rec_s"), run_s, ok)
            if ok or not killed:
                break
            print("killed (out of memory?) — retrying in 30 s", flush=True)
            time.sleep(30)

        if not ok:
            # the analysis command records its own errors; if it was killed or timed
            # out before it could, record that so the page doesn't wait forever
            t = Trial.objects.get(pk=pk)
            if not t.analysisError or not t.analysisOutput:
                t.analysisError = True
                t.analysisStarted = True
                t.analysisOutput = ("The background analysis did not finish: %s\n"
                                    "(The server may have run out of memory. Use the "
                                    "'Re-run analysis' action to try again.)\n\n%s"
                                    % ("killed" if killed else "error", tail))
                t.save(update_fields=["analysisError", "analysisStarted", "analysisOutput"])
        print("%s trial #%d: %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), pk,
                                    "done" if ok else "FAILED"), flush=True)

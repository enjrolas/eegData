"""
Run the ERP analysis for a trial outside the web request.

The analysis needs ~200 MB (numpy/scipy/matplotlib + the EDF), so it runs as a
separate process under the project virtualenv instead of inside the mod_wsgi
daemon.  Uploads queue a background job and return at once:

    queue_analysis(pk)   -> writes media/analysis/.jobs/trial<pk>.json and starts
                            `manage.py analysis_job <pk>` detached
    job_status(pk)       -> None, or {"state": "queued"|"running", "eta": epoch s, ...}

The job (Trial/management/commands/analysis_job.py) runs one analysis at a time
(file lock), waits for free memory, retries once if the kernel kills it, records
how long it took (for the next estimate) and removes its job file.

Standard library only: imported by Apache's Python, which has no numpy.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

from django.conf import settings

BASE_DIR = str(settings.BASE_DIR)
VENV_PYTHON = os.path.join(BASE_DIR, ".env", "bin", "python")
TIMEOUT_S = 600
JOBS_DIR = os.path.join(settings.MEDIA_ROOT, "analysis", ".jobs")
HISTORY = os.path.join(JOBS_DIR, "history.json")
LOCK = os.path.join(JOBS_DIR, "lock")

# measured Dec 2026: ~10 s of start-up plus ~0.04 s per second of recording
DEFAULT_FIXED_S = 10.0
DEFAULT_PER_REC_S = 0.04
MEMORY_WAIT_S = 20        # typical wait for free memory, added while queued


def _python():
    return VENV_PYTHON if os.path.exists(VENV_PYTHON) else sys.executable


def _env():
    env = dict(os.environ)
    # www-data has no writable home; give matplotlib a cache dir that persists
    env["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "eegdata-matplotlib")
    return env


def _ensure_dir():
    if not os.path.isdir(JOBS_DIR):
        os.makedirs(JOBS_DIR, exist_ok=True)
        try:
            os.chmod(JOBS_DIR, 0o777)   # written by both www-data and the shell user
        except OSError:
            pass


def write_json(path, data):
    _ensure_dir()
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f)
    try:
        os.chmod(tmp, 0o666)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def job_path(pk):
    return os.path.join(JOBS_DIR, "trial%d.json" % pk)


def edf_seconds(path):
    """Recording length from the EDF header (no pyedflib needed), or None."""
    try:
        with open(path, "rb") as f:
            h = f.read(256)
        n_rec, rec_dur = int(h[236:244].strip()), float(h[244:252].strip())
        if n_rec > 0 and rec_dur > 0:
            return n_rec * rec_dur
        # -1 = unknown record count: work it out from the file size
        ns = int(h[252:256].strip())
        with open(path, "rb") as f:
            f.seek(256 + 216)
            spr = [int(f.read(8).strip()) for _ in range(ns)] if ns else []
        rec_bytes = 2 * sum(spr)
        return (os.path.getsize(path) - 256 * (ns + 1)) / rec_bytes * rec_dur if rec_bytes else None
    except (OSError, ValueError):
        return None


def estimate_seconds(rec_s):
    """Expected run time, from the last 20 runs if there are any."""
    rec_s = rec_s or 200.0
    hist = [h for h in read_json(HISTORY, []) if h.get("ok") and h.get("rec_s")][-20:]
    if len(hist) >= 3:
        # scale each past run to this recording length, take the median
        per = sorted(h["run_s"] / (DEFAULT_FIXED_S / DEFAULT_PER_REC_S + h["rec_s"]) for h in hist)
        return per[len(per) // 2] * (DEFAULT_FIXED_S / DEFAULT_PER_REC_S + rec_s)
    return DEFAULT_FIXED_S + DEFAULT_PER_REC_S * rec_s


def record_run(pk, rec_s, run_s, ok):
    hist = read_json(HISTORY, [])
    hist.append({"pk": pk, "rec_s": rec_s, "run_s": round(run_s, 1), "ok": ok,
                 "at": round(time.time())})
    write_json(HISTORY, hist[-200:])


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:      # someone else's process (www-data vs. shell user)
        return True
    except (OSError, TypeError):
        return False
    return True


def active_jobs():
    """Job dicts still in progress, oldest first; stale files (dead process) are ignored."""
    if not os.path.isdir(JOBS_DIR):
        return []
    jobs = []
    for fn in os.listdir(JOBS_DIR):
        if fn.startswith("trial") and fn.endswith(".json"):
            j = read_json(os.path.join(JOBS_DIR, fn))
            if j and _alive(j.get("pid")):
                jobs.append(j)
    return sorted(jobs, key=lambda j: j.get("queued_at", 0))


def job_status(pk):
    """None if no analysis is queued or running for this trial; otherwise the
    job with an estimated finish time ("eta", epoch seconds) that counts the
    jobs ahead of it in the queue."""
    now = time.time()
    t = now
    for j in active_jobs():
        if j.get("started_at"):
            remaining = max(j["started_at"] + j["est_s"] - now, 0)
            state = "running"
        else:
            remaining = j["est_s"] + MEMORY_WAIT_S * 0.25
            state = "queued"
        t += remaining
        if j["pk"] == pk:
            return dict(j, state=state, eta=t, now=now,
                        overdue=state == "running" and now > j["started_at"] + j["est_s"])
    return None


def queue_analysis(pk, edf_path=None):
    """Start a background analysis of trial pk; returns its job_status()."""
    cur = job_status(pk)
    if cur:
        return cur
    rec_s = edf_seconds(edf_path) if edf_path else None
    job = {"pk": pk, "queued_at": time.time(), "rec_s": rec_s,
           "est_s": round(estimate_seconds(rec_s), 1), "started_at": None, "pid": None}
    write_json(job_path(pk), job)
    try:
        log = open(os.path.join(JOBS_DIR, "trial%d.log" % pk), "a")
        try:
            os.chmod(log.name, 0o666)
        except OSError:
            pass
    except OSError:                       # e.g. a log another user created; run without it
        log = open(os.devnull, "w")
    p = subprocess.Popen([_python(), os.path.join(BASE_DIR, "manage.py"), "analysis_job", str(pk)],
                         cwd=BASE_DIR, env=_env(), stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    log.close()
    job["pid"] = p.pid
    # the job may already have updated the file (started_at); only fill in the pid
    cur = read_json(job_path(pk), job)
    cur["pid"] = p.pid
    write_json(job_path(pk), cur)
    return job_status(pk) or dict(job, state="queued", eta=time.time() + job["est_s"])


def run_analysis(pk):
    """Run the analysis in the foreground.  Returns (process_ok, output_tail);
    the Trial row holds the real outcome."""
    try:
        p = subprocess.run([_python(), os.path.join(BASE_DIR, "manage.py"), "analysis",
                            "--trialId", str(pk)],
                           cwd=BASE_DIR, env=_env(), capture_output=True, text=True,
                           timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, "analysis took longer than %d s and was stopped" % TIMEOUT_S
    except OSError as e:
        return False, "could not start the analysis: %s" % e
    out = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode == 0, "\n".join(out[-15:])

#!/usr/bin/env python
"""Single-container supervisor for Render Free: Gunicorn (web) + Celery worker with embedded beat.

Fail-fast by design: if ANY child exits, every other child is stopped and this process exits non-zero, so the platform
restarts the whole container instead of leaving a silently half-dead service. SIGTERM/SIGINT are forwarded to all children
(graceful shutdown), and each child's output goes straight to stdout/stderr (visible in the Render log stream).
Memory-conscious (512 MB): one Gunicorn worker with threads and a solo Celery pool. Uses the project's only Celery app (`config`).
"""
import os
import signal
import subprocess
import sys
import time


def _env_pos_int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(1, int(str(raw).strip()))
    except ValueError:
        return default


def build_children(env: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Build Gunicorn + Celery child command specs from process environment variables."""
    cfg = os.environ if env is None else env
    port = cfg.get("PORT", "8000")
    py = sys.executable
    workers = _env_pos_int(cfg, "WEB_CONCURRENCY", 1)
    threads = _env_pos_int(cfg, "GUNICORN_THREADS", 12)
    timeout = _env_pos_int(cfg, "GUNICORN_TIMEOUT", 60)
    graceful_timeout = _env_pos_int(cfg, "GUNICORN_GRACEFUL_TIMEOUT", 20)
    celery_pool = (cfg.get("CELERY_POOL") or "solo").strip() or "solo"

    celery_cmd = [
        py, "-m", "celery", "-A", "config", "worker", "-B", "-Q", "default,integrations",
        "--pool", celery_pool, "--loglevel=info", "--schedule", "/tmp/celerybeat-schedule",
    ]
    if celery_pool != "solo" and cfg.get("CELERY_CONCURRENCY"):
        celery_cmd.extend(["--concurrency", str(_env_pos_int(cfg, "CELERY_CONCURRENCY", 1))])

    return {
        "web": [
            py, "-m", "gunicorn", "config.wsgi:application", "--bind", f"0.0.0.0:{port}",
            "--workers", str(workers), "--worker-class", "gthread", "--threads", str(threads),
            "--timeout", str(timeout), "--graceful-timeout", str(graceful_timeout),
            "--access-logfile", "-", "--forwarded-allow-ips", "*",
        ],
        "celery": celery_cmd,
    }


def main() -> None:
    if os.environ.get("RUN_MIGRATIONS_ON_START", "").lower() in {"1", "true", "yes"}:
        subprocess.run([sys.executable, "manage.py", "migrate", "--noinput"], check=True)
        subprocess.run([sys.executable, "manage.py", "collectstatic", "--noinput"], check=True)

    children = build_children()
    procs: dict[str, subprocess.Popen] = {}
    stopping = False

    def stop_all(signum=None, _frame=None):
        nonlocal stopping
        stopping = True
        for p in procs.values():
            if p.poll() is None:
                p.terminate()

    signal.signal(signal.SIGTERM, stop_all)
    signal.signal(signal.SIGINT, stop_all)

    for name, cmd in children.items():
        procs[name] = subprocess.Popen(cmd)
        print(f"[supervisor] started {name} pid={procs[name].pid}", flush=True)

    exit_code = 0
    while True:
        dead = [n for n, p in procs.items() if p.poll() is not None]
        if dead:
            for n in dead:
                print(f"[supervisor] {n} exited with code {procs[n].returncode}", flush=True)
            exit_code = 0 if stopping else (procs[dead[0]].returncode or 1)
            stop_all()
            break
        time.sleep(1)

    deadline = time.time() + 25
    for p in procs.values():
        try:
            p.wait(timeout=max(1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            p.kill()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

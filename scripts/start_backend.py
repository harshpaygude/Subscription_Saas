"""Launch all UniSora microservices and the API Gateway locally from the app folder.

Usage (from Subscription_Saas/):
    backend/.venv/bin/python scripts/start_backend.py
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = str(ROOT / "backend" / ".venv" / "bin" / "python")

SERVICES: list[tuple[str, int, str | None]] = [
    ("identity-service", 8001, "identity_db"),
    ("subscription-service", 8002, "subscription_db"),
    ("asset-service", 8003, "asset_db"),
    ("lifecycle-service", 8004, "lifecycle_db"),
    ("integration-service", 8005, "integration_db"),
    ("governance-service", 8006, "governance_db"),
    ("gateway", 8000, None),
]


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _build_base_env() -> dict[str, str]:
    env = {}
    # Inherit fallback settings from backend/.env, then root .env, then shell env
    env.update(_load_env_file(ROOT / "backend" / ".env"))
    env.update(_load_env_file(ROOT / ".env"))
    env.update(os.environ)

    env.setdefault("JWT_SECRET_KEY", "replace-with-a-long-random-secret")
    env.setdefault("JWT_ALGORITHM", "HS256")
    env.setdefault("INTERNAL_SERVICE_SECRET", "unisora-local-internal-service-secret")
    env.setdefault("ENVIRONMENT", "development")
    env.setdefault("LOG_LEVEL", "INFO")
    env.setdefault("RATE_LIMIT_PER_MINUTE", "600")
    env.setdefault("FRONTEND_URL", "http://127.0.0.1:3000")
    env.setdefault("AZURE_REDIRECT_URI", "http://127.0.0.1:3000/api/integrations/azure/oauth/callback")
    env.setdefault("ANTHROPIC_DEFAULT_MODEL", "claude-sonnet-4-6")

    # Ensure local inter-service URLs point to localhost rather than Docker hostnames
    env["IDENTITY_SERVICE_URL"] = "http://127.0.0.1:8001"
    env["SUBSCRIPTION_SERVICE_URL"] = "http://127.0.0.1:8002"
    env["ASSET_SERVICE_URL"] = "http://127.0.0.1:8003"
    env["LIFECYCLE_SERVICE_URL"] = "http://127.0.0.1:8004"
    env["INTEGRATION_SERVICE_URL"] = "http://127.0.0.1:8005"
    env["GOVERNANCE_SERVICE_URL"] = "http://127.0.0.1:8006"
    return env


def main() -> int:
    if not Path(PYTHON).is_file():
        print(f"Python virtualenv not found at: {PYTHON}", file=sys.stderr)
        return 1

    busy = [(name, port) for name, port, _ in SERVICES if _is_port_in_use("127.0.0.1", port)]
    if busy:
        ports_str = ", ".join(f"{name}:{port}" for name, port in busy)
        print(f"Cannot start: port(s) already in use ({ports_str}).", file=sys.stderr)
        print("Stop existing processes first, e.g.: lsof -ti :8000,:8001,:8002,:8003,:8004,:8005,:8006 | xargs kill", file=sys.stderr)
        return 1

    base_env = _build_base_env()
    pg_user = base_env.get("POSTGRES_USER", "postgres")
    pg_pass = base_env.get("POSTGRES_PASSWORD", "postgres")
    pg_port = base_env.get("POSTGRES_PORT", "5432")

    procs: list[tuple[str, subprocess.Popen]] = []

    def shutdown(*_args):
        print("\nStopping backend services...", flush=True)
        for _name, proc in procs:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 5
        for _name, proc in procs:
            while proc.poll() is None and time.time() < deadline:
                time.sleep(0.1)
            if proc.poll() is None:
                proc.kill()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    for name, port, db_name in SERVICES:
        svc_env = base_env.copy()
        if db_name:
            svc_env["DATABASE_URL"] = f"postgresql://{pg_user}:{pg_pass}@127.0.0.1:{pg_port}/{db_name}"
        proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT / "services" / name),
            env=svc_env,
        )
        procs.append((name, proc))
        print(f"Started {name} on http://127.0.0.1:{port} (pid={proc.pid})", flush=True)

    print("All backend services running. Gateway: http://127.0.0.1:8000 (Ctrl+C to stop)", flush=True)

    while True:
        for name, proc in procs:
            code = proc.poll()
            if code is not None:
                print(f"Service {name} exited with code {code}; shutting down.", file=sys.stderr, flush=True)
                shutdown()
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())

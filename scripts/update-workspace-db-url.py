#!/usr/bin/env python3
"""Operator-selected Workspace URL replacement; does not copy database contents."""
import base64
import getpass
import importlib.util
import json
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit
import uuid


def kubectl(*args, obj=None):
    result = subprocess.run(["kubectl", "-n", "default", *args],
                            input=json.dumps(obj) if obj is not None else None,
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Kubernetes request failed; check cluster access and rollout status")
    return result.stdout


def main():
    url = getpass.getpass("URL PostgreSQL mới của Workspace: ").strip()
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in ("postgres", "postgresql") and parsed.hostname
                 and parsed.username and parsed.password and parsed.path == "/bdc_workspace"
                 and not parsed.fragment and parsed.port in (None, 5432)
                 and parse_qs(parsed.query).get("sslmode", [""])[0] in ("require", "verify-ca", "verify-full"))
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError("Cần URL PostgreSQL đủ tài khoản, TLS, cổng 5432 và DB bdc_workspace")
    spec = importlib.util.spec_from_file_location("db_lock", Path(__file__).with_name("db-operation-lock.py"))
    lock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lock)
    # This operator command intentionally targets the production default namespace.
    lock.os.environ["DEPLOY_NAMESPACE"] = "default"
    owner = "operator:workspace-url:" + str(uuid.uuid4())
    lock.lock("claim", owner)
    try:
        secret = json.loads(kubectl("get", "secret", "bdc-workspace-secrets", "-o", "json"))
        secret.setdefault("data", {})["DATABASE_URL"] = base64.b64encode(url.encode()).decode()
        kubectl("replace", "-f", "-", obj=secret)
        kubectl("rollout", "restart", "deployment/workspace-service")
        print(kubectl("rollout", "status", "deployment/workspace-service", "--timeout=180s"), end="")
    finally:
        lock.lock("release", owner)
    print("Đã cập nhật URL Workspace. Lệnh này không sao chép dữ liệu từ DB cũ.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, KeyboardInterrupt) as exc:
        raise SystemExit(str(exc) if isinstance(exc, RuntimeError) else "Đã hủy")

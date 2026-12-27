#!/usr/bin/env python3
"""Copy the live BDC databases to a fresh Neon branch during a maintenance window."""
import argparse
import base64
import getpass
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import uuid4


PREFIXES = ("POSTGRES", "LMS_POSTGRES", "LAB_POSTGRES", "CHAT_POSTGRES", "AI_POSTGRES", "DUTYLOG_POSTGRES")
DEDICATED = {"bdc-farm-secrets": ("FARM_DATABASE_URL", "gamefarm"),
             "bdc-workspace-secrets": ("DATABASE_URL", "bdc_workspace")}
MANAGED = "bdc.io/db-managed"
TABLES = """
SELECT format('%I.%I', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm', 'f', 'S', 'v')
AND n.nspname NOT IN ('information_schema', 'pg_catalog')
AND n.nspname !~ '^pg_'
ORDER BY 1;
"""


def kubectl(*args, body=None):
    result = subprocess.run(
        ["kubectl", "-n", os.environ["DEPLOY_NAMESPACE"], *args],
        input=None if body is None else json.dumps(body), text=True, capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"Kubernetes failed: {' '.join(args)}")
    return result.stdout


def get(*args):
    return json.loads(kubectl("get", *args, "-o", "json"))


def patch(kind, name, body):
    kubectl("patch", kind, name, "--type=merge", "--patch-file=/dev/stdin", body=body)


def secret_refs(template):
    refs = set()
    spec = template.get("spec", {})
    for container in spec.get("containers", []) + spec.get("initContainers", []):
        for item in container.get("env", []):
            ref = item.get("valueFrom", {}).get("secretKeyRef", {})
            if ref.get("name") in DEDICATED:
                refs.add(ref["name"])
            elif ref.get("name") == "bdc-secrets" and ref.get("key", "").startswith(
                tuple(prefix + "_" for prefix in PREFIXES)
            ):
                refs.add("bdc-secrets")
        for item in container.get("envFrom", []):
            name = item.get("secretRef", {}).get("name")
            if name == "bdc-secrets" or name in DEDICATED:
                refs.add(name)
    return refs


def read_secret(obj, key):
    return base64.b64decode(obj["data"][key], validate=True).decode()


def direct(host):
    return host.replace("-pooler.", ".", 1)


def pg_env(host, user, password, sslmode, database, channel_binding="prefer"):
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("PG")},
        "PGHOST": direct(host), "PGPORT": "5432", "PGUSER": user, "PGPASSWORD": password,
        "PGDATABASE": database, "PGSSLMODE": sslmode, "PGCHANNELBINDING": channel_binding,
        "PGCONNECT_TIMEOUT": "15",
    }


def url_env(url):
    parsed = urlsplit(url)
    options = parse_qs(parsed.query)
    return pg_env(parsed.hostname, unquote(parsed.username), unquote(parsed.password),
                  options["sslmode"][0], unquote(parsed.path[1:]),
                  options.get("channel_binding", ["prefer"])[0])


def psql(env, sql, step):
    result = subprocess.run(
        ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-c", sql],
        env=env, text=True, capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"PostgreSQL failed during {step}")
    return result.stdout


def copy_database(name, source, target):
    # Keep connection credentials out of command arguments.
    with subprocess.Popen(["pg_dump", "-w", "--format=custom"], env=source, stdout=subprocess.PIPE) as dump:
        try:
            restore = subprocess.run(
                ["pg_restore", "-w", "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl", "-d", name],
                env=target, stdin=dump.stdout,
            )
        finally:
            dump.stdout.close()
        if dump.wait() or restore.returncode:
            raise RuntimeError(f"Dump/restore failed for {name}")
    if psql(source, TABLES, f"{name} source inventory") != psql(target, TABLES, f"{name} target inventory"):
        raise RuntimeError(f"Source and target relation lists differ for {name}")


def scale(replicas):
    for name, count in replicas.items():
        kubectl("scale", "deployment", name, f"--replicas={count}")


def wait_for_writers(workloads, replicas=None):
    deadline = time.monotonic() + 720
    while time.monotonic() < deadline:
        if replicas is None:
            pods = get("pods")["items"]
            running = [pod for pod in pods if pod.get("status", {}).get("phase") not in ("Succeeded", "Failed")]
            if not any(secret_refs(pod) or any(
                all(pod["metadata"].get("labels", {}).get(k) == v for k, v in labels.items())
                for labels in workloads.values()
            ) for pod in running):
                return
        else:
            deployments = {obj["metadata"]["name"]: obj for obj in get("deployments")["items"]}
            if all(
                deployments[name].get("status", {}).get("observedGeneration", 0)
                >= deployments[name]["metadata"]["generation"]
                and all(deployments[name]["status"].get(key, 0) == count
                        for key in ("replicas", "updatedReplicas", "availableReplicas"))
                for name, count in replicas.items()
            ):
                return
        time.sleep(3)
    raise RuntimeError("Timed out waiting for database workloads")


def workload_inventory(profile):
    workloads, replicas, dedicated = {}, {}, set()
    for dep in get("deployments")["items"]:
        name, spec = dep["metadata"]["name"], dep["spec"]
        refs = secret_refs(spec["template"])
        if refs:
            selector = spec["selector"]
            if selector.get("matchExpressions") or not selector.get("matchLabels"):
                raise RuntimeError(f"Unsupported writer selector for {name}")
            workloads[name] = selector["matchLabels"]
            replicas[name] = spec.get("replicas", 1)
            dedicated.update(refs.intersection(DEDICATED))
    if set(workloads) != set(profile["writers"]):
        raise RuntimeError("Live writers differ from migration profile: " + ", ".join(
            sorted(set(workloads).symmetric_difference(profile["writers"]))))
    for kind in ("statefulsets", "daemonsets", "jobs", "cronjobs"):
        for obj in get(kind)["items"]:
            spec = obj["spec"]
            template = spec.get("jobTemplate", {}).get("spec", spec).get("template", {})
            if secret_refs(template):
                raise RuntimeError(f"Handle database-consuming {kind}/{obj['metadata']['name']} first")
    if any(obj["spec"]["scaleTargetRef"]["name"] in workloads for obj in get("hpa")["items"]):
        raise RuntimeError("Disable autoscaling of database writers first")
    for pod in get("pods")["items"]:
        if (secret_refs(pod) and pod.get("status", {}).get("phase") not in ("Succeeded", "Failed")
                and not any(all(pod["metadata"].get("labels", {}).get(k) == v for k, v in labels.items())
                            for labels in workloads.values())):
            raise RuntimeError(f"Unmanaged database pod: {pod['metadata']['name']}")
    return workloads, replicas, dedicated


def connection_plan(target, dedicated, owner, validate_url):
    config = get("configmap", "bdc-config")
    shared = get("secret", "bdc-secrets")
    sslmode = config["data"]["AI_DB_SSL"]
    if sslmode not in ("require", "verify-ca", "verify-full"):
        raise RuntimeError("Source DB configuration must require TLS")
    target_url = urlsplit(target["runtime_url"])
    target_env = url_env(target["direct_url"])
    sources, changes = {}, []

    def add_database(name, env):
        if not name or env["PGHOST"] == target_env["PGHOST"]:
            raise RuntimeError("The destination must be a different Neon branch")
        if not env["PGHOST"].endswith(".neon.tech"):
            raise RuntimeError("Every source must be a Neon endpoint")
        if name in sources and sources[name]["PGHOST"] != env["PGHOST"]:
            raise RuntimeError(f"Database {name} is used on multiple source branches")
        sources.setdefault(name, env)

    def change(kind, obj, data, annotations=None):
        annotations = {MANAGED: owner, **(annotations or {})}
        changes.append((kind, obj["metadata"]["name"],
                        {"data": data, "metadata": {"annotations": annotations}},
                        {"data": {key: obj.get("data", {}).get(key) for key in data},
                         "metadata": {"annotations": {key: obj["metadata"].get("annotations", {}).get(key)
                                                      for key in annotations}}}))

    def encode(value):
        return base64.b64encode(value.encode()).decode()

    hosts, credentials = {}, {}
    for prefix in PREFIXES:
        name = read_secret(shared, prefix + "_DB")
        host = config["data"][prefix + "_HOST"]
        add_database(name, pg_env(host, read_secret(shared, prefix + "_USER"),
                                  read_secret(shared, prefix + "_PASSWORD"), sslmode, name))
        hosts[prefix + "_HOST"] = target_url.hostname
        credentials[prefix + "_USER"] = encode(target_env["PGUSER"])
        credentials[prefix + "_PASSWORD"] = encode(target_env["PGPASSWORD"])
    hosts["AI_DB_SSL"] = target_env["PGSSLMODE"]
    change("configmap", config, hosts)
    change("secret", shared, credentials)
    for secret in sorted(dedicated):
        key, name = DEDICATED[secret]
        obj = get("secret", secret)
        env = url_env(validate_url(read_secret(obj, key))["direct_url"])
        if env["PGDATABASE"] != name:
            raise RuntimeError(f"Unexpected database in {secret}")
        add_database(name, env)
        annotations = ({"bdc.io/farm-connection-source": "explicit", "bdc.io/farm-managed-url-sha256": None}
                       if secret == "bdc-farm-secrets" else {})
        new_url = target_url._replace(path="/" + quote(name, safe="")).geturl()
        change("secret", obj, {key: encode(new_url)}, annotations)
    source_record = get("secret", "bdc-db-source")
    change("secret", source_record, {key: encode(value) for key, value in target.items()})
    return sources, target_env, changes


def prepare_databases(sources, target, runtime_host):
    versions = [
        int(re.search(r"\b(\d+)\.", subprocess.check_output([tool, "--version"], text=True)).group(1))
        for tool in ("pg_dump", "pg_restore")
    ]
    server = int(psql(target, "SHOW server_version_num", "target version").strip()) // 10000
    if versions[0] != versions[1] or versions[0] < server:
        raise RuntimeError("Install matching pg_dump/pg_restore clients at least as new as the target")
    databases = set(psql(target, "SELECT datname FROM pg_database", "target database inventory").splitlines())
    destinations = {}
    for name, source in sorted(sources.items()):
        version = int(psql(source, "SHOW server_version_num", f"{name} source version").strip()) // 10000
        if version > server:
            raise RuntimeError(f"Use a target PostgreSQL major version at least as new as {name}")
        psql(source, TABLES, f"{name} source preflight")
        if name not in databases:
            identifier = '"' + name.replace('"', '""') + '"'
            psql(target, f"CREATE DATABASE {identifier}", f"{name} target creation")
        env = {**target, "PGDATABASE": name}
        if psql(env, TABLES, f"{name} target preflight").strip():
            raise RuntimeError(f"Target database {name} already contains objects; use a fresh target branch")
        runtime = {**env, "PGHOST": runtime_host}
        if psql(runtime, "SHOW transaction_read_only", f"{name} target runtime connection").strip() != "off":
            raise RuntimeError(f"Target runtime connection for {name} is read-only")
        destinations[name] = env
    return destinations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="Path to the BDC repo on the server")
    args = parser.parse_args()
    os.environ.setdefault("DEPLOY_NAMESPACE", "default")
    for tool in ("kubectl", "psql", "pg_dump", "pg_restore"):
        if not shutil.which(tool):
            raise RuntimeError(f"Required command missing: {tool}")
    repo = args.repo.resolve()
    sys.path.insert(0, str(repo / "ops/db-migration"))
    from endpoints import neon_urls

    spec = importlib.util.spec_from_file_location("db_operation_lock", repo / "scripts/db-operation-lock.py")
    lock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lock)
    profiles = json.loads((repo / "k3s/db-migration/profiles.json").read_text())
    profile = next(item for item in profiles if item["id"] == "production-cloud-cutover")
    target = neon_urls(getpass.getpass("Neon đích, URL lấy từ Connect: ").strip())
    print("Kubernetes:", kubectl("config", "current-context").strip(), os.environ["DEPLOY_NAMESPACE"])
    print("Neon đích:", urlsplit(target["direct_url"]).hostname)
    print("Dừng mọi writer ngoài các deployment BDC, gồm cả writer ở đích.")
    if input("Xác nhận downtime và đích là branch trống. Gõ MIGRATE: ") != "MIGRATE":
        return

    owner = f"offline-migration:{uuid4()}"
    get("configmap", "bdc-db-operation")
    lock.lock("claim", owner)
    keep_lock, stopped, target_started = False, False, False
    applied = []
    try:
        workloads, replicas, dedicated = workload_inventory(profile)
        sources, target_env, changes = connection_plan(target, dedicated, owner, neon_urls)
        destinations = prepare_databases(sources, target_env, urlsplit(target["runtime_url"]).hostname)
        print("Database sẽ chuyển:", ", ".join(sorted(sources)), flush=True)
        stopped = True
        scale(dict.fromkeys(replicas, 0))
        wait_for_writers(workloads)
        for name in sorted(sources):
            print(f"Đang chuyển {name}", flush=True)
            copy_database(name, sources[name], destinations[name])
        for kind, name, new, old in changes:
            applied.append((kind, name, old))
            patch(kind, name, new)
        target_started = True
        scale(replicas)
        wait_for_writers(workloads, replicas)
        print("Đã chuyển DB và các deployment BDC đã sẵn sàng.")
    except BaseException:
        if target_started:
            keep_lock = True
        else:
            try:
                for kind, name, old in reversed(applied):
                    patch(kind, name, old)
                if stopped:
                    scale(replicas)
                    wait_for_writers(workloads, replicas)
                    print("Đã bật lại các deployment với DB nguồn.", file=sys.stderr)
            except BaseException:
                keep_lock = True
        if keep_lock:
            print(f"Giữ khóa {owner}. Replica ban đầu: {json.dumps(replicas)}", file=sys.stderr)
            if target_started:
                print("Ứng dụng có thể đã ghi vào đích. Khôi phục rollout trên đích.", file=sys.stderr)
        raise
    finally:
        if not keep_lock:
            lock.lock("release", owner)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, RuntimeError):
            print(exc, file=sys.stderr)
        else:
            print(f"Migration stopped ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)

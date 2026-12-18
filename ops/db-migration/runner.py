"""Single-attempt, fail-closed cutover Job. No retry after writers use the target."""
import base64
import json
import os
import signal
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, parse_qs, unquote

import psycopg2

from kube import APIError, Kube, LOCK, MANAGED, STATE, release, save_state, state
from replication import MigrationError, Replica, query

PREFIXES = {"POSTGRES", "LMS_POSTGRES", "LAB_POSTGRES", "CHAT_POSTGRES", "AI_POSTGRES", "DUTYLOG_POSTGRES"}
RECOVERY = "bdc-db-migration-recovery"
# Dedicated URL credentials participate in the same source/target cutover.
URL_BINDINGS = {
    "bdc-farm-secrets": ("FARM_DATABASE_URL", "gamefarm", (MANAGED,
        "bdc.io/farm-connection-source", "bdc.io/farm-managed-url-sha256")),
    "bdc-workspace-secrets": ("DATABASE_URL", "bdc_workspace", (MANAGED,)),
}


def url_consumers(template):
    names = set()
    for container in template.get("spec", {}).get("containers", []) + template.get("spec", {}).get("initContainers", []):
        for item in container.get("env", []):
            ref = item.get("valueFrom", {}).get("secretKeyRef", {})
            if ref.get("name") in URL_BINDINGS and ref.get("key") == URL_BINDINGS[ref["name"]][0]:
                names.add(ref["name"])
        names.update(item["secretRef"]["name"] for item in container.get("envFrom", [])
                     if item.get("secretRef", {}).get("name") in URL_BINDINGS)
    return names


def endpoint(url, runtime=False):
    parsed = urlsplit(url)
    if parsed.scheme not in ("postgres", "postgresql") or not all((parsed.hostname, parsed.username, parsed.password)):
        raise ValueError("A complete PostgreSQL URL is required in the endpoint Secret")
    if not parsed.path.strip("/") or (runtime and parsed.port not in (None, 5432)):
        raise ValueError("Runtime manifests require port 5432 and URLs require a database")
    options = parse_qs(parsed.query)
    if set(options) - {"sslmode", "channel_binding"}:
        raise ValueError("Only sslmode and channel_binding URL options are supported")
    sslmode = options.get("sslmode", [""])[0]
    if sslmode not in ("require", "verify-ca", "verify-full"):
        raise ValueError("TLS is required for migration endpoints")
    return {"host": parsed.hostname, "user": unquote(parsed.username),
            "password": unquote(parsed.password), "sslmode": sslmode}


def uses_database(template):
    if url_consumers(template):
        return True
    for c in template.get("spec", {}).get("containers", []) + template.get("spec", {}).get("initContainers", []):
        for item in c.get("env", []):
            ref = item.get("valueFrom", {}).get("secretKeyRef", {})
            if ref.get("name") == "bdc-secrets" and any(ref.get("key", "").startswith(p + "_") for p in PREFIXES):
                return True
        if any(item.get("secretRef", {}).get("name") == "bdc-secrets" for item in c.get("envFrom", [])):
            return True
    return False


class Migration:
    def __init__(self, kube, profile, run_id, replica_factory=Replica):
        self.kube, self.profile, self.run_id = kube, profile, run_id
        self.factory = replica_factory
        self.replicas = []
        self.prepared = []
        self.active_replicas = []
        self.max_active_replicas = 0
        self.workloads = {}
        self.quiesced = False
        self.config_changed = False
        self.target_writers_started = False
        self.snapshot = None
        self.status = state(kube)
        self.preflight_check = None
        self.current_replica = None
        self.url_bindings = {}

    def update(self, phase, **fields):
        self.status.update(phase=phase, updated_at=datetime.now(timezone.utc).isoformat(), **fields)
        save_state(self.kube, self.status)
        # Only authored diagnostics may be passed here. Never log the whole
        # state, endpoint data, database exception text, or a traceback.
        diagnostic_fields = ("failed_phase", "failed_check", "error", "error_kind", "sqlstate")
        print(json.dumps({"phase": phase, "run_id": self.run_id,
                          **{key: fields[key] for key in diagnostic_fields if fields.get(key) is not None}}), flush=True)

    def wait(self, predicate, seconds, label):
        deadline = time.monotonic() + seconds
        while not predicate():
            if time.monotonic() >= deadline:
                raise TimeoutError(label)
            time.sleep(2)

    def preflight(self):
        self.preflight_check = "operation_lock"
        if self.kube.get("configmaps", LOCK).get("data", {}).get("owner") != "migration:" + self.run_id:
            raise MigrationError("Migration does not own the operation lock")
        if set(self.profile["prefixes"]) != PREFIXES:
            raise MigrationError("Profile must cover all production PostgreSQL bindings")
        self.preflight_check = "endpoint_configuration"
        self.source = self.kube.secret("bdc-db-source")
        self.target = self.kube.secret("bdc-db-target")
        for label, values in (("source", self.source), ("destination", self.target)):
            if not all(values.get(key) for key in ("runtime_url", "direct_url")):
                raise MigrationError("Missing " + label + " endpoint URLs; configure both endpoints in the migration console")
        src = endpoint(self.source["runtime_url"], runtime=True)
        dst = endpoint(self.target["runtime_url"], runtime=True)
        source_direct = endpoint(self.source["direct_url"])
        target_direct = endpoint(self.target["direct_url"])
        if any("-pooler." in item["host"] for item in (source_direct, target_direct)):
            raise MigrationError("Use Neon direct endpoints, not pooler endpoints, for replication")
        if target_direct["user"] != dst["user"]:
            raise MigrationError("Target runtime role must own the restored schema")
        if self.source["direct_url"] == self.target["direct_url"]:
            raise MigrationError("Source and target must differ")
        self.preflight_check = "runtime_bindings"
        live_config = self.kube.get("configmaps", "bdc-config")
        live_secret = self.kube.get("secrets", "bdc-secrets")
        decoded = {key: base64.b64decode(value).decode() for key, value in live_secret["data"].items()}
        databases = set()
        for prefix in sorted(PREFIXES):
            if not live_config.get("data", {}).get(prefix + "_HOST") or not all(
                    decoded.get(prefix + suffix) for suffix in ("_USER", "_PASSWORD", "_DB")):
                raise MigrationError("Missing runtime configuration for " + prefix)
            mismatches = [field for field, actual, expected in (
                ("host", live_config["data"][prefix + "_HOST"], src["host"]),
                ("user", decoded[prefix + "_USER"], src["user"]),
                ("password", decoded[prefix + "_PASSWORD"], src["password"])) if actual != expected]
            if mismatches:
                raise MigrationError("Source profile does not match " + prefix + " (" + ", ".join(mismatches) +
                                     "); enter the source URL currently used by the applications")
            databases.add(decoded[prefix + "_DB"])
        if live_config["data"].get("AI_DB_SSL") != src["sslmode"]:
            raise MigrationError("Source profile TLS setting does not match runtime configuration")
        deployments = self.kube.get("deployments")["items"]
        present = set().union(*(url_consumers(dep["spec"]["template"]) for dep in deployments))
        for name in sorted(present):
            key, database, annotation_keys = URL_BINDINGS[name]
            self.preflight_check = "runtime_binding:" + name
            secret = self.kube.get("secrets", name)
            encoded = secret.get("data", {}).get(key)
            try:
                source_url = base64.b64decode(encoded, validate=True).decode() if encoded else ""
                binding = endpoint(source_url, runtime=True)
                parsed = urlsplit(source_url)
            except (ValueError, UnicodeError):
                raise MigrationError("Missing or invalid TLS database URL in " + name) from None
            if parsed.path != "/" + database or parsed.fragment:
                raise MigrationError(name + " must point to its service database: " + database)
            if binding["host"] not in {src["host"], source_direct["host"]} or any(binding[k] != src[k] for k in ("user", "password", "sslmode")):
                raise MigrationError(name + " does not match the selected source; migrate its separate source explicitly before this cutover")
            annotations = secret.get("metadata", {}).get("annotations", {}) or {}
            self.url_bindings[name] = {
                "key": key, "database": database, "source_url": source_url,
                "target_url": urlsplit(self.target["runtime_url"])._replace(path="/" + database, fragment="").geturl(),
                "snapshot": {"data": {key: encoded}, "annotations": {k: annotations.get(k) for k in annotation_keys}}}
            databases.add(database)
        self.preflight_check = "writer_inventory"
        for dep in deployments:
            if uses_database(dep["spec"]["template"]):
                self.workloads[dep["metadata"]["name"]] = dep
        if set(self.workloads) != set(self.profile["writers"]):
            unlisted = sorted(set(self.workloads) - set(self.profile["writers"]))
            absent = sorted(set(self.profile["writers"]) - set(self.workloads))
            raise MigrationError(
                "Profile writer list does not match discovered database consumers; "
                "discovered but not in profile: " + (", ".join(unlisted) or "none") +
                "; in profile but not discovered: " + (", ".join(absent) or "none"))
        self.preflight_check = "writer_permissions"
        for name in sorted(self.workloads):
            if not self.kube.can_scale(name):
                raise MigrationError("Migration worker cannot patch deployments/scale for " + name +
                                     "; update worker RBAC before starting migration")
        for name in self.url_bindings:
            if not self.kube.can_patch_secret(name):
                raise MigrationError("Migration worker cannot patch " + name + "; update worker RBAC before starting migration")
        for resource in ("statefulsets", "cronjobs", "jobs"):
            for obj in self.kube.get(resource)["items"]:
                spec = obj["spec"]
                template = spec.get("jobTemplate", {}).get("spec", spec).get("template", {})
                if uses_database(template):
                    raise MigrationError("Database-consuming StatefulSets/Jobs/CronJobs require explicit maintenance support")
        for hpa in self.kube.get("horizontalpodautoscalers")["items"]:
            if hpa["spec"]["scaleTargetRef"]["name"] in self.workloads:
                raise MigrationError("Disable autoscaling of database writers before enabling the migration profile")
        if not self.workloads:
            raise MigrationError("No database writers discovered")
        for dep in self.workloads.values():
            if dep["spec"]["selector"].get("matchExpressions") or not dep["spec"]["selector"].get("matchLabels"):
                raise MigrationError("Writer selectors must use matchLabels")
        for pod in self.kube.get("pods")["items"]:
            if uses_database(pod) and not any(all(pod["metadata"].get("labels", {}).get(k) == v
                    for k, v in dep["spec"]["selector"]["matchLabels"].items()) for dep in self.workloads.values()):
                raise MigrationError("An unmanaged database writer Pod is running")
        self.snapshot = {
            "config": {k: v for k, v in live_config["data"].items() if k in {p + "_HOST" for p in PREFIXES} | {"AI_DB_SSL"}},
            "secret": {k: v for k, v in live_secret["data"].items() if k in {p + suffix for p in PREFIXES for suffix in ("_USER", "_PASSWORD")}},
            "managed_config": live_config["metadata"].get("annotations", {}).get(MANAGED),
            "managed_secret": live_secret["metadata"].get("annotations", {}).get(MANAGED),
            "replicas": {name: dep["spec"].get("replicas", 1) for name, dep in self.workloads.items()}}
        self.snapshot["url_secrets"] = {name: binding["snapshot"] for name, binding in self.url_bindings.items()}
        # Only the recovery Secret contains old credential values. Dashboard
        # state, logs, ConfigMaps and Pod specifications never contain URLs.
        self.preflight_check = "recovery_snapshot"
        self.kube.patch("secrets", RECOVERY, {"stringData": {"snapshot": json.dumps(self.snapshot), "run_id": self.run_id}})
        self.destination = dst
        for index, database in enumerate(sorted(databases)):
            # Binding keys are fixed application identifiers; DB names and
            # endpoint values must never appear in diagnostics.
            bindings = [p for p in sorted(PREFIXES) if decoded[p + "_DB"] == database]
            url_binding = next((v for v in self.url_bindings.values() if v["database"] == database), None)
            if url_binding:
                bindings.append(url_binding["key"])
            self.preflight_check = "database_connection:" + ",".join(bindings)
            replica = self.factory(self.source["direct_url"], self.target["direct_url"], database, self.run_id, index)
            replica.safe_binding = ",".join(bindings)
            replica.runtime_source_url = url_binding["source_url"] if url_binding else self.source["runtime_url"]
            replica.runtime_target_url = url_binding["target_url"] if url_binding else self.target["runtime_url"]
            self.replicas.append(replica)
            self.preflight_check = "database_prerequisites:" + ",".join(bindings)
            replica.preflight()
            for label, url in (("source", replica.runtime_source_url),
                               ("destination", replica.runtime_target_url)):
                self.preflight_check = "runtime_connectivity:" + label + ":" + ",".join(bindings)
                replica.check_runtime_endpoint(url)
        # All source slots must exist to retain WAL, but only a bounded number
        # of destination subscriptions need apply workers at one time.
        self.preflight_check = "replication_capacity"
        count = len(self.replicas)
        source_conn, target_conn = self.replicas[0].source, self.replicas[0].target
        for conn, endpoint_name, setting, used_sql in (
            (source_conn, "source", "max_replication_slots", "SELECT count(*) FROM pg_replication_slots"),
            (source_conn, "source", "max_wal_senders", "SELECT count(*) FROM pg_stat_activity WHERE backend_type='walsender'"),
            (target_conn, "destination", "max_logical_replication_workers", "SELECT count(*) FROM pg_stat_subscription WHERE pid IS NOT NULL"),
        ):
            capacity = int(query(conn, "SHOW " + setting)[0][0])
            used = int(query(conn, used_sql)[0][0])
            required = count + 2 if endpoint_name == "source" else 2
            if capacity - used < required:
                raise MigrationError(
                    f"Insufficient replication capacity on {endpoint_name}: {setting}={capacity}, "
                    f"in_use={used}, free={capacity - used}, required_free={required} "
                    f"for {count} databases. Increase the {endpoint_name} limit before retrying")
            if endpoint_name == "destination":
                # One spare worker is needed while one DB performs its initial
                # table copy; at most three apply workers run concurrently.
                self.max_active_replicas = min(3, capacity - used - 1)
        # PostgreSQL 18 split origin capacity from max_replication_slots;
        # older majors use max_replication_slots for both limits.
        origin_setting = ("max_active_replication_origins" if target_conn.server_version >= 180000
                          else "max_replication_slots")
        origins = int(query(target_conn, "SHOW " + origin_setting)[0][0])
        if origins < count + 1:
            raise MigrationError(
                f"Insufficient replication capacity on destination: {origin_setting}={origins}, "
                f"required={count + 1} for {count} databases")

    def copy_ready(self, active):
        for replica in self.prepared:
            self.current_replica = replica
            replica.prepare_step = "source_guard_heartbeat"
            replica.guard_heartbeat()
        progress = []
        for replica in self.prepared:
            self.current_replica = replica
            replica.prepare_step = "replication_progress"
            progress.append(replica.progress())
        lag = sum(p["lag_bytes"] or 0 for p in progress)
        if lag > self.profile.get("max_lag_bytes", 2147483648):
            raise MigrationError("Replication lag exceeded profile WAL budget")
        self.update("replicating", tables_ready=sum(p["ready"] for p in progress),
                    tables_total=sum(p["total"] for p in progress), lag_bytes=lag)
        for replica in active:
            self.current_replica = replica
            replica.prepare_step = "replication_catch_up"
            if not replica.caught_up():
                return False
        return True

    def barriers_applied(self, replicas):
        for replica in replicas:
            self.current_replica = replica
            replica.drain_step = "final_barrier"
            if not replica.barrier_applied():
                return False
        return True

    def switch_active(self, next_active):
        for replica in self.active_replicas:
            replica.pause()
            self.wait(replica.no_workers, 30, "Paused subscription worker did not stop")
        for replica in next_active:
            replica.resume()
        self.active_replicas = list(next_active)

    def scale(self, replicas):
        for name, count in replicas.items():
            self.kube.patch("deployments", name + "/scale", {"spec": {"replicas": count}})

    def no_writer_pods(self):
        pods = self.kube.get("pods")["items"]
        for dep in self.workloads.values():
            selector = dep["spec"]["selector"]["matchLabels"]
            if any(all(pod["metadata"].get("labels", {}).get(k) == v for k, v in selector.items())
                   and pod.get("status", {}).get("phase") not in ("Succeeded", "Failed") for pod in pods):
                return False
        return True

    def ready(self):
        for name, count in self.snapshot["replicas"].items():
            dep = self.kube.get("deployments", name)
            status = dep.get("status", {})
            if (status.get("observedGeneration", 0) < dep["metadata"]["generation"] or
                    status.get("updatedReplicas", 0) != count or status.get("availableReplicas", 0) != count or
                    status.get("replicas", 0) != count):
                return False
        return True

    def patch_destination(self):
        encode = lambda value: base64.b64encode(value.encode()).decode()
        self.config_changed = True  # set before either request: failure can be ambiguous
        annotations = {MANAGED: "migration:" + self.run_id}
        self.kube.patch("configmaps", "bdc-config", {"metadata": {"annotations": annotations}, "data": {
            **{p + "_HOST": self.destination["host"] for p in PREFIXES}, "AI_DB_SSL": self.destination["sslmode"]}})
        self.kube.patch("secrets", "bdc-secrets", {"metadata": {"annotations": annotations}, "data": {
            **{p + "_USER": encode(self.destination["user"]) for p in PREFIXES},
            **{p + "_PASSWORD": encode(self.destination["password"]) for p in PREFIXES}}})

        for name, binding in self.url_bindings.items():
            annotations = {MANAGED: "migration:" + self.run_id}
            if name == "bdc-farm-secrets":
                annotations.update({"bdc.io/farm-connection-source": "explicit", "bdc.io/farm-managed-url-sha256": None})
            self.kube.patch("secrets", name, {"metadata": {"annotations": annotations},
                "data": {binding["key"]: encode(binding["target_url"])}})

    def restore_source(self):
        if self.config_changed:
            for resource, key, name in (("configmaps", "config", "bdc-config"), ("secrets", "secret", "bdc-secrets")):
                self.kube.patch(resource, name, {"data": self.snapshot[key], "metadata": {
                    "annotations": {MANAGED: self.snapshot["managed_" + key]}}})
            for name, saved in self.snapshot.get("url_secrets", {}).items():
                self.kube.patch("secrets", name, {"data": saved["data"],
                    "metadata": {"annotations": saved["annotations"]}})
        # Release table locks before allowing source writers to reconnect.
        for replica in self.replicas:
            replica.close()
        self.scale(self.snapshot["replicas"])
        self.wait(self.ready, 720, "Source rollout did not recover")

    def run(self):
        # Kubernetes can occasionally start a Job's program twice, even with
        # backoffLimit=0. Claim the queued state once with resourceVersion before
        # any database operation; a duplicate must NOT clean up or release locks.
        try:
            record = self.kube.get("configmaps", STATE)
            current = json.loads(record.get("data", {}).get("state", "{}"))
            if current.get("phase") != "queued" or current.get("run_id") != self.run_id:
                return False
            current["phase"] = "preflight"
            record["data"]["state"] = json.dumps(current)
            self.kube.request("PUT", "configmaps", STATE, record)
            self.status = current
        except Exception:
            return False
        try:
            self.update("preflight")
            self.preflight()
            self.update("preparing")
            copy_deadline = time.monotonic() + self.profile.get("timeout_seconds", 7200)
            for index, replica in enumerate(self.replicas):
                self.current_replica = replica
                if len(self.active_replicas) >= self.max_active_replicas:
                    oldest = self.active_replicas.pop(0)
                    replica.prepare_step = "pause_subscription"
                    oldest.pause()
                    self.wait(oldest.no_workers, 30, "Paused subscription worker did not stop")
                replica.prepare()
                self.prepared.append(replica)
                self.active_replicas.append(replica)
                replica.prepare_step = "verify_source_runtime"
                replica.verify_runtime(replica.runtime_source_url, self.run_id)
                # Bootstrap one database at a time. Disabled subscriptions
                # retain their source slots and WAL until re-enabled.
                replica.prepare_step = "initial_copy"
                self.wait(lambda: self.copy_ready(self.active_replicas),
                          max(1, copy_deadline - time.monotonic()), "Initial table copy timed out")
            # Drain the oldest group while writers are still online; the most
            # recently active group then has only a short final backlog.
            paused = [r for r in self.prepared if r not in self.active_replicas]
            for offset in range(0, len(paused), self.max_active_replicas):
                group = paused[offset:offset + self.max_active_replicas]
                self.current_replica = group[0]
                group[0].prepare_step = "resume_deferred_subscription"
                self.switch_active(group)
                group[0].prepare_step = "deferred_copy"
                self.wait(lambda: self.copy_ready(group), max(1, copy_deadline - time.monotonic()),
                          "Deferred replication did not catch up")
            for replica in self.replicas:
                self.current_replica = replica
                replica.prepare_step = "verify_target_runtime"
                replica.verify_runtime(replica.runtime_target_url, self.run_id)
            self.update("quiescing")
            self.quiesced = True
            self.scale({name: 0 for name in self.workloads})
            self.wait(self.no_writer_pods, 120, "Writers did not terminate")
            self.update("draining")
            for replica in self.replicas:
                self.current_replica = replica
                replica.fence()
            self.wait(lambda: self.barriers_applied(self.active_replicas),
                      60, "Final replication barrier timed out")
            deferred = [r for r in self.replicas if r not in self.active_replicas]
            for offset in range(0, len(deferred), self.max_active_replicas):
                group = deferred[offset:offset + self.max_active_replicas]
                self.current_replica = group[0]
                group[0].drain_step = "resume_deferred_subscription"
                self.switch_active(group)
                self.wait(lambda: self.barriers_applied(group),
                          60, "Deferred final replication barrier timed out")
            for replica in self.replicas:
                self.current_replica = replica
                replica.finalize()
                replica.drain_step = "verify_target_runtime"
                replica.verify_runtime(replica.runtime_target_url, self.run_id + ":final")
            # Drop replication before target writes; retain table locks until
            # application restart. Failure here still permits source recovery.
            for replica in self.replicas:
                self.current_replica = replica
                replica.drain_step = "cleanup_replication"
                replica.cleanup()
            self.update("cutover")
            self.patch_destination()
            self.update("rolling_out")
            self.target_writers_started = True  # never roll back past this point
            self.scale(self.snapshot["replicas"])
            self.wait(self.ready, 720, "Destination rollout requires operator recovery")
            # The new live database is the next run's source. Failure here
            # keeps the lock and requires operator recovery after target writes.
            self.kube.patch("secrets", "bdc-db-source", {"stringData": {
                "runtime_url": self.target["runtime_url"], "direct_url": self.target["direct_url"]}})
            self.update("succeeded")
            release(self.kube, "migration:" + self.run_id)
            return True
        except Exception as exc:
            # SQL errors can contain connection strings (CREATE SUBSCRIPTION).
            # Do not print exception text/tracebacks, even to Pod logs.
            failed_phase = self.status.get("phase", "unknown")
            recovered = not self.target_writers_started
            if recovered:
                try:
                    for replica in self.replicas:
                        replica.cleanup()
                    if self.quiesced:
                        self.restore_source()
                except Exception:
                    recovered = False
            reason = (str(exc) if isinstance(exc, MigrationError)
                      else "Operation failed; inspect prerequisites and database connectivity")
            if isinstance(exc, APIError):
                reason = f"Kubernetes API request failed (HTTP {exc.status}); check worker RBAC and required resources"
            if isinstance(exc, psycopg2.OperationalError):
                error_kind = "postgres_connection"
            elif isinstance(exc, psycopg2.Error):
                error_kind = "postgres_sql"
            elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                error_kind = "timeout"
            elif isinstance(exc, MigrationError):
                error_kind = "migration_precondition"
            elif isinstance(exc, APIError):
                error_kind = "kubernetes_api"
            else:
                error_kind = "unexpected"
            failed_check = self.preflight_check if failed_phase == "preflight" else None
            if failed_phase == "preparing" and self.current_replica is not None:
                step = self.current_replica.__dict__.get("prepare_step", "unknown")
                failed_check = "prepare:" + self.current_replica.safe_binding + ":" + step
            if failed_phase == "draining" and self.current_replica is not None:
                step = self.current_replica.__dict__.get("drain_step", "unknown")
                failed_check = "drain:" + self.current_replica.safe_binding + ":" + step
            self.update("failed_source_active" if recovered else "recovery_required", failed_phase=failed_phase,
                        failed_check=failed_check,
                        error=reason, error_kind=error_kind, sqlstate=getattr(exc, "pgcode", None))
            if recovered:
                release(self.kube, "migration:" + self.run_id)
            return False
        finally:
            for replica in self.replicas:
                replica.close()


def interrupted(*_args):
    raise MigrationError("Migration interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        ok = Migration(Kube(), json.loads(os.environ["PROFILE"]), os.environ["RUN_ID"]).run()
    except Exception:
        print('{"phase":"recovery_required","reason":"Inspect durable operation state"}', flush=True)
        ok = False
    raise SystemExit(0 if ok else 1)

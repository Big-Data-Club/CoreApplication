"""Dedicated service databases must copy and switch as part of the same cutover."""
import base64
import copy
import io
import os
import unittest
from unittest.mock import patch
from test_migration import FakeKube, FakeReplica, PROFILE, RUN_ID, REQUEST_ID, TARGET_URL
from runner import Migration, URL_BINDINGS, uses_database
from server import start
from kube import MANAGED, state


def encode(value):
    return base64.b64encode(value.encode()).decode()


class DedicatedKube(FakeKube):
    def __init__(self):
        super().__init__()
        self.deps = {"lms-service": self.dep}
        for secret, (key, database, _) in URL_BINDINGS.items():
            name = "farm-service" if database == "gamefarm" else "workspace-service"
            dep = copy.deepcopy(self.dep)
            dep["metadata"]["name"] = name
            dep["spec"]["selector"]["matchLabels"] = {"app": name}
            dep["spec"]["template"] = {"spec": {"containers": [{"env": [
                {"name": key, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}]}]}}
            self.deps[name] = dep
            self.objects[("secrets", secret)] = {"metadata": {"annotations": {"existing": "keep"}}, "data": {
                key: encode("postgresql://tester:test-only@source.invalid/" + database + "?sslmode=require"),
                "UNRELATED_KEY": encode("preserve-signing-key")}}

    def get(self, resource, name=""):
        if resource == "deployments":
            if not name:
                return {"items": copy.deepcopy(list(self.deps.values()))}
            dep = copy.deepcopy(self.deps[name])
            count = dep["spec"]["replicas"]
            dep["status"] = {"observedGeneration": 1, "updatedReplicas": count,
                             "availableReplicas": count, "replicas": count}
            return dep
        return super().get(resource, name)

    def patch(self, resource, name, body):
        if name.endswith("/scale"):
            # Retain the base fixture's failure injection and recorded requests.
            original = self.dep
            self.dep = self.deps[name.removesuffix("/scale")]
            try:
                return super().patch(resource, name, body)
            finally:
                self.dep = original
        return super().patch(resource, name, body)


class BindingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"MIGRATION_IMAGE": "example/migration:fixture-sha"})
        env.start()
        self.addCleanup(env.stop)
        self.kube = DedicatedKube()
        self.profile = dict(PROFILE, writers=list(self.kube.deps))
        FakeReplica.failure = None
        self.addCleanup(setattr, FakeReplica, "failure", None)
        self.mock_query = patch("runner.query", side_effect=lambda conn, sql: [(20,)] if sql.startswith("SHOW ") else [(0,)])
        self.mock_query.start()
        self.addCleanup(self.mock_query.stop)

    def run_migration(self):
        start(self.kube, self.profile, REQUEST_ID, 42, TARGET_URL)
        self.databases = []
        def factory(*args):
            self.databases.append(args[2])
            replica = FakeReplica(*args)
            replica.database = args[2]
            return replica
        migration = Migration(self.kube, self.profile, RUN_ID, factory)
        with patch("sys.stdout", new=io.StringIO()):
            ok = migration.run()
        return ok, migration

    def test_both_databases_copy_switch_and_restart_with_other_secret_fields_preserved(self):
        ok, migration = self.run_migration()
        self.assertTrue(ok)
        self.assertEqual(set(self.databases), {"fixture", "gamefarm", "bdc_workspace"})
        for secret, (key, database, _) in URL_BINDINGS.items():
            obj = self.kube.get("secrets", secret)
            self.assertEqual(base64.b64decode(obj["data"][key]).decode(),
                TARGET_URL.replace("/fixture?", "/" + database + "?"))
            self.assertEqual(obj["data"]["UNRELATED_KEY"], encode("preserve-signing-key"))
            self.assertIn(MANAGED, obj["metadata"]["annotations"])
            self.assertEqual(migration.snapshot["url_secrets"][secret]["data"][key],
                encode("postgresql://tester:test-only@source.invalid/" + database + "?sslmode=require"))
        for dep in self.kube.deps:
            scales = [call[3]["spec"]["replicas"] for call in self.kube.calls if call[2] == dep + "/scale"]
            self.assertEqual(scales, [0, 2])
        for replica in migration.replicas:
            self.assertIn("prepare", replica.calls)
            self.assertIn("finalize", replica.calls)
            if replica.database in ("gamefarm", "bdc_workspace"):
                self.assertIn("/" + replica.database + "?", replica.runtime_source_url)
                self.assertIn("/" + replica.database + "?", replica.runtime_target_url)

    def test_partial_secret_switch_restores_both_source_urls_before_source_restart(self):
        self.kube.fail_patch = ("secrets", "bdc-workspace-secrets")
        before = {name: copy.deepcopy(self.kube.get("secrets", name)["data"]) for name in URL_BINDINGS}
        ok, _ = self.run_migration()
        self.assertFalse(ok)
        self.assertEqual(state(self.kube)["phase"], "failed_source_active")
        for name in URL_BINDINGS:
            self.assertEqual(self.kube.get("secrets", name)["data"], before[name])

    def test_missing_url_other_source_or_wrong_db_stops_before_any_copy(self):
        for name, (key, _, _) in URL_BINDINGS.items():
            for value in ("", "postgresql://tester:test-only@other.invalid/fixture?sslmode=require",
                          "postgresql://tester:test-only@source.invalid/wrong?sslmode=require"):
                with self.subTest(name=name, value=value):
                    self.kube = DedicatedKube()
                    self.kube.objects[("secrets", name)]["data"][key] = encode(value)
                    self.assertFalse(self.run_migration()[0])
                    self.assertEqual(self.databases, [])
                    self.assertFalse(any(call[2].endswith("/scale") for call in self.kube.calls))

    def test_denied_secret_patch_stops_before_copy(self):
        self.kube.can_patch_secret = lambda name: False
        self.assertFalse(self.run_migration()[0])
        self.assertEqual(self.databases, [])

    def test_destination_writers_failure_retains_target_and_lock(self):
        self.kube.fail_target_scale = True
        self.assertFalse(self.run_migration()[0])
        self.assertEqual(state(self.kube)["phase"], "recovery_required")
        for secret, (key, _, _) in URL_BINDINGS.items():
            self.assertIn("ep-target", base64.b64decode(self.kube.get("secrets", secret)["data"][key]).decode())

    def test_consumers_detected_in_envfrom_and_init_containers(self):
        for name, (key, _, _) in URL_BINDINGS.items():
            self.assertTrue(uses_database({"spec": {"initContainers": [{"env": [
                {"valueFrom": {"secretKeyRef": {"name": name, "key": key}}}]}]}}))
            self.assertTrue(uses_database({"spec": {"containers": [{"envFrom": [{"secretRef": {"name": name}}]}]}}))

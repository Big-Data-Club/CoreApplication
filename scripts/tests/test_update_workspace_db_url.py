"""Operator URL replacement preserves other keys and respects the shared DB lock."""
import base64
import copy
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from subprocess import CompletedProcess

spec = importlib.util.spec_from_file_location('workspace_url', Path(__file__).parents[1] / 'update-workspace-db-url.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
URL = 'postgresql://test:local-only@new.invalid/bdc_workspace?sslmode=require'


class WorkspaceURLTests(unittest.TestCase):
    def execute(self, owner='', fail_restart=False):
        self.objects = {
            'configmap': {'metadata': {'resourceVersion': '1'}, 'data': {'owner': owner}},
            'secret': {'metadata': {'resourceVersion': '2'}, 'data': {'DATABASE_URL': 'b2xk', 'OTHER': 'a2VlcA=='}}}
        self.calls = []
        def run(args, **kwargs):
            command = args[3:]
            self.calls.append((command, kwargs.get('input')))
            output = ''
            if command[0] == 'get':
                output = json.dumps(self.objects[command[1]])
            elif command[0] == 'replace':
                obj = json.loads(kwargs['input'])
                kind = 'secret' if 'DATABASE_URL' in obj.get('data', {}) else 'configmap'
                self.objects[kind] = copy.deepcopy(obj)
            elif command[:2] == ['rollout', 'restart'] and fail_restart:
                return CompletedProcess(args, 1, stdout='', stderr='private URL')
            return CompletedProcess(args, 0, stdout=output, stderr='')
        with patch.object(module.getpass, 'getpass', return_value=URL), \
             patch.object(module.subprocess, 'run', side_effect=run), \
             patch('builtins.print'):
            module.main()

    def test_replaces_only_url_and_releases_lock_after_rollout(self):
        self.execute()
        data = self.objects['secret']['data']
        self.assertEqual(base64.b64decode(data['DATABASE_URL']).decode(), URL)
        self.assertEqual(data['OTHER'], 'a2VlcA==')
        self.assertEqual(self.objects['configmap']['data']['owner'], '')
        self.assertIn((['rollout', 'restart', 'deployment/workspace-service'], None), self.calls)

    def test_active_migration_prevents_url_replacement(self):
        with self.assertRaisesRegex(RuntimeError, 'active database operation'):
            self.execute(owner='migration:active')
        self.assertEqual(self.objects['secret']['data']['DATABASE_URL'], 'b2xk')
        self.assertEqual(len(self.calls), 1)

    def test_failed_restart_redacts_errors_and_releases_own_lock(self):
        with self.assertRaisesRegex(RuntimeError, '^Kubernetes request failed;'):
            self.execute(fail_restart=True)
        self.assertEqual(self.objects['configmap']['data']['owner'], '')

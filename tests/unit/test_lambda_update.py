import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import WaiterError
from botocore.session import get_session
from botocore.waiter import Waiter

from syndicate.core.build.meta_processor import S3_PATH_NAME
from syndicate.core.resources.lambda_resource import (
    LambdaResource, _matching_published_version)
from syndicate.connection.lambda_connection import LambdaConnection


class TestLambdaUpdate(unittest.TestCase):
    def _prepare_update(self):
        resource = MagicMock()
        conn = resource.lambda_conn
        conn.get_function.return_value = {'Configuration': {
            'CodeSha256': 'hash', 'FunctionArn': 'arn:probe'}}
        conn.retrieve_vpc_config.return_value = (set(), set(), None)
        conn.get_aliases.return_value = {}
        conn.publish_version.return_value = {'Version': '2'}
        meta = {
            'runtime': 'python3.12', 'memory': 512, 'timeout': 10,
            'func_name': 'handler', 'iam_role_name': 'role',
            S3_PATH_NAME: 'bundle/probe.zip'
        }
        return conn, {'self': resource, 'name': 'probe', 'meta': meta,
                      'context': {}}

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_publish_only_when_changed(self, _config):
        for publish, alias, previous, expected in (
                (False, None, [], '2'),
                (True, None, [], '2'),
                (False, 'test', [], '2'),
                (True, 'test', [], '2'),
                (None, None, [], '2'),
                (None, 'test', [], '2'),
                (True, 'test', [{'Version': '1', 'CodeSha256': 'hash'}], '1'),
                (None, 'test', [{'Version': '1', 'CodeSha256': 'hash'}], '1'),
                (True, None, [{'Version': '1', 'CodeSha256': 'old'}], '2')):
            with self.subTest(publish=publish, alias=alias, previous=previous):
                conn, params = self._prepare_update()
                conn.versions_list.return_value = previous
                meta = params['meta']
                if publish is not None:
                    meta['publish_version'] = publish
                if alias:
                    meta['alias'] = alias

                LambdaResource._update_lambda(params)

                self.assertFalse(conn.update_code_source.call_args.kwargs['publish_version'])
                conn.update_lambda_configuration.assert_called_once()
                if expected == '2':
                    conn.publish_version.assert_called_once_with(
                        function_name='probe', code_sha_256='hash')
                else:
                    conn.publish_version.assert_not_called()
                if alias:
                    conn.get_waiter.assert_called_with(
                        'published_version_active')
                    conn.get_waiter.return_value.wait.assert_called_with(
                        FunctionName='probe', Qualifier=expected)
                    conn.create_alias.assert_called_once_with(
                        function_name='probe', name=alias, version=expected)
                else:
                    conn.get_waiter.assert_called_once_with(
                        'function_updated_v2')
                    conn.create_alias.assert_not_called()

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_alias_waits_for_active_version(self, _config):
        model = get_session().get_waiter_model('lambda')
        config = model.get_waiter('PublishedVersionActive')
        config.delay = 0
        config.max_attempts = 2
        for reuse in (False, True):
            for state in ('Active', 'Failed', 'Pending'):
                with self.subTest(reuse=reuse, final_state=state):
                    conn, params = self._prepare_update()
                    params['meta']['alias'] = 'test'
                    conn.get_aliases.return_value = {'test': '1'}
                    version = {'Version': '2', 'CodeSha256': 'hash',
                               'State': 'Pending'}
                    conn.versions_list.return_value = [version] if reuse else []
                    conn.publish_version.return_value = version
                    poll = conn.client.get_function_configuration
                    poll.side_effect = [{'State': 'Pending'}, {'State': state}]
                    waiters = {
                        'function_updated_v2': MagicMock(),
                        'published_version_active': Waiter(
                            'PublishedVersionActive', config, poll)
                    }
                    conn.get_waiter.side_effect = waiters.__getitem__

                    if state == 'Active':
                        LambdaResource._update_lambda(params)
                        conn.update_alias.assert_called_once_with(
                            function_name='probe', alias_name='test',
                            function_version='2')
                    else:
                        with self.assertRaises(WaiterError):
                            LambdaResource._update_lambda(params)
                        conn.update_alias.assert_not_called()
                        conn.create_alias.assert_not_called()
                        conn.delete_alias.assert_not_called()
                    self.assertEqual(poll.call_args_list, [
                        call(FunctionName='probe', Qualifier='2')] * 2)
                    self.assertEqual(conn.publish_version.called, not reuse)

    def test_compare_only_the_latest_numbered_version(self):
        current = dict(Version='$LATEST', CodeSha256='same', MemorySize=512,
                       Timeout=10, Environment={'Variables': {'STAGE': 'test'}})
        versions = [current, dict(current, Version='10', RevisionId='old'),
                    dict(current, Version='9')]
        self.assertEqual(_matching_published_version(current, versions), '10')
        for change in (dict(MemorySize=128), dict(Timeout=20),
                       dict(Environment={}), dict(CodeSha256='new'),
                       dict(SnapStart={'ApplyOn': 'PublishedVersions'})):
            with self.subTest(change=change):
                self.assertIsNone(_matching_published_version(
                    dict(current, **change), versions))
        versions[1]['MemorySize'] = 128
        self.assertIsNone(_matching_published_version(current, versions))

    def test_ignore_only_volatile_fields_when_comparing_versions(self):
        current = dict(
            Version='$LATEST', CodeSha256='same', RevisionId='a',
            FunctionArn='arn:probe', State='Active', LastModified='later',
            LastUpdateStatus='Successful', RuntimeVersionConfig={'Arn': 'a'},
            SnapStart={'ApplyOn': 'PublishedVersions',
                       'OptimizationStatus': 'Off'})
        last = dict(
            Version='1', CodeSha256='same', RevisionId='b',
            FunctionArn='arn:probe:1', State='Pending', LastModified='earlier',
            SnapStart={'ApplyOn': 'PublishedVersions',
                       'OptimizationStatus': 'On'})
        self.assertEqual(_matching_published_version(current, [last]), '1')
        # A setting unknown to syndicate must not be ignored
        self.assertIsNone(_matching_published_version(
            dict(current, NewAwsSetting='on'), [last]))

    def test_version_pagination_keeps_function_name(self):
        conn = MagicMock()
        request = conn.client.list_versions_by_function
        request.side_effect = [
            {'Versions': [{'Version': '1'}], 'NextMarker': 'next'},
            {'Versions': [{'Version': '2'}]}]
        self.assertEqual(LambdaConnection.versions_list(conn, 'probe'),
                         [{'Version': '1'}, {'Version': '2'}])
        request.assert_called_with(FunctionName='probe', Marker='next')

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_update_configuration_before_publishing(self, _config):
        old_memory, old_timeout = 128, 3
        for memory, timeout in (
                (512, 10), (old_memory, old_timeout), (512, old_timeout)):
            with self.subTest(memory=memory, timeout=timeout):
                resource = MagicMock()
                conn = resource.lambda_conn
                conn.get_function.return_value = {'Configuration': {
                    'Runtime': 'python3.12', 'MemorySize': old_memory,
                    'Timeout': old_timeout,
                    'CodeSha256': 'hash', 'Handler': 'handler', 'Role': 'role'
                }}
                conn.retrieve_vpc_config.return_value = (set(), set(), None)
                conn.retrieve_ephemeral_storage.return_value = 512
                conn.get_aliases.return_value = {'test': '1'}
                conn.versions_list.return_value = [
                    {'Version': '1', 'CodeSha256': 'hash', 'MemorySize': 64}]
                conn.publish_version.return_value = {'Version': '2'}
                resource.iam_conn.check_if_role_exists.return_value = 'role'
                resource._resolve_snap_start.return_value = None
                conn.update_lambda_configuration.side_effect = (
                    lambda **kw: LambdaConnection.update_lambda_configuration(
                        conn, **kw))
                meta = {
                    'runtime': 'python3.12', 'memory': memory, 'timeout': timeout,
                    'func_name': 'handler', 'iam_role_name': 'role',
                    'publish_version': True, 'alias': 'test',
                    'ephemeral_storage': 1024, 'env_variables': {'STAGE': 'new'},
                    S3_PATH_NAME: 'bundle/probe.zip'
                }
                LambdaResource._update_lambda({
                    'self': resource, 'name': 'probe', 'meta': meta,
                    'context': {}})
                params = conn.client.update_function_configuration.call_args.kwargs
                self.assertEqual(params.get('MemorySize'),
                                 memory if memory != old_memory else None)
                self.assertEqual(params.get('Timeout'),
                                 timeout if timeout != old_timeout else None)
                self.assertEqual(params['EphemeralStorage'], {'Size': 1024})
                self.assertEqual(params['Environment']['Variables'], {'STAGE': 'new'})
                self.assertFalse(conn.update_code_source.call_args.kwargs['publish_version'])
                operations = [item[0] for item in conn.mock_calls if item[0] in {
                    'update_code_source', 'get_waiter().wait',
                    'client.update_function_configuration', 'publish_version',
                    'update_alias'}]
                self.assertEqual(operations, [
                    'update_code_source', 'get_waiter().wait',
                    'client.update_function_configuration', 'get_waiter().wait',
                    'publish_version', 'get_waiter().wait', 'update_alias'])
                conn.update_alias.assert_called_once_with(
                    function_name='probe', alias_name='test', function_version='2')

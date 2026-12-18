import unittest
from unittest.mock import MagicMock, call, patch

import boto3
from botocore.exceptions import ClientError, WaiterError

from syndicate.core.build.meta_processor import S3_PATH_NAME
from syndicate.core.resources.lambda_resource import (
    LambdaResource, _matching_published_version)
from syndicate.connection.lambda_connection import LambdaConnection
from syndicate.exceptions import ResourceProcessingError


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
                    conn.wait_for_published_version.assert_called_once_with(
                        name='probe', version=expected
                    )
                    conn.create_alias.assert_called_once_with(
                        function_name='probe', name=alias, version=expected)
                else:
                    conn.wait_for_published_version.assert_not_called()
                    conn.create_alias.assert_not_called()

    def _use_real_version_waiter(self, conn, *states):
        """Runs the real waiter against a stubbed AWS API call"""
        conn.client = boto3.client(
            'lambda',
            region_name='eu-west-1',
            aws_access_key_id='test',
            aws_secret_access_key='test',
        )
        poll = MagicMock(side_effect=[{'State': state} for state in states])
        conn.client.get_function_configuration = poll
        conn.wait_for_published_version.side_effect = (
            lambda **kw: LambdaConnection.wait_for_published_version(conn, **kw)
        )
        sleep = patch('botocore.waiter.time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        return poll

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_alias_waits_for_active_version(self, _config):
        for reuse in (False, True):
            for states in (
                    ('Pending', 'Active'), ('Pending', 'Failed'),
                    ('Pending',) * 312
            ):
                with self.subTest(reuse=reuse, final_state=states[-1]):
                    conn, params = self._prepare_update()
                    params['meta']['alias'] = 'test'
                    conn.get_aliases.return_value = {
                        'test': {'FunctionVersion': '1', 'RevisionId': 'rev-1'}
                    }
                    version = {'Version': '2', 'CodeSha256': 'hash'}
                    conn.versions_list.return_value = [version] if reuse else []
                    conn.publish_version.return_value = version
                    poll = self._use_real_version_waiter(conn, *states)

                    if states[-1] == 'Active':
                        LambdaResource._update_lambda(params)
                        conn.update_alias.assert_called_once_with(
                            function_name='probe', alias_name='test',
                            function_version='2', revision_id='rev-1')
                    else:
                        with self.assertRaises(WaiterError):
                            LambdaResource._update_lambda(params)
                        conn.update_alias.assert_not_called()
                        conn.create_alias.assert_not_called()
                        conn.delete_alias.assert_not_called()
                    self.assertEqual(poll.call_args_list, [
                        call(FunctionName='probe', Qualifier='2')] * len(states))
                    self.assertEqual(conn.publish_version.called, not reuse)

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_inactive_version_is_not_polled(self, _config):
        for aliases, allowed in (
                ({'test': {'FunctionVersion': '2'}}, True),
                ({'test': {'FunctionVersion': '1'}}, False),
                ({}, False)):
            for states in (('Inactive',), ('Pending', 'Inactive')):
                with self.subTest(aliases=aliases, states=states):
                    conn, params = self._prepare_update()
                    params['meta']['alias'] = 'test'
                    conn.get_aliases.return_value = aliases
                    conn.versions_list.return_value = [
                        {'Version': '2', 'CodeSha256': 'hash'}]
                    poll = self._use_real_version_waiter(conn, *states)

                    if allowed:
                        LambdaResource._update_lambda(params)
                    else:
                        with self.assertRaisesRegex(
                                ResourceProcessingError, "Invoke 'probe:2'"):
                            LambdaResource._update_lambda(params)
                    conn.update_alias.assert_not_called()
                    conn.create_alias.assert_not_called()
                    conn.delete_alias.assert_not_called()
                    self.assertEqual(poll.call_count, len(states))

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_aliases_changed_during_waiting(self, _config):
        on_old = {'test': {'FunctionVersion': '1', 'RevisionId': 'rev-1'}}
        on_new = {'test': {'FunctionVersion': '2', 'RevisionId': 'rev-2'}}
        for state, before, after, expected in (
                ('Inactive', on_new, on_old, 'error'),
                ('Active', on_new, on_old, 'update_alias'),
                ('Active', {}, on_old, 'update_alias'),
                ('Active', on_old, {}, 'create_alias'),
                ('Active', on_old, on_new, None)):
            with self.subTest(state=state, before=before, after=after):
                conn, params = self._prepare_update()
                params['meta']['alias'] = 'test'
                conn.versions_list.return_value = [
                    {'Version': '2', 'CodeSha256': 'hash'}]
                conn.get_aliases.return_value = before

                def wait(**_):
                    conn.get_aliases.return_value = after
                    return state

                conn.wait_for_published_version.side_effect = wait

                if expected == 'error':
                    with self.assertRaises(ResourceProcessingError):
                        LambdaResource._update_lambda(params)
                else:
                    LambdaResource._update_lambda(params)
                for method in ('update_alias', 'create_alias'):
                    self.assertEqual(
                        getattr(conn, method).called, method == expected)
                if expected == 'update_alias':
                    conn.update_alias.assert_called_once_with(
                        function_name='probe', alias_name='test',
                        function_version='2',
                        revision_id=after['test']['RevisionId'])

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_failed_alias_update_stops_update(self, _config):
        for code, error, message in (
                ('PreconditionFailedException', ResourceProcessingError,
                 "Alias 'test' of lambda 'probe' was changed"),
                ('AccessDeniedException', ClientError,
                 'AccessDeniedException')):
            with self.subTest(code=code):
                conn, params = self._prepare_update()
                params['meta']['alias'] = 'test'
                conn.wait_for_published_version.return_value = 'Active'
                conn.get_aliases.return_value = {
                    'test': {'FunctionVersion': '1',
                             'RevisionId': 'alias-revision'},
                    'old': {'FunctionVersion': '1',
                            'RevisionId': 'other-revision'},
                }
                conn.update_alias.side_effect = (
                    lambda **kw: LambdaConnection.update_alias(conn, **kw))
                conn.client.update_alias.side_effect = ClientError(
                    {'Error': {'Code': code, 'Message': 'test'}},
                    'UpdateAlias')

                with self.assertRaisesRegex(error, message):
                    LambdaResource._update_lambda(params)

                conn.client.update_alias.assert_called_once_with(
                    FunctionName='probe', Name='test', FunctionVersion='2',
                    RevisionId='alias-revision')
                conn.create_alias.assert_not_called()
                conn.delete_alias.assert_not_called()
                params['self'].update_lambda_triggers.assert_not_called()

    @patch('syndicate.core.CONFIG', deploy_target_bucket_key_compound='test')
    def test_missing_list_versions_permission_prevents_changes(self, _config):
        conn, params = self._prepare_update()
        conn.versions_list.side_effect = ClientError(
            {'Error': {'Code': 'AccessDeniedException', 'Message': 'denied'}},
            'ListVersionsByFunction')
        with self.assertRaises(ClientError):
            LambdaResource._update_lambda(params)
        conn.update_code_source.assert_not_called()
        conn.update_lambda_configuration.assert_not_called()
        conn.publish_version.assert_not_called()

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
                conn.get_aliases.return_value = {
                    'test': {'FunctionVersion': '1', 'RevisionId': 'rev-1'}}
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
                    'wait_for_published_version', 'update_alias'}]
                self.assertEqual(operations, [
                    'update_code_source', 'get_waiter().wait',
                    'client.update_function_configuration', 'get_waiter().wait',
                    'publish_version', 'wait_for_published_version',
                    'update_alias'])
                conn.update_alias.assert_called_once_with(
                    function_name='probe', alias_name='test',
                    function_version='2', revision_id='rev-1')

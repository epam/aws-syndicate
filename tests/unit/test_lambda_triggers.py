import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError

# syndicate.core goes first because of a circular import
from syndicate.core.resources.lambda_resource import LambdaResource
from syndicate.connection.lambda_connection import LambdaConnection

SQS = 'arn:aws:sqs:eu-west-1:123456789012:'
KINESIS = 'arn:aws:kinesis:eu-west-1:123456789012:stream/'
DYNAMODB = 'arn:aws:dynamodb:eu-west-1:123456789012:table/'
LABEL = '/stream/2026-12-22T10:00:00.000'

TRIGGERS = {
    'sqs_trigger': ('target_queue', f'{SQS}orders'),
    'kinesis_trigger': ('target_stream', f'{KINESIS}orders'),
    'dynamodb_trigger': ('target_table', f'{DYNAMODB}orders{LABEL}'),
}
SIMILAR = (
    f'{SQS}orders-dlq', f'{SQS}my-orders',
    f'{KINESIS}orders-dlq', f'{KINESIS}my-orders',
    f'{DYNAMODB}orders-dlq{LABEL}', f'{DYNAMODB}my-orders{LABEL}',
)


class TestRemoveLambdaTriggers(unittest.TestCase):
    def _removed(self, trigger_type, arns):
        """Removes the trigger 'orders', returns UUIDs of removed mappings"""
        resource = LambdaResource.__new__(LambdaResource)
        resource.lambda_conn = MagicMock()
        # A self-managed Kafka mapping has no EventSourceArn
        resource.lambda_conn.triggers_list.return_value = [
            *({'UUID': arn, 'EventSourceArn': arn} for arn in arns),
            {'UUID': 'kafka'}]
        resource.remove_lambda_triggers('probe', 'arn:probe', [{
            'resource_type': trigger_type, 'batch_size': 1,
            'starting_position': 'LATEST',
            TRIGGERS[trigger_type][0]: 'orders',
        }])
        return [c.kwargs['uuid'] for c in
                resource.lambda_conn.remove_event_source.call_args_list]

    def test_removes_only_exact_resource(self):
        # Similar names and same-named resources of other services come first
        for trigger_type, (_, target) in TRIGGERS.items():
            others = [arn for _, arn in TRIGGERS.values() if arn != target]
            with self.subTest(trigger_type=trigger_type):
                self.assertEqual(
                    self._removed(trigger_type, [*SIMILAR, *others, target]),
                    [target])

    def test_removes_nothing_when_only_others_exist(self):
        for trigger_type, (_, target) in TRIGGERS.items():
            others = [arn for _, arn in TRIGGERS.values() if arn != target]
            with self.subTest(trigger_type=trigger_type):
                self.assertEqual(
                    self._removed(trigger_type, [*SIMILAR, *others]), [])


class TestCreateKinesisTrigger(unittest.TestCase):
    def _create(self, existing):
        resource = LambdaResource.__new__(LambdaResource)
        resource.lambda_conn = MagicMock()
        resource.iam_conn = MagicMock()
        resource.kinesis_conn = MagicMock()
        resource.kinesis_conn.get_stream.return_value = {
            'StreamARN': f'{KINESIS}orders', 'StreamStatus': 'ACTIVE'}
        resource.lambda_conn.list_event_sources.return_value = existing
        with patch('syndicate.core.resources.lambda_resource.time.sleep'):
            resource.create_lambda_triggers('probe', 'arn:probe', 'role', [{
                'resource_type': 'kinesis_trigger', 'target_stream': 'orders',
                'batch_size': 5, 'starting_position': 'LATEST'}])
        resource.lambda_conn.list_event_sources.assert_called_once_with(
            event_source_arn=f'{KINESIS}orders', function_name='arn:probe')
        return resource.lambda_conn

    def test_existing_trigger_is_updated(self):
        conn = self._create([{'UUID': 'uuid', 'State': 'Enabled'}])

        conn.update_event_source.assert_called_once_with(
            'uuid', function_name='arn:probe', batch_size=5)
        conn.add_event_source.assert_not_called()

    def test_new_trigger_is_created(self):
        for existing in ([], [{'UUID': 'uuid', 'State': 'Deleting'}]):
            with self.subTest(existing=existing):
                conn = self._create(existing)

                conn.add_event_source.assert_called_once_with(
                    func_name='arn:probe', stream_arn=f'{KINESIS}orders',
                    batch_size=5, start_position='LATEST')
                conn.update_event_source.assert_not_called()


class TestUpdateLambdaTriggers(unittest.TestCase):
    def _update(self, before, after):
        """Returns the triggers that are removed and created or updated"""
        resource = LambdaResource.__new__(LambdaResource)
        resource.remove_lambda_triggers = MagicMock()
        resource.create_lambda_triggers = MagicMock()
        output = {'arn:probe': {'resource_meta': {'event_sources': before}}}
        with patch('syndicate.core.resources.lambda_resource.'
                   'load_latest_deploy_output', return_value=(True, output)):
            resource.update_lambda_triggers('probe', 'arn:probe', 'role',
                                            after)
        return (resource.remove_lambda_triggers.call_args.args[2],
                resource.create_lambda_triggers.call_args.args[3])

    def test_changed_settings_do_not_remove_trigger(self):
        for trigger_type, (target, _) in TRIGGERS.items():
            with self.subTest(trigger_type=trigger_type):
                before = {'resource_type': trigger_type, target: 'orders',
                          'batch_size': 1, 'batch_window': 5}
                after = {'resource_type': trigger_type, target: 'orders',
                         'batch_size': 7}
                self.assertEqual(self._update([before], [after]),
                                 ([], [after]))

    def test_trigger_that_cannot_be_updated_is_removed(self):
        sqs = {'resource_type': 'sqs_trigger', 'target_queue': 'orders'}
        kinesis = {'resource_type': 'kinesis_trigger',
                   'target_stream': 'orders', 'starting_position': 'LATEST'}
        s3 = {'resource_type': 's3_trigger', 'target_bucket': 'orders',
              's3_events': ['s3:ObjectCreated:*']}
        for before, after in (
                (sqs, {**sqs, 'target_queue': 'orders-dlq'}),
                (sqs, {'resource_type': 'dynamodb_trigger',
                       'target_table': 'orders'}),
                (kinesis, {**kinesis, 'starting_position': 'TRIM_HORIZON'}),
                (s3, {**s3, 's3_events': ['s3:ObjectRemoved:*']})):
            with self.subTest(before=before, after=after):
                self.assertEqual(self._update([before], [after]),
                                 ([before], [after]))

    def _prepare(self):
        resource = LambdaResource.__new__(LambdaResource)
        for name in ('lambda_conn', 'sqs_conn', 'dynamodb_conn'):
            setattr(resource, name, MagicMock())
        resource.region, resource.account_id = 'eu-west-1', '123456789012'
        resource.lambda_conn.list_event_sources.return_value = [
            {'UUID': 'uuid'}]
        return resource

    def test_settings_absent_in_meta_are_reset(self):
        for trigger_type, reset in (
                ('sqs_trigger',
                 {'batch_window': 0, 'function_response_types': []}),
                ('dynamodb_trigger', {'batch_window': 0, 'filters': []})):
            with self.subTest(trigger_type=trigger_type):
                resource = self._prepare()
                resource.create_lambda_triggers('probe', 'arn:probe', 'role', [{
                    'resource_type': trigger_type, 'batch_size': 7,
                    TRIGGERS[trigger_type][0]: 'orders'}])
                resource.lambda_conn.update_event_source \
                    .assert_called_once_with(
                        'uuid', function_name='arn:probe', batch_size=7,
                        **reset)

    def test_update_is_retried_while_mapping_is_in_use(self):
        resource = self._prepare()
        resource.lambda_conn.update_event_source.side_effect = [
            ClientError({'Error': {'Code': 'ResourceInUseException',
                                   'Message': 'in use'}},
                        'UpdateEventSourceMapping'), None]
        with patch('syndicate.connection.helper.sleep'):
            resource.create_lambda_triggers('probe', 'arn:probe', 'role', [{
                'resource_type': 'sqs_trigger', 'batch_size': 7,
                'target_queue': 'orders'}])
        self.assertEqual(
            resource.lambda_conn.update_event_source.call_count, 2)


class TestTriggersList(unittest.TestCase):
    def test_every_page_is_requested_for_the_same_function(self):
        connection = LambdaConnection.__new__(LambdaConnection)
        connection.client = MagicMock()
        request = connection.client.list_event_source_mappings
        request.side_effect = [
            {'EventSourceMappings': [{'UUID': '1'}], 'NextMarker': 'a'},
            {'EventSourceMappings': [{'UUID': '2'}], 'NextMarker': 'b'},
            {'EventSourceMappings': [{'UUID': '3'}]},
        ]

        result = connection.triggers_list('probe')

        self.assertEqual([m['UUID'] for m in result], ['1', '2', '3'])
        self.assertEqual(request.call_args_list, [
            call(FunctionName='probe'),
            call(FunctionName='probe', Marker='a'),
            call(FunctionName='probe', Marker='b'),
        ])


if __name__ == '__main__':
    unittest.main()

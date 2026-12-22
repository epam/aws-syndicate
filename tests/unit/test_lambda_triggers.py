import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError

# syndicate.core goes first because of a circular import
from syndicate.core.resources.lambda_resource import LambdaResource
from syndicate.connection.lambda_connection import LambdaConnection
from syndicate.exceptions import ResourceProcessingError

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
    # The same names in another account and region, and a stream consumer
    *(arn.replace(old, new) for _, arn in TRIGGERS.values()
      for old, new in (('123456789012', '210987654321'),
                       ('eu-west-1', 'eu-central-1'))),
    f'{KINESIS}orders/consumer/app:1',
)


def error(code, operation='UpdateEventSourceMapping'):
    return ClientError({'Error': {'Code': code, 'Message': 'message'}},
                       operation)


def lambda_resource(mappings=()):
    """A resource with a real Lambda connection and a fake AWS client"""
    connection = LambdaConnection.__new__(LambdaConnection)
    connection.client = MagicMock()
    connection.client.list_event_source_mappings.side_effect = \
        lambda **_: {'EventSourceMappings': list(mappings)}
    resource = LambdaResource.__new__(LambdaResource)
    resource.lambda_conn = connection
    resource.region, resource.account_id = 'eu-west-1', '123456789012'
    for name in ('iam_conn', 'sqs_conn', 'dynamodb_conn', 'kinesis_conn'):
        setattr(resource, name, MagicMock())
    resource.kinesis_conn.get_stream.return_value = {
        'StreamARN': TRIGGERS['kinesis_trigger'][1], 'StreamStatus': 'ACTIVE'}
    resource.dynamodb_conn.get_table_stream_arn.return_value = \
        TRIGGERS['dynamodb_trigger'][1]
    return resource, connection.client


def trigger(trigger_type, **settings):
    meta = {'resource_type': trigger_type, 'batch_size': 7,
            TRIGGERS[trigger_type][0]: 'orders', **settings}
    if trigger_type == 'kinesis_trigger':
        meta.setdefault('starting_position', 'LATEST')
    return meta


class TestRemoveLambdaTriggers(unittest.TestCase):
    def _removed(self, trigger_type, arns):
        """Removes the trigger 'orders', returns UUIDs of removed mappings"""
        resource = LambdaResource.__new__(LambdaResource)
        resource.lambda_conn = MagicMock()
        resource.region, resource.account_id = 'eu-west-1', '123456789012'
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


class NoSleepTestCase(unittest.TestCase):
    def setUp(self):
        for target in ('syndicate.connection.helper.sleep',
                       'syndicate.core.resources.lambda_resource.time.sleep'):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)


class TestCreateEventSourceTriggers(NoSleepTestCase):
    def _create(self, resource, *triggers):
        resource.create_lambda_triggers('probe', 'arn:probe', 'role',
                                        list(triggers))

    def test_only_given_settings_are_sent_for_existing_trigger(self):
        for trigger_type in TRIGGERS:
            with self.subTest(trigger_type=trigger_type):
                resource, client = lambda_resource(
                    [{'UUID': 'uuid', 'State': 'Enabled'}])
                self._create(resource, trigger(trigger_type))
                client.update_event_source_mapping.assert_called_once_with(
                    UUID='uuid', FunctionName='arn:probe', BatchSize=7)
                client.create_event_source_mapping.assert_not_called()

    def test_new_trigger_is_created_when_there_is_no_live_one(self):
        for trigger_type, (_, arn) in TRIGGERS.items():
            for mappings in ([], [{'UUID': 'old', 'State': 'Deleting'}]):
                with self.subTest(trigger_type=trigger_type,
                                  mappings=mappings):
                    resource, client = lambda_resource(mappings)
                    # AWS refuses the creation until the old one is deleted
                    client.create_event_source_mapping.side_effect = [
                        error('ResourceConflictException',
                              'CreateEventSourceMapping'), {}]
                    self._create(resource, trigger(trigger_type))
                    self.assertEqual(
                        client.create_event_source_mapping.call_count, 2)
                    request = client.create_event_source_mapping \
                        .call_args.kwargs
                    self.assertEqual(request['EventSourceArn'], arn)
                    self.assertEqual(
                        request.get('StartingPosition'),
                        None if trigger_type == 'sqs_trigger' else 'LATEST')
                    client.update_event_source_mapping.assert_not_called()

    def test_trigger_deleted_during_update_is_created(self):
        for trigger_type in TRIGGERS:
            with self.subTest(trigger_type=trigger_type):
                resource, client = lambda_resource(
                    [{'UUID': 'old', 'State': 'Enabled'}])
                client.update_event_source_mapping.side_effect = [
                    error('ResourceInUseException'),
                    error('ResourceNotFoundException')]
                self._create(resource, trigger(trigger_type))
                client.create_event_source_mapping.assert_called_once()

    def test_update_is_retried_while_mapping_is_in_use(self):
        resource, client = lambda_resource(
            [{'UUID': 'uuid', 'State': 'Updating'}])
        client.update_event_source_mapping.side_effect = [
            error('ResourceInUseException'), {}]
        self._create(resource, trigger('sqs_trigger'))
        self.assertEqual(client.update_event_source_mapping.call_count, 2)
        client.create_event_source_mapping.assert_not_called()

    def test_other_errors_are_not_hidden(self):
        resource, client = lambda_resource([{'UUID': 'uuid'}])
        client.update_event_source_mapping.side_effect = \
            error('AccessDeniedException')
        with self.assertRaises(ClientError):
            self._create(resource, trigger('sqs_trigger'))
        client.create_event_source_mapping.assert_not_called()

    def test_kinesis_starting_position_mismatch_is_reported(self):
        resource, client = lambda_resource(
            [{'UUID': 'uuid', 'StartingPosition': 'LATEST'}])
        with self.assertRaisesRegex(ResourceProcessingError, "'uuid'"):
            self._create(resource, trigger('kinesis_trigger',
                                           starting_position='TRIM_HORIZON'))
        client.update_event_source_mapping.assert_not_called()
        client.create_event_source_mapping.assert_not_called()

        self._create(resource, trigger('kinesis_trigger'))
        client.update_event_source_mapping.assert_called_once()

    def test_waits_for_table_stream(self):
        resource, client = lambda_resource([{'UUID': 'uuid'}])
        arn = TRIGGERS['dynamodb_trigger'][1]
        resource.dynamodb_conn.get_table_stream_arn.side_effect = [None, arn]
        self._create(resource, trigger('dynamodb_trigger'))
        client.list_event_source_mappings.assert_called_once_with(
            EventSourceArn=arn, FunctionName='arn:probe')

    def test_nothing_is_changed_without_table_stream(self):
        resource, client = lambda_resource([{'UUID': 'unrelated'}])
        resource.dynamodb_conn.get_table_stream_arn.return_value = None
        with self.assertRaises(ResourceProcessingError):
            self._create(resource, trigger('dynamodb_trigger'))
        client.update_event_source_mapping.assert_not_called()
        client.create_event_source_mapping.assert_not_called()


class TestRemoveEventSource(NoSleepTestCase):
    def _remove(self, resource, trigger_type):
        resource.remove_lambda_triggers('probe', 'arn:probe',
                                        [trigger(trigger_type)])

    def test_busy_mapping_is_removed(self):
        for trigger_type, (_, arn) in TRIGGERS.items():
            for result in ({}, error('ResourceNotFoundException',
                                     'DeleteEventSourceMapping')):
                with self.subTest(trigger_type=trigger_type, result=result):
                    resource, client = lambda_resource(
                        [{'UUID': 'uuid', 'EventSourceArn': arn}])
                    client.delete_event_source_mapping.side_effect = [
                        error('ResourceInUseException',
                              'DeleteEventSourceMapping'), result]
                    self._remove(resource, trigger_type)
                    self.assertEqual(
                        client.delete_event_source_mapping.call_count, 2)

    def test_mapping_that_is_being_deleted_is_skipped(self):
        resource, client = lambda_resource([{
            'UUID': 'uuid', 'State': 'Deleting',
            'EventSourceArn': TRIGGERS['sqs_trigger'][1]}])
        self._remove(resource, 'sqs_trigger')
        client.delete_event_source_mapping.assert_not_called()

    def test_mapping_of_current_table_stream_is_removed(self):
        current = TRIGGERS['dynamodb_trigger'][1]
        mappings = [
            {'UUID': 'old', 'EventSourceArn':
                f'{DYNAMODB}orders/stream/2025-01-01T10:00:00.000'},
            {'UUID': 'current', 'EventSourceArn': current}]
        for order in (mappings, mappings[::-1]):
            with self.subTest(order=order):
                resource, client = lambda_resource(order)
                self._remove(resource, 'dynamodb_trigger')
                client.delete_event_source_mapping.assert_called_once_with(
                    UUID='current')

    def test_trigger_of_deleted_table_is_removed(self):
        resource, client = lambda_resource([
            {'UUID': label, 'EventSourceArn':
                f'{DYNAMODB}orders/stream/{label}'} for label in 'ab'])
        resource.dynamodb_conn.get_table_stream_arn.side_effect = \
            error('ResourceNotFoundException', 'DescribeTable')
        self._remove(resource, 'dynamodb_trigger')
        client.delete_event_source_mapping.assert_called_once()


class TestUpdateLambdaTriggers(NoSleepTestCase):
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
                          'batch_size': 1}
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

    def _sent(self, before, after, is_succeeded=True):
        """Returns the update request after a change of the configuration"""
        resource, client = lambda_resource([{'UUID': 'uuid'}])
        output = {'arn:probe': {'resource_meta': {'event_sources': [before]}}}
        with patch('syndicate.core.resources.lambda_resource.'
                   'load_latest_deploy_output',
                   return_value=(is_succeeded, output)):
            resource.update_lambda_triggers('probe', 'arn:probe', 'role',
                                            [after])
        client.delete_event_source_mapping.assert_not_called()
        request = client.update_event_source_mapping.call_args.kwargs
        return {key: value for key, value in request.items()
                if key not in ('UUID', 'FunctionName', 'BatchSize')}

    def test_only_settings_removed_from_configuration_are_reset(self):
        filters = [{'Pattern': '{}'}]
        reports = ['ReportBatchItemFailures']
        for trigger_type, before, after, sent in (
                ('sqs_trigger', {}, {}, {}),
                ('dynamodb_trigger', {}, {}, {}),
                ('kinesis_trigger', {}, {}, {}),
                ('sqs_trigger',
                 {'batch_window': 5, 'function_response_types': reports}, {},
                 {'MaximumBatchingWindowInSeconds': 0,
                  'FunctionResponseTypes': []}),
                ('dynamodb_trigger', {'batch_window': 5, 'filters': filters},
                 {}, {'MaximumBatchingWindowInSeconds': 0,
                      'FilterCriteria': {'Filters': []}}),
                ('dynamodb_trigger', {'filters': filters},
                 {'filters': filters},
                 {'FilterCriteria': {'Filters': filters}}),
                # The window of a large batch is set implicitly
                ('sqs_trigger', {'batch_size': 100}, {},
                 {'MaximumBatchingWindowInSeconds': 0}),
                ('sqs_trigger', {'batch_size': 100}, {'batch_size': 100},
                 {'MaximumBatchingWindowInSeconds': 1})):
            with self.subTest(trigger_type=trigger_type, before=before,
                              after=after):
                self.assertEqual(
                    self._sent(trigger(trigger_type, **before),
                               trigger(trigger_type, **after)), sent)

    def test_absent_settings_are_reset_after_failed_deployment(self):
        # The failed output already contains the new configuration
        window = {'MaximumBatchingWindowInSeconds': 0}
        for trigger_type, sent in (
                ('sqs_trigger', {**window, 'FunctionResponseTypes': []}),
                ('dynamodb_trigger',
                 {**window, 'FilterCriteria': {'Filters': []}}),
                ('kinesis_trigger', {})):
            with self.subTest(trigger_type=trigger_type):
                meta = trigger(trigger_type)
                self.assertEqual(self._sent(meta, meta, is_succeeded=False),
                                 sent)

    def test_history_of_another_lambda_is_not_used(self):
        def meta(queue):
            return {'resource_meta': {'event_sources': [
                {'resource_type': 'sqs_trigger', 'target_queue': queue}]}}

        for version in ('', ':$LATEST'):
            items = [(f'arn:app-worker{version}', meta('worker')),
                     (f'arn:app{version}', meta('app'))]
            for output in (dict(items), dict(reversed(items))):
                with self.subTest(output=list(output)):
                    resource = LambdaResource.__new__(LambdaResource)
                    resource.remove_lambda_triggers = MagicMock()
                    resource.create_lambda_triggers = MagicMock()
                    with patch('syndicate.core.resources.lambda_resource.'
                               'load_latest_deploy_output',
                               return_value=(True, output)):
                        resource.update_lambda_triggers('app', 'arn:app',
                                                        'role', [])
                    removed = resource.remove_lambda_triggers.call_args.args[2]
                    self.assertEqual(
                        [each['target_queue'] for each in removed], ['app'])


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

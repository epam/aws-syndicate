import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

# syndicate.core goes first because of a circular import
from syndicate.core.resources.lambda_resource import LambdaResource
from syndicate.connection.lambda_connection import LambdaConnection
from syndicate.exceptions import ResourceProcessingError

APP = 'arn:aws:lambda:eu-west-1:123456789012:function:app'
SQS = 'arn:aws:sqs:eu-west-1:123456789012:'
KINESIS = 'arn:aws:kinesis:eu-west-1:123456789012:stream/'
DYNAMODB = 'arn:aws:dynamodb:eu-west-1:123456789012:table/'
LABEL = '/stream/2026-12-22T10:00:00.000'

TARGETS = {'sqs_trigger': 'target_queue', 'kinesis_trigger': 'target_stream',
           'dynamodb_trigger': 'target_table'}
REPORTS = ['ReportBatchItemFailures']
FILTERS = [{'Pattern': '{"eventName": ["INSERT"]}'}]


def source_arn(trigger_type, name='orders'):
    return {'sqs_trigger': f'{SQS}{name}',
            'kinesis_trigger': f'{KINESIS}{name}',
            'dynamodb_trigger': f'{DYNAMODB}{name}{LABEL}'}[trigger_type]


def trigger(trigger_type, name='orders', **settings):
    """A trigger in the configuration"""
    meta = {'resource_type': trigger_type, 'batch_size': 1,
            TARGETS[trigger_type]: name}
    if trigger_type == 'kinesis_trigger':
        meta['starting_position'] = 'LATEST'
    return {**meta, **settings}


def mapping(arn, uuid=None, function=APP, **settings):
    """An event source mapping in AWS"""
    result = {'UUID': uuid or f'{function} {arn}', 'FunctionName': function, 'State': 'Enabled',
              'BatchSize': 1, 'EventSourceArn': arn}
    if ':sqs:' not in arn:
        result['StartingPosition'] = 'LATEST'
    return {**result, **settings}


class FakeLambdaClient:
    """Keeps event source mappings like AWS does, one mapping on a page"""

    def __init__(self, *mappings):
        self.mappings = [dict(each) for each in mappings]
        self.errors = {}  # operation: codes of the errors for the next calls

    def _raise(self, code, operation):
        raise ClientError({'Error': {'Code': code, 'Message': ''}}, operation)

    def _find(self, uuid, operation):
        if self.errors.get(operation):
            self._raise(self.errors[operation].pop(0), operation)
        found = next((m for m in self.mappings if m['UUID'] == uuid), None)
        if not found:
            self._raise('ResourceNotFoundException', operation)
        if found['State'] == 'Deleting' or found.get('disappears'):
            self.mappings.remove(found)  # the deletion ends before a retry
            self._raise('ResourceInUseException', operation)
        return found

    def list_event_source_mappings(self, FunctionName=None,
                                   EventSourceArn=None, Marker='0'):
        found = [dict(m) for m in self.mappings
                 if FunctionName in (None, m['FunctionName'])
                 and EventSourceArn in (None, m.get('EventSourceArn'))]
        page = int(Marker)
        response = {'EventSourceMappings': found[page:page + 1]}
        if page + 1 < len(found):
            response['NextMarker'] = str(page + 1)
        return response

    def create_event_source_mapping(self, Enabled, **settings):
        operation = 'CreateEventSourceMapping'
        for each in self.mappings:
            if all(each.get(key) == settings[key]
                   for key in ('FunctionName', 'EventSourceArn')):
                if each['State'] == 'Deleting':
                    self.mappings.remove(each)
                self._raise('ResourceConflictException', operation)
        self.mappings.append({'UUID': 'new', 'State': 'Enabled', **settings})

    def update_event_source_mapping(self, UUID, Enabled=None, **settings):
        found = self._find(UUID, 'UpdateEventSourceMapping')
        if Enabled is not None:
            settings['State'] = 'Enabled' if Enabled else 'Disabled'
        found.update(settings)

    def delete_event_source_mapping(self, UUID):
        # The deletion is asynchronous
        self._find(UUID, 'DeleteEventSourceMapping')['State'] = 'Deleting'


class TriggersTestCase(unittest.TestCase):
    def setUp(self):
        for target in ('syndicate.connection.helper.sleep',
                       'syndicate.core.resources.lambda_resource.time.sleep'):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def prepare(self, *live):
        self.client = FakeLambdaClient(*live)
        self.resource = LambdaResource.__new__(LambdaResource)
        self.resource.lambda_conn = LambdaConnection.__new__(LambdaConnection)
        self.resource.lambda_conn.client = self.client
        self.resource.region = 'eu-west-1'
        self.resource.account_id = '123456789012'
        for name in ('iam_conn', 'sqs_conn', 's3_conn'):
            setattr(self.resource, name, MagicMock())
        self.resource.kinesis_conn = MagicMock()
        self.resource.kinesis_conn.get_stream.side_effect = lambda name: {
            'StreamARN': f'{KINESIS}{name}', 'StreamStatus': 'ACTIVE'}
        self.resource.dynamodb_conn = MagicMock()
        self.resource.dynamodb_conn.get_table_stream_arn.side_effect = \
            lambda name: f'{DYNAMODB}{name}{LABEL}'

    def update(self, before, after, is_succeeded=True, output=None):
        """Updates the configuration, returns the mappings that remain in AWS"""
        output = output or {
            APP: {'resource_meta': {'event_sources': before}}}
        with patch('syndicate.core.resources.lambda_resource.'
                   'load_latest_deploy_output',
                   return_value=(is_succeeded, output)):
            self.resource.update_lambda_triggers('app', APP, 'role', after)
        return [each for each in self.client.mappings
                if each['State'] != 'Deleting']


class TestRemovedTriggers(TriggersTestCase):
    def test_only_mapping_of_removed_trigger_is_deleted(self):
        for removed in TARGETS:
            arn = source_arn(removed)
            others = [
                *(mapping(source_arn(kind, name))
                  for kind in TARGETS for name in ('orders-dlq', 'my-orders')),
                *(mapping(source_arn(kind)) for kind in TARGETS
                  if kind != removed),
                mapping(arn.replace('123456789012', '210987654321')),
                mapping(arn.replace('eu-west-1', 'eu-central-1')),
                mapping(f'{KINESIS}orders/consumer/app:1'),
                mapping(arn, function=f'{APP}-worker'),
                # A self-managed Kafka mapping has no EventSourceArn
                {'UUID': 'kafka', 'FunctionName': APP, 'State': 'Enabled'}]
            for target in ([], [mapping(arn)]):
                with self.subTest(removed=removed, exists=bool(target)):
                    self.prepare(*others, *target)
                    self.assertEqual(self.update([trigger(removed)], []),
                                     others)

    def test_mapping_is_deleted_after_it_becomes_free(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.client.errors['DeleteEventSourceMapping'] = [
            'ResourceInUseException'] * 2
        self.assertEqual(self.update([trigger('sqs_trigger')], []), [])

    def test_already_deleted_mapping_is_not_an_error(self):
        arn = source_arn('sqs_trigger')
        self.prepare(mapping(arn, disappears=True))
        self.assertEqual(self.update([trigger('sqs_trigger')], []), [])

    def test_mapping_that_is_being_deleted_is_not_touched(self):
        deleting = mapping(source_arn('sqs_trigger'), State='Deleting')
        self.prepare(deleting)
        self.update([trigger('sqs_trigger')], [])
        self.assertEqual(self.client.mappings, [deleting])

    def test_other_errors_are_reported(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.client.errors['DeleteEventSourceMapping'] = [
            'AccessDeniedException']
        with self.assertRaisesRegex(ClientError, 'AccessDenied'):
            self.update([trigger('sqs_trigger')], [])

    def test_mapping_of_current_table_stream_is_deleted(self):
        current = mapping(source_arn('dynamodb_trigger'), 'current')
        old = mapping(f'{DYNAMODB}orders/stream/2025', 'old')
        for live in ((old, current), (current, old)):
            with self.subTest(first=live[0]['UUID']):
                self.prepare(*live)
                self.assertEqual(
                    self.update([trigger('dynamodb_trigger')], []), [old])

    def test_mapping_of_deleted_table_is_deleted(self):
        self.prepare(*(mapping(f'{DYNAMODB}orders/stream/{label}', label)
                       for label in ('2025', '2026')))
        self.resource.dynamodb_conn.get_table_stream_arn.side_effect = \
            ClientError({'Error': {'Code': 'ResourceNotFoundException'}}, '')
        self.assertEqual(
            len(self.update([trigger('dynamodb_trigger')], [])), 1)

    def test_triggers_of_another_lambda_are_not_used(self):
        # Without an alias, the output contains a version and the ARN does not
        def meta(queue):
            return {'resource_meta': {
                'event_sources': [trigger('sqs_trigger', queue)]}}

        manual = mapping(source_arn('sqs_trigger', 'worker'), 'manual')
        for version in ('', ':$LATEST'):
            items = [(f'{APP}-worker{version}', meta('worker')),
                     (f'{APP}{version}', meta('orders'))]
            for output in (items, items[::-1]):
                with self.subTest(first=output[0][0]):
                    self.prepare(manual, mapping(source_arn('sqs_trigger')))
                    self.assertEqual(
                        self.update(None, [], output=dict(output)), [manual])


class TestChangedTriggers(TriggersTestCase):
    def test_mapping_is_updated_in_place(self):
        for kind in TARGETS:
            # These settings were changed only in AWS
            live = mapping(source_arn(kind), State='Disabled',
                           MaximumBatchingWindowInSeconds=5,
                           FilterCriteria={'Filters': FILTERS},
                           FunctionResponseTypes=REPORTS)
            for batch_size in (1, 7):
                with self.subTest(kind=kind, batch_size=batch_size):
                    self.prepare(live)
                    self.assertEqual(
                        self.update([trigger(kind)],
                                    [trigger(kind, batch_size=batch_size)]),
                        [{**live, 'BatchSize': batch_size}])

    def test_settings_from_configuration_are_applied(self):
        window = 'MaximumBatchingWindowInSeconds'
        for kind, before, after, expected in (
                ('sqs_trigger', {},
                 {'batch_window': 5, 'function_response_types': REPORTS},
                 {window: 5, 'FunctionResponseTypes': REPORTS}),
                ('sqs_trigger',
                 {'batch_window': 5, 'function_response_types': REPORTS}, {},
                 {window: 0, 'FunctionResponseTypes': []}),
                ('dynamodb_trigger', {},
                 {'batch_window': 5, 'filters': FILTERS},
                 {window: 5, 'FilterCriteria': {'Filters': FILTERS}}),
                ('dynamodb_trigger',
                 {'batch_window': 5, 'filters': FILTERS}, {},
                 {window: 0, 'FilterCriteria': {'Filters': []}}),
                # SQS needs a window for a large batch, it is set implicitly
                ('sqs_trigger', {}, {'batch_size': 100},
                 {window: 1, 'BatchSize': 100}),
                ('sqs_trigger', {'batch_size': 100}, {}, {window: 0})):
            with self.subTest(kind=kind, before=before, after=after):
                live = mapping(source_arn(kind))
                self.prepare(live)
                self.assertEqual(self.update([trigger(kind, **before)],
                                             [trigger(kind, **after)]),
                                 [{**live, **expected}])

    def test_absent_settings_are_reset_after_failed_deployment(self):
        # The failed output already contains the new configuration
        for kind, setting, value, reset in (
                ('sqs_trigger', 'FunctionResponseTypes', REPORTS, []),
                ('dynamodb_trigger', 'FilterCriteria', {'Filters': FILTERS},
                 {'Filters': []})):
            with self.subTest(kind=kind):
                live = mapping(source_arn(kind), **{
                    setting: value, 'MaximumBatchingWindowInSeconds': 5})
                self.prepare(live)
                self.assertEqual(
                    self.update([trigger(kind)], [trigger(kind)],
                                is_succeeded=False),
                    [{**live, setting: reset,
                      'MaximumBatchingWindowInSeconds': 0}])

    def test_mapping_is_replaced_if_aws_cannot_change_it(self):
        horizon = {'starting_position': 'TRIM_HORIZON'}
        for before, after, arn, position in (
                (trigger('sqs_trigger'), trigger('sqs_trigger', 'new'),
                 source_arn('sqs_trigger', 'new'), None),
                (trigger('dynamodb_trigger'),
                 trigger('dynamodb_trigger', 'new'),
                 source_arn('dynamodb_trigger', 'new'), 'LATEST'),
                (trigger('kinesis_trigger'), trigger('kinesis_trigger', 'new'),
                 source_arn('kinesis_trigger', 'new'), 'LATEST'),
                (trigger('kinesis_trigger'),
                 trigger('kinesis_trigger', **horizon),
                 source_arn('kinesis_trigger'), 'TRIM_HORIZON'),
                (trigger('sqs_trigger'), trigger('dynamodb_trigger'),
                 source_arn('dynamodb_trigger'), 'LATEST')):
            with self.subTest(before=before, after=after):
                self.prepare(mapping(source_arn(before['resource_type'])))
                result = self.update([before], [after])
                self.assertEqual(
                    [(each['UUID'], each['EventSourceArn'],
                      each.get('StartingPosition')) for each in result],
                    [('new', arn, position)])

    def test_changed_s3_trigger_is_replaced(self):
        self.prepare()
        self.resource.lambda_conn = MagicMock()
        self.resource.remove_permissions_by_resource_name = MagicMock()
        before, after = (
            {'resource_type': 's3_trigger', 'target_bucket': 'orders',
             's3_events': [event]}
            for event in ('s3:ObjectCreated:*', 's3:ObjectRemoved:*'))
        with patch('syndicate.core.resources.lambda_resource.'
                   'load_latest_deploy_output', return_value=(True, {
                       APP: {'resource_meta': {'event_sources': [before]}}})):
            self.resource.update_lambda_triggers('app', APP, 'role', [after])
        s3 = self.resource.s3_conn
        s3.remove_lambda_event_source.assert_called_once_with(
            'orders', APP, before)
        s3.add_lambda_event_source.assert_called_once_with(
            'orders', APP, after)

    def test_update_is_retried_while_mapping_is_in_use(self):
        live = mapping(source_arn('sqs_trigger'))
        self.prepare(live)
        self.client.errors['UpdateEventSourceMapping'] = [
            'ResourceInUseException'] * 2
        self.assertEqual(
            self.update([trigger('sqs_trigger')],
                        [trigger('sqs_trigger', batch_size=7)]),
            [{**live, 'BatchSize': 7}])

    def test_other_errors_are_reported(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.client.errors['UpdateEventSourceMapping'] = [
            'AccessDeniedException']
        with self.assertRaisesRegex(ClientError, 'AccessDenied'):
            self.update([], [trigger('sqs_trigger')])

    def test_other_starting_position_in_aws_is_reported(self):
        live = mapping(source_arn('kinesis_trigger'), 'live')
        self.prepare(live)
        with self.assertRaisesRegex(ResourceProcessingError, "'live'"):
            self.update([], [trigger('kinesis_trigger',
                                     starting_position='TRIM_HORIZON')])
        self.assertEqual(self.client.mappings, [live])


class TestNewTriggers(TriggersTestCase):
    def test_mapping_is_created_with_all_settings(self):
        window = {'batch_size': 7, 'batch_window': 5}
        created = {'BatchSize': 7, 'MaximumBatchingWindowInSeconds': 5}
        for kind, settings, expected in (
                ('sqs_trigger',
                 {**window, 'function_response_types': REPORTS},
                 {**created, 'FunctionResponseTypes': REPORTS}),
                ('dynamodb_trigger', {**window, 'filters': FILTERS},
                 {**created, 'FilterCriteria': {'Filters': FILTERS}}),
                ('kinesis_trigger', {'batch_size': 7}, {'BatchSize': 7})):
            arn = source_arn(kind)
            # The same source of another Lambda, another source of this one
            others = [mapping(arn, function=f'{APP}-worker'),
                      mapping(source_arn(kind, 'my-orders'))]
            for old in ([], [mapping(arn, State='Deleting')],
                        [mapping(arn, disappears=True)]):
                with self.subTest(kind=kind, old=old):
                    self.prepare(*others, *old)
                    self.assertEqual(
                        self.update([], [trigger(kind, **settings)]),
                        [*others, mapping(arn, 'new', **expected)])

    def test_table_stream_is_enabled_and_awaited(self):
        self.prepare()
        table = self.resource.dynamodb_conn
        table.is_stream_enabled.return_value = False
        arns = [source_arn('dynamodb_trigger'), None]
        table.get_table_stream_arn.side_effect = \
            lambda _: arns.pop() if table.enable_table_stream.called else None

        result = self.update([], [trigger('dynamodb_trigger')])

        self.assertEqual([each['EventSourceArn'] for each in result],
                         [source_arn('dynamodb_trigger')])

    def test_nothing_is_changed_without_table_stream(self):
        live = mapping(source_arn('sqs_trigger'))
        self.prepare(live)
        self.resource.dynamodb_conn.get_table_stream_arn.side_effect = \
            lambda _: None
        with self.assertRaises(ResourceProcessingError):
            self.update([], [trigger('dynamodb_trigger', batch_size=7)])
        self.assertEqual(self.client.mappings, [live])


if __name__ == '__main__':
    unittest.main()

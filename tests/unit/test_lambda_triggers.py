import copy
import json
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

# syndicate.core goes first because of a circular import
from syndicate.core.resources import lambda_resource
from syndicate.core.resources.lambda_resource import LambdaResource
from syndicate.core.build import deployment_processor
from syndicate.connection.lambda_connection import LambdaConnection
from syndicate.exceptions import ResourceProcessingError

APP = 'arn:aws:lambda:eu-west-1:123456789012:function:app'
SQS = 'arn:aws:sqs:eu-west-1:123456789012:'
KINESIS = 'arn:aws:kinesis:eu-west-1:123456789012:stream/'
DYNAMODB = 'arn:aws:dynamodb:eu-west-1:123456789012:table/'
LABEL = '/stream/2026-12-22T10:00:00.000'

TARGETS = {
    'sqs_trigger': 'target_queue',
    'kinesis_trigger': 'target_stream',
    'dynamodb_trigger': 'target_table',
}
REPORTS = ['ReportBatchItemFailures']
FILTERS = [{'Pattern': '{"eventName": ["INSERT"]}'}]


def source_arn(trigger_type, name='orders'):
    return {
        'sqs_trigger': f'{SQS}{name}',
        'kinesis_trigger': f'{KINESIS}{name}',
        'dynamodb_trigger': f'{DYNAMODB}{name}{LABEL}',
    }[trigger_type]


def trigger(trigger_type, name='orders', **settings):
    """A trigger in the configuration"""
    meta = {
        'resource_type': trigger_type,
        'batch_size': 1,
        TARGETS[trigger_type]: name,
    }
    if trigger_type == 'kinesis_trigger':
        meta['starting_position'] = 'LATEST'
    return {**meta, **settings}


def mapping(arn, uuid=None, function=APP, **settings):
    """An event source mapping in AWS"""
    result = {
        'UUID': uuid or f'{function} {arn}',
        'FunctionName': function,
        'State': 'Enabled',
        'BatchSize': 1,
        'EventSourceArn': arn,
    }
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

    def list_event_source_mappings(
            self,
            FunctionName=None,
            EventSourceArn=None,
            Marker='0',
    ):
        found = [
            dict(m)
            for m in self.mappings
            if FunctionName in (None, m['FunctionName'])
            and EventSourceArn in (None, m.get('EventSourceArn'))
        ]
        page = int(Marker)
        response = {'EventSourceMappings': found[page : page + 1]}
        if page + 1 < len(found):
            response['NextMarker'] = str(page + 1)
        return response

    def create_event_source_mapping(self, Enabled, **settings):
        operation = 'CreateEventSourceMapping'
        for each in self.mappings:
            if all(
                each.get(key) == settings[key]
                for key in ('FunctionName', 'EventSourceArn')
            ):
                if each['State'] == 'Deleting':
                    self.mappings.remove(each)
                self._raise('ResourceConflictException', operation)
        state = 'Enabled' if Enabled else 'Disabled'
        uuid = 'new'
        while any(each['UUID'] == uuid for each in self.mappings):
            uuid += '+'
        self.mappings.append({'UUID': uuid, 'State': state, **settings})

    def update_event_source_mapping(self, UUID, Enabled=None, **settings):
        found = self._find(UUID, 'UpdateEventSourceMapping')
        if Enabled is not None:
            settings['State'] = 'Enabled' if Enabled else 'Disabled'
        found.update(settings)

    def delete_event_source_mapping(self, UUID):
        # The deletion is asynchronous
        self._find(UUID, 'DeleteEventSourceMapping')['State'] = 'Deleting'

    def delete_function(self, FunctionName):
        pass


class TriggersTestCase(unittest.TestCase):
    def setUp(self):
        for target in (
            'syndicate.connection.helper.sleep',
            'syndicate.core.resources.lambda_resource.time.sleep',
        ):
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
        for name in ('iam_conn', 'sqs_conn', 's3_conn', 'cw_logs_conn'):
            setattr(self.resource, name, MagicMock())
        self.resource.kinesis_conn = MagicMock()
        self.resource.kinesis_conn.get_stream.side_effect = lambda name: {
            'StreamARN': f'{KINESIS}{name}',
            'StreamStatus': 'ACTIVE',
        }
        self.resource.dynamodb_conn = MagicMock()
        self.resource.dynamodb_conn.get_table_stream_arn.side_effect = (
            lambda name: f'{DYNAMODB}{name}{LABEL}'
        )

    def remaining(self):
        """Mappings that are not being deleted"""
        return [
            each
            for each in self.client.mappings
            if each['State'] != 'Deleting'
        ]

    def update(self, before, after, previous=None, output=None):
        """
        Updates the configuration, returns the mappings that remain in AWS.
        `previous` are the triggers from before the failed updates.
        """
        entry = {'resource_meta': {'event_sources': before}}
        if previous is not None:
            entry['previous_event_sources'] = previous
        with patch.object(
            lambda_resource,
            'load_latest_deploy_output',
            return_value=(True, output or {APP: entry}),
        ):
            self.resource.update_lambda_triggers('app', APP, 'role', after)
        return self.remaining()

    def clean(self, entry):
        """Removes the Lambda, returns the mappings that remain in AWS"""
        config = {'resource_name': 'app', **entry}
        # Errors are returned in a tuple
        self.assertEqual(
            self.resource.remove_lambdas([{'arn': APP, 'config': config}]),
            {APP: config},
        )
        return self.remaining()


class TestRemovedTriggers(TriggersTestCase):
    def test_only_mapping_of_removed_trigger_is_deleted(self):
        for removed in TARGETS:
            arn = source_arn(removed)
            others = [
                *(
                    mapping(source_arn(kind, name))
                    for kind in TARGETS
                    for name in ('orders-dlq', 'my-orders')
                ),
                *(
                    mapping(source_arn(kind))
                    for kind in TARGETS
                    if kind != removed
                ),
                mapping(arn.replace('123456789012', '210987654321')),
                mapping(arn.replace('eu-west-1', 'eu-central-1')),
                mapping(f'{KINESIS}orders/consumer/app:1'),
                mapping(arn, function=f'{APP}-worker'),
                # A self-managed Kafka mapping has no EventSourceArn
                {'UUID': 'kafka', 'FunctionName': APP, 'State': 'Enabled'},
            ]
            for target in (
                [],
                [mapping(arn)],
                [mapping(arn, State='Disabled')],
            ):
                with self.subTest(removed=removed, exists=bool(target)):
                    self.prepare(*others, *target)
                    self.assertEqual(
                        self.update([trigger(removed)], []), others
                    )

    def test_mapping_of_similar_name_is_not_deleted(self):
        # The only mapping of the Lambda, the removed one is already absent
        for kind in TARGETS:
            for name in ('orders-dlq', 'my-orders'):
                with self.subTest(kind=kind, name=name):
                    live = mapping(source_arn(kind, name))
                    self.prepare(live)
                    self.assertEqual(self.update([trigger(kind)], []), [live])

    def test_mapping_is_deleted_after_it_becomes_free(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.client.errors['DeleteEventSourceMapping'] = [
            'ResourceInUseException'
        ] * 2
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
            'AccessDeniedException'
        ]
        with self.assertRaisesRegex(ClientError, 'AccessDenied'):
            self.update([trigger('sqs_trigger')], [])

    def test_mapping_of_current_table_stream_is_deleted(self):
        current = mapping(source_arn('dynamodb_trigger'), 'current')
        old = mapping(f'{DYNAMODB}orders/stream/2025', 'old')
        for live in ((old, current), (current, old)):
            with self.subTest(first=live[0]['UUID']):
                self.prepare(*live)
                self.assertEqual(
                    self.update([trigger('dynamodb_trigger')], []), [old]
                )

    def prepare_old_streams(self, error=None):
        """Two mappings, none of them is of the current table stream"""
        live = [
            mapping(f'{DYNAMODB}orders/stream/{label}', label)
            for label in ('2024', '2025')
        ]
        self.prepare(*live)
        if error:
            self.resource.dynamodb_conn.get_table_stream_arn.side_effect = (
                ClientError({'Error': {'Code': error}}, 'DescribeTable')
            )
        return live

    def test_mapping_of_deleted_table_is_deleted(self):
        live = self.prepare_old_streams('ResourceNotFoundException')
        self.assertEqual(
            self.update([trigger('dynamodb_trigger')], []), live[1:]
        )

    def test_nothing_is_deleted_if_table_cannot_be_read(self):
        live = self.prepare_old_streams('InternalServerError')
        with self.assertRaisesRegex(ClientError, 'InternalServerError'):
            self.update([trigger('dynamodb_trigger')], [])
        self.assertEqual(self.client.mappings, live)

    def test_mappings_of_other_streams_are_reported_and_kept(self):
        live = self.prepare_old_streams()
        with self.assertLogs(lambda_resource.USER_LOG, 'WARNING') as logs:
            self.assertEqual(
                self.update([trigger('dynamodb_trigger')], []), live
            )
        self.assertIn('2024, 2025', logs.output[0])

    def test_clean_deletes_a_mapping_of_another_stream(self):
        live = self.prepare_old_streams()
        entry = {
            'resource_meta': {'event_sources': [trigger('dynamodb_trigger')]}
        }
        self.assertEqual(self.clean(entry), live[1:])

    def test_trigger_of_history_is_removed(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.assertEqual(
            self.update([], [], previous=[trigger('sqs_trigger')]), []
        )

    def test_trigger_is_removed_once(self):
        # The second removal would delete the mapping of the old stream
        current = mapping(source_arn('dynamodb_trigger'), 'current')
        old = mapping(f'{DYNAMODB}orders/stream/2025', 'old')
        history = [trigger('dynamodb_trigger', batch_size=7)]
        self.prepare(current, old)
        self.assertEqual(
            self.update([trigger('dynamodb_trigger')], [], previous=history),
            [old],
        )

    def test_clean_removes_triggers_of_history(self):
        current = mapping(source_arn('dynamodb_trigger'), 'current')
        old = mapping(f'{DYNAMODB}orders/stream/2025', 'old')
        self.prepare(mapping(source_arn('sqs_trigger')), current, old)
        entry = {
            'resource_meta': {'event_sources': [trigger('dynamodb_trigger')]},
            'previous_event_sources': [
                trigger('sqs_trigger'),
                trigger('dynamodb_trigger', batch_size=7),
            ],
        }
        self.assertEqual(self.clean(entry), [old])

    def test_kinesis_mapping_with_another_position_is_kept(self):
        live = mapping(source_arn('kinesis_trigger'), State='Disabled')
        horizon = trigger('kinesis_trigger', starting_position='TRIM_HORIZON')
        for after in ([], [trigger('kinesis_trigger')]):
            with self.subTest(after=after):
                self.prepare(live)
                self.assertEqual(self.update([horizon], after), [live])

    def test_kinesis_replacement_is_completed_after_failure(self):
        # The history has both positions, only the requested one must remain
        horizon = trigger('kinesis_trigger', starting_position='TRIM_HORIZON')
        latest = trigger('kinesis_trigger')
        arn = source_arn('kinesis_trigger')
        for requested in (latest, horizon):
            position = requested['starting_position']
            for live in ('LATEST', 'TRIM_HORIZON'):
                with self.subTest(requested=position, live=live):
                    self.prepare(mapping(arn, 'live', StartingPosition=live))
                    result = self.update(
                        [requested], [requested], previous=[latest, horizon]
                    )
                    self.assertEqual(
                        [
                            (each['UUID'], each['StartingPosition'])
                            for each in result
                        ],
                        [('live' if live == position else 'new', position)],
                    )

    def test_kinesis_mapping_without_position_is_deleted(self):
        live = mapping(source_arn('kinesis_trigger'))
        del live['StartingPosition']
        self.prepare(live)
        self.assertEqual(self.update([trigger('kinesis_trigger')], []), [])

    def test_clean_deletes_kinesis_mapping_with_another_position(self):
        self.prepare(mapping(source_arn('kinesis_trigger')))
        entry = {
            'resource_meta': {
                'event_sources': [
                    trigger(
                        'kinesis_trigger', starting_position='TRIM_HORIZON'
                    )
                ]
            }
        }
        self.assertEqual(self.clean(entry), [])

    def test_triggers_of_another_lambda_are_not_used(self):
        # Without an alias, the output contains a version and the ARN does not
        def meta(queue):
            return {
                'resource_meta': {
                    'event_sources': [trigger('sqs_trigger', queue)]
                }
            }

        manual = mapping(source_arn('sqs_trigger', 'worker'), 'manual')
        for version in ('', ':$LATEST'):
            items = [
                (f'{APP}-worker{version}', meta('worker')),
                (f'{APP}{version}', meta('orders')),
            ]
            for output in (items, items[::-1]):
                with self.subTest(first=output[0][0]):
                    self.prepare(manual, mapping(source_arn('sqs_trigger')))
                    self.assertEqual(
                        self.update(None, [], output=dict(output)), [manual]
                    )


class TestChangedTriggers(TriggersTestCase):
    def test_mapping_is_updated_in_place(self):
        for kind in TARGETS:
            # These settings were changed only in AWS
            live = mapping(
                source_arn(kind),
                State='Disabled',
                MaximumBatchingWindowInSeconds=5,
                FilterCriteria={'Filters': FILTERS},
                FunctionResponseTypes=REPORTS,
            )
            for batch_size in (1, 7):
                with self.subTest(kind=kind, batch_size=batch_size):
                    self.prepare(live)
                    self.assertEqual(
                        self.update(
                            [trigger(kind)],
                            [trigger(kind, batch_size=batch_size)],
                        ),
                        [{**live, 'BatchSize': batch_size}],
                    )

    def test_settings_from_configuration_are_applied(self):
        window = 'MaximumBatchingWindowInSeconds'
        for kind, before, after, expected in (
            (
                'sqs_trigger',
                {},
                {'batch_window': 5, 'function_response_types': REPORTS},
                {window: 5, 'FunctionResponseTypes': REPORTS},
            ),
            (
                'sqs_trigger',
                {'batch_window': 5, 'function_response_types': REPORTS},
                {},
                {window: 0, 'FunctionResponseTypes': []},
            ),
            (
                'dynamodb_trigger',
                {},
                {'batch_window': 5, 'filters': FILTERS},
                {window: 5, 'FilterCriteria': {'Filters': FILTERS}},
            ),
            (
                'dynamodb_trigger',
                {'batch_window': 5, 'filters': FILTERS},
                {},
                {window: 0, 'FilterCriteria': {'Filters': []}},
            ),
            # SQS needs a window for a large batch, it is set implicitly
            (
                'sqs_trigger',
                {},
                {'batch_size': 100},
                {window: 1, 'BatchSize': 100},
            ),
            ('sqs_trigger', {'batch_size': 100}, {}, {window: 0}),
        ):
            with self.subTest(kind=kind, before=before, after=after):
                live = mapping(source_arn(kind))
                self.prepare(live)
                self.assertEqual(
                    self.update(
                        [trigger(kind, **before)], [trigger(kind, **after)]
                    ),
                    [{**live, **expected}],
                )

    def test_only_settings_of_history_are_reset(self):
        window = 'MaximumBatchingWindowInSeconds'
        for kind, setting, value, name, reset in (
            (
                'sqs_trigger',
                'function_response_types',
                REPORTS,
                'FunctionResponseTypes',
                [],
            ),
            (
                'dynamodb_trigger',
                'filters',
                FILTERS,
                'FilterCriteria',
                {'Filters': []},
            ),
        ):
            with self.subTest(kind=kind):
                applied = (
                    value
                    if name == 'FunctionResponseTypes'
                    else {'Filters': value}
                )
                # The window was set only in AWS
                live = mapping(source_arn(kind), **{name: applied, window: 5})
                self.prepare(live)
                self.assertEqual(
                    self.update(
                        [trigger(kind)],
                        [trigger(kind)],
                        previous=[trigger(kind, **{setting: value})],
                    ),
                    [{**live, name: reset}],
                )

    def test_mapping_is_replaced_if_aws_cannot_change_it(self):
        horizon = {'starting_position': 'TRIM_HORIZON'}
        for before, after, arn, position in (
            (
                trigger('sqs_trigger'),
                trigger('sqs_trigger', 'new'),
                source_arn('sqs_trigger', 'new'),
                None,
            ),
            (
                trigger('dynamodb_trigger'),
                trigger('dynamodb_trigger', 'new'),
                source_arn('dynamodb_trigger', 'new'),
                'LATEST',
            ),
            (
                trigger('kinesis_trigger'),
                trigger('kinesis_trigger', 'new'),
                source_arn('kinesis_trigger', 'new'),
                'LATEST',
            ),
            (
                trigger('kinesis_trigger'),
                trigger('kinesis_trigger', **horizon),
                source_arn('kinesis_trigger'),
                'TRIM_HORIZON',
            ),
            (
                trigger('sqs_trigger'),
                trigger('dynamodb_trigger'),
                source_arn('dynamodb_trigger'),
                'LATEST',
            ),
        ):
            with self.subTest(before=before, after=after):
                self.prepare(mapping(source_arn(before['resource_type'])))
                result = self.update([before], [after])
                self.assertEqual(
                    [
                        (
                            each['UUID'],
                            each['EventSourceArn'],
                            each.get('StartingPosition'),
                        )
                        for each in result
                    ],
                    [('new', arn, position)],
                )

    def test_changed_s3_trigger_is_replaced(self):
        self.prepare()
        self.resource.lambda_conn = MagicMock()
        self.resource.remove_permissions_by_resource_name = MagicMock()
        before, after = (
            {
                'resource_type': 's3_trigger',
                'target_bucket': 'orders',
                's3_events': [event],
            }
            for event in ('s3:ObjectCreated:*', 's3:ObjectRemoved:*')
        )
        with patch(
            'syndicate.core.resources.lambda_resource.'
            'load_latest_deploy_output',
            return_value=(
                True,
                {APP: {'resource_meta': {'event_sources': [before]}}},
            ),
        ):
            self.resource.update_lambda_triggers('app', APP, 'role', [after])
        s3 = self.resource.s3_conn
        s3.remove_lambda_event_source.assert_called_once_with(
            'orders', APP, before
        )
        s3.add_lambda_event_source.assert_called_once_with(
            'orders', APP, after
        )

    def test_update_is_retried_while_mapping_is_in_use(self):
        live = mapping(source_arn('sqs_trigger'))
        self.prepare(live)
        self.client.errors['UpdateEventSourceMapping'] = [
            'ResourceInUseException'
        ] * 2
        self.assertEqual(
            self.update(
                [trigger('sqs_trigger')],
                [trigger('sqs_trigger', batch_size=7)],
            ),
            [{**live, 'BatchSize': 7}],
        )

    def test_other_errors_are_reported(self):
        self.prepare(mapping(source_arn('sqs_trigger')))
        self.client.errors['UpdateEventSourceMapping'] = [
            'AccessDeniedException'
        ]
        with self.assertRaisesRegex(ClientError, 'AccessDenied'):
            self.update([], [trigger('sqs_trigger')])

    def test_other_starting_position_in_aws_is_reported(self):
        for state in ('Enabled', 'Disabled'):
            with self.subTest(state=state):
                live = mapping(
                    source_arn('kinesis_trigger'), 'live', State=state
                )
                self.prepare(live)
                with self.assertRaisesRegex(ResourceProcessingError, "'live'"):
                    self.update(
                        [],
                        [
                            trigger(
                                'kinesis_trigger',
                                starting_position='TRIM_HORIZON',
                            )
                        ],
                    )
                self.assertEqual(self.client.mappings, [live])


class TestNewTriggers(TriggersTestCase):
    def test_mapping_is_created_with_all_settings(self):
        window = {'batch_size': 7, 'batch_window': 5}
        created = {'BatchSize': 7, 'MaximumBatchingWindowInSeconds': 5}
        for kind, settings, expected in (
            (
                'sqs_trigger',
                {**window, 'function_response_types': REPORTS},
                {**created, 'FunctionResponseTypes': REPORTS},
            ),
            (
                'dynamodb_trigger',
                {**window, 'filters': FILTERS},
                {**created, 'FilterCriteria': {'Filters': FILTERS}},
            ),
            ('kinesis_trigger', {'batch_size': 7}, {'BatchSize': 7}),
        ):
            arn = source_arn(kind)
            # The same source of another Lambda, another source of this one
            others = [
                mapping(arn, function=f'{APP}-worker'),
                mapping(source_arn(kind, 'my-orders')),
            ]
            for old in (
                [],
                [mapping(arn, State='Deleting')],
                [mapping(arn, disappears=True)],
            ):
                with self.subTest(kind=kind, old=old):
                    self.prepare(*others, *old)
                    self.assertEqual(
                        self.update([], [trigger(kind, **settings)]),
                        [*others, mapping(arn, 'new', **expected)],
                    )

    def test_table_stream_is_enabled_and_awaited(self):
        self.prepare()
        table = self.resource.dynamodb_conn
        table.is_stream_enabled.return_value = False
        arns = [source_arn('dynamodb_trigger'), None]
        table.get_table_stream_arn.side_effect = lambda _: (
            arns.pop() if table.enable_table_stream.called else None
        )

        result = self.update([], [trigger('dynamodb_trigger')])

        self.assertEqual(
            [each['EventSourceArn'] for each in result],
            [source_arn('dynamodb_trigger')],
        )

    def test_nothing_is_changed_without_table_stream(self):
        live = mapping(source_arn('sqs_trigger'))
        self.prepare(live)
        self.resource.dynamodb_conn.get_table_stream_arn.side_effect = (
            lambda _: None
        )
        with self.assertRaises(ResourceProcessingError):
            self.update([], [trigger('dynamodb_trigger', batch_size=7)])
        self.assertEqual(self.client.mappings, [live])


WORKER = APP.replace(':app', ':worker')
ARNS = {'app': APP, 'worker': WORKER}


class TestUpdateAfterFailure(TriggersTestCase):
    """Runs the update command, the saved output is used by the next one"""

    def deploy(self, *live, **triggers):
        """Triggers of each Lambda and the mappings that are in AWS"""
        self.prepare(*live)
        self.saved = {
            ARNS[name]: self.describe(
                name, {'resource_type': 'lambda', 'event_sources': each}
            )[ARNS[name]]
            for name, each in triggers.items()
        }
        self.config = dict(triggers)
        self.succeeded = True

    @staticmethod
    def describe(name, meta):
        return {ARNS[name]: {'resource_name': name, 'resource_meta': meta}}

    def update_handler(self, args):
        result, errors = {}, []
        for arg in args:
            name, meta = arg['name'], arg['meta']
            try:
                self.resource.update_lambda_triggers(
                    name, ARNS[name], 'role', meta['event_sources']
                )
                result.update(self.describe(name, meta))
            except (ClientError, ResourceProcessingError) as e:
                errors.append(str(e))
        return result, errors

    def command(self, only=(), **triggers):
        """`syndicate update` with the changed configuration"""
        self.config.update(triggers)
        resources = {
            name: {
                'resource_type': 'lambda',
                'event_sources': copy.deepcopy(each),
            }
            for name, each in self.config.items()
        }
        facade = MagicMock()
        facade.update_handlers.return_value = {'lambda': self.update_handler}
        facade.describe_handlers.return_value = {'lambda': self.describe}
        saved = []

        def save(*, output, success, **_):
            saved.append((json.loads(json.dumps(output)), success))

        def load(**_):
            return self.succeeded, copy.deepcopy(self.saved)

        with (
            patch('syndicate.core.PROCESSOR_FACADE', facade),
            patch.object(lambda_resource, 'load_latest_deploy_output', load),
            patch.multiple(
                deployment_processor,
                load_latest_deploy_output=load,
                get_meta_from_output=lambda output: {
                    v['resource_name']: v for v in output.values()
                },
                load_meta_resources=lambda _: resources,
                resolve_meta=lambda meta: meta,
                populate_s3_paths=lambda meta, _: meta,
                resolve_tags=MagicMock(),
                preprocess_tags=MagicMock(),
                _resolve_names=lambda names: set(names or ()),
                strip_prefix_suffix=lambda name: name,
                _update_tags=lambda *_: True,
                create_deploy_output=save,
                remove_failed_deploy_output=MagicMock(),
            ),
        ):
            deployment_processor.update_deployment_resources(
                bundle_name='bundle',
                deploy_name='deploy',
                force=True,
                update_only_resources=only or None,
            )
        self.saved, self.succeeded = saved[0]
        return self.succeeded

    def queues(self):
        return sorted(
            each['EventSourceArn'].removeprefix(SQS)
            for each in self.remaining()
        )

    def deny(self, operation):
        self.client.errors[operation] = ['AccessDeniedException']

    def history(self):
        return self.saved[APP].get('previous_event_sources')

    def test_failed_removal_is_repeated(self):
        orders = trigger('sqs_trigger')
        self.deploy(mapping(source_arn('sqs_trigger')), app=[orders])
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                self.deny('DeleteEventSourceMapping')
                self.assertFalse(self.command(app=[]))
                self.assertEqual(self.queues(), ['orders'])
                self.assertEqual(self.history(), [orders])
        self.assertTrue(self.command())
        self.assertEqual(self.queues(), [])
        self.assertIsNone(self.history())

    def test_rollback_after_failure(self):
        orders, extra = trigger('sqs_trigger'), trigger('sqs_trigger', 'new')
        self.deploy(mapping(source_arn('sqs_trigger')), app=[orders])
        # The new trigger is created and the change of the other one fails
        self.deny('UpdateEventSourceMapping')
        self.assertFalse(self.command(app=[extra, orders]))
        self.assertEqual(self.queues(), ['new', 'orders'])
        # The rollback cannot remove the new one at the first attempt
        self.deny('DeleteEventSourceMapping')
        self.assertFalse(self.command(app=[orders]))
        self.assertEqual(self.queues(), ['new', 'orders'])
        self.assertTrue(self.command())
        self.assertEqual(self.queues(), ['orders'])

    def test_failed_reset_is_repeated(self):
        orders = trigger('dynamodb_trigger')
        filtered = trigger('dynamodb_trigger', batch_window=5, filters=FILTERS)
        live = mapping(source_arn('dynamodb_trigger'))
        applied = {
            **live,
            'MaximumBatchingWindowInSeconds': 5,
            'FilterCriteria': {'Filters': FILTERS},
        }
        self.deploy(applied, app=[filtered])
        for _ in range(2):
            self.deny('UpdateEventSourceMapping')
            self.assertFalse(self.command(app=[orders]))
            self.assertEqual(self.remaining(), [applied])
        self.assertTrue(self.command())
        self.assertEqual(
            self.remaining(),
            [
                {
                    **live,
                    'MaximumBatchingWindowInSeconds': 0,
                    'FilterCriteria': {'Filters': []},
                }
            ],
        )

    def test_manual_settings_of_other_lambda_are_kept(self):
        orders = trigger('sqs_trigger')
        # The filter and the window were set only in AWS
        manual = mapping(
            source_arn('dynamodb_trigger'),
            function=WORKER,
            MaximumBatchingWindowInSeconds=5,
            FilterCriteria={'Filters': FILTERS},
        )
        for only in (('app',), ()):
            with self.subTest(first_update_of=only or 'all'):
                self.deploy(
                    mapping(source_arn('sqs_trigger')),
                    manual,
                    app=[orders],
                    worker=[trigger('dynamodb_trigger')],
                )
                self.deny('UpdateEventSourceMapping')
                self.assertFalse(self.command(only=only))
                self.assertTrue(self.command())
                self.assertIn(manual, self.remaining())

    def test_advice_of_position_error_keeps_paused_mapping(self):
        live = mapping(
            source_arn('kinesis_trigger'), 'manual', State='Disabled'
        )
        self.deploy(live, app=[])
        self.assertFalse(
            self.command(
                app=[
                    trigger(
                        'kinesis_trigger', starting_position='TRIM_HORIZON'
                    )
                ]
            )
        )
        self.assertTrue(self.command(app=[trigger('kinesis_trigger')]))
        self.assertEqual(self.client.mappings, [live])


if __name__ == '__main__':
    unittest.main()

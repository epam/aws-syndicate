import unittest
from unittest.mock import MagicMock, patch

import syndicate.core  # noqa: F401  goes first because of a circular import
from syndicate.core.build import deployment_processor

LAMBDA = 'arn:aws:lambda:eu-west-1:123456789012:function:'
LAYER = 'arn:aws:lambda:eu-west-1:123456789012:layer:'


def output(*arns):
    return {arn: {
        'resource_name': arn.split(':')[6],
        'resource_meta': {'resource_type': 'lambda' if arn.startswith(LAMBDA)
                          else 'lambda_layer'}
    } for arn in arns}


class TestOutputAfterUpdate(unittest.TestCase):
    def _saved(self, old, new):
        """Runs the update command, returns the ARNs in the saved output"""
        resources = {each['resource_name']: each['resource_meta']
                     for each in output(*new).values()}
        create_output = MagicMock()
        with patch.multiple(
                deployment_processor,
                load_latest_deploy_output=lambda **_: (True, output(*old)),
                get_meta_from_output=lambda _: {},
                load_meta_resources=lambda _: resources,
                resolve_meta=lambda meta: meta,
                populate_s3_paths=lambda meta, _: meta,
                resolve_tags=MagicMock(), preprocess_tags=MagicMock(),
                _resolve_names=lambda names: names or (),
                strip_prefix_suffix=lambda name: name,
                _update_tags=lambda *_: True,
                update_resources=lambda *_: (True, output(*new)),
                create_deploy_output=create_output,
                remove_failed_deploy_output=MagicMock()):
            self.assertTrue(deployment_processor.update_deployment_resources(
                bundle_name='bundle', deploy_name='deploy'))
        return sorted(create_output.call_args.kwargs['output'])

    def test_new_version_replaces_only_the_old_one(self):
        for prefix in (LAMBDA, LAYER):
            # The name "lambda" is also a part of every ARN
            for name in ('app', 'lambda'):
                others = [f'{prefix}{name}-x:1', f'{prefix}my-{name}:1']
                with self.subTest(prefix=prefix, name=name):
                    self.assertEqual(
                        self._saved([f'{prefix}{name}:1', *others],
                                    [f'{prefix}{name}:2']),
                        sorted([f'{prefix}{name}:2', *others]))

    def test_similar_names_are_updated_together(self):
        self.assertEqual(
            self._saved([f'{LAMBDA}app:1', f'{LAMBDA}app-worker:1'],
                        [f'{LAMBDA}app:2', f'{LAMBDA}app-worker:2']),
            [f'{LAMBDA}app-worker:2', f'{LAMBDA}app:2'])

    def test_two_new_versions_of_layer(self):
        # A failed update can add both the reused and the latest version
        self.assertEqual(
            self._saved([f'{LAYER}lib:2'], [f'{LAYER}lib:1', f'{LAYER}lib:3']),
            [f'{LAYER}lib:1', f'{LAYER}lib:3'])


if __name__ == '__main__':
    unittest.main()

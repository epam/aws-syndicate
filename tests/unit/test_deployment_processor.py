import unittest

import syndicate.core  # noqa: F401  goes first because of a circular import
from syndicate.core.build.deployment_processor import _detect_duplicates

LAMBDA = 'arn:aws:lambda:eu-west-1:123456789012:function:'
LAYER = 'arn:aws:lambda:eu-west-1:123456789012:layer:'


def output(*arns):
    return {arn: {
        'resource_name': arn.split(':')[6],
        'resource_meta': {'resource_type': 'lambda' if arn.startswith(LAMBDA)
                          else 'lambda_layer'}
    } for arn in arns}


class TestDetectDuplicates(unittest.TestCase):
    def test_only_old_versions_of_updated_resources_are_found(self):
        for prefix in (LAMBDA, LAYER):
            # The name "lambda" is also a part of every ARN
            for name in ('app', 'lambda'):
                with self.subTest(prefix=prefix, name=name):
                    old = output(f'{prefix}{name}:1', f'{prefix}{name}-x:1',
                                 f'{prefix}my-{name}:1')
                    self.assertEqual(
                        _detect_duplicates(old, output(f'{prefix}{name}:2')),
                        [f'{prefix}{name}:1'])

    def test_lambda_and_layer_with_the_same_name(self):
        self.assertEqual(
            _detect_duplicates(output(f'{LAYER}app:1'),
                               output(f'{LAMBDA}app:2')), [])

    def test_unchanged_arn_is_not_a_duplicate(self):
        for suffix in ('', ':$LATEST', ':live'):
            with self.subTest(suffix=suffix):
                same = output(f'{LAMBDA}app{suffix}')
                self.assertEqual(_detect_duplicates(same, same), [])

    def test_similar_names_updated_together_are_found_once(self):
        old = output(f'{LAMBDA}app:1', f'{LAMBDA}app-worker:1')
        new = output(f'{LAMBDA}app:2', f'{LAMBDA}app-worker:2')
        self.assertEqual(_detect_duplicates(old, new), list(old))

    def test_two_new_versions_of_layer(self):
        # A failed update can add both the reused and the latest version
        self.assertEqual(
            _detect_duplicates(output(f'{LAYER}lib:2'),
                               output(f'{LAYER}lib:1', f'{LAYER}lib:3')),
            [f'{LAYER}lib:2'])


if __name__ == '__main__':
    unittest.main()

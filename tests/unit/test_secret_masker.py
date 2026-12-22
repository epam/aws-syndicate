import base64
import json
import logging
import os
import statistics
import sys
import time
import unittest
from unittest import mock

from syndicate.commons.log_helper import (
    LOG_FORMAT_FOR_FILE,
    ConsoleLogFormatter,
    SecretMaskingFormatter,
)
from syndicate.commons.secret_masker import MASK, mask_secrets

# synthetic values, not real credentials
ACCESS_KEY_ID = 'ASIAZ3EXAMPLE7QWERTY'
SECRET_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
SESSION_TOKEN = ('IQoJb3JpZ2luX2VjEHUaCXVzLWVhc3QtMSJHMEUCIQDexample'
                 'AbCdEfGh0123456789+/xyz==')
JWT = ('eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.'
       'eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.'
       'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c')
LTI_TOKEN = 'lti-opaque-value-123'
SECRETS = (ACCESS_KEY_ID, SECRET_KEY, SESSION_TOKEN, JWT, LTI_TOKEN)


def b64url(data: str) -> str:
    return base64.urlsafe_b64encode(data.encode()).decode().rstrip('=')


def make_jwt(header: str, payload: str, signature='c2lnbmF0dXJl') -> str:
    """A compact token with the given JSON header and payload"""
    json.loads(header), json.loads(payload)
    return f'{b64url(header)}.{b64url(payload)}.{signature}'

SANDBOX_ENV = {
    'AWS_ACCESS_KEY_ID': ACCESS_KEY_ID,
    'AWS_SECRET_ACCESS_KEY': SECRET_KEY,
    'AWS_SESSION_TOKEN': SESSION_TOKEN,
    'LTI_PARAMETERS_TOKEN': LTI_TOKEN,
}


def make_record(msg, args=(), level=logging.ERROR, exc_info=None):
    return logging.LogRecord('syndicate', level, __file__, 1, msg, args,
                             exc_info)


class MaskSecretsTestBase(unittest.TestCase):

    def setUp(self):
        # the tests must not depend on the environment of the machine
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_no_secrets(self, text, secrets=SECRETS):
        for secret in secrets:
            self.assertNotIn(secret, text)


class TestKeyValueMasking(MaskSecretsTestBase):

    def test_os_environ_repr(self):
        # what print(os.environ) of a student's handler writes to the log
        text = (
            "environ({'PATH': '/usr/bin', "
            f"'AWS_ACCESS_KEY_ID': '{ACCESS_KEY_ID}', "
            f"'AWS_SECRET_ACCESS_KEY': '{SECRET_KEY}', "
            f"'AWS_SESSION_TOKEN': '{SESSION_TOKEN}', "
            f"'LTI_PARAMETERS_TOKEN': '{LTI_TOKEN}', "
            "'AWS_REGION': 'eu-central-1'})"
        )
        masked = mask_secrets(text)
        self.assert_no_secrets(masked)
        self.assertIn("'PATH': '/usr/bin'", masked)
        self.assertIn("'AWS_REGION': 'eu-central-1'})", masked)
        self.assertIn(f"'LTI_PARAMETERS_TOKEN': '{MASK}'", masked)

    def test_env_lines(self):
        text = (f'AWS_ACCESS_KEY_ID={ACCESS_KEY_ID}\n'
                f'AWS_SECRET_ACCESS_KEY={SECRET_KEY}\n'
                f'AWS_SESSION_TOKEN={SESSION_TOKEN}\n'
                f'LTI_PARAMETERS_TOKEN={LTI_TOKEN}\n'
                'HOME=/root')
        masked = mask_secrets(text)
        self.assert_no_secrets(masked)
        self.assertIn('HOME=/root', masked)

    def test_json_and_escaped_json(self):
        text = (f'{{"SecretAccessKey": "{SECRET_KEY}", '
                f'"SessionToken": "{SESSION_TOKEN}"}} '
                f'{{\\"LTI_PARAMETERS_TOKEN\\": \\"{LTI_TOKEN}\\"}}')
        self.assert_no_secrets(mask_secrets(text))

    def test_credentials_object_preserves_structure_and_masks_first_field(self):
        data = {'Credentials': {'SecretAccessKey': SECRET_KEY,
                                'SessionToken': 'opaque-child-token'},
                'ok': True}
        expected = {'Credentials': {'SecretAccessKey': MASK,
                                    'SessionToken': MASK},
                    'ok': True}
        self.assertEqual(json.loads(mask_secrets(json.dumps(data))), expected)
        self.assertEqual(mask_secrets(repr(data)), repr(expected))
        self.assertEqual(mask_secrets(json.dumps(json.dumps(data))),
                         json.dumps(json.dumps(expected)))
        wrapped = {'Credentials': [data['Credentials']]}
        self.assertEqual(json.loads(mask_secrets(json.dumps(wrapped))),
                         {'Credentials': [expected['Credentials']]})
        self.assertEqual(mask_secrets('Credentials=opaque'), 'Credentials=****')
        self.assertEqual(mask_secrets('TOKEN={"value":"opaque"}'), 'TOKEN=****')

    def test_sensitive_containers_hide_all_children_and_keep_siblings(self):
        cases = [
            ('TOKEN', {'value': 'child-opaque'}),
            ('AWS_CREDENTIALS', {'access': 'child-id', 'secret': 'child-key'}),
            ('secret', ['child-one', 'child-two']),
            ('Credentials', {'Expiration': '2026-12-21',
                             'SecretAccessKey': 'child-sk'}),
            ('TOKEN', {'SessionToken': 'child-first', 'value': 'child-next'}),
            ('secret', [{'value': 'child-]"\\}'}, ['child-second'], 123456]),
        ]
        for key, value in cases:
            data = {key: value, 'ok': True}
            for options in ({}, {'indent': 2}, {'separators': (',', ':')}):
                with self.subTest(key=key, options=options):
                    text = json.dumps(data, **options)
                    masked = mask_secrets(text)
                    self.assertNotIn('child-', masked)
                    self.assertNotIn('123456', masked)
                    self.assertIn(MASK, masked)
                    self.assertTrue(json.loads(masked)['ok'])
                    self.assertEqual(mask_secrets(masked), masked)
                    escaped = mask_secrets(json.dumps(text))
                    self.assertNotIn('child-', escaped)
                    self.assertTrue(json.loads(json.loads(escaped))['ok'])
            self.assertNotIn('child-', mask_secrets(repr(data)))

    def test_container_with_whitespace_around_separators(self):
        text = '{"TOKEN":\n  {"value" : "child-secret"}, "ok": true}'
        self.assertEqual(json.loads(mask_secrets(text)),
                         {'TOKEN': {'value': MASK}, 'ok': True})

    def test_opaque_container_assignments(self):
        for text in ('log TOKEN={"value": "child-opaque"} ok',
                     'log TOKEN={\n "value": "child-multiline"\n} ok',
                     'log TOKEN=[{"value": "child-]}"}] ok'):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), f'log TOKEN={MASK} ok')
        self.assertEqual(mask_secrets('PASSWORD=[abc]tail secret'),
                         f'PASSWORD={MASK}')
        self.assertEqual(mask_secrets('log TOKEN={{}}tail ok'),
                         f'log TOKEN={MASK} ok')

    def test_broken_containers_preserve_following_diagnostics(self):
        cases = [
            "AssertionError: {'Credentials': {'AccessKeyId': 'child-[95 chars]123}} != None",
            'ERROR invalid token: [see child-docs',
            'TOKEN={\n  "value": "child-secret',
            'TOKEN={\n  "value": "child-secret",',
            "TOKEN=['child-secret'}",
            'Authorization: {',
        ]
        tail = '\ntest_2 ... FAILED\nTOKEN=another-secret\nFAILED (failures=2)'
        for text in cases:
            with self.subTest(text=text):
                masked = mask_secrets(text + tail)
                self.assertNotIn('child-', masked)
                self.assertTrue(masked.endswith(tail.replace('another-secret', MASK)))
        for diagnostic in ('[INFO] next test', '2 failed'):
            text = 'ERROR invalid token: [see docs\r\n' + diagnostic
            self.assertEqual(mask_secrets(text),
                             f'ERROR invalid token: {MASK}\r\n{diagnostic}')

    def test_container_delimiters_and_sibling_arguments(self):
        for suffix in (')', ", user='alice')", ",user='alice')"):
            with self.subTest(suffix=suffix):
                text = "foo(TOKEN={'value': 'child-secret'}" + suffix
                self.assertEqual(mask_secrets(text), f'foo(TOKEN={MASK}{suffix}')
        data = {'b': 'TOKEN={"x": "child-secret"}', 'ok': True}
        self.assertEqual(json.loads(mask_secrets(json.dumps(data))),
                         {'b': f'TOKEN={MASK}', 'ok': True})

    def test_assertion_comparison(self):
        for op in ('==', '!='):
            with self.subTest(op=op):
                self.assertEqual(
                    mask_secrets(f"E   assert api_token {op} 'child-secret'"),
                    f"E   assert api_token {op} '{MASK}'")

    def test_pytest_diff_and_failure_summary(self):
        for prefix in ('E         ', '  '):
            text = (f"{prefix}    'token': [\n"
                    f"{prefix}-       'child-old',\n"
                    f"{prefix}+       'child-new',\n"
                    f"{prefix}    ],\n"
                    f"{prefix}    'user': 'bob',\n"
                    "FAILED test_other")
            with self.subTest(prefix=prefix):
                masked = mask_secrets(text)
                self.assertNotIn('child-', masked)
                self.assertIn("'user': 'bob'", masked)
                self.assertIn('FAILED test_other', masked)
        self.assertNotIn('child-', mask_secrets(
            "E    {'token': ['child-one',\nE       'child-two']}"))

    def test_pytest_repeats_sensitive_operands_without_the_name(self):
        error = "AssertionError: assert 'child-actual' == 'child-expected'"
        text = (
            ">       assert api_token == 'child-expected'\n"
            f"E       {error}\nE         \n"
            "E         - child-expected\nE         + child-actual\n\n"
            ">       assert score == 42\nE       assert 21 == 42\n\n"
            f"FAILED test.py::test_auth - {error}\n"
            "  - child-expected\n  + child-actual\n"
            "FAILED test.py::test_score - assert 21 == 42\n2 failed")
        for report in (text, text.replace(f' - {error}', f' - {error[:37]}...')):
            masked = mask_secrets(report)
            self.assertNotIn('child-', masked)
            self.assertIn('FAILED test.py::test_auth', masked)
            self.assertIn('E       assert 21 == 42', masked)
            self.assertIn('FAILED test.py::test_score - assert 21 == 42', masked)
            self.assertTrue(masked.endswith('2 failed'))

    def test_multiline_pytest_assertion(self):
        sources = (">       assert api_token == (\n            'child-b')\n",
                   ">       assert (api_token ==\n            'child-b')\n",
                   ">       assert (\n            api_token == 'child-b')\n")
        for source in sources:
            text = (source + "E       AssertionError: assert 'child-a' == "
                    "'child-b'\nE         - child-b\nE         + child-a\n\n"
                    "test_auth.py:15: AssertionError\n"
                    "FAILED test_auth.py::test_a - AssertionError: assert 'ch...")
            with self.subTest(source=source):
                masked = mask_secrets(text)
                self.assertNotIn('child-', masked)
                self.assertNotIn("'ch...", masked)
                self.assertIn('test_auth.py:15: AssertionError', masked)
                self.assertIn('FAILED test_auth.py::test_a', masked)

    def test_truncated_summaries_of_other_tests_are_unchanged(self):
        other = "FAILED t.py::b - AssertionError: assert {'statusCode'..."
        text = (">       assert api_token == 'child-b'\n"
                "E       AssertionError: assert 'child-a' == 'child-b'\n\n"
                "FAILED t.py::a - AssertionError: assert 'child-a...\n" + other)
        masked = mask_secrets(text)
        self.assertNotIn('child-', masked)
        self.assertTrue(masked.endswith(other))

    def test_comparisons_without_secrets_are_unchanged(self):
        for text in ("AssertionError: 'Missing token' != 'Invalid token'",
                     "assert 'Missing token' == 'Invalid token'",
                     'if token != None: raise ValueError',
                     'if token == None: raise ValueError'):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), text)

    def test_empty_values_are_unchanged(self):
        for text in ("{'token': '', 'password': 'None'}", "token=b'' next",
                     "os.environ.setdefault('TOKEN', '')"):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), text)

    def test_assignment_inside_string_keeps_sibling_fields(self):
        for end in ('', ' ', '  '):
            for quote in ("'", '"'):
                message = f'password={quote}child-secret{quote}{end}'
                data = {'message': message, 'b': 1, 'c': 'z'}
                expected = {**data, 'message':
                            message.replace('child-secret', MASK)}
                with self.subTest(message=message):
                    self.assertEqual(
                        json.loads(mask_secrets(json.dumps(data))), expected)
                    self.assertEqual(mask_secrets(repr(data)), repr(expected))

    def test_tuple_under_sensitive_key(self):
        data = {'TOKEN': ('child-one', 'child-two'), 'ok': True}
        expected = {'TOKEN': (MASK, MASK), 'ok': True}
        self.assertEqual(mask_secrets(repr(data)), repr(expected))

    def test_colored_assignment_in_subprocess_output(self):
        text = 'TOKEN=\x1b[32mchild-\x1b[0msecret\nTests passed.'
        self.assertEqual(mask_secrets(text), f'TOKEN={MASK}\nTests passed.')
        clean = '\x1b[32mTests passed.\x1b[0m'
        self.assertEqual(mask_secrets(clean), clean)

    def test_quoted_values_with_special_characters(self):
        cases = {
            'PASSWORD="abc\'def"': f'PASSWORD="{MASK}"',
            '{"PASSWORD": "abc\\"def"}': f'{{"PASSWORD": "{MASK}"}}',
            "{'PASSWORD': 'abc\\'def'}": f"{{'PASSWORD': '{MASK}'}}",
            "{'PASSWORD': \"abc'def\"}": f"{{'PASSWORD': \"{MASK}\"}}",
            'PASSWORD="a\\\\b" next': f'PASSWORD="{MASK}" next',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), expected)

    def test_unquoted_values(self):
        cases = {
            'PASSWORD=abc,def': f'PASSWORD={MASK}',
            'f(token=abc123), next': f'f(token={MASK}), next',
            'x password=abc,def other': f'x password={MASK} other',
            'x password=alpha&tail other': f'x password={MASK} other',
            'Token: Bearer opaque': f'Token: Bearer {MASK}',
            'Authorization: Basic dXNlcjpwYXNz': f'Authorization: Basic {MASK}',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), expected)

    def test_env_lines_are_masked_to_the_end_of_line(self):
        cases = {
            'PASSWORD=foo bar': f'PASSWORD={MASK}',
            'PASSWORD=alpha&tail-secret': f'PASSWORD={MASK}',
            '  export DB_PASSWORD=a b c  \nHOME=/root':
                f'  export DB_PASSWORD={MASK}  \nHOME=/root',
            'PASSWORD=foo bar\r\nnext': f'PASSWORD={MASK}\r\nnext',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), expected)

    def test_nested_escaped_json(self):
        # a secret that exists only in the child process, so the environment
        # of Syndicate can't mask it
        secret = 'example"trailing-secret\\end'
        text = json.dumps(json.dumps({'PASSWORD': secret, 'user': 'bob'}))
        masked = mask_secrets(text)
        for part in ('example', 'trailing-secret', 'end'):
            self.assertNotIn(part, masked)
        self.assertIn('bob', masked)

    def test_nested_json_preserves_fields_after_trailing_backslashes(self):
        for count in range(1, 4):
            with self.subTest(count=count):
                secret = 'example"tail' + '\\' * count
                data = {'PASSWORD': secret, 'user': 'bob'}
                masked = mask_secrets(json.dumps(json.dumps(data)))
                self.assertEqual(json.loads(json.loads(masked)),
                                 {'PASSWORD': MASK, 'user': 'bob'})

    def test_empty_value_does_not_mask_next_line(self):
        text = 'LTI_PARAMETERS_TOKEN=\nAWS_REGION=eu-west-1\nTOKEN:\nnext'
        self.assertEqual(mask_secrets(text), text)

    def test_presigned_url(self):
        text = ('url=https://b.s3.amazonaws.com/k?X-Amz-Security-Token='
                f'{SESSION_TOKEN}&X-Amz-Signature=abcdef0123&X-Amz-Expires=60')
        masked = mask_secrets(text)
        self.assertNotIn(SESSION_TOKEN, masked)
        self.assertNotIn('abcdef0123', masked)
        self.assertIn('X-Amz-Expires=60', masked)

    def test_presigned_url_inside_json_and_repr(self):
        url = 'https://example.org/k?X-Amz-Signature=child-signature'
        data = {'url': url, 'ok': True}
        expected = {'url': url.replace('child-signature', MASK), 'ok': True}
        for encode in (json.dumps, repr, lambda x: json.dumps(json.dumps(x)),
                       lambda x: json.dumps(x, separators=(',', ':'))):
            self.assertEqual(mask_secrets(encode(data)), encode(expected))

    def test_text_without_secrets_is_unchanged(self):
        text = ("test_handler (test_hello.TestHello) ... ok\n"
                "Resolving aws_secret_access_key from config\n"
                "{'token': None}, token=null, PWD=/home/user, "
                "AWS_WEB_IDENTITY_TOKEN_FILE=/var/run/token, "
                "commit 2fd4e1c67a2d28fced849ee1bb76e7391b93eb12 at 12:30:00")
        self.assertEqual(mask_secrets(text), text)

    def test_source_code_assignments(self):
        for text in ("os.environ['DB_PASSWORD'] = '{}'",
                     'headers["Authorization"] = "{}"',
                     "assert event['token'] == '{}'",
                     "token: str = '{}'",
                     "def f(token: Optional[str] = '{}', user='bob'):",
                     "token: str | None = '{}'",
                     "[('PATH', '/bin'), ('DB_PASSWORD', '{}'), ('A', 'b')]",
                     "os.environ.setdefault('DB_PASSWORD', '{}')"):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text.format('child-secret')),
                                 text.format(MASK))

    def test_source_code_continuation_literals(self):
        for value in ("b'child one two'", "r'child-one' 'child-two'",
                      "'child-one' + 'child-two'", '"child-one" "child-two"'):
            with self.subTest(value=value):
                masked = mask_secrets(f"set_value(password={value}, user='bob')")
                self.assertNotIn('child', masked)
                self.assertIn(MASK, masked)
                self.assertIn("user='bob'", masked)

    def test_annotation_like_text_does_not_expose_value(self):
        self.assertNotIn('child-', mask_secrets('password: child-secret = x'))

    def test_list_with_sensitive_name_is_not_a_subscript(self):
        for text in ("assert ['user', 'token'] == ['user', 'id']",
                     "assert ['token'] == ['session']",
                     "['token'] == ['session']"):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), text)

    def test_comparison_of_subscript_with_list_is_masked(self):
        for name in ("data['tokens']", "data['a']['tokens']",
                     "load()['tokens']"):
            with self.subTest(name=name):
                self.assertNotIn(
                    'child-', mask_secrets(f"assert {name} == ['child-one']"))

    def test_exception_messages_are_unchanged(self):
        for text in ('botocore.exceptions.NoCredentialsError: Unable to locate credentials',
                     'ExpiredTokenException: The security token is expired'):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), text)
        self.assertEqual(
            mask_secrets('InvalidTokenError: token=child-secret'),
            f'InvalidTokenError: token={MASK}')
        self.assertEqual(mask_secrets(f'InvalidTokenError: {JWT}'),
                         f'InvalidTokenError: {MASK}')

    def test_ssm_parameters(self):
        for name in ('db_password', '/app/dev/db_password', '/app/db/master'):
            data = {'Parameter': {'Name': name, 'Type': 'SecureString',
                                  'Value': 'child-secret', 'Version': 1}}
            expected = {'Parameter': {**data['Parameter'], 'Value': MASK}}
            with self.subTest(name=name):
                self.assertEqual(mask_secrets(repr(data)), repr(expected))
                text = json.dumps(data, indent=2)
                self.assertEqual(json.loads(mask_secrets(text)), expected)
                self.assertEqual(
                    json.loads(json.loads(mask_secrets(json.dumps(text)))),
                    expected)
        data = {'Name': '/app/region', 'Type': 'String', 'Value': 'eu-west-1'}
        self.assertEqual(mask_secrets(repr(data)), repr(data))

    def test_ssm_history_and_reordered_fields(self):
        public = {'Name': '/app/region', 'Type': 'String', 'Value': 'eu-west-1'}
        secure = {'Name': '/app/master', 'Type': 'SecureString',
                  'KeyId': 'alias/ssm', 'Description': 'Build {id}',
                  'Metadata': public, 'Value': 'child-secret', 'Version': 2}
        for item in (secure, dict(reversed(secure.items()))):
            data = {'Parameters': [public, item, public]}
            expected = {'Parameters': [public, {**item, 'Value': MASK}, public]}
            self.assertEqual(mask_secrets(repr(data)), repr(expected))
            self.assertEqual(json.loads(mask_secrets(json.dumps(data))), expected)

    def test_name_and_value_of_different_records_are_unchanged(self):
        for text in ("name='auth_token'\nother\nvalue='hello'",
                     "    name = 'auth_token'\n    value = 'hello'",
                     "E    {...\nE\n\nt.py:1: Error\n  name='auth_token'\n"
                     "\n  value='hello'",
                     "see (docs\nname='auth_token'\ntest_b\n  value='hello'"):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), text)
        text = '"name": "DB_PASSWORD", "value": "child-secret"'
        self.assertNotIn('child-', mask_secrets(text))

    def test_ssm_keyword_arguments_in_traceback(self):
        call = ("client.put_parameter(Name='/app/db', Value='child-ssm', "
                "Type='SecureString')\n"
                "dict(Name='region', Value='eu-west-1')")
        self.assertEqual(mask_secrets(call), call.replace('child-ssm', MASK))

    def test_name_value_objects(self):
        for name, value in (('name', 'value'), ('Name', 'Value'),
                            ('ParameterKey', 'ParameterValue')):
            data = [{name: 'DB_PASSWORD', value: 'child-secret'},
                    {name: 'APP', value: 'demo'}]
            expected = [{name: 'DB_PASSWORD', value: MASK}, data[1]]
            with self.subTest(name=name):
                self.assertEqual(mask_secrets(repr(data)), repr(expected))
                for indent in (None, 2):
                    text = json.dumps(data, indent=indent)
                    self.assertEqual(json.loads(mask_secrets(text)), expected)
                    self.assertEqual(
                        json.loads(json.loads(mask_secrets(json.dumps(text)))),
                        expected)

    def test_test_ids_and_source_locations_are_unchanged(self):
        text = ('tests/test_token.py::test_expired PASSED [ 50%]\n'
                'tests/test_a.py::TestToken::test_expired FAILED\n'
                'tests/test_token.py:12: AssertionError\n'
                'tests/test_token.py: 2 warnings\n'
                'FAILED tests/test_token.py::test_expired - KeyError')
        self.assertEqual(mask_secrets(text), text)


class TestStandaloneMasking(MaskSecretsTestBase):

    def test_private_keys(self):
        for kind in ('', 'RSA ', 'EC ', 'OPENSSH ', 'ENCRYPTED '):
            pem = (f'-----BEGIN {kind}PRIVATE KEY-----\n'
                   'MIIEchildbody1\nMIIEchildbody2\n'
                   f'-----END {kind}PRIVATE KEY-----')
            with self.subTest(kind=kind):
                self.assertEqual(
                    mask_secrets(f'DB_PRIVATE_KEY={pem}\nHOME=/root'),
                    f'DB_PRIVATE_KEY={MASK}\nHOME=/root')
                self.assertEqual(mask_secrets(f'pem {pem} end'),
                                 f'pem {MASK} end')
                self.assertEqual(mask_secrets(repr({'pem': pem})),
                                 repr({'pem': MASK}))

    def test_truncated_private_key(self):
        text = ('-----BEGIN PRIVATE KEY-----\n' + 'childbody' * 7 +
                '\ntest_2 ... FAILED')
        self.assertEqual(mask_secrets(text), f'{MASK}\ntest_2 ... FAILED')
        text = ('-----BEGIN PRIVATE KEY-----\n' + 'a' * 64 +
                '\nZHVtbXk=\ntest_2 ... FAILED')
        self.assertEqual(mask_secrets(text), f'{MASK}\ntest_2 ... FAILED')

    def test_public_certificate_is_unchanged(self):
        text = '-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----'
        self.assertEqual(mask_secrets(text), text)

    def test_placeholder_credentials_do_not_mask_text(self):
        text = 'test_handler (tests.test_hello.T) ... ok\ntesting 1 test'
        for value in ('test', 'testing'):
            os.environ.update(AWS_ACCESS_KEY_ID=value,
                              AWS_SECRET_ACCESS_KEY=value)
            with self.subTest(value=value):
                self.assertEqual(mask_secrets(text), text)

    def test_short_env_value_is_masked_only_as_a_word(self):
        os.environ['LTI_PARAMETERS_TOKEN'] = 'hand'
        self.assertEqual(mask_secrets('handler hand (hand)'),
                         f'handler {MASK} ({MASK})')

    def test_env_value_with_normalized_line_breaks(self):
        # subprocess.run(text=True) turns \r\n of the output into \n
        os.environ['DB_PASSWORD'] = 'line-one\r\nline-two'
        self.assertEqual(mask_secrets('v line-one\nline-two end'),
                         f'v {MASK} end')

    def test_escaped_env_values(self):
        for secret in ('pa\\ss"wo\'rd1', 'line-one\nline-two',
                       'line-one\r\nline-two', 'p\u00e4ssw\u00f6rd1'):
            os.environ['DB_PASSWORD'] = secret
            data = {'x': secret}
            encoded = json.dumps(data)
            with self.subTest(secret=secret):
                self.assertEqual(mask_secrets(f'v {secret} end'),
                                 f'v {MASK} end')
                self.assertEqual(mask_secrets(repr(data)).replace('"', "'"),
                                 repr({'x': MASK}))
                self.assertEqual(json.loads(mask_secrets(encoded)),
                                 {'x': MASK})
                self.assertEqual(
                    json.loads(json.loads(mask_secrets(json.dumps(encoded)))),
                    {'x': MASK})

    def test_standalone_patterns(self):
        text = (f'key {ACCESS_KEY_ID} token {SESSION_TOKEN} '
                f'Authorization header Bearer {JWT}')
        self.assert_no_secrets(mask_secrets(text),
                               (ACCESS_KEY_ID, SESSION_TOKEN, JWT))

    def test_jwts_with_any_json_encoding(self):
        headers = ('{"alg":"HS256","typ":"JWT"}', '{ "alg": "none" }',
                   '{"typ":"JWT","alg":"RS256"}')
        payloads = ('{"sub":"alice"}', '{ "sub": "alice" }', '{}')
        for header in headers:
            for payload in payloads:
                for signature in ('c2lnbmF0dXJl', ''):
                    token = make_jwt(header, payload, signature)
                    with self.subTest(token=token):
                        self.assertEqual(mask_secrets(f'jwt {token} end'),
                                         f'jwt {MASK} end')

    def test_jwe_is_masked(self):
        token = make_jwt('{"alg":"RSA-OAEP","enc":"A256GCM"}', '{}') + \
            '.aXY.dGFn'
        self.assertEqual(mask_secrets(f'jwe {token}.'), f'jwe {MASK}.')

    def test_direct_jwe_has_an_empty_encrypted_key(self):
        header = b64url('{"alg":"dir","enc":"A256GCM","typ":"JWT"}')
        token = f'{header}..aXY.Y2lwaGVy.dGFn'
        self.assertEqual(mask_secrets(f'jwt {token}.'), f'jwt {MASK}.')
        other = b64url('{"alg":"HS256"}') + '..aXY.Y2lwaGVy.dGFn'
        self.assertEqual(mask_secrets(other), other)

    def test_dotted_names_are_not_jwts(self):
        text = ('syndicate.core.helper.build_path '
                'my-very-long-host-name.example.com.local '
                + make_jwt('{"typ":"JWT"}', '{}'))  # no alg: not a JWT
        self.assertEqual(mask_secrets(text), text)

    def test_basic_in_text_is_not_masked(self):
        text = 'Basic configuration complete'
        self.assertEqual(mask_secrets(text), text)
        self.assertEqual(mask_secrets('Bearer authentication is on'),
                         'Bearer authentication is on')

    def test_standalone_env_values(self):
        # print(os.environ['AWS_SECRET_ACCESS_KEY']) in a student's handler
        os.environ.update(SANDBOX_ENV)
        text = f'{SECRET_KEY}\n{LTI_TOKEN}\nkey={SECRET_KEY}x'
        self.assert_no_secrets(mask_secrets(text))

    def test_short_values_of_known_vars(self):
        os.environ['LTI_PARAMETERS_TOKEN'] = 'abc1234'
        os.environ['OTHER_TOKEN'] = 'abc5678'
        self.assertEqual(mask_secrets('raw abc1234 abc5678'),
                         f'raw {MASK} abc5678')
        os.environ['LTI_PARAMETERS_TOKEN'] = 'abc'  # too short to mask
        self.assertEqual(mask_secrets('abc'), 'abc')

    def test_env_values_of_other_sensitive_vars(self):
        os.environ.update({'DB_PASSWORD': 'Sup3r-Secr3t!',
                           'SHORT_TOKEN': 'abc',
                           'APP_NAME': 'my-application'})
        masked = mask_secrets('Sup3r-Secr3t! abc my-application')
        self.assertEqual(masked, f'{MASK} abc my-application')

    def test_multiple_mixed_secrets_in_one_message(self):
        os.environ.update(SANDBOX_ENV)
        text = (f"creds {{'AccessKeyId': '{ACCESS_KEY_ID}', "
                f'"SecretAccessKey": "{SECRET_KEY}"}}, raw {LTI_TOKEN}, '
                f'SESSION={SESSION_TOKEN} jwt={JWT} done')
        masked = mask_secrets(text)
        self.assert_no_secrets(masked)
        self.assertTrue(masked.startswith('creds {'))
        self.assertTrue(masked.endswith(' done'))


class TestPerformance(MaskSecretsTestBase):

    @staticmethod
    def measure(text):
        times = []
        for _ in range(3):
            start = time.perf_counter()
            mask_secrets(text)
            times.append(time.perf_counter() - start)
        return statistics.median(times)

    def test_time_grows_linearly(self):
        # a quadratic scan takes about 16 times longer on a 4 times longer
        # input, a linear one about 4 times
        inputs = {
            'repeated name': lambda n: 'token' * (n // 5),
            'assignments on one line': lambda n:
                'log ' + 'LTI_PARAMETERS_TOKEN=synthetic-value ' * (n // 10),
            'nested arrays': lambda n: 'TOKEN=' + '[' * n + '1' + ']' * n,
            'names and spaces': lambda n: 'token ' * (n // 6),
            'long name': lambda n: 'a' * n,
            'commas after a value': lambda n: 'x token=x' + ',' * n + 'end',
            'letters and commas': lambda n: 'x token=' + 'a,' * (n // 2),
            'unterminated quote': lambda n: "PASSWORD='" + 'a' * n,
            'unterminated escaped quote':
                lambda n: 'PASSWORD=\\"' + 'a' * n,
            'escaped quotes': lambda n: 'TOKEN=\\"' * (n // 9),
            'jwt candidates': lambda n: 'eyJ' + 'a' * n + '.b.c',
            'private key headers':
                lambda n: '-----BEGIN PRIVATE KEY-----\n' * (n // 28),
            'unterminated private key': lambda n:
                '-----BEGIN PRIVATE KEY-----\n' + ('a' * 64 + '\n') * (n // 65),
            'backslashes': lambda n: '\\' * n,
            'private key and backslashes':
                lambda n: '-----BEGIN PRIVATE KEY-----' + '\\' * n,
            'pytest assertions': lambda n: "".join(
                f"> assert token == 'a'\nE x{i}\n" for i in range(n // 60)
            ) + "".join(f'FAILED t - x{i}...\n' for i in range(n // 60)),
            'parameter lines': lambda n: "name='token'\n" * (n // 13),
            'joined literals': lambda n: 'token=' + "'a' " * (n // 4),
            'tuples': lambda n: "('TOKEN', " * (n // 10),
            'name objects': lambda n: '"name": "TOKEN", ' * (n // 17),
            'annotations': lambda n: 'token: str[a' * (n // 12),
            'dotted parts': lambda n: 'abcdefghijklmnop.' * (n // 17),
        }
        for name, make_text in inputs.items():
            with self.subTest(name):
                small = self.measure(make_text(20000))
                large = self.measure(make_text(80000))
                self.assertLess(large, 0.5)
                self.assertLess(large, small * 8 + 0.005)


class TestFormatters(MaskSecretsTestBase):

    def test_source_location_and_cached_diagnostics(self):
        record = logging.LogRecord(
            'syndicate', logging.INFO, 'secret_masker.py', 42,
            'TOKEN=child-message', (), None, func='my_func')
        record.exc_text = 'ValueError: PASSWORD=child-error'
        record.stack_info = 'Stack trace: TOKEN=child-stack'
        output = SecretMaskingFormatter(LOG_FORMAT_FOR_FILE).format(record)
        self.assertIn('secret_masker.py:42:my_func LOG: TOKEN=****', output)
        self.assertIn('ValueError: PASSWORD=****', output)
        self.assertIn('Stack trace: TOKEN=****', output)
        self.assertNotIn('child-', output)
        self.assertIn('child-error', record.exc_text)
        self.assertIn('child-stack', record.stack_info)

    def test_child_only_container_values_are_masked(self):
        record = make_record('%s', (json.dumps({
            'TOKEN': {'value': 'child-opaque'},
            'secret': ['child-one', 'child-two'], 'ok': True,
        }),))
        for formatter in (SecretMaskingFormatter(LOG_FORMAT_FOR_FILE),
                          ConsoleLogFormatter()):
            with self.subTest(formatter=type(formatter).__name__):
                output = formatter.format(record)
                self.assertNotIn('child-', output)
                self.assertIn('"ok": true', output)
                self.assertIn(MASK, output)

    def test_sts_debug_response_masks_child_credentials(self):
        # Botocore logs the response body as bytes before parsing it.
        body = (b'<AssumeRoleResponse><AssumeRoleResult><Credentials>'
                b'<AccessKeyId>child-id</AccessKeyId>'
                b'<SecretAccessKey>child-key</SecretAccessKey>'
                b'<SessionToken>child-token</SessionToken>'
                b'<Expiration>2026-12-21T12:00:00Z</Expiration>'
                b'</Credentials></AssumeRoleResult></AssumeRoleResponse>')
        record = make_record('Response body:\n%s', (body,))
        for formatter in (SecretMaskingFormatter(LOG_FORMAT_FOR_FILE),
                          ConsoleLogFormatter()):
            with self.subTest(formatter=type(formatter).__name__):
                output = formatter.format(record)
                self.assertNotIn('child-', output)
                for tag in ('AccessKeyId', 'SecretAccessKey', 'SessionToken'):
                    self.assertIn(f'<{tag}>{MASK}</{tag}>', output)
                self.assertIn('<Expiration>2026-12-21T12:00:00Z', output)

    def test_first_env_line_is_masked_before_log_prefix_is_added(self):
        message = 'PASSWORD=foo tail-secret\nPASSWORD=foo tail-secret\nok'
        record = make_record('%s', (message,))
        for formatter in (SecretMaskingFormatter(LOG_FORMAT_FOR_FILE),
                          ConsoleLogFormatter()):
            with self.subTest(formatter=type(formatter).__name__):
                output = formatter.format(record)
                self.assertIn(f'PASSWORD={MASK}\nPASSWORD={MASK}\nok', output)
                self.assertEqual(record.getMessage(), message)

    def test_file_formatter_masks_message_and_traceback(self):
        formatter = SecretMaskingFormatter(fmt='%(message)s')
        try:
            raise ValueError(f'AWS_SESSION_TOKEN={SESSION_TOKEN}')
        except ValueError:
            exc_info = sys.exc_info()
        record = make_record('env: %s', ({'LTI_PARAMETERS_TOKEN': LTI_TOKEN},),
                             exc_info=exc_info)
        output = formatter.format(record)
        self.assertNotIn(LTI_TOKEN, output)
        self.assertNotIn(SESSION_TOKEN, output)
        self.assertIn('ValueError', output)

    def test_console_formatter_keeps_color_reset(self):
        formatter = ConsoleLogFormatter()
        output = formatter.format(make_record(f'PASSWORD={LTI_TOKEN}'))
        self.assertEqual(
            output,
            f'{ConsoleLogFormatter.red}[ERROR] PASSWORD={MASK}'
            f'{ConsoleLogFormatter.reset}')

    def test_console_formatter_custom_level_has_no_color(self):
        formatter = ConsoleLogFormatter()
        output = formatter.format(make_record('hello', level=25))
        self.assertEqual(output, '[Level 25] hello')


if __name__ == '__main__':
    unittest.main()

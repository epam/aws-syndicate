import logging
import os
import sys
import time
import unittest
from unittest import mock

from syndicate.commons.log_helper import (
    ConsoleLogFormatter, SecretMaskingFormatter,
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
            'PASSWORD=abc,def other': f'PASSWORD={MASK} other',
            'f(token=abc123), next': f'f(token={MASK}), next',
            'Token: Bearer opaque': f'Token: Bearer {MASK}',
            'Authorization: Basic dXNlcjpwYXNz': f'Authorization: Basic {MASK}',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text), expected)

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

    def test_text_without_secrets_is_unchanged(self):
        text = ("test_handler (test_hello.TestHello) ... ok\n"
                "Resolving aws_secret_access_key from config\n"
                "{'token': None}, token=null, PWD=/home/user, "
                "AWS_WEB_IDENTITY_TOKEN_FILE=/var/run/token, "
                "commit 2fd4e1c67a2d28fced849ee1bb76e7391b93eb12 at 12:30:00")
        self.assertEqual(mask_secrets(text), text)


class TestStandaloneMasking(MaskSecretsTestBase):

    def test_standalone_patterns(self):
        text = (f'key {ACCESS_KEY_ID} token {SESSION_TOKEN} '
                f'Authorization header Bearer {JWT}')
        self.assert_no_secrets(mask_secrets(text),
                               (ACCESS_KEY_ID, SESSION_TOKEN, JWT))

    def test_short_jwt(self):
        short_jwt = 'eyJhbGciOiJub25lIn0.eyJ9.'
        self.assertEqual(mask_secrets(f'jwt {short_jwt} end'),
                         f'jwt {MASK} end')

    def test_standalone_env_values(self):
        # print(os.environ['AWS_SECRET_ACCESS_KEY']) in a student's handler
        os.environ.update(SANDBOX_ENV)
        text = f'{SECRET_KEY}\n{LTI_TOKEN}\nkey={SECRET_KEY}x'
        self.assert_no_secrets(mask_secrets(text))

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

    def test_time_grows_linearly(self):
        inputs = [
            'token ' * 5000,
            'token' * 5000,
            'a' * 30000,
            'token=' + 'a,' * 10000,
            "PASSWORD='" + 'a' * 30000,
            'eyJ' + 'a' * 30000,
        ]
        for text in inputs:
            with self.subTest(text=text[:20]):
                start = time.perf_counter()
                mask_secrets(text)
                self.assertLess(time.perf_counter() - start, 0.5)


class TestFormatters(MaskSecretsTestBase):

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

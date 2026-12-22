"""Tests of the separate regular expressions of the secret masker.

The behavior of the masker as a whole is tested in test_secret_masker.py.
"""
import re
import unittest

from syndicate.commons import secret_masker

BEGIN = '-----BEGIN PRIVATE KEY-----'
END = '-----END PRIVATE KEY-----'
KEY_ID = 'ASIAZ3EXAMPLE7QWERTY'
BODY = 'a' * 64

# pattern: (method, {text: the expected match, None if there is no match})
CASES = {
    '_TUPLE_RE': ('search', {
        "('TOKEN', 'x')": "('TOKEN', ",
        "f( \"TOKEN\" , 'x')": '( "TOKEN" , ',
        "(\\'TOKEN\\', \\'x\\')": "(\\'TOKEN\\', ",
        "('TOKEN','x')": "('TOKEN',",
        "['TOKEN', 'x']": None,
        "('', 'x')": None,
        "('TOKEN')": None,
        "('TOKEN\", 'x')": None,
    }),
    '_PRIVATE_KEY_RE': ('search', {
        f'k {BEGIN}\nabc\n{END} end': f'{BEGIN}\nabc\n{END}',
        f'{BEGIN}\\nabc\\n{END}': f'{BEGIN}\\nabc\\n{END}',
        '-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----':
            '-----BEGIN RSA PRIVATE KEY-----\nabc\n'
            '-----END RSA PRIVATE KEY-----',
        f'{BEGIN}\n{BODY}\ntest_2 ok': f'{BEGIN}\n{BODY}',
        f'{BEGIN}\n{BODY}\nZHVtbXk=\ntest_2': f'{BEGIN}\n{BODY}\nZHVtbXk=',
        f'{BEGIN}\n{BODY}\n{BEGIN}\nabc\n{END}': f'{BEGIN}\n{BODY}',
        # base64 can contain "+" and "/"
        f'{BEGIN}\n{"a+b/" * 16}\nab+/cd==':
            f'{BEGIN}\n{"a+b/" * 16}\nab+/cd==',
        f'{BEGIN}\nZHVtbXk=': f'{BEGIN}\nZHVtbXk=',
        BEGIN: BEGIN,
        # ordinary text after a truncated key
        f'{BEGIN}\nconnection lost': BEGIN,
        f'{BEGIN}\nname=next': BEGIN,
        '-----BEGIN PUBLIC KEY-----\nabc': None,
        '-----BEGIN CERTIFICATE-----\nabc': None,
    }),
    '_CONTAINER_START_RE': ('match', {
        '{': '', ' \n [1]': ' \n ', '(1, 2)': '', 'x{': None, '"{': None,
    }),
    '_FIELD_SEPARATOR_RE': ('match', {
        ': 1': ':', ' \n : 1': ' \n :', ', 1': None, '= 1': None,
    }),
    '_CONTAINER_CONTINUATION_RE': ('match', {
        "  'a': 1": "  '", '}': '}', "E       'a'": "E       '",
        "E   -  'a'": "E   -  '", "+ 'a'": "+ '", '  123,': '  123',
        '1,': '1', '1e+5,': '1e+5', '[]': '[',
        '  null': '  null', '[1, 2]': '[', '[INFO] next': None,
        '2 failed': None, 'test_2 ... ok': None, 'ERROR: x': None,
        'nullable': None,
    }),
    '_STS_ELEMENT_RE': ('search', {
        '<a><SessionToken>x</SessionToken></a>':
            '<SessionToken>x</SessionToken>',
        '<SecretAccessKey>x</SecretAccessKey>':
            '<SecretAccessKey>x</SecretAccessKey>',
        '<AccessKeyId>x</SessionToken>': None,
        '<AccessKeyId></AccessKeyId>': None,
        '<Expiration>x</Expiration>': None,
    }),
    '_LINE_START_RE': ('match', {
        'A=1': '', '  A=1': '  ', '\texport  A=1': '\texport  ',
        'exported=1': '',
    }),
    '_QUOTED_VALUE_RE': ('match', {
        "'a' 'b'": "'a'", '"a\'b" c': '"a\'b"', "'a\\'b' c": "'a\\'b'",
        "'a\\\\' c'": "'a\\\\'", "'' x": "''",
        '\\"a\\" \\"b\\"': '\\"a\\"',
        '\\"a\\\\\\"b\\" c': '\\"a\\\\\\"b\\"',
        '\\"a\\\\\\\\\\" c': '\\"a\\\\\\\\\\"',
        '"" x': '""', '\\"\\" x': '\\"\\"',
        "'a": None, "'a\nb'": None, "'a\"": None, "x'a'": None,
    }),
    '_LITERAL_PREFIX_RE': ('match', {
        "'a'": '', "b'a'": 'b', 'Rb"a"': 'Rb', "f\\'a": 'f',
        "x'a'": None, 'b a': None, "bb'a'": None,
    }),
    '_LITERAL_JOIN_RE': ('match', {
        "  'b'": '  ', " + 'b'": ' + ', "+'b'": '+',
        "'b'": None, "\n'b'": None, ", 'b'": None,
    }),
    '_ASSERT_RE': ('match', {
        '  assert x': '  assert', 'assert(x)': 'assert',
        'assertEqual(x)': None, 'if assert': None,
    }),
    '_SCHEME_RE': ('match', {
        'Bearer abc': 'Bearer ', 'basic\tabc': 'basic\t',
        'Bearer': None, 'Digest abc': None,
    }),
    '_LINE_VALUE_RE': ('match', {
        'a b&c\nd': 'a b&c', 'a\r\nb': 'a', 'a\x1b[0m': 'a', '\na': None,
    }),
    '_URL_VALUE_RE': ('match', {
        'abc&d=1': 'abc', 'abc#top': 'abc', 'abc" x': 'abc',
        "abc', 'x'": 'abc', "abc'": 'abc', "a'b&c": "a'b",
        'abc\\", x': 'abc', 'a%2Fb+c= x': 'a%2Fb+c=', '&a': None,
    }),
    '_TEXT_VALUE_RE': ('match', {
        'a,b c': 'a,b', 'a&b': 'a&b', 'a\x1b[0m': 'a', ' a': None,
    }),
    '_ANSI_COLOR_RE': ('search', {
        'a\x1b[31mb': '\x1b[31m', '\x1b[0;38m': '\x1b[0;38m',
        '\x1b[m': '\x1b[m', '\x1b[2K': None, '[31m': None,
    }),
    '_JWT_CANDIDATE_RE': ('search', {
        f'jwt {"a" * 14}.b.c end': f'{"a" * 14}.b.c',
        f'{"a" * 14}.b.': f'{"a" * 14}.b.',
        f'{"a" * 14}.b.c.d.e': f'{"a" * 14}.b.c.d.e',
        f'{"a" * 14}..b.c.d': f'{"a" * 14}..b.c.d',
        f'{"a" * 14}.b.c..e': f'{"a" * 14}.b.c..e',
        f'{"a" * 14}..b.c.': None,
        f'{"a" * 13}.b.c': None,
        f'{"a" * 14}.b': None,
        f'{"a" * 14}..b.c': None,
    }),
}

# text: (name, operator), None if there is no match
KEY_CASES = {
    'TOKEN=x': ('TOKEN', '='),
    'export TOKEN=x': ('TOKEN', '='),
    'token : x': ('token', ':'),
    'token == x': ('token', '=='),
    'token != x': ('token', '!='),
    "{'TOKEN': 'x'}": ('TOKEN', ':'),
    '{\\"TOKEN\\": \\"x\\"}': ('TOKEN', ':'),
    "d['TOKEN'] = 'x'": ('TOKEN', '='),
    'token: str = x': ('token', '='),
    'token: Optional[str] = x': ('token', '='),
    'token: str | None = x': ('token', '='),
    'token:str=x': ('token', '='),
    'token: str|None = x': ('token', '='),
    'token: some words = x': ('token', ':'),
    'X-Amz-Signature=x': ('X-Amz-Signature', '='),
    'test_token.py::test_x': None,
    'token\n= x': None,
    'token x': None,
    '= x': None,
}

STANDALONE_CASES = (
    {f'key {KEY_ID} end': KEY_ID, f'{KEY_ID}.': KEY_ID,
     'AKIA' + 'A' * 16: 'AKIA' + 'A' * 16,
     f'{KEY_ID}A': None, f'X{KEY_ID}': None, KEY_ID[:-1]: None,
     KEY_ID.lower(): None},
    {'IQoJb3JpZ2luX2Vj' + 'a' * 20 + ' end': 'IQoJb3JpZ2luX2Vj' + 'a' * 20,
     'FwoGZXIvYXdz' + 'a' * 20: 'FwoGZXIvYXdz' + 'a' * 20,
     'FQoGZXIvYXdz' + 'a' * 20: 'FQoGZXIvYXdz' + 'a' * 20,
     'IQoJb3JpZ2luX2Vj' + 'a' * 19: None, 'a' * 60: None},
    {'x Bearer ' + 'a' * 16 + ', y': 'Bearer ' + 'a' * 16,
     'Bearer ' + 'a' * 15: None, 'bearer ' + 'a' * 16: None,
     'Bearer authentication is on': None},
)


class TestPatterns(unittest.TestCase):

    def check(self, pattern, method, cases):
        for text, expected in cases.items():
            with self.subTest(pattern=pattern.pattern[:40], text=text):
                match = getattr(pattern, method)(text)
                self.assertEqual(match and match.group(0), expected)

    def test_matches(self):
        for name, (method, cases) in CASES.items():
            with self.subTest(name=name):
                self.check(getattr(secret_masker, name), method, cases)

    def test_standalone_patterns(self):
        patterns = [item[0] for item in secret_masker._STANDALONE_PATTERNS]
        self.assertEqual(len(patterns), len(STANDALONE_CASES))
        for pattern, cases in zip(patterns, STANDALONE_CASES):
            self.check(pattern, 'search', cases)

    def test_key(self):
        for text, expected in KEY_CASES.items():
            with self.subTest(text=text):
                match = secret_masker._KEY_RE.search(text)
                self.assertEqual(
                    match and (match['key'], match['operator']), expected)

    def test_key_match_ends_at_the_value(self):
        for text in ('TOKEN=VALUE', "'TOKEN' : VALUE", "d['TOKEN'] == VALUE",
                     'token: str = VALUE', 'token != VALUE'):
            with self.subTest(text=text):
                match = secret_masker._KEY_RE.search(text)
                self.assertEqual(text[match.end():], 'VALUE')

    def test_key_subscript(self):
        search = secret_masker._KEY_RE.search
        self.assertIsNotNone(search("d['TOKEN'] = 1")['subscript'])
        self.assertIsNone(search("{'TOKEN': 1}")['subscript'])

    def test_quoted_value_groups(self):
        for text, group in (('\\"a\\"', 'ev'), ('"a"', 'dv'), ("'a'", 'sv')):
            with self.subTest(text=text):
                match = secret_masker._QUOTED_VALUE_RE.match(text)
                self.assertEqual(match[group], 'a')

    def test_parameter_fields(self):
        def tokens(text):
            return [match['field'] or match['argument'] or match[0]
                    for match in
                    secret_masker._PARAMETER_FIELD_RE.finditer(text)]

        self.assertEqual(tokens("{'Name': 1, \\\"Value\\\": 2}"),
                         ['{', 'Name', 'Value', '}'])
        self.assertEqual(tokens('put(Name=1, Value = 2)'),
                         ['(', 'Name', 'Value', ')'])
        self.assertEqual(tokens("{'Name':1}"), ['{', 'Name', '}'])
        self.assertEqual(tokens("{'': 1}"), ['{', '}'])
        self.assertEqual(tokens('name == 1'), [])

    def test_parameter_record_boundary(self):
        search = secret_masker._PARAMETER_FIELD_RE.search
        for text, expected in (('\n\n', True), ('\n\r\n', True),
                               ('\ntest_2', True), ('\n====', True),
                               ('\n  x', False), ('\n}', False)):
            with self.subTest(text=text):
                self.assertEqual(search(text)['boundary'] is not None,
                                 expected)

    def test_every_pattern_is_tested(self):
        patterns = {name for name, value in vars(secret_masker).items()
                    if isinstance(value, re.Pattern)}
        self.assertEqual(
            patterns, {*CASES, '_KEY_RE', '_PARAMETER_FIELD_RE'})


if __name__ == '__main__':
    unittest.main()

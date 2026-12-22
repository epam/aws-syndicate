"""
    Copyright 2018 EPAM Systems, Inc.

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""
import base64
import binascii
import bisect
import json
import os
import re

MASK = '****'

# Environment variables whose values are always masked, wherever the values
# appear in a log, even without the variable name
KNOWN_SENSITIVE_ENV_VARS = (
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    'AWS_SECURITY_TOKEN',
    'LTI_PARAMETERS_TOKEN',
)
# Shorter values are too likely to occur in ordinary text. Values of the known
# variables above are masked from a shorter length than values of other
# variables with a sensitive name.
_MIN_KNOWN_ENV_VALUE_LENGTH = 4
_MIN_ENV_VALUE_LENGTH = 8
# Fake credentials used with moto and LocalStack. They are not secret, and
# masking such words everywhere makes test results unreadable.
_PLACEHOLDER_ENV_VALUES = (
    'test', 'testing', 'dummy', 'fake', 'mock', 'example', 'localstack',
    'none', 'null',
)

# Names of variables and fields whose values are secret, for example
# LTI_PARAMETERS_TOKEN, AWS_SECRET_ACCESS_KEY, SessionToken, db_password,
# X-Amz-Security-Token, Authorization
_SENSITIVE_NAME_PARTS = (
    'secret', 'password', 'passwd', 'token', 'credential', 'signature',
    'authorization',
    'privatekey', 'private_key', 'private-key',
    'apikey', 'api_key', 'api-key',
    'accesskey', 'access_key', 'access-key',
)
# Variables that hold a location of a secret, not the secret itself
_NOT_SECRET_NAME_SUFFIXES = ('_file', '_path', '_dir')

# A name followed by a separator on the same line: NAME=, NAME:, 'NAME':,
# "NAME"=, \"NAME\":, ['NAME'] =, NAME: str =. A double colon is not a
# separator: it is a part of a pytest test ID. The lookbehind makes the scan
# start only at the beginning of a name, which keeps it linear.
_KEY_RE = re.compile(
    r'(?<![\w.\-])(?P<key>[\w.\-]+)'
    r'(?:(?P<quote>\\?[\'"])(?P<subscript>[ \t]*\])?'
    # Only known types: in "password: some words = x" the value is not "x"
    r'|[ \t]*:[ \t]*(?:typing\.)?(?:str|bytes|dict|list|Any|Dict|List|Optional)'
    r'(?:\[[\w., \[\]]{1,60}\])?(?:[ \t]*\|[ \t]*None)?[ \t]*(?==(?!=)))?'
    r'[ \t]*(?P<operator>[!=]=|=|:(?!:))[ \t]*'
)
# A location in a source file, such as tests/test_token.py:12
_SOURCE_FILE_SUFFIXES = ('.py', '.java', '.js', '.ts', '.cs')
# An exception before its message, such as NoCredentialsError: Unable to ...
_EXCEPTION_SUFFIXES = ('Error', 'Exception')

# What precedes the value in ('NAME', 'value'), such as an item of
# os.environ.items() or arguments of os.environ.setdefault()
_TUPLE_RE = re.compile(
    r'\(\s*(?P<q>\\?[\'"])(?P<key>[\w.\-]+)(?P=q)\s*,\s*'
)
# Parameter records in JSON, escaped JSON, repr and Python keyword arguments
# shown by a test runner in lines such as put_parameter(Name=..., Value=...).
# A blank line or a word at the start of a line ends a record: the output can
# contain brackets that are never closed.
_PARAMETER_FIELD_RE = re.compile(
    r'[{}()]|(?P<boundary>\n(?=\r?\n|[\w=]{2}))|\n'
    r'|(?P<q>\\?[\'"])(?P<field>[\w.-]+)(?P=q)\s*:\s*'
    r'|\b(?P<argument>[\w]+)[ \t]*=(?!=)[ \t]*'
)

# A PEM private key, with real or escaped line breaks. Without the END line,
# as in truncated output, only the lines that look like base64 are masked.
_PEM_BEGIN = r'-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----'
_PRIVATE_KEY_RE = re.compile(
    _PEM_BEGIN +
    r'(?:(?:(?!-----BEGIN )[\s\S]){0,20000}?'
    r'-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----'
    r'|(?:(?:\s|\\+[nr])+[A-Za-z0-9+/=]{16,})*'
    # A short padded final base64 line can occur before the missing END.
    r'(?:(?:\s|\\+[nr])+[A-Za-z0-9+/]{2,14}={1,2}(?=$|\\+[nr]|[\r\n]))?)'
)
_CLOSING_DELIMITER = {'{': '}', '[': ']', '(': ')'}
_CONTAINER_START_RE = re.compile(r'\s*(?=[{\[(])')
_FIELD_SEPARATOR_RE = re.compile(r'\s*:')
# A test failure may truncate a repr mid-container. Only continue across a
# line break when the next line looks like part of a JSON or Python value.
_CONTAINER_CONTINUATION_RE = re.compile(
    # Pytest prefixes traceback lines with E and diff entries with + or -.
    r'(?:E(?=[ \t]))?[ \t]*(?:[+-][ \t]+)?'
    r'(?:[{}()\],:\'"\r\n]|\\["\']|\[(?![A-Z]+\])'
    r'|-?\d[\d.eE+-]*(?=[ \t]*(?:[,\]})\r\n]|$))'
    r'|(?:true|false|null|True|False|None)\b)'
)

# Botocore debug logs can contain the raw XML response from STS.
_STS_ELEMENT_RE = re.compile(
    r'<(?P<tag>AccessKeyId|SecretAccessKey|SessionToken)>[^<]+</(?P=tag)>'
)

# What can precede the name of an environment line: NAME=value, export NAME=
_LINE_START_RE = re.compile(r'[ \t]*(?:export[ \t]+)?')

# Quoted values
_QUOTED_VALUE_RE = re.compile(
    # In twice-encoded JSON each literal backslash becomes four. A closing
    # quote adds one backslash to that run, an embedded quote adds three.
    r'(?P<eq>\\[\'"])(?P<ev>[^\n]*?(?<!\\)(?:\\{4})*)(?P=eq)'
    r'|"(?P<dv>(?:[^"\\\n]|\\.)*)"'   # "value"
    r"|'(?P<sv>(?:[^'\\\n]|\\.)*)'"   # 'value'
)
# Python traceback source can contain byte strings and adjacent literals.
_LITERAL_PREFIX_RE = re.compile(
    r"""(?:br|rb|fr|rf|[bruf])?(?=['"\\])""", re.IGNORECASE
)
_ASSERT_RE = re.compile(r'\s*assert\b')
_LITERAL_JOIN_RE = re.compile(r'[ \t]*(?P<plus>\+)[ \t]*|[ \t]+')
_SCHEME_RE = re.compile(r'(?:Bearer|Basic)[ \t]+', re.IGNORECASE)
# Unquoted values: of an environment line, of a URL query parameter, and in
# other text
_LINE_VALUE_RE = re.compile(r'[^\r\n\x1b]+')
_URL_VALUE_RE = re.compile(r"""(?:[^\s&#\x1b"'\\]|'(?![\s,)}\]]|$))+""")
_TEXT_VALUE_RE = re.compile(r'[^\s\x1b]+')
_ANSI_COLOR_RE = re.compile(r'\x1b\[[\d;:]*m')
_TRAILING_PUNCTUATION = ',;)}]'
_NOT_SECRET_VALUES = ('', 'None', 'null')

# Values that are secret wherever they appear
_STANDALONE_PATTERNS = [
    # AWS access key IDs: long-term (AKIA) and temporary (ASIA)
    (re.compile(r'(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])'),
     MASK),
    # AWS STS session tokens
    (re.compile(
        r'(?:IQoJb3JpZ2luX2Vj|FwoGZXIvYXdz|FQoGZXIvYXdz)[A-Za-z0-9+/=]{20,}'),
     MASK),
    # Bearer tokens. A standalone "Basic" is not masked, because it is common
    # in ordinary text: it is masked only as a value of a sensitive name such
    # as Authorization.
    (re.compile(r'\b(Bearer)[ \t]+[A-Za-z0-9._~+/=\-]{16,}'),
     r'\1 ' + MASK),
]

# A candidate JWT or JWE: three to five base64url parts separated by dots.
# The shortest JSON header with "alg" takes 14 characters in base64url.
_JWT_CANDIDATE_RE = re.compile(
    r'(?<![A-Za-z0-9_\-])(?P<header>[A-Za-z0-9_\-]{14,})'
    # Direct encryption leaves the encrypted-key segment empty.
    r'(?:\.(?P<direct>(?:\.[A-Za-z0-9_\-]+){3})'
    r'|\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*(?:\.[A-Za-z0-9_\-]*){0,2})'
    r'(?![A-Za-z0-9_\-])'
)
_MAX_JWT_HEADER_LENGTH = 4096


def _is_sensitive_name(name: str) -> bool:
    name = name.lower()
    return any(part in name for part in _SENSITIVE_NAME_PARTS) and \
        not name.endswith(_NOT_SECRET_NAME_SUFFIXES)


def _escaped_variants(value: str) -> set:
    """The value as it appears in plain text, a Python repr and JSON"""
    variants = {value, value.replace('\r\n', '\n')}
    for variant in tuple(variants):
        encoded = json.dumps(variant)
        variants.update((
            repr(variant)[1:-1],
            encoded[1:-1],
            json.dumps(variant, ensure_ascii=False)[1:-1],
            json.dumps(encoded)[3:-3],  # twice-encoded JSON
        ))
    return variants


def _sensitive_env_values() -> list:
    """Values of sensitive environment variables, the longest first"""
    values = set()
    for name, value in os.environ.items():
        if name in KNOWN_SENSITIVE_ENV_VARS:
            min_length = _MIN_KNOWN_ENV_VALUE_LENGTH
        elif _is_sensitive_name(name):
            min_length = _MIN_ENV_VALUE_LENGTH
        else:
            continue
        if len(value) >= min_length and \
                value.lower() not in _PLACEHOLDER_ENV_VALUES:
            values.update(_escaped_variants(value))
    return sorted(values, key=len, reverse=True)


def _mask_env_values(text: str) -> str:
    for value in _sensitive_env_values():
        if len(value) >= _MIN_ENV_VALUE_LENGTH:
            text = text.replace(value, MASK)
        else:
            # a short value can be a part of an ordinary word
            text = re.sub(rf'(?<!\w){re.escape(value)}(?!\w)', MASK, text)
    return text


def _is_line_start(text: str, search_start: int, key_start: int) -> bool:
    """Whether the name starts an environment line such as NAME=value"""
    # A previous pair on this line rules out a line-start assignment.
    # Only search the gap since that pair, even on very long lines.
    line_start = text.rfind('\n', search_start, key_start) + 1
    if line_start < search_start:
        return False
    prefix = _LINE_START_RE.match(text, line_start)
    return prefix.end() == key_start


def _mask_quoted_value(text: str, start: int) -> tuple[str, int] | None:
    """Mask one quoted value, including any same-line continuation literals."""
    prefix = _LITERAL_PREFIX_RE.match(text, start)
    if not prefix:
        return None
    match = _QUOTED_VALUE_RE.match(text, prefix.end())
    if not match:
        return None
    quote = match['eq'] or text[prefix.end()]
    end = match.end()
    while end < len(text):
        join = _LITERAL_JOIN_RE.match(text, end)
        if not join:
            break
        next_prefix = _LITERAL_PREFIX_RE.match(text, join.end())
        if not next_prefix:
            break
        continuation = _QUOTED_VALUE_RE.match(text, next_prefix.end())
        if not continuation:
            break
        # Another quote after a space can close a string around this value,
        # as in {"message": "password='value' ", "user": "bob"}.
        next_quote = continuation['eq'] or text[next_prefix.end()]
        if not join['plus'] and next_quote != quote:
            break
        end = continuation.end()
    if end == match.end():
        value = match['ev'] or match['dv'] or match['sv'] or ''
        if value in _NOT_SECRET_VALUES:
            return '', start
    return f'{prefix[0]}{quote}{MASK}{quote}', end


def _mask_unquoted_value(text: str, start: int, value_re):
    """Returns (masked value, end) for an unquoted value at start, or None"""
    scheme = _SCHEME_RE.match(text, start)
    value_start = scheme.end() if scheme else start
    match = value_re.match(text, value_start)
    if not match:
        return None
    value = match.group(0)
    if value_re is _LINE_VALUE_RE:
        value = value.rstrip()
    else:
        value = value.rstrip(_TRAILING_PUNCTUATION)
    # the colon ends a statement such as "if token != None:"
    if value.rstrip(':') in _NOT_SECRET_VALUES:
        return None
    return f'{scheme.group(0) if scheme else ""}{MASK}', \
        value_start + len(value)


def _mask_container(text: str, start: int, quote: str) -> tuple[str, int]:
    """Consume a sensitive mapping, list or tuple up to its closing delimiter."""
    # Keep the structure of quoted credential records. For opaque assignments
    # and non-string values, replace the whole container with one mask.
    opaque = f'{quote}{MASK}{quote}'
    preserve = bool(quote)
    parts = []
    stack = []
    pos = last = start
    while pos < len(text):
        char = text[pos]
        if char in _CLOSING_DELIMITER:
            stack.append(_CLOSING_DELIMITER[char])
        elif char in '}])':
            if char != stack.pop():
                break
            if not stack:
                if preserve and parts:
                    parts.append(text[last:pos + 1])
                    return ''.join(parts), pos + 1
                return opaque, pos + 1
        elif char in '\r\n':
            next_line = pos + (2 if text.startswith('\r\n', pos) else 1)
            if not _CONTAINER_CONTINUATION_RE.match(text, next_line):
                return opaque, pos
            pos = next_line
            continue
        elif char == '\\' and text.startswith(('\\n', '\\r', '\\t'), pos):
            # Whitespace between fields of twice-encoded, indented JSON.
            pos += 2
            continue
        elif char in '"\'\\':
            string = _QUOTED_VALUE_RE.match(text, pos)
            if not string:
                break
            end = string.end()
            if preserve and not _FIELD_SEPARATOR_RE.match(text, end):
                delimiter = string.group('eq') or char
                parts.extend((text[last:pos], delimiter, MASK, delimiter))
                last = end
            pos = end
            continue
        elif char not in ':,' and not char.isspace():
            preserve = False
        pos += 1
    # A broken quote or mismatched bracket invalidates the current line.
    # The rest of the record can contain other tests and their tracebacks.
    end = text.find('\n', pos)
    return opaque, len(text) if end == -1 else end


def _is_not_assignment(text: str, match: re.Match) -> bool:
    """Whether a match of a name and a separator is not a name with a value"""
    if match.group('subscript') is not None:
        # data['NAME'] is a subscript, ['NAME'] and ['a', 'NAME'] are lists
        bracket = match.start('key') - len(match.group('quote')) - 1
        if bracket < 1 or text[bracket] != '[':
            return True
        previous = text[bracket - 1]
        return not (previous.isalnum() or previous in '_])')
    if match.group('quote') is not None:
        # 'Missing token' == 'Invalid token' compares two strings
        return match.group('operator') in ('==', '!=')
    if not match.group(0).rstrip().endswith(':'):
        return False
    key = match.group('key')
    return key.endswith(_EXCEPTION_SUFFIXES) or \
        key.lower().endswith(_SOURCE_FILE_SUFFIXES)


def _mask_tuple_values(text: str) -> str:
    """Mask the second element of a sensitive name/value pair."""
    parts = []
    pos = 0
    while match := _TUPLE_RE.search(text, pos):
        end = match.end()
        parts.append(text[pos:end])
        pos = end
        if _is_sensitive_name(match.group('key')):
            masked = _mask_quoted_value(text, end)
            if masked:
                parts.append(masked[0])
                pos = masked[1]
    parts.append(text[pos:])
    return ''.join(parts)


def _mask_parameter_values(text: str) -> str:
    """Match Value with Name or Type in the same parameter record, in any order."""
    if 'value' not in text.lower():
        return text
    # Use the opening delimiter offset as a record ID. A nested metadata object
    # must neither reset the parent nor inherit its sensitivity. Outside of
    # brackets, a record is one line, and its ID is negative.
    records = [-1]
    sensitive = set()
    candidates = []
    pos = 0
    while match := _PARAMETER_FIELD_RE.search(text, pos):
        pos = match.end()
        if match[0] == '\n':
            if match['boundary'] or len(records) == 1:
                records = [-match.start() - 2]
            continue
        if match[0] in ('{', '('):
            records.append(match.start())
            continue
        if match[0] in ('}', ')'):
            if len(records) > 1:
                records.pop()
            continue
        # Skip complete string values, including braces inside descriptions.
        string = _QUOTED_VALUE_RE.match(text, pos)
        if not string:
            continue
        pos = string.end()
        field = (match['field'] or match['argument']).lower()
        if field in ('value', 'parametervalue'):
            candidates.append((records[-1], string))
        elif field in ('name', 'key', 'parametername', 'parameterkey', 'type'):
            value = string['ev'] or string['dv'] or string['sv'] or ''
            if (field == 'type' and value.lower() == 'securestring') or \
                    (field != 'type' and _is_sensitive_name(value)):
                sensitive.add(records[-1])
    parts = []
    last = 0
    for record, string in candidates:
        if record in sensitive:
            delimiter = string['eq'] or text[string.start()]
            parts.extend((text[last:string.start()], delimiter, MASK, delimiter))
            last = string.end()
    parts.append(text[last:])
    return ''.join(parts)


def _is_sensitive_comparison(statement: str) -> bool:
    """Whether the statement compares a variable with a sensitive name"""
    return any(match['operator'] in ('==', '!=')
               and _is_sensitive_name(match['key'])
               and not _is_not_assignment(statement, match)
               for match in _KEY_RE.finditer(statement))


def _mask_pytest_assertions(text: str) -> str:
    """Hide evaluated operands that pytest repeats without the variable name."""
    if '> ' not in text or 'assert' not in text:
        return text
    lines = text.splitlines(keepends=True)
    errors = set()
    sorted_errors = []
    statement = []  # indexes of the lines of the failed assert statement
    in_assertion = in_summary = False
    for index, line in enumerate(lines):
        body = line.rstrip('\r\n')
        if body.startswith('> '):
            in_assertion = False
            statement = [index] if _ASSERT_RE.match(body, 1) else []
            continue
        if statement and body.startswith('  '):
            statement.append(index)
            continue
        if body.startswith('E '):
            if statement:
                in_assertion = _is_sensitive_comparison(
                    ' '.join(lines[i].strip() for i in statement))
                if in_assertion:
                    for i in statement[1:]:
                        lines[i] = _QUOTED_VALUE_RE.sub(f"'{MASK}'", lines[i])
                statement = []
            detail = body[1:].strip()
            if in_assertion and detail:
                errors.add(detail)
                lines[index] = body.replace(detail, MASK, 1) + line[len(body):]
            continue
        statement = []
        in_assertion = False
        if not errors:
            continue
        if body.startswith('FAILED '):
            test_id, sep, detail = body.partition(' - ')
            in_summary = detail in errors
            if not in_summary and detail.endswith('...'):
                # The summary is truncated to the terminal width
                if len(sorted_errors) != len(errors):
                    sorted_errors = sorted(errors)
                start = detail[:-3]
                found = bisect.bisect_left(sorted_errors, start)
                in_summary = found < len(sorted_errors) and \
                    sorted_errors[found].startswith(start)
            if in_summary:
                lines[index] = test_id + sep + MASK + line[len(body):]
        elif in_summary and body.startswith('  ') and body.strip() in errors:
            lines[index] = '  ' + MASK + line[len(body):]
    return ''.join(lines)


def _mask_pairs(text: str) -> str:
    """Masks the values of NAME=value pairs whose name is sensitive"""
    parts = []
    pos = 0
    while True:
        search_start = pos
        key_match = _KEY_RE.search(text, search_start)
        if not key_match:
            break
        value_start = key_match.end()
        parts.append(text[pos:value_start])
        pos = value_start
        if not _is_sensitive_name(key_match.group('key')) or \
                _is_not_assignment(text, key_match):
            # the value is scanned too: it can hold a pair, as a URL does
            continue
        masked = _mask_quoted_value(text, value_start)
        if masked is None:
            key_start = key_match.start('key')
            if key_start > 0 and text[key_start - 1] in '?&':
                value_re = _URL_VALUE_RE
            elif key_match.group(0).rstrip().endswith('=') and \
                    _is_line_start(text, search_start, key_start):
                value_re = _LINE_VALUE_RE
            else:
                value_re = _TEXT_VALUE_RE
            quote = key_match.group('quote') or ''
            container = _CONTAINER_START_RE.match(text, value_start)
            if container and (quote or container.end() == value_start):
                parts.append(text[value_start:container.end()])
                replacement, pos = _mask_container(text, container.end(), quote)
                # An unquoted password can start with brackets and continue
                # past them. Apply the same boundary as a scalar assignment.
                if not quote and pos < len(text) and \
                        text[pos] not in _TRAILING_PUNCTUATION + '"\'':
                    suffix = _mask_unquoted_value(text, pos, value_re)
                    if suffix:
                        pos = suffix[1]
                parts.append(replacement)
                continue
            masked = _mask_unquoted_value(text, value_start, value_re)
        if masked is not None:
            parts.append(masked[0])
            pos = masked[1]
    parts.append(text[pos:])
    return ''.join(parts)


def _is_jwt_header(segment: str, *, encrypted: bool) -> bool:
    if len(segment) > _MAX_JWT_HEADER_LENGTH:
        return False
    try:
        header = json.loads(
            base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4)))
    except (binascii.Error, ValueError, RecursionError):
        return False
    return (isinstance(header, dict) and 'alg' in header
            and (not encrypted or 'enc' in header))


def _mask_jwt(match: re.Match) -> str:
    direct = match.group('direct') is not None
    if _is_jwt_header(match.group('header'), encrypted=direct):
        return MASK
    return match.group(0)


def mask_secrets(text: str) -> str:
    """Replaces credentials, tokens and values of sensitive variables in the
    text with a mask."""
    if not text:
        return text
    # Color codes from a test runner can split both names and values. Keep
    # the original colors when no redaction is necessary.
    original = text
    plain = _ANSI_COLOR_RE.sub('', text) if '\x1b[' in text else text
    text = _mask_env_values(plain)
    # before the pairs: NAME=value is masked only to the end of the line
    text = _PRIVATE_KEY_RE.sub(MASK, text)
    text = _STS_ELEMENT_RE.sub(r'<\g<tag>>' + MASK + r'</\g<tag>>', text)
    text = _mask_pytest_assertions(text)
    text = _mask_pairs(text)
    text = _mask_tuple_values(text)
    text = _mask_parameter_values(text)
    text = _JWT_CANDIDATE_RE.sub(_mask_jwt, text)
    for pattern, replacement in _STANDALONE_PATTERNS:
        text = pattern.sub(replacement, text)
    return original if text == plain else text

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

# Names of variables and fields whose values are secret, for example
# LTI_PARAMETERS_TOKEN, AWS_SECRET_ACCESS_KEY, SessionToken, db_password,
# X-Amz-Security-Token, Authorization
_SENSITIVE_NAME_RE = re.compile(
    r'SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE[_\-]?KEY|API[_\-]?KEY'
    r'|ACCESS[_\-]?KEY|CREDENTIAL|SIGNATURE|AUTHORIZATION',
    re.IGNORECASE,
)
# Variables that hold a location of a secret, not the secret itself
_NOT_SECRET_NAME_RE = re.compile(r'(?:_FILE|_PATH|_DIR)$', re.IGNORECASE)

# A name followed by a separator on the same line: NAME=, NAME:, 'NAME':,
# "NAME"=, \"NAME\":. The lookbehind makes the scan start only at the
# beginning of a name, which keeps it linear.
_KEY_RE = re.compile(
    r'(?<![\w.\-])(?P<key>[\w.\-]+)(?P<quote>\\?[\'"])?[ \t]*(?:==|[:=])[ \t]*'
)
_CONTAINER_START_RE = re.compile(r'\s*(?=[{\[])')
_FIELD_SEPARATOR_RE = re.compile(r'\s*:')
# A test failure may truncate a repr mid-container. Only continue across a
# line break when the next line looks like part of a JSON or Python value.
_CONTAINER_CONTINUATION_RE = re.compile(
    r'[ \t]*(?:[{}\],:\'"\r\n]|\\["\']|\[(?![A-Z]+\])'
    r'|-?\d[\d.eE+-]*(?=[ \t]*(?:[,\]}\r\n]|$))'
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
_SCHEME_RE = re.compile(r'(?:Bearer|Basic)[ \t]+', re.IGNORECASE)
# Unquoted values: of an environment line, of a URL query parameter, and in
# other text
_LINE_VALUE_RE = re.compile(r'[^\r\n\x1b]+')
_URL_VALUE_RE = re.compile(r'[^\s&#\x1b]+')
_TEXT_VALUE_RE = re.compile(r'[^\s\x1b]+')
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
    return bool(_SENSITIVE_NAME_RE.search(name)) and \
        not _NOT_SECRET_NAME_RE.search(name)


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
        if len(value) >= min_length:
            values.add(value)
    return sorted(values, key=len, reverse=True)


def _is_line_start(text: str, search_start: int, key_start: int) -> bool:
    """Whether the name starts an environment line such as NAME=value"""
    # A previous pair on this line rules out a line-start assignment.
    # Only search the gap since that pair, even on very long lines.
    line_start = text.rfind('\n', search_start, key_start) + 1
    if line_start < search_start:
        return False
    prefix = _LINE_START_RE.match(text, line_start)
    return prefix.end() == key_start


def _mask_quoted_value(text: str, start: int):
    """Returns (masked value, end) for a quoted value at start, or None"""
    match = _QUOTED_VALUE_RE.match(text, start)
    if not match:
        return None
    if match.group('eq') is not None:
        quote, value = match.group('eq'), match.group('ev')
    elif match.group('dv') is not None:
        quote, value = '"', match.group('dv')
    else:
        quote, value = "'", match.group('sv')
    if value in _NOT_SECRET_VALUES:
        return '', start
    return f'{quote}{MASK}{quote}', match.end()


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
    if value in _NOT_SECRET_VALUES:
        return None
    return f'{scheme.group(0) if scheme else ""}{MASK}', \
        value_start + len(value)


def _mask_container(text: str, start: int, quote: str) -> tuple[str, int]:
    """Consume a sensitive mapping or list without crossing into sibling fields."""
    # Keep the structure of quoted credential records. For opaque assignments
    # and non-string values, replace the whole container with one mask.
    opaque = f'{quote}{MASK}{quote}'
    preserve = bool(quote)
    parts = []
    stack = []
    pos = last = start
    while pos < len(text):
        char = text[pos]
        if char in '{[':
            stack.append('}' if char == '{' else ']')
        elif char in '}]':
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
        if not _is_sensitive_name(key_match.group('key')):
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
    for value in _sensitive_env_values():
        text = text.replace(value, MASK)
    text = _STS_ELEMENT_RE.sub(r'<\g<tag>>' + MASK + r'</\g<tag>>', text)
    text = _mask_pairs(text)
    text = _JWT_CANDIDATE_RE.sub(_mask_jwt, text)
    for pattern, replacement in _STANDALONE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text

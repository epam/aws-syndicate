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
# Shorter values are too likely to occur in ordinary text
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
    r'(?<![\w.\-])(?P<key>[\w.\-]+)(?:\\?[\'"])?[ \t]*[:=][ \t]*'
)

# The value after the separator
_VALUE_RE = re.compile(
    r'(?P<eq>\\[\'"])(?P<ev>(?:(?!(?P=eq))[^\n])*)(?P=eq)'  # \"value\"
    r'|"(?P<dv>(?:[^"\\\n]|\\.)*)"'                         # "value"
    r"|'(?P<sv>(?:[^'\\\n]|\\.)*)'"                         # 'value'
    r'|(?P<scheme>(?:Bearer|Basic)[ \t]+)?'                 # value
    r'(?P<uv>[^\s&\x1b]+?)(?=[,;)}\]]*(?:[\s&\x1b]|$))',
    re.IGNORECASE,
)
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
    # JWTs: header.payload.signature (the signature can be empty)
    (re.compile(r'eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]*\.[A-Za-z0-9_\-]*'),
     MASK),
    # Authorization header values
    (re.compile(r'\b(Bearer|Basic)[ \t]+[A-Za-z0-9._~+/=\-]{8,}'),
     r'\1 ' + MASK),
]


def _is_sensitive_name(name: str) -> bool:
    return bool(_SENSITIVE_NAME_RE.search(name)) and \
        not _NOT_SECRET_NAME_RE.search(name)


def _sensitive_env_values() -> list:
    """Values of sensitive environment variables, the longest first"""
    values = set()
    for name, value in os.environ.items():
        if len(value) < _MIN_ENV_VALUE_LENGTH:
            continue
        if name in KNOWN_SENSITIVE_ENV_VARS or _is_sensitive_name(name):
            values.add(value)
    return sorted(values, key=len, reverse=True)


def _mask_value(match: re.Match) -> str:
    """Returns the value with the secret part masked, or None if the value is
    not a secret"""
    if match.group('eq') is not None:
        quote, value = match.group('eq'), match.group('ev')
        masked = f'{quote}{MASK}{quote}'
    elif match.group('dv') is not None:
        value, masked = match.group('dv'), f'"{MASK}"'
    elif match.group('sv') is not None:
        value, masked = match.group('sv'), f"'{MASK}'"
    else:
        value = match.group('uv')
        masked = f'{match.group("scheme") or ""}{MASK}'
    if value in _NOT_SECRET_VALUES:
        return None
    return masked


def _mask_pairs(text: str) -> str:
    """Masks the values of NAME=value pairs whose name is sensitive"""
    parts = []
    pos = 0
    while True:
        key_match = _KEY_RE.search(text, pos)
        if not key_match:
            break
        value_start = key_match.end()
        parts.append(text[pos:value_start])
        pos = value_start
        if not _is_sensitive_name(key_match.group('key')):
            # the value is scanned too: it can hold a pair, as a URL does
            continue
        value_match = _VALUE_RE.match(text, value_start)
        if not value_match:
            continue
        masked = _mask_value(value_match)
        if masked is not None:
            parts.append(masked)
            pos = value_match.end()
    parts.append(text[pos:])
    return ''.join(parts)


def mask_secrets(text: str) -> str:
    """Replaces credentials, tokens and values of sensitive variables in the
    text with a mask."""
    if not text:
        return text
    for value in _sensitive_env_values():
        text = text.replace(value, MASK)
    text = _mask_pairs(text)
    for pattern, replacement in _STANDALONE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text

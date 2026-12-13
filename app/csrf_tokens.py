"""Per-response masking of a stable session CSRF secret.

The mask and masked secret are sent together, so this does not replace CSRF
validation. Fresh randomness prevents compression from matching against the
same secret on every response. Legacy tokens remain valid for existing tabs.
"""
import base64
import binascii
import secrets

PREFIX = 'm1.'
MAX_TOKEN_LENGTH = 512


def mask_token(secret: str) -> str:
    raw = secret.encode('utf-8')
    mask = secrets.token_bytes(len(raw))
    masked = bytes(a ^ b for a, b in zip(raw, mask))
    return PREFIX + base64.urlsafe_b64encode(mask + masked).decode('ascii')


def valid_token(secret: str, provided: str) -> bool:
    if not secret or not isinstance(provided, str) or len(provided) > MAX_TOKEN_LENGTH:
        return False
    expected = secret.encode('utf-8')
    if provided.startswith(PREFIX):
        try:
            combined = base64.b64decode(provided[len(PREFIX):], altchars=b'-_', validate=True)
        except (ValueError, binascii.Error):
            return False
        if len(combined) != len(expected) * 2:
            return False
        midpoint = len(expected)
        candidate = bytes(a ^ b for a, b in zip(combined[:midpoint], combined[midpoint:]))
    else:
        try:
            candidate = provided.encode('utf-8')
        except UnicodeEncodeError:
            return False
    return secrets.compare_digest(expected, candidate)

"""Selective gzip for public HTML; no shared response cache or private-page compression."""
import gzip
from io import BytesIO
import secrets

from flask import current_app, g, request

PUBLIC_ENDPOINTS = frozenset({'main.index', 'main.memes', 'main.clips', 'main.search', 'politics.feed', 'politics.leaderboard'})
MIN_BYTES = 1024


def padded_gzip(data: bytes) -> bytes:
    # Random-length gzip filename padding complements per-response token masking.
    # It is inside the TLS-protected response and ignored by normal gzip decoders.
    output = BytesIO()
    with gzip.GzipFile(filename='a' * secrets.randbelow(101), mode='wb',
                       fileobj=output, compresslevel=6, mtime=0) as compressor:
        compressor.write(data)
    return output.getvalue()


def compress_public_html(response):
    if not current_app.config.get('HTML_COMPRESSION_ENABLED', True):
        return response
    # Never compress these responses if token masking has been switched off.
    if not current_app.config.get('CSRF_MASK_TOKENS', True):
        return response
    eligible = request.endpoint in PUBLIC_ENDPOINTS or (
        request.endpoint == 'main.joke_detail' and g.get('compressible_public_joke', False))
    if (not eligible or request.method not in ('GET', 'HEAD')
            or response.status_code != 200 or response.mimetype != 'text/html'
            or response.direct_passthrough or response.is_streamed
            or response.headers.get('Content-Encoding') or response.cache_control.no_transform):
        return response

    # The same URL can return different content codings; keep existing Cookie Vary.
    response.vary.add('Accept-Encoding')
    # HTML still carries a session-bound masked token: never put it in a shared cache.
    response.cache_control.public = False
    response.cache_control.private = True
    if request.accept_encodings.best_match(['gzip', 'identity']) != 'gzip':
        return response
    data = response.get_data()
    if len(data) < MIN_BYTES:
        return response
    compressed = padded_gzip(data)
    if len(compressed) >= len(data):
        return response
    response.set_data(compressed)
    response.headers['Content-Encoding'] = 'gzip'
    # A strong validator for identity bytes is not valid for their gzip encoding.
    response.headers.pop('ETag', None)
    response.headers.pop('Content-MD5', None)
    return response


def compress_public_json(response):
    """Padded gzip for explicit public feed JSON responses (no CSRF tokens)."""
    if not current_app.config.get('HTML_COMPRESSION_ENABLED', True):
        return response
    if (request.method not in ('GET', 'HEAD')
            or response.status_code != 200 or response.mimetype != 'application/json'
            or response.direct_passthrough or response.is_streamed
            or response.headers.get('Content-Encoding') or response.cache_control.no_transform):
        return response

    response.vary.add('Accept-Encoding')
    response.vary.add('Cookie')
    if request.accept_encodings.best_match(['gzip', 'identity']) != 'gzip':
        return response
    data = response.get_data()
    if len(data) < MIN_BYTES:
        return response
    compressed = padded_gzip(data)
    if len(compressed) >= len(data):
        return response
    response.set_data(compressed)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers.pop('ETag', None)
    response.headers.pop('Content-MD5', None)
    return response

"""OAuth helpers: redirect URI rules and Client ID Metadata Document fetch.

Fetching a client's metadata document means Odoo makes an outgoing HTTPS
request to an address chosen by the caller, so it is guarded: HTTPS only,
public IP addresses only, no redirects, short timeout and a size cap.
"""
import ipaddress
import json
import socket
from urllib.parse import urlsplit

import requests

LOOPBACK_HOSTS = ('localhost', '127.0.0.1', '[::1]', '::1')
CIMD_MAX_BYTES = 64 * 1024
CIMD_TIMEOUT = 5


class OAuthError(Exception):
    def __init__(self, error, description=''):
        super().__init__(description or error)
        self.error = error
        self.description = description


def is_loopback(url):
    parts = urlsplit(url)
    return parts.scheme == 'http' and (parts.hostname or '') in LOOPBACK_HOSTS


def valid_redirect_uri(url):
    """Redirect URIs must be HTTPS, or http on a loopback address (RFC 8252)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.fragment or not parts.hostname:
        return False
    return parts.scheme == 'https' or is_loopback(url)


def redirect_origin(url):
    """Origin used to recognise an app that registers itself (DCR).

    The port is ignored for loopback addresses, because desktop tools pick a
    free port each time.
    """
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if is_loopback(url):
        return 'http://%s' % ('localhost' if host in ('localhost', '127.0.0.1', '::1') else host)
    port = '' if parts.port in (None, 443) else ':%s' % parts.port
    return '%s://%s%s' % (parts.scheme, host, port)


def redirect_matches(registered, requested):
    """Exact match, except that the port of a loopback address may differ (RFC 8252 7.3)."""
    if registered == requested:
        return True
    if is_loopback(registered) and is_loopback(requested):
        a, b = urlsplit(registered), urlsplit(requested)
        return (a.hostname, a.path, a.query) == (b.hostname, b.path, b.query)
    return False


def is_cimd_client_id(client_id):
    """An HTTPS URL with a path, and none of what the Client ID Metadata Document
    draft forbids: fragment, user:password, or "." / ".." path segments."""
    try:
        parts = urlsplit(client_id or '')
    except ValueError:
        return False
    if parts.scheme != 'https' or not parts.hostname or parts.path in ('', '/'):
        return False
    if parts.fragment or '#' in (client_id or '') or parts.username is not None or parts.password is not None:
        return False
    return not any(segment in ('.', '..') for segment in parts.path.split('/'))


# AI vendors that give every connector its own metadata URL (ChatGPT uses
# https://chatgpt.com/oauth/<connector id>/client.json). Every URL under one of
# these prefixes is the same AI app, so the administrator approves it once.
# Only hosts run by the vendor itself are listed: on a shared host anybody
# could publish a document under the same prefix.
CIMD_VENDOR_PREFIXES = (
    'https://chatgpt.com/oauth/',
    'https://chat.openai.com/oauth/',
    'https://claude.ai/',
    'https://claude.com/',
)

# The name an AI app grouped by vendor prefix is shown with. Without it the app
# would take the name of whichever connector signed in first (for Claude that
# can be "Claude Code"), which misleads the administrator who approves it.
CIMD_VENDOR_NAMES = {
    'https://chatgpt.com/oauth/': 'ChatGPT',
    'https://chat.openai.com/oauth/': 'ChatGPT',
    'https://claude.ai/': 'Claude',
    'https://claude.com/': 'Claude',
}

# Browser origins of AI apps that call the MCP endpoint themselves. Requests
# from them still need a valid access token: the Origin check only stops
# DNS-rebinding requests that carry no token of their own.
TRUSTED_CLIENT_ORIGINS = (
    'https://claude.ai',
    'https://claude.com',
    'https://chatgpt.com',
)


def same_resource(issued_for, current):
    """Whether a token issued for one MCP address is valid at another.

    http:// and https:// of the same host and path count as the same server:
    Odoo announces http:// when it runs behind a proxy or tunnel without
    proxy_mode, and tokens issued then must keep working once it is fixed.
    """
    def normal(url):
        url = (url or '').rstrip('/')
        return url[len('http://'):] if url.startswith('http://') else \
            url[len('https://'):] if url.startswith('https://') else url
    return bool(issued_for) and normal(issued_for) == normal(current)


def host_label(url):
    """The host a user should recognise for a URL ("claude.ai", "localhost")."""
    try:
        return (urlsplit(url or '').hostname or '').lower()
    except ValueError:
        return ''


def cimd_app_key(client_id):
    """The value an AI app is recognised by, for a metadata-document client_id."""
    for prefix in CIMD_VENDOR_PREFIXES:
        if client_id.startswith(prefix):
            return prefix
    return client_id


def _check_public_host(hostname):
    try:
        infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise OAuthError('invalid_client', 'Cannot resolve client metadata host') from e
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise OAuthError('invalid_client', 'Client metadata host is not a public address')


def fetch_cimd(client_id):
    """Fetch and validate a Client ID Metadata Document. Returns the parsed dict."""
    if not is_cimd_client_id(client_id):
        raise OAuthError('invalid_client', 'client_id is not an HTTPS metadata URL')
    _check_public_host(urlsplit(client_id).hostname)
    try:
        response = requests.get(client_id, timeout=CIMD_TIMEOUT, allow_redirects=False, stream=True,
                                headers={'Accept': 'application/json'})
        if response.status_code != 200:
            raise OAuthError('invalid_client', 'Client metadata URL answered %s' % response.status_code)
        body = response.raw.read(CIMD_MAX_BYTES + 1, decode_content=True)
    except requests.RequestException as e:
        raise OAuthError('invalid_client', 'Cannot fetch client metadata') from e
    if len(body) > CIMD_MAX_BYTES:
        raise OAuthError('invalid_client', 'Client metadata document is too large')
    try:
        document = json.loads(body)
    except ValueError as e:
        raise OAuthError('invalid_client', 'Client metadata is not JSON') from e
    return validate_cimd(client_id, document)


def validate_cimd(client_id, document):
    if not isinstance(document, dict) or document.get('client_id') != client_id:
        raise OAuthError('invalid_client', 'Client metadata client_id does not match its URL')
    redirect_uris = document.get('redirect_uris')
    if not isinstance(redirect_uris, list) or not redirect_uris \
            or not all(isinstance(u, str) and valid_redirect_uri(u) for u in redirect_uris):
        raise OAuthError('invalid_client', 'Client metadata has invalid redirect_uris')
    # We only offer public clients (PKCE, no client secret or signed assertion).
    # A client that prefers another method but also lists "none" as supported
    # (ChatGPT prefers private_key_jwt) signs in as a public client.
    method = document.get('token_endpoint_auth_method', 'none')
    supported = document.get('token_endpoint_auth_methods_supported')
    if method != 'none' and not (isinstance(supported, list) and 'none' in supported):
        raise OAuthError('invalid_client', 'Only public clients (token_endpoint_auth_method "none") are supported')
    return document

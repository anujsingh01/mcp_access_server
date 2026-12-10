"""Secret generation and hashing for OAuth codes and tokens.

All secrets are long random strings, so a single SHA-256 is enough to store
them safely: there is no password to guess. Only the hash is stored; the
plain value is shown once and then forgotten.
"""
import base64
import hashlib
import hmac
import secrets

ACCESS_TOKEN_PREFIX = 'mcpo_'
REFRESH_TOKEN_PREFIX = 'mcpr_'
CODE_PREFIX = 'mcpc_'

# Characters after the prefix that are stored in clear text to find the row.
INDEX_SIZE = 8


def new_secret(prefix):
    return prefix + secrets.token_urlsafe(32)


def hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def secret_index(secret):
    """Return the lookup index of a secret: the prefix plus the next few characters."""
    for prefix in (ACCESS_TOKEN_PREFIX, REFRESH_TOKEN_PREFIX, CODE_PREFIX):
        if secret.startswith(prefix):
            return secret[:len(prefix) + INDEX_SIZE]
    return secret[:INDEX_SIZE]


def same_hash(secret, stored_hash):
    return bool(stored_hash) and hmac.compare_digest(hash_secret(secret), stored_hash)


def pkce_s256(verifier):
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')

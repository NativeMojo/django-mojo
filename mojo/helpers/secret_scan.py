"""
Does this text, or this file name, look like it holds a secret?

Broad on purpose: a false yes leaves a harmless document unread, a false no
sends a key to an outside service. Stdlib only.

    from mojo.helpers import secret_scan
    secret_scan.text_has_secret(text)        # True / False
    secret_scan.name_looks_secret(filename)  # True / False

The assistant's memory service keeps its own narrower list
(`mojo/apps/assistant/services/memory.py`); moving it here would change what
it refuses to remember.
"""

import os
import re


TEXT_PATTERNS = [
    # The nine the assistant's memory service refuses.
    re.compile(r"sk-[a-zA-Z0-9]{20,}"),
    re.compile(r"password\s*[:=]\s*\S+", re.I),
    re.compile(r"secret\s*[:=]\s*\S+", re.I),
    re.compile(r"token\s*[:=]\s*\S+", re.I),
    re.compile(r"-----BEGIN\s+(RSA\s+)?PRIVATE\s+KEY", re.I),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"mongodb(\+srv)?://\S+"),
    re.compile(r"postgres(ql)?://\S+", re.I),
    re.compile(r"mysql://\S+", re.I),
    # Other private keys.
    re.compile(r"-----BEGIN\s+(EC|DSA|OPENSSH|ENCRYPTED)\s+PRIVATE\s+KEY", re.I),
    re.compile(r"-----BEGIN\s+PGP\s+PRIVATE\s+KEY\s+BLOCK", re.I),
    # Provider tokens.
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9-]+"),
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(r"(sk|rk)_live_[A-Za-z0-9]+"),
]

# A header cell that names a password column: a password list or an export.
HEADER_CELLS = frozenset(("password", "passwd", "pwd"))
HEADER_LINES = 5
_CELL_SPLIT = re.compile(r"[,;\t]")

SECRET_EXTENSIONS = frozenset((
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk",
    ".ovpn", ".tfstate", ".tfvars", ".1pux", ".psafe3",
))
SECRET_NAMES = frozenset((
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials",
    "credentials.json", "credentials.csv", ".npmrc", ".pypirc", ".netrc",
    ".htpasswd", "htpasswd", "kubeconfig", "wallet.dat",
))
SECRET_PREFIXES = ("secrets.", "service-account")
SECRET_WORDS = ("password", "passwd")


def text_has_secret(text):
    """True when `text` holds what looks like a key, a token, a connection
    string or a password column."""
    if not text or not isinstance(text, str):
        return False
    for pattern in TEXT_PATTERNS:
        if pattern.search(text):
            return True
    for line in text.splitlines()[:HEADER_LINES]:
        for cell in _CELL_SPLIT.split(line):
            if cell.strip().strip("\"'").casefold() in HEADER_CELLS:
                return True
    return False


def name_looks_secret(filename):
    """True when a file name looks like a key, a password store or a
    credentials file."""
    if not filename or not isinstance(filename, str):
        return False
    name = os.path.basename(filename.replace("\\", "/")).strip().casefold()
    if not name:
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if name in SECRET_NAMES:
        return True
    if os.path.splitext(name)[1] in SECRET_EXTENSIONS:
        return True
    if name.startswith(SECRET_PREFIXES):
        return True
    return any(word in name for word in SECRET_WORDS)

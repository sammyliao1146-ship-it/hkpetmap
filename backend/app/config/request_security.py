"""Reject secret-file and unsupported framework probes before routing."""
import re
from urllib.parse import unquote


SCANNER_SEGMENTS = {
    'wp-admin', 'wp-content', 'wp-includes', 'actuator', 'debug', '_debug',
    '_profiler', '_wdt', 'phpunit', 'cgi-bin', 'server-status', 'server-info',
}


def is_blocked_probe(path: str) -> bool:
    for _ in range(4):
        if re.search(r'%(?![0-9a-fA-F]{2})', path):
            return True
        try:
            decoded = unquote(path, errors='strict')
        except UnicodeError:
            return True
        if decoded == path:
            break
        path = decoded
    if re.search(r'%(?:25|2e|2f|5c)', path, re.I):
        return True
    for segment in path.replace('\\', '/').split('/'):
        name = segment.lower().split(';')[0].rstrip(' .')
        if name in SCANNER_SEGMENTS or re.search(r'\.(?:php\d*|phtml)(?:[.~]|$)', name):
            return True
        if re.search(r'^\.(?:env|dev\.vars)(?:[.~]|$)', name) or re.search(
            r'^\.(?:git|svn|hg|aws|ssh|docker|npmrc|pypirc|netrc|htpasswd|htaccess|ds_store)(?:[.~]|$)', name
        ) or re.search(r'^(?:id_rsa|id_dsa|id_ecdsa|id_ed25519|wp-config\.php)(?:[.~]|$)', name):
            return True
    return False

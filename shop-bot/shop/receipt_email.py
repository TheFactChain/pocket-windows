"""Validation for the optional address used to deliver payment receipts."""
import re

_LOCAL = re.compile(r'[A-Za-z0-9!%*+\-=?^_`{|}~.]+')
_LABEL = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')


def normalize_receipt_email(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > 64 or value.count('@') != 1:
        return None
    local, domain = value.rsplit('@', 1)
    if not local or not _LOCAL.fullmatch(local) or local.startswith('.') or local.endswith('.') or '..' in local:
        return None
    labels = domain.split('.')
    if len(labels) < 2 or any(not _LABEL.fullmatch(label) for label in labels) or not any(c.isalpha() for c in labels[-1]):
        return None
    return local + '@' + domain.lower()

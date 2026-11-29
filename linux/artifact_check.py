"""Read-only, bounded export verification. Never repeats the producing action."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import time
import zipfile

MAX_BYTES = 64 * 1024 * 1024


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def inspect_artifact(path, format='file'):
    path = Path(path).expanduser().absolute()
    # Nonblocking open avoids hanging on a FIFO supplied as an output path.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return {'exists': False, 'path': str(path), 'revision': 'missing'}
    with os.fdopen(fd, 'rb') as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('Artifact must be a regular file')
        if before.st_size > MAX_BYTES:
            raise ValueError('Artifact exceeds the 64 MiB verification limit')
        data = source.read(MAX_BYTES + 1)
        after = os.fstat(source.fileno())
    if len(data) > MAX_BYTES or _identity(before) != _identity(after) or _identity(after) != _identity(path.stat()):
        raise RuntimeError('Artifact changed while being read')
    digest = hashlib.sha256(data).hexdigest()
    revision = hashlib.sha256((repr(_identity(after)) + digest).encode()).hexdigest()
    details = {}
    if format == 'png':
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            if image.format != 'PNG': raise ValueError('Expected a PNG export')
            if image.width * image.height > 25_000_000: raise ValueError('Image exceeds 25 megapixels')
            details = {'width': image.width, 'height': image.height}
            image.verify()
        with Image.open(io.BytesIO(data)) as image: image.load()
    elif format == 'json':
        if len(data) > 16 * 1024 * 1024: raise ValueError('JSON exceeds 16 MiB')
        value = json.loads(data)
        details = {'jsonType': type(value).__name__}
    elif format == 'zip':
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 10000 or sum(entry.file_size for entry in entries) > 128 * 1024 * 1024:
                raise ValueError('Archive exceeds verification limits')
            if archive.testzip() is not None: raise ValueError('Archive checksum failed')
            details = {'entries': len(entries)}
    elif format != 'file':
        raise ValueError('Format must be file, png, json or zip')
    return {'exists': True, 'path': str(path), 'bytes': len(data), 'sha256': digest,
            'revision': revision, 'format': format, 'structureVerified': format != 'file', **details}


def wait_artifact(path, changed_since=None, timeout=10, stable_for=.5, format='file'):
    if not .05 <= timeout <= 120 or not .05 <= stable_for <= 10:
        raise ValueError('Timeout must be 0.05–120 seconds; stability must be 0.05–10 seconds')
    deadline = time.monotonic() + timeout
    revision, since, last_error = None, None, 'Output missing, empty or unchanged'
    while True:
        try:
            value = inspect_artifact(path, format)
            now = time.monotonic()
            if value['exists'] and value['bytes'] > 0 and value['revision'] != changed_since:
                if revision != value['revision']: revision, since = value['revision'], now
                if now - since >= stable_for:
                    return {**value, 'verified': True, 'stableForSeconds': stable_for,
                            'changedSinceBaseline': changed_since is not None}
            else: revision, since = None, None
        except (OSError, ValueError, RuntimeError, EOFError, SyntaxError, zipfile.BadZipFile) as exc:
            revision, since, last_error = None, None, type(exc).__name__
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Export UNVERIFIED: {last_error}; inspect before repeating the action')
        time.sleep(min(.1, max(.001, deadline - time.monotonic())))

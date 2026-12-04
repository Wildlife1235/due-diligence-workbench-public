"""Verify packaged bytes and exact offline dependencies with the Python standard library."""
import hashlib
import json
from pathlib import Path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(root):
    root = root.resolve(strict=True)
    manifest = json.loads((root / 'MANIFEST.json').read_text())
    for name, expected in manifest['files'].items():
        path = root / name
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root) or digest(path) != expected:
            raise ValueError('Delivery manifest mismatch: ' + name)
    runtime = json.loads((root / 'wheel-runtime.json').read_text())
    if runtime != manifest['runtime']:
        raise ValueError('Wheel runtime manifest differs from delivery manifest')
    if digest(root / 'requirements.txt') != runtime['requirements_sha256']:
        raise ValueError('Application requirements differ from the wheel bundle')
    if digest(root / 'requirements-intranet.lock') != runtime['lock_sha256']:
        raise ValueError('Locked requirements differ from the wheel bundle')
    actual = {path.name: digest(path) for path in (root / 'wheels').glob('*.whl')}
    if not actual or actual != runtime['wheels']:
        raise ValueError('Offline wheel list/hash mismatch')
    return runtime


if __name__ == '__main__':
    import sys, traceback
    try:
        target = verify(Path(__file__).resolve().parents[1])
        print(json.dumps({'phase': 'verify-delivery', 'manifest': 'passed', 'wheels': len(target['wheels']),
                          'python': target['python'], 'platform': target['platform']}))
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(json.dumps({'phase': 'verify-delivery', 'line': frame.lineno, 'command': frame.line,
                          'exit_status': 1, 'error_type': type(exc).__name__, 'services': 'unchanged'}), file=sys.stderr)
        sys.exit(1)


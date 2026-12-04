"""Owner-operated version-local service control; never kills a process found by port."""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import traceback
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ddservice.config import load


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['check', 'start', 'status', 'stop'])
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('port must be 1024..65535')
    config = args.config.resolve(strict=True)
    s = load(config)
    runtime = s.data_dir / 'runtime'
    pidfile = runtime / ('service-' + str(args.port) + '.json')
    command = [str(ROOT / '.venv/bin/python'), str(ROOT / 'run_service.py'),
               '--config', str(config), '--port', str(args.port)]

    def owned(state):
        proc = Path('/proc') / str(state['pid'])
        try:
            argv = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
            return ((proc / 'cwd').resolve(strict=True) == ROOT and proc.stat().st_uid == os.getuid()
                    and [v.decode() for v in argv] == command
                    and (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19] == state['start_tick'])
        except (OSError, ValueError, KeyError):
            return False

    def request(path):
        with httpx.Client(trust_env=False, timeout=5) as client:
            response = client.get('http://127.0.0.1:' + str(args.port) + path,
                                  headers={'Authorization': 'Bearer ' + s.service_key})
            if response.is_error:
                raise ValueError('Backend probe port=' + str(args.port) + ' path=' + path
                                 + ' status=' + str(response.status_code))
            response.raise_for_status()
            return response.json()

    state = json.loads(pidfile.read_text()) if pidfile.is_file() else None
    print('phase=' + args.action, flush=True)
    if args.action == 'status':
        if not state or not owned(state):
            print('version_service=not_running_or_identity_mismatch'); return
        print(json.dumps({'pid': state['pid'], 'uid': os.getuid(), 'cwd': str(ROOT),
                          'command': command, 'health': request('/health')}, ensure_ascii=False)); return
    if args.action == 'stop':
        if not state or not owned(state):
            raise ValueError('Refuse stop: PID/owner/cwd/command/start-time not verified')
        if request('/api/v2/runtime')['busy']:
            raise ValueError('Active business work exists; stop deferred')
        if not owned(state):
            raise ValueError('Process identity changed before stop')
        print(json.dumps({'verified_pid': state['pid'], 'uid': os.getuid(), 'cwd': str(ROOT),
                          'command': command, 'start_tick': state['start_tick']}, ensure_ascii=False), flush=True)
        os.kill(state['pid'], signal.SIGTERM)
        for _ in range(100):
            if not owned(state):
                print('version_service=stopped'); return
            time.sleep(.1)
        raise RuntimeError('Graceful stop timed out; no forced kill performed')
    subprocess.run(command + ['--check'], cwd=ROOT, check=True)
    if args.action == 'check':
        return
    if state and owned(state):
        raise ValueError('This version is already running')
    # Bind-test without changing the owner of any existing listener.
    with socket.socket() as probe:
        try:
            probe.bind(('127.0.0.1', args.port))
        except OSError as exc:
            raise ValueError(f'Cannot bind 127.0.0.1:{args.port}: errno={exc.errno}; check existing listener') from exc
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.umask(0o077)
    with (runtime / ('service-' + str(args.port) + '.log')).open('ab') as log:
        child = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=log, start_new_session=True)
    proc = Path('/proc') / str(child.pid)
    record = {'pid': child.pid, 'start_tick': (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]}
    pidfile.write_text(json.dumps(record))
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError('Service exited during startup; inspect protected runtime log')
            try:
                health = request('/health')
                session = request('/api/v2/session')
                current = request('/api/v2/runtime')
                if (health.get('ok') is True and health.get('profile') == 'intranet'
                        and session.get('ok') is True and current.get('pid') == child.pid):
                    if not owned(record): raise ValueError('Service identity mismatch')
                    print(json.dumps({'pid': child.pid, 'uid': os.getuid(), 'cwd': str(ROOT),
                                      'startup': 'passed', 'business_acceptance': 'pending'}, ensure_ascii=False)); return
            except (OSError, ValueError, httpx.HTTPError):
                pass
            time.sleep(.5)
        raise RuntimeError('Startup health/authentication timed out')
    except Exception:
        if owned(record):
            os.kill(child.pid, signal.SIGTERM)
        raise


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        trace = traceback.extract_tb(exc.__traceback__)[-1]
        # Do not echo configuration contents, API responses or credentials.
        print(json.dumps({'result': 'failed', 'line': trace.lineno, 'file': Path(trace.filename).name,
                          'command': sys.argv, 'exit_status': 1, 'error_type': type(exc).__name__,
                          'reason': str(exc) if isinstance(exc, (ValueError, RuntimeError)) else 'See phase and protected log',
                          'existing_services': 'No process outside the verified version was stopped'}, ensure_ascii=False), file=sys.stderr)
        try:
            listeners = subprocess.run(['ss', '-ltn'], capture_output=True, text=True, check=False)
            ports = {'8788', '8792', '8793', '8794'}
            if '--port' in sys.argv:
                ports.add(sys.argv[sys.argv.index('--port') + 1])
            print('current_service_listeners:', file=sys.stderr)
            for line in listeners.stdout.splitlines():
                if any(':' + port + ' ' in line for port in ports):
                    print(line, file=sys.stderr)
        except (OSError, IndexError):
            print('current_service_listeners=unavailable', file=sys.stderr)
        raise SystemExit(1)

"""Owner-operated shared test entry. Uses existing nginx, no per-user data model."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ddservice.config import load
import httpx


def protected_write(path, text):
    with open(path, 'x', encoding='utf-8', opener=lambda p, f: os.open(p, f, 0o600)) as output:
        output.write(text)


def config_text(prefix, origin, backend_port, service_key):
    parsed = urlsplit(origin)
    if (parsed.scheme != 'http' or not parsed.hostname or parsed.port is None or
            parsed.username or parsed.password or parsed.path not in {'', '/'} or parsed.query or parsed.fragment):
        raise ValueError('Shared test entry requires an explicit HTTP IP:port origin')
    if not 1024 <= parsed.port <= 65535 or not 1024 <= backend_port <= 65535 or parsed.port == backend_port:
        raise ValueError('Public and loopback ports must be distinct and nonprivileged')
    if not re.fullmatch(r'[A-Za-z0-9._~-]{24,}', service_key):
        raise ValueError('Use the generated service key, not a browser password or model key')
    if any(c in str(prefix) for c in ('"', '\\', '$', '\n', '\r', ';', '{', '}')):
        raise ValueError('Unsupported nginx runtime path')
    host = parsed.netloc
    if not re.fullmatch(r'[A-Za-z0-9.:-]+', host):
        raise ValueError('Unsupported origin host')
    return f'''worker_processes 1;
daemon off;
pid "{prefix}/nginx.pid";
working_directory "{prefix}";
error_log "{prefix}/error.log" warn;
events {{ worker_connections 512; }}
http {{
    access_log off;
    server_tokens off;
    client_body_temp_path "{prefix}/client-temp";
    proxy_temp_path "{prefix}/proxy-temp";
    fastcgi_temp_path "{prefix}/fastcgi-temp";
    uwsgi_temp_path "{prefix}/uwsgi-temp";
    scgi_temp_path "{prefix}/scgi-temp";
    server {{
        listen 0.0.0.0:{parsed.port};
        server_name {parsed.hostname};
        if ($http_host != "{host}") {{ return 421; }}
        client_max_body_size 0;
        client_body_timeout 120s;
        location = /api/v2/runtime {{ return 404; }}
        location / {{
            proxy_pass http://127.0.0.1:{backend_port};
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header Connection "";
            proxy_set_header Authorization "Bearer {service_key}";
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_read_timeout 900s;
            proxy_send_timeout 600s;
        }}
    }}
}}
'''


def prepare(prefix, origin, backend_port, service_key):
    text = config_text(prefix, origin, backend_port, service_key)
    prefix.mkdir(mode=0o700)  # Never replace a previous entry's credentials/configuration.
    for name in ('client-temp', 'proxy-temp', 'fastcgi-temp', 'uwsgi-temp', 'scgi-temp'):
        (prefix / name).mkdir(mode=0o700)
    protected_write(prefix / 'nginx.conf', text)
    protected_write(prefix / 'entry.json', json.dumps({'origin': origin, 'backend_port': backend_port}))
    return {'prepared': True, 'browser_login': False}


def identity(proc):
    return {'pid': int(proc.name), 'uid': proc.stat().st_uid,
            'cwd': str((proc / 'cwd').resolve(strict=True)),
            'exe': str((proc / 'exe').resolve(strict=True)),
            'command': (proc / 'cmdline').read_bytes().replace(b'\0', b' ').decode().strip(),
            'start': (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]}


def matches(item, saved, prefix, binary, command):
    return (item['pid'] == saved['pid'] and item['start'] == saved['start']
            and item['uid'] == os.getuid() and item['cwd'] == str(prefix)
            and item['exe'] == str(binary)
            and item['command'] == 'nginx: master process ' + ' '.join(command))


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser()
    cli.add_argument('action', choices=['prepare', 'check', 'start', 'status', 'stop'])
    cli.add_argument('--config', type=Path, required=True)
    cli.add_argument('--backend-port', type=int, default=8813)
    args = cli.parse_args()
    settings = load(args.config.resolve(strict=True))
    if settings.profile != 'intranet':
        raise ValueError('Shared test entry is only for the intranet profile')
    if args.config.stat().st_mode & 0o077:
        raise ValueError('Runtime config must have mode 600')
    prefix = (ROOT / '.shared-test').resolve()
    if (ROOT / '.shared-test').is_symlink():
        raise ValueError('Refuse aliased entry runtime directory')
    if args.action == 'prepare':
        print(json.dumps(prepare(prefix, settings.report_base_url, args.backend_port, settings.service_key), ensure_ascii=False))
        return
    if prefix.stat().st_uid != os.getuid() or prefix.stat().st_mode & 0o077:
        raise ValueError('Shared test runtime must be private and owned by the current user')
    for name in ('nginx.conf', 'entry.json'):
        path = prefix / name
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            raise ValueError('Shared test runtime files must be private and owned by the current user')
    entry = json.loads((prefix / 'entry.json').read_text())
    if entry['origin'] != settings.report_base_url or entry['backend_port'] != args.backend_port:
        raise ValueError('Entry origin/backend differs from the prepared configuration')
    if (prefix / 'nginx.conf').read_text() != config_text(prefix, entry['origin'], args.backend_port, settings.service_key):
        raise ValueError('Entry configuration changed; refuse to launch another configuration')
    binary_name = shutil.which('nginx')
    if not binary_name:
        raise ValueError('The verified host nginx command is unavailable')
    binary = Path(binary_name).resolve(strict=True)
    command = [str(binary), '-p', str(prefix) + '/', '-c', str(prefix / 'nginx.conf'),
               '-e', str(prefix / 'error.log')]
    statefile = prefix / 'master.json'
    if statefile.is_symlink() or (statefile.exists() and
            (statefile.stat().st_uid != os.getuid() or statefile.stat().st_mode & 0o077)):
        raise ValueError('Entry process record must be private and owned by the current user')
    state = json.loads(statefile.read_text()) if statefile.exists() else None
    def owned(saved):
        try:
            return matches(identity(Path('/proc') / str(saved['pid'])), saved, prefix, binary, command)
        except (OSError, ValueError, KeyError):
            return False
    def backend(path):
        with httpx.Client(trust_env=False, timeout=5) as client:
            response = client.get('http://127.0.0.1:' + str(args.backend_port) + path,
                                  headers={'Authorization': 'Bearer ' + settings.service_key})
            if response.is_error:
                raise ValueError('Backend probe port=' + str(args.backend_port) + ' path=' + path
                                 + ' status=' + str(response.status_code))
            response.raise_for_status()
            return response.json()
    if args.action == 'status':
        if not state or not owned(state):
            print('shared_entry=not_running_or_identity_mismatch')
            return
        print(json.dumps({'shared_entry': 'running', 'pid': state['pid'], 'origin': entry['origin'],
                          'cwd': str(prefix), 'uid': os.getuid()}, ensure_ascii=False))
        return
    if args.action == 'stop':
        if not state or not owned(state):
            raise ValueError('Refuse stop: entry PID/owner/cwd/exe/command/start-time mismatch')
        if backend('/api/v2/runtime')['busy']:
            raise ValueError('Active tasks exist; entry stop deferred')
        if not owned(state):
            raise ValueError('Entry identity changed before graceful stop')
        print(json.dumps({'verified_entry_pid': state['pid'], 'uid': os.getuid(), 'cwd': str(prefix),
                          'command': command, 'start_tick': state['start']}), flush=True)
        os.kill(state['pid'], signal.SIGQUIT)
        for _ in range(100):
            if not owned(state):
                print('shared_entry=stopped'); return
            time.sleep(.1)
        raise ValueError('Entry graceful stop timed out; no force used')
    # Syntax test output may quote configuration lines. Keep any output private.
    result = subprocess.run(command + ['-t'], capture_output=True, text=True)
    if result.returncode:
        protected_write(prefix / ('syntax-failure-' + str(time.time_ns()) + '.log'), result.stdout + result.stderr)
        raise ValueError('nginx configuration test failed; inspect the private runtime log')
    if args.action == 'check':
        print('shared_entry_configuration=passed')
        return
    if state and owned(state):
        raise ValueError('This shared entry is already running')
    if backend('/api/v2/session').get('ok') is not True:
        raise ValueError('Backend session contract did not pass')
    port = urlsplit(entry['origin']).port
    with socket.socket() as probe:
        probe.bind(('0.0.0.0', port))
    with (prefix / 'error.log').open('ab') as log:
        child = subprocess.Popen(command, cwd=prefix, stdout=log, stderr=log, start_new_session=True)
    saved = {'pid': child.pid, 'start': (Path('/proc') / str(child.pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]}
    protected_write(prefix / ('launch-' + str(child.pid) + '.json'), json.dumps(saved))
    # Replace only the explicit small process-state file; never remove directories.
    with open(statefile, 'w', encoding='utf-8', opener=lambda p, f: os.open(p, f, 0o600)) as output:
        output.write(json.dumps(saved))
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise ValueError('Shared entry exited; inspect its private runtime log')
            try:
                with httpx.Client(trust_env=False, timeout=2) as client:
                    url = 'http://127.0.0.1:' + str(port)
                    headers = {'Host': urlsplit(entry['origin']).netloc}
                    anonymous = client.get(url + '/api/v2/session', headers=headers)
                    if (anonymous.status_code == 200
                            and anonymous.json().get('ok') is True and owned(saved)):
                        print(json.dumps({'shared_entry': 'passed', 'pid': child.pid, 'origin': entry['origin'],
                                          'browser_login': False, 'anonymous_session': 200,
                                          'business_acceptance': 'pending'}, ensure_ascii=False))
                        return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(.25)
        raise ValueError('Shared entry login/startup check failed')
    except Exception:
        if owned(saved):
            os.kill(child.pid, signal.SIGQUIT)
        else:
            proc = Path('/proc') / str(child.pid)
            try:
                print(json.dumps({'entry_identity_guard': 'mismatch', 'pid': child.pid,
                    'cwd_link': str((proc / 'cwd').readlink()), 'exe_link': str((proc / 'exe').readlink()),
                    'command': (proc / 'cmdline').read_bytes().replace(b'\0', b' ').decode().strip(),
                    'expected_command': command}), file=sys.stderr)
            except OSError:
                print('entry_identity_guard=process_unavailable', file=sys.stderr)
        raise


if __name__ == '__main__':
    try:
        print('phase=shared-test-' + (sys.argv[1] if len(sys.argv) > 1 else 'arguments'), flush=True)
        main()
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(json.dumps({'result': 'failed', 'file': Path(frame.filename).name, 'line': frame.lineno, 'command': frame.line,
                          'exit_status': 1, 'error_type': type(exc).__name__,
                          'reason': str(exc) if isinstance(exc, ValueError) else 'Inspect phase and private runtime log',
                          'os_error': {'errno': exc.errno, 'path': exc.filename} if isinstance(exc, OSError) else None,
                          'existing_services': 'No unrelated process stopped'}, ensure_ascii=False), file=sys.stderr)
        result = subprocess.run(['ss', '-ltn'], capture_output=True, text=True, check=False)
        print('current_listeners=' + json.dumps(result.stdout.splitlines()), file=sys.stderr)
        sys.exit(1)

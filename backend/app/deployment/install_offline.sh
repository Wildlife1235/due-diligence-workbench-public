#!/usr/bin/env bash
set -euo pipefail
phase=runtime
root_dir="$(cd "$(dirname "$0")/.." && pwd)"
trap 'rc=$?; printf "FAILED phase=%s line=%s command=%s exit=%s\n" "$phase" "$LINENO" "$BASH_COMMAND" "$rc" >&2; ss -ltn 2>/dev/null | awk "NR==1 || /:8788 |:8792 |:8793 |:8794 /"; exit "$rc"' ERR
cd "$root_dir"
python_bin="${1:?Pass the Python executable verified on the target host}"
test "$(uname -s)" = Linux
test -f wheel-runtime.json
test -d wheels
phase=delivery-integrity
printf '\n[%s]\n' "$phase"
"$python_bin" deployment/verify_delivery.py
phase=runtime
"$python_bin" - <<'PY'
import json, platform, sys
from pathlib import Path
target=json.loads(Path('wheel-runtime.json').read_text())
assert '.'.join(map(str,sys.version_info[:2])) == target['python'], 'Python version differs from wheel bundle'
arch={'x86_64':'x86_64','aarch64':'aarch64'}.get(platform.machine())
assert arch and target['platform'].endswith('_'+arch), 'Wheel architecture mismatch'
assert not Path('.venv').exists(), 'Refuse to reuse or replace an existing virtual environment'
print('Runtime and wheel target match')
PY
phase=offline-install
printf '\n[%s]\n' "$phase"
umask 077
"$python_bin" -m venv .venv
.venv/bin/python -m pip install --no-index --no-cache-dir --require-hashes --no-deps --find-links "$root_dir/wheels" -r requirements-intranet.lock
phase=thread-preflight
printf '\n[%s]\n' "$phase"
.venv/bin/python - <<'PY'
import threading
from concurrent.futures import ThreadPoolExecutor
flag=[]
t=threading.Thread(target=lambda:flag.append(True)); t.start(); t.join(timeout=5)
assert flag == [True], 'threading.Thread failed'
with ThreadPoolExecutor(max_workers=1) as pool:
    assert pool.submit(lambda: True).result(timeout=5)
from pathlib import Path
import fastapi, uvicorn, httpx, pydantic, docx, openpyxl, xlrd, pypdf, pypdfium2
import PIL, fitz, pdfplumber, cv2, numpy, onnxruntime, rapidocr_onnxruntime, rapid_table
import ddservice.api, ddservice.workflow, ddservice.rapid_ocr, ddservice.external_data
model = Path('models/slanet-plus.onnx')
assert model.is_file() and model.stat().st_size > 0, 'Local RapidTable model missing or empty'
from ddservice.review_preview import template_preview
for code in ('puhui','template2','template3'): template_preview(code)
print('Imports, local table model, threads and all three report templates verified')
PY
printf '\nOffline installation passed; no service stopped or started.\n'

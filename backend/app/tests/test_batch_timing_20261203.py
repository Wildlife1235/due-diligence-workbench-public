import subprocess
from pathlib import Path

from ddservice import workflow as module
from ddservice.config import Settings


def task(files):
    return {'id': 'a', 'status': 'processing', 'batch_id': 'one',
            'batch_started_at': 'batch', 'batch_file_ids': [f['id'] for f in files], 'files': files}


def test_queue_after_large_file_and_throughput_calibration(monkeypatch):
    monkeypatch.setattr(module, 'elapsed_between', lambda start, end=None: 300 if start == 'batch' else 0)
    files = [{'id': 'big', 'status': 'parsing', 'initial_estimated_seconds': 300, 'remaining_seconds': 300}]
    files += [{'id': str(i), 'status': 'queued', 'initial_estimated_seconds': 30} for i in range(64)]
    t = task(files)
    ticks = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: ticks[0])
    service = module.Workflow(Settings(file_concurrency=64, model_concurrency=64, ocr_concurrency=2), None, None)
    before = service.batch_timing(t)
    files[0]['status'] = 'extracted'
    ticks[0] = 1
    after = service.batch_timing(t)
    assert before['estimated_remaining_seconds'] == 300
    assert module.estimate_batch_timing(t, 64)['estimated_remaining_seconds'] == 30
    assert after['estimated_remaining_seconds'] >= before['estimated_remaining_seconds'] * .95
    assert after['estimated_remaining_seconds'] > 40
    assert after['estimated_total_seconds'] == 300 + after['estimated_remaining_seconds']
    # New batches do not inherit the old smoothing baseline.
    t['batch_id'] = 'two'; t['batch_file_ids'] = ['0']
    assert service.batch_timing(t)['estimated_remaining_seconds'] == 30
    t['status'] = 'review'
    assert service.batch_timing(t)['estimated_remaining_seconds'] == 0


def test_slow_actual_throughput_raises_estimate_and_ignores_other_batches(monkeypatch):
    monkeypatch.setattr(module, 'elapsed_between', lambda start, end=None: 300 if start == 'batch' else 0)
    done = [{'id': str(i), 'status': 'extracted', 'initial_estimated_seconds': 30} for i in range(5)]
    pending = [{'id': str(i + 5), 'status': 'queued', 'initial_estimated_seconds': 30} for i in range(10)]
    t = task(done + pending)
    raw = module.estimate_batch_timing(t, 4)
    assert raw['estimated_remaining_seconds'] > module.parallel_estimate([30] * 10, 4)
    assert raw['estimated_total_seconds'] == 300 + raw['estimated_remaining_seconds']
    t['batch_file_ids'] = ['5']
    assert module.estimate_batch_timing(t, 4)['estimated_remaining_seconds'] == 30


def test_running_file_counts_only_since_last_estimate(monkeypatch):
    monkeypatch.setattr(module, 'elapsed_between', lambda start, end=None: {'batch': 100, 'updated': 10, 'started': 90}.get(start, 0))
    f = {'id': '1', 'status': 'extracting', 'initial_estimated_seconds': 200,
         'remaining_seconds': 80, 'started_at': 'started', 'remaining_updated_at': 'updated'}
    timing = module.estimate_batch_timing(task([f]), 4)
    assert timing == {'estimated_remaining_seconds': 70, 'estimated_total_seconds': 170}


def test_frontend_estimator_server_countdown_and_legacy_queue():
    frontend = Path(__file__).resolve().parents[2].parent / 'frontend' / 'public' / 'js' / 'api.js'
    script = r'''(async () => {
      const api = await import('file://' + process.argv[1]);
      let now = Date.parse('2026-01-01T00:05:00Z'); Date.now = () => now;
      const files = Array.from({length: 64}, (_, i) => ({id:String(i), status:'queued', initial_estimated_seconds:30}));
      const t = {status:'processing', batch_started_at:'2026-01-01T00:00:00Z', files, effective_workers:4};
      let result = api.estimateBatchTiming(t);
      if (result.remaining !== 480 || result.total !== 780) throw Error(JSON.stringify(result));
      if (!api.computeStageProgress(t).etaText.includes('预计剩余约')) throw Error('missing eta label');
      t.estimated_remaining_seconds = 240; t.estimated_total_seconds = 540;
      result = api.estimateBatchTiming(t);
      if (result.remaining !== 240 || result.total !== 540) throw Error('server estimate ignored');
      now += 5000; result = api.estimateBatchTiming(t);
      if (result.remaining !== 235 || result.total !== 540) throw Error('countdown mismatch');
      t.batch_file_ids = ['0']; delete t.estimated_remaining_seconds;
      if (api.estimateBatchTiming(t).remaining !== 30) throw Error('batch scope');
      t.batch_file_ids = []; t.files = [
        ...Array.from({length:5}, (_, i) => ({id:'d'+i,status:'extracted',initial_estimated_seconds:30})),
        ...Array.from({length:10}, (_, i) => ({id:'p'+i,status:'queued',initial_estimated_seconds:30}))
      ];
      if (api.estimateBatchTiming(t).remaining <= 90) throw Error('slow throughput ignored');
    })();'''
    subprocess.run(['node', '-e', script, str(frontend)], check=True)


def test_timing_is_exposed_in_live_progress_detail_and_summary(tmp_path, monkeypatch):
    import asyncio
    import time
    from fastapi.testclient import TestClient
    from ddservice.api import create_app

    async def hold_batch(self, tid, initial_ids=None, force_ids=None, external_retry=False):
        t = self.read(tid)
        t['status'] = 'processing'
        self.states[tid] = t
        try:
            await asyncio.sleep(5)
        finally:
            self.states.pop(tid, None)
            self.running.pop(tid, None)

    monkeypatch.setattr(module.Workflow, 'process', hold_batch)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.get('/local')
        response = client.post('/api/v2/tasks', data={'company': '测试企业', 'amount_wan': '100', 'type_id': 'M03'},
                               files={'files': ('材料.txt', '测试数据'.encode())})
        assert response.status_code == 202
        tid = response.json()['id']
        for _ in range(100):
            progress = client.get(f'/api/v2/tasks/{tid}?view=progress').json()
            if progress['status'] == 'processing': break
            time.sleep(.01)
        detail = client.get(f'/api/v2/tasks/{tid}?view=workbench').json()
        listing = client.get('/api/v2/tasks?summary=true').json()
        summary = next(x for x in listing if x['id'] == tid)
        for result in (progress, detail, summary):
            assert result['estimated_remaining_seconds'] >= 3
            assert result['estimated_total_seconds'] >= result['estimated_remaining_seconds']
            assert result['effective_workers'] > 0


def test_completed_batch_reports_its_actual_duration():
    result = module.estimate_batch_timing({'status': 'review', 'batch_actual_seconds': 47.4, 'files': []}, 4)
    assert result == {'estimated_remaining_seconds': 0, 'estimated_total_seconds': 47}

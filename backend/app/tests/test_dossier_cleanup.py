"""Recoverable archive cleanup; never remove original files or reports."""
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings


def seed(root, number=1, status='review', deleted=False):
    tid=f'{number:032x}'
    folder=root/'tasks'/tid;folder.mkdir(parents=True,exist_ok=True)
    task={'id':tid,'company':f'隔离测试企业{number}','status':status,'created_at':'2026-10-08T10:00:00+08:00',
          'files':[],'reports':[{'version':1}],'revision':1,'fields':{'申请人名称':{'value':'原始企业'}}}
    if deleted:task['deleted_at']='2026-10-08T11:00:00+08:00'
    (folder/'task.json').write_text(json.dumps(task,ensure_ascii=False))
    (folder/'original.txt').write_bytes(b'original evidence')
    (folder/'report-v1.docx').write_bytes(b'preserved report')
    return tid,task


def test_delete_restore_preserves_evidence_and_survives_restart(tmp_path):
    tid,original=seed(tmp_path,status='generated');folder=tmp_path/'tasks'/tid
    settings=Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.delete(f'/api/v2/tasks/{tid}').status_code==401
        assert client.post(f'/api/v2/tasks/{tid}/restore').status_code==401
        client.get('/local')
        assert client.delete(f'/api/v2/tasks/{tid}',headers={'Origin':'http://evil.test'}).status_code==403
        response=client.delete(f'/api/v2/tasks/{tid}')
        assert response.status_code==200 and response.json()['recoverable'] is True
        assert client.delete(f'/api/v2/tasks/{tid}').status_code==200
        assert client.get('/api/v2/tasks').json()==[]
        assert client.get('/api/v2/tasks?deleted=true').json()[0]['id']==tid
        assert client.get(f'/api/v2/tasks/{tid}').status_code==404
        assert client.get(f'/api/v2/tasks/{tid}/reports/1').status_code==404
        assert (folder/'original.txt').read_bytes()==b'original evidence'
        assert (folder/'report-v1.docx').read_bytes()==b'preserved report'
        saved=json.loads((folder/'task.json').read_text());saved.pop('deleted_at')
        assert saved==original
    with TestClient(create_app(settings)) as client:
        client.get('/local')
        assert client.get('/api/v2/tasks?deleted=true').json()[0]['id']==tid
        assert client.post(f'/api/v2/tasks/{tid}/restore').status_code==200
        assert client.post(f'/api/v2/tasks/{tid}/restore').status_code==200
        assert client.get('/api/v2/tasks').json()[0]['id']==tid
        assert client.get('/api/v2/tasks?deleted=true').json()==[]
        assert json.loads((folder/'task.json').read_text())==original
        assert (folder/'original.txt').read_bytes()==b'original evidence'


@pytest.mark.parametrize('status',['uploading','queued','processing','generating'])
def test_processing_archive_cannot_be_deleted(tmp_path,status):
    tid,_=seed(tmp_path)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.get('/local')
        path=tmp_path/'tasks'/tid/'task.json'
        task=json.loads(path.read_text());task['status']=status;path.write_text(json.dumps(task))
        assert client.delete(f'/api/v2/tasks/{tid}').status_code==409
        assert 'deleted_at' not in json.loads(path.read_text())


def test_listing_filters_deleted_before_limit_and_validates_ids(tmp_path):
    for i in range(1,37):
        tid,_=seed(tmp_path,i,deleted=i>30)
        os.utime(tmp_path/'tasks'/tid/'task.json',(1000+i,1000+i))
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.get('/local')
        assert len(client.get('/api/v2/tasks').json())==30
        assert len(client.get('/api/v2/tasks?deleted=true').json())==6
        assert client.delete('/api/v2/tasks/not-a-task').status_code==404
        assert client.post('/api/v2/tasks/not-a-task/restore').status_code==404
        assert client.post('/api/v2/tasks/'+'f'*32+'/restore').status_code==404


def test_cleanup_does_not_follow_a_task_symlink_outside_root(tmp_path):
    tid,_=seed(tmp_path/'outside',deleted=True)
    root=tmp_path/'service';(root/'tasks').mkdir(parents=True)
    (root/'tasks'/tid).symlink_to(tmp_path/'outside'/'tasks'/tid,target_is_directory=True)
    with TestClient(create_app(Settings(data_dir=root))) as client:
        client.get('/local')
        assert client.delete(f'/api/v2/tasks/{tid}').status_code==403
        assert client.post(f'/api/v2/tasks/{tid}/restore').status_code==403
        assert client.delete(f'/api/v2/tasks/{tid}/permanent').status_code==403
        batch=client.delete('/api/v2/tasks/deleted')
        assert batch.status_code==200
        assert batch.json()['count']==0
        assert (tmp_path/'outside'/'tasks'/tid/'task.json').exists()
        assert 'deleted_at' in json.loads((tmp_path/'outside'/'tasks'/tid/'task.json').read_text())


def test_permanent_delete_single_requires_trash_and_removes_folder(tmp_path):
    active_tid,_=seed(tmp_path,1,deleted=False)
    trashed_tid,_=seed(tmp_path,2,deleted=True)
    settings=Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.delete(f'/api/v2/tasks/{trashed_tid}/permanent').status_code==401
        client.get('/local')
        assert client.delete(f'/api/v2/tasks/{trashed_tid}/permanent',headers={'Origin':'http://evil.test'}).status_code==403
        # Active archive cannot be permanently deleted before soft-delete
        assert client.delete(f'/api/v2/tasks/{active_tid}/permanent').status_code==409
        assert (tmp_path/'tasks'/active_tid).exists()
        # Trashed archive can be permanently deleted and disk files are removed
        resp=client.delete(f'/api/v2/tasks/{trashed_tid}/permanent')
        assert resp.status_code==200
        body=resp.json()
        assert body['purged']==trashed_tid
        assert body['freed_bytes']>0
        assert not (tmp_path/'tasks'/trashed_tid).exists()
        assert client.get('/api/v2/tasks?deleted=true').json()==[]
        assert len(client.get('/api/v2/tasks').json())==1
        # Second permanent delete returns 404
        assert client.delete(f'/api/v2/tasks/{trashed_tid}/permanent').status_code==404


def test_permanent_delete_all_deleted_clears_trash_only(tmp_path):
    keep_tid,_=seed(tmp_path,1,deleted=False)
    del_a,_=seed(tmp_path,2,deleted=True)
    del_b,_=seed(tmp_path,3,deleted=True)
    settings=Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.delete('/api/v2/tasks/deleted').status_code==401
        client.get('/local')
        assert client.delete('/api/v2/tasks/deleted',headers={'Origin':'http://evil.test'}).status_code==403
        resp=client.delete('/api/v2/tasks/deleted')
        assert resp.status_code==200
        body=resp.json()
        assert body['count']==2
        assert set(body['purged'])=={del_a,del_b}
        assert body['freed_bytes']>0
        assert not (tmp_path/'tasks'/del_a).exists()
        assert not (tmp_path/'tasks'/del_b).exists()
        assert (tmp_path/'tasks'/keep_tid/'task.json').exists()
        assert client.get('/api/v2/tasks?deleted=true').json()==[]
        assert [t['id'] for t in client.get('/api/v2/tasks').json()]==[keep_tid]
        # Idempotent when trash is already empty
        second=client.delete('/api/v2/tasks/deleted')
        assert second.status_code==200 and second.json()['count']==0

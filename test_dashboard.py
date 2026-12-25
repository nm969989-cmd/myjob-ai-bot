"""Offline Flask regressions. No polling workers, messages or applications."""
import csv
import importlib
import io
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ('TELEGRAM_TOKEN', 'TELEGRAM_BOT_TOKEN', 'GEMINI_API_KEY', 'GROQ_API_KEY', 'NOTION_API_KEY'):
        monkeypatch.delenv(key, raising=False)
    module = importlib.import_module('main')
    monkeypatch.setattr(module, 'DASHBOARD_TOKEN', 'offline-admin')
    return module, module.app.test_client()


def test_auth_boundaries(dashboard, monkeypatch):
    module, client = dashboard
    assert client.get('/healthz').status_code == 200
    assert client.get('/').status_code == 401
    assert client.get('/api/status').status_code == 401
    assert client.post('/api/pause').status_code == 401
    response = client.get('/api/status', headers={'X-Admin-Token': 'offline-admin'})
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Robots-Tag'] == 'noindex, nofollow'
    assert client.get('/api/status', headers={'Authorization': 'Bearer offline-admin'}).status_code == 200
    monkeypatch.setattr(module, 'DASHBOARD_TOKEN', '')
    assert client.get('/api/status').status_code == 503
    assert client.get('/').status_code == 503
    assert client.get('/healthz').status_code == 200


def test_dashboard_renders_and_escapes_saved_jobs(dashboard):
    _, client = dashboard
    with open('applied_jobs_log.csv', 'w', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(['date', 'title', 'url', 'status'])
        writer.writerow(['<b>date</b>', '<img src=x onerror=alert(1)>', 'javascript:alert(1)', 'Applied'])
    response = client.get('/?token=offline-admin')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '&lt;img' in html
    assert 'href="javascript:' not in html
    assert 'function adminFetch' in html
    assert 'X-Admin-Token' in html


def test_template_failure_is_http_error(dashboard):
    _, client = dashboard
    with patch('builtins.open', side_effect=OSError('private path')):
        response = client.get('/?token=offline-admin')
    assert response.status_code == 500
    assert 'private path' not in response.get_data(as_text=True)


def test_miniapp_aliases(dashboard):
    _, client = dashboard
    for path in ['/app', '/miniapp']:
        response = client.get(path + '?token=offline-admin')
        assert response.status_code == 200
        assert 'X-Admin-Token' in response.get_data(as_text=True)


def test_download_helper_keeps_token_out_of_url(dashboard):
    _, client = dashboard
    html = client.get('/?token=offline-admin').get_data(as_text=True)
    # The admin token must travel in the X-Admin-Token header, never in a URL
    # that ends up in browser history or access logs.
    assert "url.searchParams.set('token'" not in html
    assert 'async function downloadAdminFile' in html
    assert "headers.set('X-Admin-Token', adminToken)" in html


def test_logs_route_escapes_and_hides_errors(dashboard):
    _, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    assert client.get('/logs').status_code == 401
    with open('debug.log', 'w', encoding='utf-8') as handle:
        handle.write('<script>alert(1)</script>\n')
    response = client.get('/logs', headers=auth)
    assert response.status_code == 200
    assert '<script>alert(1)</script>' not in response.get_data(as_text=True)
    assert '&lt;script&gt;' in response.get_data(as_text=True)

    with patch('builtins.open', side_effect=OSError('secret-path')):
        failed = client.get('/logs', headers=auth)
    assert failed.status_code == 500
    assert 'secret-path' not in failed.get_data(as_text=True)


def test_api_errors_do_not_leak_exception_details(dashboard):
    _, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    # A failing resume build must not echo the exception text to the client.
    with patch('subprocess.run', side_effect=OSError('/private/path/generate_resume.py')):
        response = client.post('/api/regenerate_resume', headers=auth)
    assert response.status_code == 200
    body = response.get_json()
    assert body['status'] == 'error'
    assert 'private' not in body['message']

    # Empty/absent JSON bodies must not crash the route with an AttributeError.
    for path in ('/api/manual_apply', '/api/update_profile', '/api/mark_crm', '/api/add_channel'):
        response = client.post(path, headers=auth, data=b'', content_type='application/json')
        assert response.status_code == 200
        assert response.get_json()['status'] == 'error'


def test_upload_rejects_wrong_extension_case_insensitively(dashboard):
    _, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    pdf = (io.BytesIO(b'%PDF-1.4 test'), 'resume.PDF')
    response = client.post('/api/upload_resume', headers=auth,
                           data={'resume': pdf}, content_type='multipart/form-data')
    assert response.get_json()['status'] == 'success'

    txt = (io.BytesIO(b'nope'), 'resume.txt')
    response = client.post('/api/upload_resume', headers=auth,
                           data={'resume': txt}, content_type='multipart/form-data')
    assert response.get_json()['status'] == 'error'

    state = (io.BytesIO(b'{}'), 'state.JSON')
    response = client.post('/api/upload_auth', headers=auth,
                           data={'auth': state}, content_type='multipart/form-data')
    assert response.get_json()['status'] == 'success'


def test_screenshot_route_does_not_traverse_out_of_directory(dashboard, tmp_path):
    _, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    (tmp_path / 'screenshots').mkdir()
    secret = tmp_path / 'secret.txt'
    secret.write_text('top-secret', encoding='utf-8')
    response = client.get('/screenshots/../secret.txt', headers=auth)
    assert response.status_code in (400, 403, 404)
    assert b'top-secret' not in response.get_data()


def test_update_profile_allows_empty_and_persists_atomically(dashboard, tmp_path):
    module, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    module.safe_save_json('profile.json', {'last_name': 'Kumar', 'portfolio': 'https://old.example'})
    monkey_cache = None
    module._PROFILE_CACHE = monkey_cache
    module._PROFILE_CACHE_MTIME = 0

    r = client.post('/api/update_profile', headers=auth, json={'field': 'last_name', 'value': ''})
    assert r.get_json()['status'] == 'success'
    assert module.load_profile()['last_name'] == ''
    assert module.load_profile()['portfolio'] == 'https://old.example'

    bad = client.post('/api/update_profile', headers=auth, json={'field': 'bad field!', 'value': 'x'})
    assert bad.get_json()['status'] == 'error'


def test_regenerate_resume_uses_sys_executable(dashboard):
    import subprocess as sp
    module, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    with patch('subprocess.run') as run_mock:
        r = client.post('/api/regenerate_resume', headers=auth)
    assert r.get_json()['status'] == 'success'
    args, kwargs = run_mock.call_args
    assert args[0][0] == sys.executable
    assert args[0][1].endswith('generate_resume.py')
    assert kwargs.get('check') is True and kwargs.get('cwd')


def test_generate_resume_script_runs_standalone_in_clean_dir(tmp_path):
    import subprocess as sp
    import shutil
    import sys as _sys
    repo = Path(__file__).resolve().parent
    shutil.copy2(repo / 'generate_resume.py', tmp_path / 'generate_resume.py')
    (tmp_path / 'profile.json').write_text(
        '{"full_name": "Test Candidate", "email": "t@example.com", "phone": "+91 9000000000", "skills": "Python"}',
        encoding='utf-8',
    )
    proc = sp.run([_sys.executable, str(tmp_path / 'generate_resume.py')], cwd=tmp_path,
                  capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    pdf = tmp_path / 'resume.pdf'
    assert pdf.exists() and pdf.read_bytes().startswith(b'%PDF-')


def test_upload_resume_and_auth_validate_content(dashboard, tmp_path):
    _, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    bad_pdf = client.post('/api/upload_resume', headers=auth,
                          data={'resume': (io.BytesIO(b'plain text'), 'resume.pdf')},
                          content_type='multipart/form-data')
    assert bad_pdf.get_json()['status'] == 'error'
    assert not (tmp_path / 'resume.pdf').exists()

    ok_pdf = client.post('/api/upload_resume', headers=auth,
                         data={'resume': (io.BytesIO(b'%PDF-1.4\nhello\n%%EOF\n'), 'resume.PDF')},
                         content_type='multipart/form-data')
    assert ok_pdf.get_json()['status'] == 'success'
    assert (tmp_path / 'resume.pdf').read_bytes().startswith(b'%PDF-')

    bad_json = client.post('/api/upload_auth', headers=auth,
                           data={'auth': (io.BytesIO(b'{not-json'), 'auth.json')},
                           content_type='multipart/form-data')
    assert bad_json.get_json()['status'] == 'error'
    assert not (tmp_path / 'instahyre_auth.json').exists()


def test_add_channel_persists_and_rejects_traversal(dashboard, tmp_path, monkeypatch):
    module, client = dashboard
    monkeypatch.setattr(module, 'TARGET_CHANNELS', list(module.TARGET_CHANNELS))
    auth = {'X-Admin-Token': 'offline-admin'}
    bad = client.post('/api/add_channel', headers=auth, json={'channel': '../evil/path'})
    assert bad.get_json()['status'] == 'error'
    ok = client.post('/api/add_channel', headers=auth, json={'channel': '@TestChannel999'})
    assert ok.get_json()['status'] == 'success'
    assert 'TestChannel999' in module.TARGET_CHANNELS
    import json as _json
    saved = _json.loads((tmp_path / 'custom_channels.json').read_text(encoding='utf-8'))
    assert 'TestChannel999' in saved


def test_manual_apply_url_validation_and_failure_status(dashboard, tmp_path, monkeypatch):
    module, client = dashboard
    auth = {'X-Admin-Token': 'offline-admin'}
    monkeypatch.setattr(module, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(module, '_APPLIED_JOBS_CACHE', None)
    monkeypatch.setattr(module, 'bypass_blog_redirect', lambda u: u)

    for bad_url in ('ftp://example.com/x', 'javascript:alert(1)', 'http://example.com:badport/x'):
        r = client.post('/api/manual_apply', headers=auth, json={'url': bad_url})
        assert r.get_json()['status'] == 'error', bad_url

    class SyncThread:
        def __init__(self, target=None, args=(), kwargs=None, **kw):
            self._target, self._args, self._kwargs = target, args, kwargs or {}
        def start(self):
            self._target(*self._args, **self._kwargs)

    monkeypatch.setattr(module, 'Thread', SyncThread)

    def fake_fail(url, jd=''):
        module._APPLY_LOCAL.deferred_busy = False
        return False

    monkeypatch.setattr(module, 'run_playwright_apply', fake_fail)
    r = client.post('/api/manual_apply', headers=auth, json={'url': 'https://jobs.example.com/1'})
    assert r.get_json()['status'] == 'success'
    rows = list(csv.reader((tmp_path / 'applied_jobs_log.csv').read_text(encoding='utf-8').splitlines()))
    assert rows[-1][3] == 'Failed'
    assert module.load_stats()['failed'] == 1
    assert module.load_stats()['applied'] == 0

    def fake_ok(url, jd=''):
        module._APPLY_LOCAL.deferred_busy = False
        return True

    monkeypatch.setattr(module, 'run_playwright_apply', fake_ok)
    client.post('/api/manual_apply', headers=auth, json={'url': 'https://jobs.example.com/2'})
    assert 'https://jobs.example.com/2' in module.load_applied_jobs()
    assert module.load_stats()['applied'] == 1

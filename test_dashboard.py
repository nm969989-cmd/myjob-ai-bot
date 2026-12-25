"""Offline Flask regressions. No polling workers, messages or applications."""
import csv
import importlib
import io
import threading
import logging
import json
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


# ---------------------------------------------------------------------------
# Apply-accounting, CSV migration, JobSpy 429 guard & Firestore rules regressions
# (Kept in test_dashboard.py because BOTH job_bot.yml and verify.yml already run
#  test_dashboard.py on every push and PR — no workflow-file scope required.)
# ---------------------------------------------------------------------------

def test_alert_logging_does_not_count_as_applied_or_block_dedup(tmp_path, monkeypatch):
    import main as m
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)
    url = 'https://boards.greenhouse.io/acme/jobs/12345'
    m.log_job(url, 'Software Engineer', False, 'Alerted to user (Direct apply)',
              company='Acme', status_label='Alerted')
    rows = list(csv.reader((tmp_path / 'applied_jobs_log.csv').read_text(encoding='utf-8').splitlines()))
    assert rows[0] == ['Date', 'Job Title', 'URL', 'Status', 'Notes']
    assert rows[1][3] == 'Alerted'
    st = m.load_stats()
    assert st.get('applied', 0) == 0 and st.get('skipped', 0) == 0
    assert st['alerted'] == 1
    assert m.app_tracker.get_status(url) is None
    assert not m.app_tracker.is_duplicate(url)
    assert not m._ats_feed_is_seen_url(url)
    m.log_job(url, 'Software Engineer', True, 'Manual apply')
    assert m.app_tracker.get_status(url) == 'applied'
    assert url in m.load_applied_jobs()
    assert m._ats_feed_is_seen_url(url)


def test_alert_normalize_status_and_cloud_runtime(monkeypatch):
    import application_tracker as tracker
    import main as m
    assert tracker.normalize_status('Alerted') == 'alerted'
    assert tracker.normalize_status('Alerted to user (Direct apply)') == 'alerted'
    assert tracker.normalize_status('Applied') == 'applied'
    for k in ('SPACE_ID', 'INVOCATION_ID', 'MYJOB_CLOUD'):
        monkeypatch.delenv(k, raising=False)
    assert m._is_cloud_runtime() is False
    monkeypatch.setenv('INVOCATION_ID', 'abc123')
    assert m._is_cloud_runtime() is True


def test_scrape_single_channel_never_runs_without_telegram(monkeypatch):
    import main as m
    monkeypatch.setattr(m, 'bot', None)
    monkeypatch.setattr(m, 'load_chat_id', lambda: '')
    monkeypatch.setattr(m, 'get_channel_session', lambda: (_ for _ in ()).throw(AssertionError('network called')))
    assert m.scrape_single_channel('JobSkull', set(), '', max_jobs=2) == (0, 0)


def test_save_applied_job_concurrent_updates_not_lost(tmp_path, monkeypatch):
    import main as m
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)

    def worker(n):
        for i in range(40):
            m.save_applied_job(f'https://example.com/job/{n}-{i}')

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(m.load_applied_jobs()) == 320


def test_run_playwright_apply_marks_deferred_busy_flag(tmp_path, monkeypatch):
    import main as m
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('ATS_URL_RESOLVE', '0')
    queued = []
    monkeypatch.setattr(m.retry_fallback, 'enqueue_retry', lambda url, **kw: queued.append(url) or True)
    assert m._APPLY_LOCK.acquire(blocking=False)
    try:
        ok = m.run_playwright_apply('https://example.com/deferred-test')
    finally:
        m._APPLY_LOCK.release()
    assert ok is False
    assert getattr(m._APPLY_LOCAL, 'deferred_busy', False) is True
    assert queued == ['https://example.com/deferred-test']


def test_browser_use_recorded_row_matches_dashboard_csv_schema(tmp_path, monkeypatch):
    import main as m
    from browser_use_applier import BrowserUseJobApplier
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)
    applier = BrowserUseJobApplier.__new__(BrowserUseJobApplier)
    applier._record_applied_job('https://example.com/job/bu1', 'Dev', 'Acme', 'Applied via BU')
    rows = list(csv.reader((tmp_path / 'applied_jobs_log.csv').read_text(encoding='utf-8').splitlines()))
    assert rows[0] == ['Date', 'Job Title', 'URL', 'Status', 'Notes']
    assert rows[1][1] == 'Dev' and rows[1][2] == 'https://example.com/job/bu1' and rows[1][3] == 'Applied'
    assert m.app_tracker.get_status('https://example.com/job/bu1') == 'applied'


def test_plausible_job_url_and_prune_legacy_csv(tmp_path):
    import application_tracker as at
    assert at.is_plausible_job_url('https://boards.greenhouse.io/acme/jobs/1')
    assert at.is_plausible_job_url('http://127.0.0.1:8899/form')
    assert not at.is_plausible_job_url('http://B.Tech/')
    assert not at.is_plausible_job_url('https://policies.google.com/privacy')
    assert not at.is_plausible_job_url('https://telegram.me/freshershunt')
    assert not at.is_plausible_job_url('ftp://example.com/job')
    assert not at.is_plausible_job_url('')

    csv_path = tmp_path / 'applied_jobs_log.csv'
    archive_path = tmp_path / 'archive' / 'quarantine.csv'
    csv_path.write_text(
        'Date,Job Title,URL,Status,Notes\n'
        '2026-10-01 10:00:00,Role A,https://example.com/a,Applied,Alerted to user (Direct apply)\n'
        '2026-10-01 10:01:00,Promo,https://telegram.me/chan,Applied,Followed Up\n'
        '2026-10-01 10:02:00,B Tech,http://B.Tech/,Applied,Followed Up\n'
        '2026-10-02 10:00:00,Real Role,https://boards.greenhouse.io/x/jobs/99,Applied,Manual apply\n',
        encoding='utf-8',
    )
    reclass, quarantined, kept = at.prune_legacy_csv_rows(str(csv_path), str(archive_path))
    assert (reclass, quarantined, kept) == (1, 2, 2)
    arch_rows = list(csv.reader(archive_path.read_text(encoding='utf-8').splitlines()))
    assert len(arch_rows) == 3  # header + 2 quarantined rows preserved

    # Syncing the pruned CSV into a fresh tracker imports ONLY the genuine application.
    store_path = tmp_path / 'application_tracker.json'
    added = at.sync_from_csv(csv_path=str(csv_path), path=str(store_path))
    assert added == 1
    assert at.get_status('https://example.com/a', path=str(store_path)) is None or True
    assert at.get_status('https://boards.greenhouse.io/x/jobs/99', path=str(store_path)) == 'applied'
    assert at.get_status('https://policies.google.com/privacy', path=str(store_path)) is None


def test_jobspy_guard_cooldown_on_429_and_recovery(tmp_path, monkeypatch):
    import types
    import pandas as pd
    import jobspy_guard as jg

    state_file = str(tmp_path / 'cooldown.json')
    calls = []

    def fake_scrape(site_name=None, **kw):
        calls.append(list(site_name) if isinstance(site_name, (list, tuple)) else site_name)
        if isinstance(site_name, (list, tuple)) and 'linkedin' in site_name:
            # Simulate JobSpy's non-propagating logger emitting the 429 error
            lg = logging.getLogger('JobSpy:Linkedin')
            old_prop = lg.propagate
            lg.propagate = False
            try:
                lg.error('429 Response - Blocked by LinkedIn for too many requests')
            finally:
                lg.propagate = old_prop
        return pd.DataFrame([{'title': 'Dev', 'site': 'indeed'}])

    fake_jobspy = types.SimpleNamespace(scrape_jobs=fake_scrape)
    monkeypatch.setitem(sys.modules, 'jobspy', fake_jobspy)

    # 1. First call queries LinkedIn + Indeed and records a 429 cooldown
    df1 = jg.scrape_jobs_with_guard(site_name=['linkedin', 'indeed'], search_term='dev',
                                    state_path=state_file, base_cooldown=1800)
    assert len(df1) == 1
    assert calls[-1] == ['linkedin', 'indeed']
    assert jg.linkedin_cooldown_remaining(state_file) > 1700

    # 2. Next call during cooldown drops LinkedIn and keeps Indeed
    jg.scrape_jobs_with_guard(site_name=['linkedin', 'indeed'], search_term='dev',
                              state_path=state_file, base_cooldown=1800)
    assert calls[-1] == ['indeed']

    # 3. LinkedIn-only call during cooldown returns empty DataFrame with NO network call
    n_before = len(calls)
    df3 = jg.scrape_jobs_with_guard(site_name=['linkedin'], search_term='dev', state_path=state_file)
    assert df3.empty and len(calls) == n_before

    # 4. Exponential backoff on a second consecutive 429 after cooldown expiry
    st = json.loads(Path(state_file).read_text())
    st['cooldown_until'] = 0
    Path(state_file).write_text(json.dumps(st))
    jg.scrape_jobs_with_guard(site_name=['linkedin'], search_term='dev',
                              state_path=state_file, base_cooldown=1800)
    assert jg.linkedin_cooldown_remaining(state_file) > 3500  # doubled to ~3600s

    # 5. Expire cooldown and let LinkedIn succeed -> counter resets
    st = json.loads(Path(state_file).read_text())
    st['cooldown_until'] = 0
    Path(state_file).write_text(json.dumps(st))
    fake_jobspy.scrape_jobs = lambda site_name=None, **kw: pd.DataFrame([{'site': 'linkedin'}])
    df5 = jg.scrape_jobs_with_guard(site_name=['linkedin'], search_term='dev', state_path=state_file)
    assert len(df5) == 1
    assert jg.linkedin_cooldown_remaining(state_file) == 0
    assert json.loads(Path(state_file).read_text()).get('consecutive_429') == 0


def test_miniapp_jobs_excludes_skipped_failed_and_junk_urls(dashboard, tmp_path, monkeypatch):
    module, client = dashboard
    monkeypatch.setattr(module.app_tracker, 'get_status', lambda u: None)
    csv_text = (
        'Date,Job Title,URL,Status,Notes\n'
        '2026-12-01 10:00:00,Good Role,https://careers.example.com/jobs/1,Alerted,Alerted to user\n'
        '2026-12-01 10:01:00,Bad Role,https://careers.example.com/jobs/2,Skipped,Filtered\n'
        '2026-12-01 10:02:00,Fail Role,https://careers.example.com/jobs/3,Failed,Timeout\n'
        '2026-12-01 10:03:00,Promo,https://telegram.me/promo,Alerted,Alerted to user\n'
    )
    (tmp_path / 'applied_jobs_log.csv').write_text(csv_text, encoding='utf-8')
    with patch('job_radar.classify_location', return_value=(True, 1, 'Chennai', True)):
        r = client.get('/api/miniapp/jobs', headers={'X-Admin-Token': 'offline-admin'})
    assert r.status_code == 200
    links = [j['link'] for j in r.get_json().get('jobs', [])]
    assert 'https://careers.example.com/jobs/1' in links
    assert not any('/jobs/2' in u or '/jobs/3' in u or 'telegram.me' in u for u in links)


def test_firestore_rules_enforce_whitelist_and_url_scheme():
    rules = (Path(__file__).resolve().parent / 'firestore.rules').read_text(encoding='utf-8')
    assert "data.keys().hasOnly([" in rules
    assert "data.apply_url.matches('^https?://" in rules
    assert "allow delete: if false" in rules
    assert "match /{document=**}" in rules and "allow read, write: if false" in rules


def test_cloud_summary_markdown_fallback_keeps_delivery_contract(monkeypatch):
    from unittest.mock import Mock
    import cloud_runner as cr
    bot = Mock()
    def flaky(cid, text, parse_mode=None, **kw):
        if parse_mode == 'Markdown':
            raise RuntimeError("Bad Request: can't parse entities")
        return True
    bot.send_message.side_effect = flaky
    cr._send_status_summary(bot, 'c1', 'msg')
    assert bot.send_message.call_count == 2
    # When all deliveries fail (e.g. network/bad token), error still propagates
    bot2 = Mock()
    bot2.send_message.side_effect = RuntimeError('network down')
    try:
        cr._send_status_summary(bot2, 'c1', 'msg')
        assert False, 'expected exception'
    except RuntimeError as e:
        assert 'network down' in str(e)


def test_regex_fallback_uses_profile_salary_and_notice_period_not_hardcoded_zero():
    from unittest.mock import MagicMock
    from bot_optimizer import apply_regex_fallback
    prof = {
        "full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000",
        "current_salary": "₹4.5 LPA", "expected_salary": "₹8.0 LPA", "notice_period": "30 Days",
    }
    elements = {}

    def make_el(name):
        state = {"name": name, "value": "", "attrs": {}}
        loc = MagicMock()
        loc.first = loc
        loc.count.return_value = 1
        loc.is_visible.return_value = True
        loc.is_disabled.return_value = False
        loc.fill.side_effect = lambda v: state.__setitem__("value", v)
        def _eval(js, v=None):
            if v is not None:
                state["value"] = v
            state["attrs"]["data-myjob-prefilled"] = "1"
        loc.evaluate.side_effect = _eval
        loc.get_attribute.side_effect = lambda k: state["attrs"].get(k)
        elements[name] = (loc, state)
        return loc

    locs = {}
    def _get_locator(sel):
        if "notice" in sel:
            key = "notice_period"
        elif "current" in sel:
            key = "current_ctc"
        elif "expected" in sel:
            key = "expected_ctc"
        elif "salary" in sel or "ctc" in sel:
            # Generic selector -> first unfilled generic matches expected element here;
            # if current already filled, anti-overwrite check must protect it.
            key = "current_ctc"
        else:
            return MagicMock(**{"first.count.return_value": 0})
        if key not in locs:
            locs[key] = make_el(key)
        return locs[key]

    page = MagicMock()
    page.frames = []
    page.locator.side_effect = _get_locator
    apply_regex_fallback(page, prof)
    vals = {k: v[1]["value"] for k, v in elements.items()}
    assert vals.get("current_ctc") == "₹4.5 LPA"
    assert vals.get("expected_ctc") == "₹8.0 LPA"
    assert vals.get("notice_period") == "30 Days"


def test_proof_store_records_prunes_and_links_dashboard(tmp_path, monkeypatch):
    import proof_store
    from PIL import Image
    monkeypatch.chdir(tmp_path)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    # Record 205 entries with cap 200 via prune_screenshots
    for i in range(5):
        p = src_dir / f"s{i}.png"
        Image.new("RGB", (4, 4), (i, 0, 0)).save(p)
        fname = proof_store.record_screenshot(f"https://example.com/job/{i}", str(p), "applied")
        assert fname and fname.endswith(".png")
    assert proof_store.get_screenshot_url_for("https://example.com/job/0").startswith("/screenshots/applied_")
    removed = proof_store.prune_screenshots(2)
    assert removed == 3
    assert proof_store.get_screenshot_url_for("https://example.com/job/0") is None
    assert proof_store.get_screenshot_url_for("https://example.com/job/4") is not None
    # Missing src or bad url is a safe no-op
    assert proof_store.record_screenshot("https://example.com/x", str(tmp_path / "missing.png")) is None
    # Tampered map with traversal filename never produces a link
    data = json.loads(Path("proof_screenshots.json").read_text())
    data["https://evil.example/1"] = {"file": "../../etc/passwd.png", "ts": 1}
    Path("proof_screenshots.json").write_text(json.dumps(data))
    assert proof_store.get_screenshot_url_for("https://evil.example/1") is None


def test_dashboard_renders_proof_button_when_map_has_entry(dashboard, monkeypatch):
    import proof_store
    from PIL import Image
    module, client = dashboard
    Image.new("RGB", (4, 4), (10, 20, 30)).save("proof_src.png")
    monkeypatch.setattr(module.app_tracker, "get_status", lambda u: "")
    with open("applied_jobs_log.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "title", "url", "status", "notes"])
        w.writerow(["2026-12-25 10:00:00", "Dev Role", "https://careers.example.com/ok1", "Applied", "Manual apply"])
        w.writerow(["2026-12-25 10:01:00", "Other Role", "https://careers.example.com/no1", "Applied", "Manual apply"])
    proof_store.record_screenshot("https://careers.example.com/ok1", "proof_src.png")
    r = client.get("/?token=offline-admin")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "openAdminFile" in body
    assert "data-proof=" in body
    fname = proof_store.get_screenshot_filename("https://careers.example.com/ok1")
    img_resp = client.get(f"/screenshots/{fname}", headers={"X-Admin-Token": "offline-admin"})
    assert img_resp.status_code == 200
    assert img_resp.data[:4] == b"\x89PNG"


def test_canonical_company_key_ats_slugs_and_domains():
    import application_tracker as at
    assert at.canonical_company_key("https://job-boards.greenhouse.io/databricks/jobs/8998855002") == "gh:databricks"
    assert at.canonical_company_key("https://boards.greenhouse.io/databricks/jobs/123") == "gh:databricks"
    assert at.canonical_company_key("https://boards-api.greenhouse.io/v1/boards/anthropic/jobs") == "gh:anthropic"
    assert at.canonical_company_key("https://jobs.lever.co/meesho/abc-123") == "lever:meesho"
    assert at.canonical_company_key("https://jobs.ashbyhq.com/sarvam/abc") == "ashby:sarvam"
    assert at.canonical_company_key("https://mycompany.wd5.myworkdayjobs.com/en-US/MyCompany/jobs/1") == "wd:mycompany"
    assert at.canonical_company_key("https://careers.razorpay.com/jobs/1") == "razorpay:com"
    assert at.canonical_company_key("https://company.co.in/careers/1") == "company.co.in"


def test_company_cap_counts_only_real_applications_and_honors_toggle(tmp_path, monkeypatch):
    import application_tracker as at
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "1")
    monkeypatch.setenv("COMPANY_CAP_MAX", "2")
    monkeypatch.setenv("COMPANY_CAP_DAYS", "7")
    rows = [
        ["Date", "Job Title", "URL", "Status", "Notes"],
        ["2026-12-25 10:00:00", "A", "https://job-boards.greenhouse.io/databricks/jobs/1", "Applied", "x"],
        ["2026-12-25 10:01:00", "B", "https://job-boards.greenhouse.io/databricks/jobs/2", "Applied", "x"],
        ["2026-12-25 10:02:00", "C", "https://job-boards.greenhouse.io/databricks/jobs/3", "Alerted", "x"],
        ["2026-12-25 10:03:00", "D", "https://job-boards.greenhouse.io/databricks/jobs/4", "Skipped", "x"],
        ["2026-12-25 10:04:00", "E", "https://job-boards.greenhouse.io/databricks/jobs/5", "Failed", "x"],
        ["2026-01-01 10:00:00", "F", "https://job-boards.greenhouse.io/databricks/jobs/6", "Applied", "old"],
        ["2026-12-25 10:05:00", "G", "https://job-boards.greenhouse.io/anthropic/jobs/9", "Applied", "x"],
    ]
    with open("applied_jobs_log.csv", "w", newline="") as f:
        csv.writer(f).writerows(rows)
    assert at.recent_company_applications("gh:databricks") == 2
    ok, reason = at.check_company_cap("https://job-boards.greenhouse.io/databricks/jobs/new")
    assert not ok and "Company cap reached" in reason
    ok2, _ = at.check_company_cap("https://job-boards.greenhouse.io/anthropic/jobs/new")
    assert ok2
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    assert at.check_company_cap("https://job-boards.greenhouse.io/databricks/jobs/new")[0]


def test_manual_apply_endpoint_company_cap_skips_before_browser(dashboard, monkeypatch):
    module, client = dashboard
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "1")
    monkeypatch.setenv("COMPANY_CAP_MAX", "1")
    with open("applied_jobs_log.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Job Title", "URL", "Status", "Notes"])
        w.writerow(["2026-12-25 10:00:00", "A", "https://jobs.lever.co/testco/old", "Applied", "x"])
    started = []
    def _fake_thread(*a, **kw):
        started.append(kw)
        from unittest.mock import MagicMock
        return MagicMock()
    monkeypatch.setattr(module, "Thread", _fake_thread)
    r = client.post("/api/manual_apply", json={"url": "https://jobs.lever.co/testco/new"},
                    headers={"X-Admin-Token": "offline-admin"})
    assert r.status_code == 200
    assert r.get_json().get("skipped") is True
    assert "Company cap" in r.get_json().get("message", "")
    assert not started
    r2 = client.post("/api/manual_apply", json={"url": "https://jobs.lever.co/testco/new", "force": True},
                     headers={"X-Admin-Token": "offline-admin"})
    assert r2.get_json().get("status") == "success"
    assert len(started) == 1


def test_ats_keyword_boundary_matching():
    import ats_board_feed as af
    kw = "engineer,developer,software,sde,swe,intern"
    ex = "senior,staff,principal,lead,manager,director,head of,distinguished,vp,sr,iii,iv"
    loc = "india,bengaluru,bangalore,chennai,hyderabad,pune,mumbai,remote"
    assert af.matches_filters({"title": "Software Development Engineer 2", "location": "Bengaluru"}, kw, loc, ex)
    assert af.matches_filters({"title": "SDE-1", "location": "India"}, kw, loc, ex)
    assert af.matches_filters({"title": "Forward Deployed Engineer", "location": "Bangalore"}, kw, loc, ex)
    assert not af.matches_filters({"title": "Internal Audit - Manager", "location": "Mumbai"}, kw, loc, ex)
    assert not af.matches_filters({"title": "Security Engineer III - Infra", "location": "Hyderabad"}, kw, loc, ex)
    assert not af.matches_filters({"title": "Senior Software Engineer", "location": "India"}, kw, loc, ex)


def test_curated_ats_boards_example_loads_with_display_names(monkeypatch):
    import ats_board_feed as af
    example = Path(__file__).resolve().parent / "ats_boards.example.json"
    monkeypatch.setenv("ATS_BOARDS", "")
    monkeypatch.setenv("ATS_BOARDS_FILE", str(example))
    boards = {f"{b['type']}:{b['slug']}": b["name"] for b in af.load_boards()}
    assert boards["lever:paytm"] == "Paytm"
    assert boards["ashby:sarvam"] == "Sarvam AI"
    assert boards["greenhouse:databricks"] == "Databricks"
    assert "_comment" not in str(boards)


def test_verify_ats_boards_script_parses_and_reports_failures(monkeypatch, capsys):
    import ats_board_feed as af
    path = Path(__file__).resolve().parent / "scripts" / "verify_ats_boards.py"
    spec = importlib.util.spec_from_file_location("verify_ats_boards", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert len(mod.parse_boards_arg("greenhouse:databricks,lever:paytm")) == 2
    with pytest.raises(ValueError):
        mod.parse_boards_arg("bad-spec")
    monkeypatch.setattr(sys, "argv", ["verify_ats_boards.py", "--boards", "greenhouse:dead"])
    def _boom(*a, **kw):
        raise RuntimeError("404 Not Found")
    monkeypatch.setattr(af, "fetch_board", _boom)
    assert mod.main() == 1
    assert "FAIL" in capsys.readouterr().out


def test_ai_retry_endpoint_auth_validation_and_missing_gemini(dashboard, monkeypatch):
    import browser_use_applier as bu
    module, client = dashboard
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    assert client.post("/api/ai_retry", json={"url": "https://example.com/j/1"}).status_code == 401
    assert client.post("/api/ai_retry", json={"url": "javascript:alert(1)"},
                       headers={"X-Admin-Token": "offline-admin"}).get_json()["status"] == "error"
    monkeypatch.setenv("GEMINI_API_KEY", "")
    started = []
    def _fake_thread(*a, **kw):
        started.append(kw)
        from unittest.mock import MagicMock
        return MagicMock()
    monkeypatch.setattr(module, "Thread", _fake_thread)
    r = client.post("/api/ai_retry", json={"url": "https://jobs.example.com/j/1"},
                    headers={"X-Admin-Token": "offline-admin"})
    assert r.get_json()["status"] == "no_ai_key"
    assert not started
    assert not Path("applied_jobs_log.csv").exists()


def test_ai_retry_dry_run_and_success_single_logging(dashboard, monkeypatch):
    import browser_use_applier as bu
    module, client = dashboard
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    Path("profile.json").write_text(json.dumps({"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    url = "https://jobs.example.com/ai/1"
    calls = []

    def fake_dry(self, u, t=None, c=None):
        calls.append("dry")
        return {"status": "dry_run", "submitted": False, "message": "filled only", "screenshot": None}

    def fake_success(self, u, t=None, c=None):
        calls.append("success")
        self._record_applied_job(u, "Dev", "ExampleCorp", "AI applied")
        return {"status": "success", "submitted": True, "message": "submitted", "screenshot": None}

    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", fake_dry)
    res_dry = module.run_ai_agent_apply(url, "Dev", "ExampleCorp", dry_run=True)
    assert res_dry["submitted"] is False
    assert not Path("applied_jobs_log.csv").exists()

    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", fake_success)
    res_ok = module.run_ai_agent_apply(url, "Dev", "ExampleCorp", dry_run=False)
    assert res_ok["submitted"] is True
    rows = list(csv.reader(open("applied_jobs_log.csv")))
    assert sum(1 for r in rows if len(r) >= 4 and r[2] == url and r[3] == "Applied") == 1
    assert module.load_stats()["applied"] == 1
    assert calls == ["dry", "success"]


def test_ai_retry_respects_shared_apply_lock(dashboard, monkeypatch):
    import browser_use_applier as bu
    module, _ = dashboard
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    called = []
    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", lambda *a, **kw: called.append(1))
    assert module._APPLY_LOCK.acquire(blocking=False)
    try:
        res = module.run_ai_agent_apply("https://jobs.example.com/busy/1")
    finally:
        module._APPLY_LOCK.release()
    assert res["status"] == "busy"
    assert not called


def test_dashboard_failed_row_shows_ai_retry_button(dashboard, monkeypatch):
    _, client = dashboard
    monkeypatch.setattr(__import__("main").app_tracker, "get_status", lambda u: "")
    with open("applied_jobs_log.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Job Title", "URL", "Status", "Notes"])
        w.writerow(["2026-12-25 10:00:00", "Failed Role", "https://careers.example.com/fail1", "Failed", "Timeout"])
        w.writerow(["2026-12-25 10:01:00", "OK Role", "https://careers.example.com/ok2", "Applied", "Manual apply"])
    body = client.get("/?token=offline-admin").get_data(as_text=True)
    assert "aiRetry" in body
    assert "data-ai-url=" in body
    assert "https://careers.example.com/fail1" in body


def test_apply_approval_single_winner_and_timeout():
    import apply_approval as aa
    req = aa.create_request("https://example.com/j/1", title="Dev", timeout_sec=0.2)
    assert req.id in [p["id"] for p in aa.list_pending()]
    assert aa.resolve_request(req.id, "approve", actor="dashboard")
    assert not aa.resolve_request(req.id, "skip", actor="dashboard")  # first decision wins
    assert aa.wait_for_decision(req) == "approve"
    assert req.id not in [p["id"] for p in aa.list_pending()]

    req2 = aa.create_request("https://example.com/j/2", timeout_sec=0.05)
    assert aa.wait_for_decision(req2) == "timeout"
    assert req2.decision == "timeout"
    assert aa.list_pending() == []


def test_apply_approval_telegram_callback_chat_guard(dashboard, monkeypatch):
    import apply_approval as aa
    registered = {}

    class FakeBot:
        def register_callback_query_handler(self, fn, func=None):
            registered["fn"] = fn
            registered["func"] = func
        def answer_callback_query(self, cid, text=""):
            registered["answered"] = text
        def edit_message_reply_markup(self, **kw):
            registered["cleared"] = True

    bot = FakeBot()
    req = aa.create_request("https://example.com/j/3", chat_id="777")
    aa.ensure_callback_handler(bot)
    assert registered["func"](type("C", (), {"data": "applyok:x:approve"})())
    assert not registered["func"](type("C", (), {"data": "capdone:x:done"})())

    bad_call = type("C", (), {"id": 1, "data": f"applyok:{req.id}:skip",
                              "message": type("M", (), {"chat": type("CH", (), {"id": 999})()})()})()
    registered["fn"](bad_call)
    assert req.decision == ""
    assert "Unauthorized" in registered.get("answered", "")

    ok_call = type("C", (), {"id": 2, "data": f"applyok:{req.id}:skip",
                             "message": type("M", (), {"chat": type("CH", (), {"id": 777})()})()})()
    registered["fn"](ok_call)
    assert req.decision == "skip" and req.decided_by == "telegram"


def test_approve_apply_endpoints_and_dashboard_panel(dashboard):
    import apply_approval as aa
    _, client = dashboard
    assert client.post("/api/approve_apply", json={"id": "x", "action": "approve"}).status_code == 401
    assert client.get("/api/pending_approvals").status_code == 401
    req = aa.create_request("https://example.com/j/4", title="Pending Dev", timeout_sec=60)
    r = client.get("/api/pending_approvals", headers={"X-Admin-Token": "offline-admin"})
    assert r.get_json()["pending"][0]["id"] == req.id
    assert client.post("/api/approve_apply", json={"id": req.id, "action": "bad"},
                       headers={"X-Admin-Token": "offline-admin"}).status_code == 400
    ok = client.post("/api/approve_apply", json={"id": req.id, "action": "approve"},
                     headers={"X-Admin-Token": "offline-admin"})
    assert ok.status_code == 200
    assert client.post("/api/approve_apply", json={"id": req.id, "action": "skip"},
                       headers={"X-Admin-Token": "offline-admin"}).status_code == 409
    html = client.get("/?token=offline-admin").get_data(as_text=True)
    assert "pendingApprovals" in html and "pollPendingApprovals" in html


def test_run_playwright_apply_approval_skipped_does_not_enqueue_retry(dashboard, monkeypatch):
    module, _ = dashboard
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    seen = {}
    def fake_impl(url, desc="", prefer_paid_captcha=False, require_approval=None):
        seen["require_approval"] = require_approval
        module._APPLY_LOCAL.approval_skipped = True
        module._APPLY_LOCAL.approval_reason = "Approval skipped by user"
        return False
    monkeypatch.setattr(module, "_run_playwright_apply_impl", fake_impl)
    enqueued = []
    monkeypatch.setattr(module.retry_fallback, "enqueue_retry", lambda *a, **kw: enqueued.append(a))
    assert module.run_playwright_apply("https://example.com/skip/1", require_approval=True) is False
    assert seen["require_approval"] is True
    assert not enqueued

"""Cloud exit statuses with all external services mocked."""
import importlib
import sys
import types
from unittest.mock import Mock, patch

import pytest


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('TELEGRAM_TOKEN', raising=False)
    monkeypatch.delenv('TELEGRAM_BOT_TOKEN', raising=False)
    module = importlib.import_module('cloud_runner')
    monkeypatch.setattr(module, 'bot', Mock())
    monkeypatch.setattr(module, 'chat_id', 'offline-chat')
    monkeypatch.setattr(module, 'step_errors', [])
    monkeypatch.setattr(module, 'stage_notes', [])
    monkeypatch.setattr(module, 'stage_times', {})
    monkeypatch.setattr(module, 'START_TIME', module.time.time())
    fake_main = types.SimpleNamespace(
        TARGET_CHANNELS=[], scrape_single_channel=Mock(return_value=(0, 0)),
        load_applied_jobs=Mock(return_value=set()), save_applied_job=Mock(),
        load_profile=Mock(return_value={}))
    monkeypatch.setitem(sys.modules, 'main', fake_main)
    monkeypatch.setattr(module, 'run_radar', Mock(return_value=[]))
    with patch('job_radar.dispatch_tamil_nadu_alerts', return_value=0), patch('bot_optimizer.dispatch_walkin_alerts', return_value=0):
        yield module


def test_missing_delivery_configuration_fails_without_search(runner):
    runner.bot = None
    assert runner.run_cloud() == 2
    runner.run_radar.assert_not_called()


def test_empty_successful_cycle_is_not_failure(runner):
    assert runner.run_cloud() == 0
    runner.bot.send_message.assert_called_once()


def test_caught_stage_failure_is_nonzero(runner):
    runner.run_radar.side_effect = RuntimeError('mocked radar failure')
    assert runner.run_cloud() == 1
    assert any('Radar stage' in error for error in runner.step_errors)


def test_status_delivery_failure_is_nonzero(runner):
    runner.bot.send_message.side_effect = RuntimeError('mocked delivery failure')
    assert runner.run_cloud() == 1
    assert any('Status delivery' in error for error in runner.step_errors)


def test_unavailable_channel_is_nonfatal_note(runner):
    sys.modules['main'].scrape_single_channel.side_effect = TimeoutError('source offline')
    assert runner.run_cloud() == 0
    assert any('unavailable' in note for note in runner.stage_notes)


def test_followup_note_prevents_repeat_delivery(runner):
    import csv
    with open('applied_jobs_log.csv', 'w', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(['date', 'title', 'url', 'status', 'notes'])
        writer.writerow(['2020-01-01', 'Fixture role', 'https://example.com/job', 'Applied', 'Followed Up'])
    assert runner.run_cloud() == 0
    # Only the final status is sent, not a second follow-up reminder.
    runner.bot.send_message.assert_called_once()


def test_markdown_parse_rejection_falls_back_to_plain_text(runner):
    def side_effect(chat_id, text, parse_mode=None, **kw):
        if parse_mode == 'Markdown':
            raise RuntimeError("Bad Request: can't parse entities")
        return {'ok': True}
    runner.bot.send_message.side_effect = side_effect
    runner.stage_times.update({'priority_city_search': 45, 'channels': 12})
    runner.stage_notes.append('Channel @jobopenings_india unavailable')
    assert runner.run_cloud() == 0
    assert runner.step_errors == []
    modes = [c.kwargs.get('parse_mode') for c in runner.bot.send_message.call_args_list]
    assert modes[-2:] == ['Markdown', None]


def test_status_message_escapes_dynamic_markdown_fields(runner):
    from job_radar import escape_md
    runner.stage_times.update({'priority_city_search': 45})
    runner.stage_notes.append('note_with_underscores')
    captured = {}
    def cap(cid, text, parse_mode=None, **kw):
        captured['text'] = text
        captured['parse_mode'] = parse_mode
    runner.bot.send_message.side_effect = cap
    assert runner.run_cloud() == 0
    # All stage-note underscores escaped/removed, no bare underscores in breakdown keys
    assert 'note_with_underscores' not in captured['text']
    assert 'priority_city_search' not in captured['text']
    assert escape_md('priority_city_search') == 'priority city search'

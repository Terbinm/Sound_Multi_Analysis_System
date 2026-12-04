"""判定通知服務測試：觸發條件、停機轉換、去重、首次啟動與寄送失敗重試"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
import pytest

from services.notification_service import (NotificationService, build_message, evaluate, trend_category)

NOW = datetime(2026, 12, 4, 8, 0)
TREND = {'abnormal', 'warning', 'insufficient', 'normal_insufficient'}
KNN = {'abnormal'}


def row(uid, minutes_ago, trend='normal', knn='normal', state='running', note=None, **extra):
    results = {}
    if trend is not None:
        results['trend'] = {'prediction': trend, 'score': 0.71, 'threshold': 0.72,
                            'details': {'below_count': 3, 'window_count': 8, **({'note': note} if note else {})}}
    if knn is not None:
        results['knn'] = {'prediction': knn, 'score': 0.9, 'threshold': 1.0,
                          'details': {'comb_strength': 95.0, 'running_threshold': 15, 'rms_dbfs': -28.7}}
    if state is not None:
        results['state'] = {'prediction': state, 'details': {}}
    results.update(extra)
    return {'analyze_uuid': uid, 'filename': f'CPC016_20261204_{uid}.wav',
            'time': NOW - timedelta(minutes=minutes_ago), 'results': results}


def reasons_of(rows, processed=()):
    return {r['analyze_uuid']: reasons for r, reasons in evaluate(rows, set(processed), NOW, TREND, KNN)}


class TestEvaluate:
    def test_normal_does_not_trigger(self):
        assert reasons_of([row('a', 30)]) == {'a': []}

    def test_trend_and_knn_triggers(self):
        out = reasons_of([row('a', 90, trend='watch'), row('b', 60, knn='abnormal'),
                          row('c', 30, trend='normal', note='insufficient data'), row('d', 10, trend='insufficient')])
        assert out['a'] == ['移動門檻 abnormal']
        assert out['b'] == ['kNN abnormal']
        assert out['c'] == ['移動門檻 normal + insufficient data']
        assert out['d'] == ['移動門檻 insufficient data']

    def test_both_trigger_listed_together(self):
        assert reasons_of([row('a', 30, trend='warning', knn='abnormal')])['a'] == ['移動門檻 warning', 'kNN abnormal']

    def test_stop_only_on_transition(self):
        rows = [row('a', 180), row('b', 120, trend='stopped', knn='stopped', state='stopped'),
                row('c', 60, trend='stopped', knn='stopped', state='stopped')]
        out = reasons_of(rows, processed={'a'})
        assert out == {'b': ['停機'], 'c': []}

    def test_stop_after_processed_stop_not_repeated(self):
        rows = [row('a', 120, trend='stopped', knn='stopped', state='stopped'),
                row('b', 60, trend='stopped', knn='stopped', state='stopped')]
        assert reasons_of(rows, processed={'a'}) == {'b': []}

    def test_normal_insufficient_only_first_of_run(self):
        ni = dict(trend='normal', note='insufficient data')
        rows = [row('a', 300, **ni), row('b', 240, **ni), row('c', 180), row('d', 120, **ni),
                row('e', 60, trend='watch'), row('f', 30, **ni)]
        out = reasons_of(rows)
        assert out['a'] == ['移動門檻 normal + insufficient data']
        assert out['b'] == [] and out['c'] == []
        assert out['d'] == ['移動門檻 normal + insufficient data']
        assert out['f'] == ['移動門檻 normal + insufficient data']

    def test_abnormal_only_first_of_run(self):
        rows = [row('a', 300, trend='watch'), row('b', 240, trend='watch', knn='abnormal'),
                row('c', 180, trend='watch', knn='abnormal'), row('d', 120), row('e', 60, trend='watch', knn='abnormal')]
        out = reasons_of(rows)
        assert out['a'] == ['移動門檻 abnormal']
        assert out['b'] == ['kNN abnormal']
        assert out['c'] == [] and out['d'] == []
        assert out['e'] == ['移動門檻 abnormal', 'kNN abnormal']

    def test_normal_insufficient_after_processed_run_not_repeated(self):
        ni = dict(trend='normal', note='insufficient data')
        assert reasons_of([row('a', 60, **ni), row('b', 30, **ni)], processed={'a'}) == {'b': []}

    def test_waits_for_both_results(self):
        assert reasons_of([row('a', 30, trend=None)]) == {}
        assert reasons_of([row('a', 150, trend=None, knn='abnormal')]) == {'a': ['kNN abnormal']}

    def test_old_recordings_recorded_without_notice(self):
        assert reasons_of([row('a', 60 * 30, trend='watch')]) == {'a': []}

    def test_processed_skipped(self):
        assert reasons_of([row('a', 30, trend='watch')], processed={'a'}) == {}


def test_trend_category():
    assert trend_category({'prediction': 'watch'}) == 'abnormal'
    assert trend_category({'prediction': 'normal', 'details': {'note': 'insufficient data'}}) == 'normal_insufficient'
    assert trend_category(None) is None


def test_build_message_lists_scores_and_thresholds():
    r = row('a', 0, trend='watch', knn='abnormal')
    r['time'] = datetime(2026, 12, 4, 7, 1)
    r['filename'] = 'CPC016_20261204_070100.wav'
    subject, text, html = build_message(r, ['移動門檻 abnormal', 'kNN abnormal'], 'https://sa.example')
    assert subject == '[CPC016] 移動門檻 abnormal、kNN abnormal（12/04 15:01）'
    assert 'CPC016_Gan 移動門檻：abnormal｜分數 0.710｜門檻 0.720' in text
    assert 'kNN：abnormal｜分數 0.900｜門檻 1.000' in text
    assert 'https://sa.example/data/a' in text and '<table' in html


def cfg(**kw):
    base = dict(NOTIFY_DRY_RUN=False, NOTIFY_TREND_TRIGGERS='abnormal,warning,insufficient,normal_insufficient',
                NOTIFY_KNN_TRIGGERS='abnormal', PUBLIC_BASE_URL='', NOTIFY_EMAIL_TO='a@example.com',
                SMTP_HOST='smtp.example.com', SMTP_PORT=587, SMTP_USE_SSL=False, SMTP_USER='', SMTP_PASSWORD='',
                SMTP_FROM='')
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def log():
    col = mongomock.MongoClient().db.notification_log
    col.create_index('analyze_uuid', unique=True)
    return col


class TestProcess:
    def test_first_run_marks_baseline_without_sending(self, log):
        with patch('services.notification_service.send_email') as send:
            counts = NotificationService().process([row('a', 30, trend='watch')], log, cfg(), NOW)
        assert counts['baseline'] == 1 and not send.called

    def test_sends_once(self, log):
        log.insert_one({'analyze_uuid': 'old', 'status': 'baseline'})
        rows = [row('a', 30, trend='watch'), row('b', 20)]
        svc = NotificationService()
        with patch('services.notification_service.send_email') as send:
            first = svc.process(rows, log, cfg(), NOW)
            second = svc.process(rows, log, cfg(), NOW)
        assert first['sent'] == 1 and first['no_trigger'] == 1
        assert second['sent'] == 0 and send.call_count == 1
        assert log.find_one({'analyze_uuid': 'a'})['status'] == 'sent'

    def test_dry_run_does_not_send(self, log):
        log.insert_one({'analyze_uuid': 'old', 'status': 'baseline'})
        with patch('services.notification_service.send_email') as send:
            counts = NotificationService().process([row('a', 30, knn='abnormal')], log, cfg(NOTIFY_DRY_RUN=True), NOW)
        assert counts['dry_run'] == 1 and not send.called

    def test_failed_send_retried_up_to_limit(self, log):
        log.insert_one({'analyze_uuid': 'old', 'status': 'baseline'})
        rows = [row('a', 30, trend='watch')]
        svc = NotificationService()
        with patch('services.notification_service.send_email', side_effect=OSError('連線失敗')) as send:
            for _ in range(5):
                svc.process(rows, log, cfg(), NOW)
        assert send.call_count == 3
        doc = log.find_one({'analyze_uuid': 'a'})
        assert doc['status'] == 'failed' and doc['attempts'] == 3

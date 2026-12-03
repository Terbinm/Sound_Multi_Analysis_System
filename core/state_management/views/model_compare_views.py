"""
模型比對視圖
彙整同一筆錄音在不同模型下的判定，列出判定不一致的錄音
"""
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np
from flask import render_template, request
from flask_login import login_required

from views import views_bp
from views.legacy_trend import compute_trend
from views.stop_warning import compute_run_state
from utils.mongodb_handler import get_db
from config import get_config

logger = logging.getLogger(__name__)

# 比對欄位：同一欄收納的分類方法與顯示名稱；header 為表頭分行顯示的名稱；divider 於欄位左右兩側畫分隔線
# trend 非分析方法，依時間序列計算（views/legacy_trend.py），並併入警告（views/stop_warning.py）
MODEL_GROUPS = [
    {'key': 'trend', 'label': 'CPC016_Gan 移動門檻', 'header': ('CPC016_Gan', '移動門檻'), 'divider': True, 'methods': ()},
    {'key': 'legacy', 'label': 'CPC016_Gan', 'methods': ('cyclegan_rf', 'rf_model', 'random')},
    {'key': 'knn', 'label': '無監督 kNN', 'methods': ('logmel_knn',)},
]
# 分數時序可選的欄位（第一個為預設）；縱軸為分數 ÷ 門檻
CHART_GROUPS = ('trend', 'knn')
# 各欄位的縱軸上限、刻度與說明；移動門檻低於門檻為異常方向，kNN 高於門檻為異常方向
CHART_SPECS = {
    'trend': {'ymin': 0.5, 'ymax': 1.5, 'ticks': [0.5, 0.75, 1, 1.25, 1.5], 'score_label': '正常機率中位數',
              'desc': '縱軸為正常機率中位數 ÷ 移動門檻；虛線（1.0）以下為低於門檻，最近 12 小時內 3 筆以上低於門檻判為異常，'
                      '超出 0.5～1.5 者畫於上下緣。停機與基準不足的錄音無門檻，不繪製。'},
    'knn': {'ymin': 0, 'ymax': 3, 'ticks': [0, 0.5, 1, 1.5, 2, 2.5, 3], 'score_label': '分數',
            'desc': '縱軸為分數 ÷ 門檻；虛線（1.0）以上判為異常，超過 3 者畫於上緣。'},
}
_METHOD_TO_GROUP = {m: g['key'] for g in MODEL_GROUPS for m in g['methods']}
# 舊模型分類步驟的名稱（analyze_features.runs.<id>.steps）
_CLASSIFICATION_STEP = 'Classification'

# 判定結果以英文顯示，與正式機列表一致
PREDICTION_LABELS = {
    'normal': 'normal',
    'abnormal': 'abnormal',
    'stopped': 'stopped',
    'uncertain': 'unknown',
    'unknown': 'unknown',
    'random': 'random',
    'watch': 'abnormal',
    'insufficient': 'insufficient data',
    'running': 'running',
    'partial': 'warning',
    'warning': 'warning',
}
# 停機前一筆補標警告：與下一筆停機錄音的間隔上限（錄音中斷過久時不補標）
WARNING_LOOKAHEAD = timedelta(hours=3)
# 依時間序列計算的欄位
DERIVED_GROUPS = ('state', 'trend')

# 清單篩選：先選模型欄位，再選判定類別；類別與統計卡相同
STATUS_FILTERS = [
    {'key': 'all', 'label': '全部'},
    {'key': 'abnormal', 'label': '異常'},
    {'key': 'normal', 'label': '正常'},
    {'key': 'stopped', 'label': '停機'},
    {'key': 'other', 'label': '其他'},
]
_STATUS_OF = {'abnormal': 'abnormal', 'watch': 'abnormal', 'warning': 'abnormal', 'partial': 'abnormal',
              'normal': 'normal', 'stopped': 'stopped'}

_FILENAME_TIME = re.compile(r'(\d{8})_(\d{6})')
_EPOCH = datetime.min


def _segment_proba_normal(run: Dict[str, Any]) -> List[float]:
    """
    取舊模型各段正常機率

    來源依序為：聚合查詢投影的 segment_proba_normal、執行紀錄的分類步驟
    （steps 為 dict，或經 data_views._normalize_steps 轉成含 name 的列表）。
    """
    values = run.get('segment_proba_normal')
    if values is None:
        steps = run.get('steps')
        step = None
        if isinstance(steps, dict):
            step = steps.get(_CLASSIFICATION_STEP)
        elif isinstance(steps, list):
            step = next((s for s in steps if isinstance(s, dict) and s.get('name') == _CLASSIFICATION_STEP), None)
        segments = (step or {}).get('features_data') or []
        values = [seg.get('proba_normal') for seg in segments if isinstance(seg, dict)]
    return [float(v) for v in values or [] if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _legacy_median(run: Dict[str, Any]) -> Optional[float]:
    """舊模型各段正常機率的中位數；無各段資料時使用摘要內已存的中位數（離線匯入資料）"""
    values = _segment_proba_normal(run)
    if values:
        return float(np.median(values))
    return (run.get('analysis_summary') or {}).get('median_proba_normal')


def build_model_results(runs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    取各模型欄位最近一次成功的判定

    Args:
        runs: 含 analysis_summary、completed_at、analysis_id、error_message 的執行紀錄；
              舊模型另需 steps 或 segment_proba_normal 以計算中位數

    Returns:
        {欄位鍵: {prediction, score, threshold, method, analysis_id, details}}
    """
    latest: Dict[str, Dict[str, Any]] = {}
    for run in runs:
        summary = run.get('analysis_summary') or {}
        group = _METHOD_TO_GROUP.get(summary.get('method'))
        if not group or run.get('error_message') or not run.get('completed_at'):
            continue
        current = latest.get(group)
        if current is None or run['completed_at'] >= current['completed_at']:
            latest[group] = run

    results = {}
    for group, run in latest.items():
        summary = run['analysis_summary']
        # 隨機分類的判定不具意義，不參與比對
        is_random = summary.get('method') == 'random'
        results[group] = {
            'prediction': 'random' if is_random else summary.get('final_prediction') or 'unknown',
            'score': summary.get('score'),
            'threshold': summary.get('threshold'),
            'method': summary.get('method'),
            'reason': summary.get('reason'),
            'details': summary.get('details') or {},
            'raw_prediction': summary.get('raw_prediction'),
            'analysis_id': run.get('analysis_id'),
            # 舊模型各段正常機率中位數（移動門檻用）
            'median': _legacy_median(run) if group == 'legacy' else None,
        }
    return results


def recording_time(filename: Optional[str], fallback: Optional[datetime]) -> Optional[datetime]:
    """由 Edge 檔名取得錄音時間（UTC）；無法解析時使用建立時間"""
    match = _FILENAME_TIME.search(filename or '')
    if match:
        try:
            return datetime.strptime(match.group(1) + match.group(2), '%Y%m%d%H%M%S')
        except ValueError:
            pass
    return fallback


def _status_of(results: Dict[str, Dict[str, Any]], model: str) -> Optional[str]:
    """指定欄位的判定類別；該欄位無結果時回傳 None"""
    res = results.get(model)
    if not res:
        return None
    return _STATUS_OF.get(res.get('prediction'), 'other')


def _load_rows(recordings_col) -> List[Dict[str, Any]]:
    """讀取含分析結果的錄音，僅取摘要欄位，避免載入特徵資料"""
    pipeline = [
        {'$match': {'analyze_features.runs': {'$type': 'object'}}},
        {'$project': {
            'AnalyzeUUID': 1,
            'created_at': 1,
            'filename': '$files.raw.filename',
            'runs': {'$map': {
                'input': {'$objectToArray': '$analyze_features.runs'},
                'as': 'r',
                'in': {
                    'analysis_id': '$$r.v.analysis_id',
                    'analysis_summary': '$$r.v.analysis_summary',
                    'completed_at': '$$r.v.completed_at',
                    'error_message': '$$r.v.error_message',
                    # 舊模型各段正常機率；MongoDB 6.0 無 $median，於 Python 計算
                    'segment_proba_normal': '$$r.v.steps.Classification.features_data.proba_normal',
                },
            }},
        }},
    ]
    rows = []
    for doc in recordings_col.aggregate(pipeline, allowDiskUse=True):
        results = build_model_results(doc.get('runs') or [])
        if results:
            rows.append({
                'analyze_uuid': doc.get('AnalyzeUUID'),
                'filename': doc.get('filename'),
                'time': recording_time(doc.get('filename'), doc.get('created_at')),
                'results': results,
            })
    rows.sort(key=lambda r: r['time'] or _EPOCH, reverse=True)
    derived = {'trend': compute_trend(rows), 'state': compute_run_state(rows)}
    for r in rows:
        for key, values in derived.items():
            if r['analyze_uuid'] in values:
                r['results'][key] = values[r['analyze_uuid']]
    _apply_warnings(rows)
    return rows


def _apply_warnings(rows: List[Dict[str, Any]]) -> None:
    """
    將警告併入移動門檻欄：
    - 即時：部分停機（運轉中位準驟降且多個階次消失）。
    - 事後：下一筆錄音（3 小時內）為停機時，本筆補標；須待下一筆錄到停機後才會出現。
    """
    seq = sorted((r for r in rows if r['time'] and 'state' in r['results']), key=lambda r: r['time'])
    for i, r in enumerate(seq):
        state = r['results']['state'].get('prediction')
        if state == 'stopped':
            continue
        sources = []
        if state == 'partial':
            sources.append('部分停機')
        nxt = seq[i + 1] if i + 1 < len(seq) else None
        if (nxt and nxt['results']['state'].get('prediction') == 'stopped'
                and nxt['time'] - r['time'] <= WARNING_LOOKAHEAD):
            sources.append('停機前一筆')
        if sources:
            base = r['results'].get('trend') or {'score': None, 'threshold': None, 'method': 'legacy_trend',
                                                 'analysis_id': r['results']['state'].get('analysis_id')}
            r['results']['trend'] = {**base, 'prediction': 'warning',
                                     'details': {**(base.get('details') or {}),
                                                 'warning_source': '、'.join(sources)}}


_DERIVED_CACHE: Dict[str, Any] = {'key': None, 'map': {}}


def get_derived_map(recordings_col) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """全部錄音依時間序列計算的欄位（運轉狀態、移動門檻）；資料筆數與最後更新時間未變時沿用快取"""
    latest = recordings_col.find_one({}, {'updated_at': 1}, sort=[('updated_at', -1)]) or {}
    key = (recordings_col.estimated_document_count(), latest.get('updated_at'))
    if _DERIVED_CACHE['key'] != key:
        rows = _load_rows(recordings_col)
        _DERIVED_CACHE['map'] = {
            r['analyze_uuid']: {k: r['results'][k] for k in DERIVED_GROUPS if k in r['results']} for r in rows
        }
        _DERIVED_CACHE['key'] = key
    return _DERIVED_CACHE['map']


@views_bp.route('/model-compare')
@login_required
def model_compare():
    """模型比對頁"""
    model_key = request.args.get('model', 'trend')
    status_key = request.args.get('status', 'all')
    chart_key = request.args.get('chart', CHART_GROUPS[0])
    if chart_key not in CHART_GROUPS:
        chart_key = CHART_GROUPS[0]
    if model_key not in {g['key'] for g in MODEL_GROUPS} | {'all'}:
        model_key = 'trend'
    if model_key == 'all' or status_key not in {f['key'] for f in STATUS_FILTERS}:
        status_key = 'all'
    page = max(request.args.get('page', 1, type=int), 1)
    page_size = 50

    rows: List[Dict[str, Any]] = []
    error = None
    try:
        rows = _load_rows(get_db()[get_config().COLLECTIONS['recordings']])
    except Exception as exc:
        logger.error(f"載入模型比對失敗: {exc}", exc_info=True)
        error = str(exc)

    stats = {
        g['key']: Counter(r['results'][g['key']]['prediction'] for r in rows if g['key'] in r['results'])
        for g in MODEL_GROUPS
    }
    if model_key == 'all':
        model_rows = rows
        status_counts = {}
    else:
        model_rows = [r for r in rows if model_key in r['results']]
        status_counts = Counter(_status_of(r['results'], model_key) for r in model_rows)
        status_counts['all'] = len(model_rows)
    matched = [r for r in model_rows if status_key == 'all' or _status_of(r['results'], model_key) == status_key]
    points = []
    for r in rows:
        res = r['results'].get(chart_key) or {}
        if r['time'] and res.get('score') is not None and res.get('threshold'):
            points.append({
                't': int(r['time'].replace(tzinfo=timezone.utc).timestamp() * 1000),
                'r': res['score'] / res['threshold'],
                's': res['score'],
                'p': _STATUS_OF.get(res['prediction'], 'other'),
                'f': r['filename'],
                'u': r['analyze_uuid'],
            })
    pages = (len(matched) + page_size - 1) // page_size
    page = min(page, max(pages, 1))

    return render_template(
        'data/compare.html',
        rows=matched[(page - 1) * page_size: page * page_size],
        total=len(matched),
        page=page,
        pages=pages,
        groups=MODEL_GROUPS,
        stats=stats,
        status_filters=STATUS_FILTERS,
        status_counts=status_counts,
        model_key=model_key,
        status_key=status_key,
        model_count=len(rows),
        points=points,
        chart_key=chart_key,
        chart_spec=CHART_SPECS[chart_key],
        chart_groups=[g for g in MODEL_GROUPS if g['key'] in CHART_GROUPS],
        labels=PREDICTION_LABELS,
        error=error,
    )

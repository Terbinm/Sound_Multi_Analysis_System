"""
運轉狀態與部分停機警告

依無監督 kNN 結果中的運轉判定（轉動諧波梳強度）、收音位準與第 4～60 階突出度，逐筆判定：
- 停機：梳強度低於運轉門檻。
- 部分停機：仍在運轉，但位準較前 3 筆運轉錄音中位下降 ≥ 5 dB，且 ≥ 5 個階次突出度下降 ≥ 10 dB。
  收音增益改變時各頻率一同變化、突出度幾乎不變（歷史上最多 3 個階次），以此與部分機台停止或降載區分。
- 運轉：其餘運轉錄音。

門檻依 2026-12-02 單一事件與 1/31～12/3 歷史資料擬定（該期間僅 12/2 10:41 觸發），需前瞻驗證。
直接全停時前一筆無位準下降，不觸發部分停機，由停機判定處理。
"""
from typing import Any, Dict, List

import numpy as np

PREV_COUNT = 3
LEVEL_DROP_DB = -5.0
ORDER_DROP_DB = -10.0
ORDER_DROP_MIN = 5


def compute_run_state(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Args:
        rows: 含 analyze_uuid、time、results（build_model_results 輸出）的錄音清單

    Returns:
        {analyze_uuid: 判定結果}，格式與 build_model_results 的單一欄位相同
    """
    out: Dict[str, Dict[str, Any]] = {}
    series = []
    for r in rows:
        knn = r['results'].get('knn') or {}
        if r.get('time') is None or knn.get('prediction') in (None, 'unknown'):
            continue
        d = knn.get('details') or {}
        base = {'method': 'run_state', 'analysis_id': knn.get('analysis_id'), 'threshold': None, 'score': None}
        if knn.get('prediction') == 'stopped':
            out[r['analyze_uuid']] = {**base, 'prediction': 'stopped',
                                      'details': {k: d[k] for k in ('comb_strength', 'running_threshold')
                                                  if d.get(k) is not None}}
            continue
        if d.get('rms_dbfs') is None or not d.get('order_prominence_db'):
            out[r['analyze_uuid']] = {**base, 'prediction': 'running', 'details': {},
                                      'reason': '缺少位準與階次資料，未判定部分停機'}
            continue
        series.append((r['time'], r['analyze_uuid'], float(d['rms_dbfs']),
                       np.asarray(d['order_prominence_db'], dtype=float), base, d))

    series.sort(key=lambda s: s[0])
    for i, (t, uid, level, orders, base, d) in enumerate(series):
        info = {'rms_dbfs': level}
        if d.get('comb_strength') is not None and d.get('running_threshold') is not None:
            info.update(comb_strength=d['comb_strength'], running_threshold=d['running_threshold'])
        if i < PREV_COUNT:
            out[uid] = {**base, 'prediction': 'running', 'details': info, 'reason': '前方運轉錄音不足 3 筆'}
            continue
        prev = series[i - PREV_COUNT:i]
        level_change = level - float(np.median([p[2] for p in prev]))
        order_change = orders - np.median(np.stack([p[3] for p in prev]), axis=0)
        n_drop = int((order_change <= ORDER_DROP_DB).sum())
        partial = level_change <= LEVEL_DROP_DB and n_drop >= ORDER_DROP_MIN
        out[uid] = {**base, 'prediction': 'partial' if partial else 'running',
                    'details': {**info, 'level_change_db': round(level_change, 1), 'order_drop_count': n_drop}}
    return out

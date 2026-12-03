"""
舊模型移動門檻判定

以舊模型（正式機 WAV_LEAF_RF_v1）各段正常機率的中位數為指標，與同一設備前 7 天的運轉錄音比較：
最近 12 小時內（至多 8 筆運轉錄音）有 3 筆以上低於「8 小時前至 7 天前」錄音中位數的第 10 百分位時，判為「偏低」。
前 7 天不足 50 筆時，基準延伸至前 14 天；仍不足 30 筆時判為「資料不足」。停機錄音不參與計算。

此規則係依 2026 年 4 月與 12/2 兩次事件事後擬定，僅供前瞻觀察，不作為正式警報。
門檻隨前 7 天資料移動，收音位準改變或運轉狀態切換後，基準不代表目前的聲音，低於門檻多屬誤報。
因此低於門檻但符合下列任一條件時，不判偏低，改為正常並加註資料不足：
- 收音位準：判斷窗口與基準的 RMS 中位數相差 3 dB 以上。
- 聲音組成：基準中與判斷窗口第 4～60 階突出度輪廓相近（平均絕對差 < 4 dB）的錄音少於 20%。
兩項取自無監督 kNN 結果的 details（rms_dbfs、order_prominence_db）；無此資料時不檢查。
"""
from bisect import bisect_left, bisect_right
from datetime import timedelta
from typing import Any, Dict, List

import numpy as np

BASELINE_DAYS = 7
BASELINE_GAP_HOURS = 8
BASELINE_MIN = 50
# 錄音稀疏時延伸回溯，避免長時間無法判斷
BASELINE_EXT_DAYS = 14
BASELINE_EXT_MIN = 30
PERCENTILE = 10
RECENT_HOURS = 12
RECENT_MAX = 8
RECENT_MIN = 4
BELOW_MIN = 3
# 基準不代表目前聲音的判定（依 2026 年 CPC016 資料：同狀態內相近比例約 0.9 以上，一般切換 0.10～0.21，12/2 停機前 0.35～0.48）
LEVEL_CHANGE_DB = 3.0
PROFILE_DIST_DB = 4.0
SIMILAR_MIN = 0.2


def _is_running(results: Dict[str, Dict[str, Any]]) -> bool | None:
    """以無監督 kNN 的運轉判定為準；無 kNN 結果時回傳 None"""
    res = results.get('knn')
    if res and res.get('prediction') not in (None, 'unknown'):
        return res.get('prediction') != 'stopped'
    return None


def _baseline_mismatch(levels: np.ndarray, profiles: List[Any], lo: int, hi: int,
                       start: int, end: int, details: Dict[str, Any]) -> str | None:
    """
    判斷基準是否代表目前的聲音；不代表時回傳原因並將量測值寫入 details

    Args:
        levels: 各錄音收音位準（dBFS），缺值為 NaN
        profiles: 各錄音第 4～60 階突出度（dB），缺值為 None
        lo, hi: 基準範圍（索引，不含 hi）
        start, end: 判斷窗口範圍（索引，含 end）
    """
    reasons = []
    base_lv, win_lv = levels[lo:hi], levels[start:end + 1]
    base_lv, win_lv = base_lv[~np.isnan(base_lv)], win_lv[~np.isnan(win_lv)]
    if len(base_lv) and len(win_lv):
        change = float(np.median(win_lv) - np.median(base_lv))
        details['level_shift_db'] = round(change, 2)
        if abs(change) >= LEVEL_CHANGE_DB:
            reasons.append('收音位準改變')
    base_pf = [p for p in profiles[lo:hi] if p is not None]
    win_pf = [p for p in profiles[start:end + 1] if p is not None]
    if base_pf and win_pf and all(len(p) == len(win_pf[0]) for p in base_pf + win_pf):
        ref = np.median(np.array(win_pf), axis=0)
        dist = np.mean(np.abs(np.array(base_pf) - ref), axis=1)
        similar = float(np.mean(dist < PROFILE_DIST_DB))
        details['similar_ratio'] = round(similar, 3)
        if similar < SIMILAR_MIN:
            reasons.append('聲音組成改變')
    return '、'.join(reasons) or None


def compute_trend(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Args:
        rows: 含 analyze_uuid、time（錄音時間）、results（build_model_results 輸出）的錄音清單

    Returns:
        {analyze_uuid: 判定結果}，格式與 build_model_results 的單一欄位相同
    """
    out: Dict[str, Dict[str, Any]] = {}
    series = []
    for r in rows:
        legacy = r['results'].get('legacy') or {}
        median = legacy.get('median')
        if r.get('time') is None or median is None:
            continue
        running = _is_running(r['results'])
        if running is False:
            out[r['analyze_uuid']] = {'prediction': 'stopped', 'score': float(median), 'threshold': None,
                                      'method': 'legacy_trend', 'analysis_id': legacy.get('analysis_id'),
                                      'details': {}, 'reason': '停機錄音不參與計算'}
            continue
        if running is None:
            continue
        knn_details = (r['results'].get('knn') or {}).get('details') or {}
        rms = knn_details.get('rms_dbfs')
        profile = knn_details.get('order_prominence_db')
        series.append((r['time'], float(median), r['analyze_uuid'], legacy.get('analysis_id'),
                       float(rms) if rms is not None else np.nan,
                       np.asarray(profile, dtype=float) if profile else None))

    series.sort(key=lambda s: s[0])
    times = [s[0] for s in series]
    values = np.array([s[1] for s in series])
    levels = np.array([s[4] for s in series])
    profiles = [s[5] for s in series]
    for i, (t, v, uid, aid, _, _) in enumerate(series):
        hi = bisect_right(times, t - timedelta(hours=BASELINE_GAP_HOURS))
        base_days = BASELINE_DAYS
        lo = bisect_left(times, t - timedelta(days=BASELINE_DAYS))
        if hi - lo < BASELINE_MIN:
            base_days = BASELINE_EXT_DAYS
            lo = bisect_left(times, t - timedelta(days=BASELINE_EXT_DAYS))
        base = values[lo:hi]
        if base_days == BASELINE_EXT_DAYS:
            if len(base) < BASELINE_EXT_MIN:
                out[uid] = {'prediction': 'insufficient', 'score': v, 'threshold': None, 'method': 'legacy_trend',
                            'analysis_id': aid, 'details': {'baseline_count': int(len(base)),
                                                            'baseline_days': BASELINE_EXT_DAYS},
                            'reason': f'前 {BASELINE_EXT_DAYS} 天運轉錄音 {len(base)} 筆，少於 {BASELINE_EXT_MIN} 筆'}
                continue
        threshold = float(np.percentile(base, PERCENTILE))
        start = max(bisect_left(times, t - timedelta(hours=RECENT_HOURS)), i - RECENT_MAX + 1)
        recent = values[start:i + 1]
        below = int((recent < threshold).sum())
        watch = len(recent) >= RECENT_MIN and below >= BELOW_MIN
        details = {'below_count': below, 'window_count': int(len(recent)),
                   'baseline_count': int(len(base)), 'baseline_days': base_days}
        # 判斷窗口不足（如錄音中斷後恢復的頭幾筆）時仍顯示正常，另加註
        if len(recent) < RECENT_MIN:
            details['note'] = 'insufficient data'
        elif watch:
            reason = _baseline_mismatch(levels, profiles, lo, hi, start, i, details)
            if reason:
                watch = False
                details['note'] = 'insufficient data'
                details['mismatch_reason'] = reason
        out[uid] = {'prediction': 'watch' if watch else 'normal', 'score': v, 'threshold': threshold,
                    'method': 'legacy_trend', 'analysis_id': aid, 'details': details}
    return out

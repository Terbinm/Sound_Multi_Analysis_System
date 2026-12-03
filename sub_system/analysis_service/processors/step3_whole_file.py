"""
整檔推論處理器

提供以整段錄音為輸入的分類方法，不經過切片與 LEAF 特徵：
- logmel_knn：log-mel 頻帶統計 + 與正常樣本的 k 近鄰距離（無監督）

正常樣本取自 CPC016，不適用其他設備。運轉／停機以轉動諧波梳強度判定。
"""

import json
import math
from typing import Any, Dict, Optional

import numpy as np
from scipy.io import wavfile

from processors.cpc016 import logmel, orderfeat
from utils.logger import logger

WHOLE_FILE_METHODS = ('logmel_knn',)

# 部分停機判定所需的位準與階次輪廓（第 4～60 階）
PROFILE_ORDERS = tuple(range(4, 61))

# 模型以 16 kHz 訓練，頻率解析度與階次範圍隨取樣率改變
EXPECTED_SAMPLE_RATE = 16000
# 門檻以 10 秒錄音建立；短於 8.75 秒的錄音判為 unknown
MIN_SAMPLES = 140000


class WholeFileClassifier:
    """整檔分類器；模型檔無效時拋出例外，不降級為隨機分類"""

    def __init__(self, method: str, local_paths: Dict[str, Any]):
        """
        Args:
            method: 分類方法（WHOLE_FILE_METHODS 之一）
            local_paths: 模型檔本地路徑映射
        """
        if method not in WHOLE_FILE_METHODS:
            raise ValueError(f"不支援的整檔分類方法: {method}")
        self.method = method
        self.running_threshold = 15.0
        self._signature = self.signature(method, local_paths)

        self._load_knn(local_paths)
        logger.info(f"整檔分類器載入完成: method={method}, threshold={self.threshold:.6g}")

    @staticmethod
    def signature(method: str, local_paths: Dict[str, Any]) -> tuple:
        """用於判斷模型是否需要重新載入"""
        return (method,) + tuple(sorted((k, str(v)) for k, v in local_paths.items()))

    def matches(self, method: str, local_paths: Dict[str, Any]) -> bool:
        """目前載入的模型是否與指定設定相同"""
        return self._signature == self.signature(method, local_paths)

    def _load_knn(self, paths: Dict[str, Any]):
        # 僅含數值陣列與 JSON 字串，不允許 pickle
        with np.load(paths['knn_model'], allow_pickle=False) as z:
            meta = json.loads(str(z['metadata']))
            self._knn_mean = np.asarray(z['mean'], dtype=np.float64)
            self._knn_scale = np.asarray(z['scale'], dtype=np.float64)
            self._knn_train = np.asarray(z['train'], dtype=np.float64)
        if meta.get('feature_set') != logmel.FEATURE_SET:
            raise ValueError(f"kNN 特徵集不一致: 模型 {meta.get('feature_set')}，前端 {logmel.FEATURE_SET}")
        if self._knn_train.ndim != 2 or self._knn_train.shape[1] != self._knn_mean.size:
            raise ValueError(f"kNN 訓練矩陣維度不符: {self._knn_train.shape}")
        self._knn_k = int(meta['k'])
        if not 1 <= self._knn_k <= len(self._knn_train):
            raise ValueError(f"kNN k={self._knn_k} 超出訓練樣本數 {len(self._knn_train)}")
        self.threshold = float(meta['threshold'])
        self.model_version = meta.get('model_ver')
        self.running_threshold = float(meta.get('comb_running_threshold', self.running_threshold))

    @staticmethod
    def _read_wav(filepath: str):
        sr, x = wavfile.read(filepath)
        x = np.asarray(x)
        if x.ndim > 1:
            x = x[:, 0]
        # 與訓練端相同：整數 PCM 除以 32768
        x = x.astype(np.float64)
        if x.size and np.abs(x).max() > 2.0:
            x = x / 32768.0
        return int(sr), x

    def classify_file(self, filepath: str) -> Dict[str, Any]:
        """
        對整段錄音推論

        Returns:
            與 AudioClassifier.classify 相同格式的結果；輸入不適用時判定為 unknown
        """
        sr, x = self._read_wav(filepath)
        if sr != EXPECTED_SAMPLE_RATE:
            return self._unknown(f'取樣率 {sr} Hz 不符，需為 {EXPECTED_SAMPLE_RATE} Hz')
        if len(x) < MIN_SAMPLES:
            return self._unknown(f'錄音長度 {len(x) / sr:.2f} 秒不足，至少需 {MIN_SAMPLES / sr:.2f} 秒')

        feat = orderfeat.features_from_signal(x, sr)
        strength = float(feat['comb_strength'])
        details: Dict[str, Any] = {
            'comb_f0': round(float(feat['comb_f0']), 4),
            'comb_strength': round(strength, 3),
            'running_threshold': self.running_threshold,
        }

        score = self._score_knn(x)
        segment_scores = [score]
        details['k'] = self._knn_k
        details.update(self._level_profile(x, sr))

        if not math.isfinite(score) or not math.isfinite(strength):
            return self._unknown('特徵計算結果非有限值，可能為靜音或損毀錄音')

        raw = 'abnormal' if score >= self.threshold else 'normal'
        # 未運轉時錄到的是環境音，模型判定不具意義，獨立為停機
        running = orderfeat.is_running(strength, self.running_threshold)
        final = raw if running else 'stopped'

        predictions = [
            {'segment_id': i + 1, 'score': float(s),
             'prediction': 'abnormal' if s >= self.threshold else 'normal'}
            for i, s in enumerate(segment_scores)
        ]
        return {
            'features_data': predictions,
            'processor_metadata': {
                **self._base_metadata(),
                'score': score,
                'raw_prediction': raw,
                'machine_state': 'running' if running else 'stopped',
                'final_prediction': final,
                'details': details,
                'total_segments': len(predictions),
                'normal_count': sum(p['prediction'] == 'normal' for p in predictions),
                'abnormal_count': sum(p['prediction'] == 'abnormal' for p in predictions),
                'unknown_count': 0,
                'average_confidence': 0.0,
            },
        }

    @staticmethod
    def _level_profile(x: np.ndarray, sr: int) -> Dict[str, Any]:
        """收音位準（dBFS）與各階次突出度（dB）；供前端比較相鄰錄音以判定部分停機"""
        y = x - x.mean()
        rms = float(np.sqrt(np.mean(y ** 2)))
        f, pr, psd = orderfeat._prominence_spectrum(x, sr)
        f0, _ = orderfeat.refine_f0(f, pr)
        orders = [round(10 * math.log10(orderfeat.order_prominence(f, pr, psd, f0, n) + 1e-6), 2) for n in PROFILE_ORDERS]
        return {
            'rms_dbfs': round(20 * math.log10(max(rms, 1e-12)), 2),
            'order_prominence_db': orders,
            'profile_orders': [PROFILE_ORDERS[0], PROFILE_ORDERS[-1]],
        }

    def _score_knn(self, x: np.ndarray) -> float:
        z = (logmel.features_from_signal(x) - self._knn_mean) / self._knn_scale
        d = np.sqrt(((self._knn_train - z) ** 2).sum(axis=1))
        return float(np.sort(d)[:self._knn_k].mean())

    def _base_metadata(self) -> Dict[str, Any]:
        return {
            'method': self.method,
            'threshold': self.threshold,
            'model_version': self.model_version,
        }

    def _unknown(self, reason: str) -> Dict[str, Any]:
        logger.warning(f"整檔分類無法判定 ({self.method}): {reason}")
        return {
            'features_data': [],
            'processor_metadata': {
                **self._base_metadata(),
                'score': None,
                'raw_prediction': None,
                'machine_state': 'unknown',
                'final_prediction': 'unknown',
                'reason': reason,
                'total_segments': 0,
                'normal_count': 0,
                'abnormal_count': 0,
                'unknown_count': 1,
                'average_confidence': 0.0,
            },
        }


def load_whole_file_classifier(
    method: str, local_paths: Dict[str, Any], current: Optional[WholeFileClassifier] = None
) -> WholeFileClassifier:
    """載入整檔分類器；模型未變更時沿用現有實例"""
    if current is not None and current.matches(method, local_paths):
        return current
    return WholeFileClassifier(method, local_paths)

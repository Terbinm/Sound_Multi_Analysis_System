"""
log-mel 頻帶統計特徵（無監督 k 近鄰方法用）

整段錄音計算 128 帶 log-mel（n_fft 1024、hop 256、20–8000 Hz），逐檔扣除整體平均
log 能量以消除收音位準差異，取各頻帶時間平均與標準差，共 256 維。

計算方式須與模型檔建立時相同：torchaudio MelSpectrogram 預設參數（hann 窗、center、
reflect 填補、HTK mel、無正規化），功率譜，10·log10(x + 1e-10)。
"""

import numpy as np

SAMPLE_RATE = 16000
N_FFT = 1024
HOP = 256
N_MELS = 128
F_MIN = 20.0
F_MAX = 8000.0
FEATURE_SET = 'logmel128_meanstd_v1'

_mel = None


def _transform():
    global _mel
    if _mel is None:
        import torchaudio
        _mel = torchaudio.transforms.MelSpectrogram(
            SAMPLE_RATE, n_fft=N_FFT, hop_length=HOP, n_mels=N_MELS,
            f_min=F_MIN, f_max=F_MAX, power=2.0,
        )
    return _mel


def logmel(x: np.ndarray) -> np.ndarray:
    """
    Args:
        x: 已縮放至約 [-1, 1] 的單聲道訊號（16 kHz）

    Returns:
        (N_MELS, 幀數) 位準正規化後的 log-mel，float32
    """
    import torch

    t = torch.as_tensor(np.asarray(x, dtype=np.float32))
    t = t - t.mean()
    with torch.no_grad():
        m = torch.log10(_transform()(t) + 1e-10) * 10
    m = m - m.mean()
    return m.numpy().astype(np.float32)


def band_stats(m: np.ndarray) -> np.ndarray:
    """各頻帶時間平均與母體標準差，回傳 (256,) float64"""
    m = np.asarray(m, dtype=np.float64)
    return np.concatenate([m.mean(axis=1), m.std(axis=1)])


def features_from_signal(x: np.ndarray) -> np.ndarray:
    return band_stats(logmel(x))

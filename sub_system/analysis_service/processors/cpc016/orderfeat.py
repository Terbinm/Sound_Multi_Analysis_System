# -*- coding: utf-8 -*-
"""階次特徵前端:轉動諧波梳的基頻精修 + 指定階次的突出度。

自足模組(僅依賴 numpy / scipy),可直接 vendored 進推論端。

## 為什麼不是 log-mel

CPC016 的故障判據是 6.650 Hz(399 rpm)軸的第 10 階(66.50 Hz)。
mel 濾波器在低頻每格寬 20–23 Hz,而階次間距只有 6.65 Hz;突出度的定義是
「譜線 ÷ 鄰近背景」,mel 把兩者加總後比值即消失。
實測同一個 66.5 Hz 當單一維度:mel band 的 AUC 0.608 vs 本模組的 0.994。
細節見 `code/臨時/cpc016/cpc016.md` §11.2。

## 量測方式

Welch PSD(nperseg=32768、解析度 0.488 Hz @16 kHz),突出度 = 該頻率功率 ÷ 51 點
中值濾波基底。分子分母取自同一條 PSD 的同一位置,增益在兩者同時出現而抵銷,
故**不受整體音量影響**(實測 ×0.01 / ×1 / ×100 數值不變)。

基頻逐檔精修(掃描 F0_LO–F0_HI,取第 4–40 階突出度平均為最大者),對轉速漂移免疫。
`comb_strength` 即該平均值,可直接當運轉/停機旗標:CPC016 上運轉中 858 筆最小 28.1、
未運轉 93 筆最大 8.8,門檻 15 時 951 筆全數正確。

## ⚠️ 適用邊界

**v2 更動(2026-09-16)**:階次由 `7/10/18` 改為 `10/18/37`。
`ord_7` 被測出是**批次指紋**——加入它會讓「兩批都是正常」的對照 AUC 由 0.643 衝到 0.976
(R1 的 `ord_7` 中位 4.7、B 19.2、R2 15.1),連帶把 batch-holdout 平均從 94.6% 拉低到 87.7%。
改用 `10/18/37` 後:誤報 13→11、holdout 87.7%→94.6%、對照 AUC 0.976→0.706。

`F0_LO/F0_HI` 與 `ORDERS` 綁定 CPC016 這台機器的轉速與幾何。
階次索引正規化掉的是「轉速」不是「幾何」—— A 機器的第 10 階與 B 機器的第 10 階
對應不同機件。換機器必須重新決定這兩個常數,且「哪個階次會出事」需要該機的故障標籤。
"""
from __future__ import annotations

import numpy as np
from scipy.io import wavfile
from scipy.signal import welch, medfilt

# --- CPC016 專屬常數(換機器必須重新決定)------------------------------------ #
F0_LO, F0_HI, F0_STEP = 6.30, 7.00, 0.002   # 399 rpm 軸的搜尋範圍
ORDERS = (10, 18, 37)                        # 本模型使用的三個階次(v2;v1 為 7/10/18)
COMB_ORDERS = range(4, 41)                   # comb_strength 的取平均範圍
TOL_HZ = 0.7                                 # 階次頻率的容許窗(±Hz)

# --- 與機器無關的量測參數 ----------------------------------------------------- #
NPERSEG = 32768
MEDFILT_KERNEL = 51

FEATURE_VERSION = "cpc016-order3-v2"
FEATURE_NAMES = tuple(f"ord_{n}" for n in ORDERS)


def _prominence_spectrum(sig: np.ndarray, sr: int):
    """回 (freqs, prominence)。prominence = PSD ÷ 中值濾波基底。"""
    x = np.asarray(sig, dtype=np.float64).reshape(-1)
    if x.ndim > 1:
        x = x.mean(axis=0)
    x = x - x.mean()
    nperseg = min(NPERSEG, len(x))
    f, p = welch(x, sr, nperseg=nperseg)
    return f, p / medfilt(p, MEDFILT_KERNEL), p


def refine_f0(f: np.ndarray, pr: np.ndarray) -> tuple[float, float]:
    """掃描基頻,回 (f0, comb_strength)。comb_strength 為第 4–40 階突出度平均。"""
    best_f0, best_s = F0_LO, -1.0
    n_ord = len(list(COMB_ORDERS))
    for a in np.arange(F0_LO, F0_HI, F0_STEP):
        s = sum(np.interp(a * n, f, pr) for n in COMB_ORDERS) / n_ord
        if s > best_s:
            best_f0, best_s = float(a), float(s)
    return best_f0, best_s


def order_prominence(f, pr, psd, f0: float, n: int) -> float:
    """第 n 階的突出度:f0*n ± TOL_HZ 內 PSD 最大處的突出度。"""
    m = (f >= f0 * n - TOL_HZ) & (f <= f0 * n + TOL_HZ)
    idx = np.flatnonzero(m)
    if not len(idx):
        return 1.0
    return float(pr[idx[np.argmax(psd[idx])]])


def features_from_signal(sig: np.ndarray, sr: int) -> dict:
    """整段錄音 → 特徵 dict。推論端唯一需要呼叫的函式。

    回傳 comb_f0 / comb_strength / ord_<n>(原值)與 `vector`(模型輸入,取 log)。
    **一段錄音一個特徵向量** —— 與 log-mel 的逐窗管線不同,因為 6.65 Hz 的階次間距
    需要 >=1.4 秒的分析長度,逐 0.45 秒窗解不開。
    """
    f, pr, psd = _prominence_spectrum(sig, sr)
    f0, strength = refine_f0(f, pr)
    ords = {n: order_prominence(f, pr, psd, f0, n) for n in ORDERS}
    return {
        "comb_f0": f0,
        "comb_strength": strength,
        **{f"ord_{n}": ords[n] for n in ORDERS},
        "vector": np.log(np.array([ords[n] for n in ORDERS], dtype=np.float64)),
    }


def features_from_wav(path) -> dict:
    sr, x = wavfile.read(str(path))
    x = np.asarray(x)
    if x.ndim > 1:
        x = x[:, 0]
    x = x.astype(np.float64)
    if np.abs(x).max() > 2.0:
        x = x / 32768.0
    return features_from_signal(x, int(sr))


def is_running(comb_strength: float, threshold: float = 15.0) -> bool:
    """運轉旗標。不依賴音量,可分辨「機器停止」與「機器運轉但很安靜」。"""
    return float(comb_strength) >= threshold

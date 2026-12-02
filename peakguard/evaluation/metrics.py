"""[4] 평가 — 오차 지표와 피크 사전 감지 지표 (요구사항 FR-EV-002·003)

연결 ─ 화면: ③ 표의 MAE·MSE·RMSE·MAPE·R2·오분류표 계산식
       API : —
       DB  : — (train.py 가 결과를 st_eval·st_peak_eval 에 씀)

  MAE  = Σ|y−ŷ|/n,  MSE = Σ(y−ŷ)²/n (Mean Squared Error, 평균제곱오차),  RMSE = √MSE,
  MAPE = 100×Σ(|y−ŷ|/|y|)/m (저사용량 제외)
  R2   = 1 − Σ(y−ŷ)² / Σ(y−ȳ)² (R2 Score, 결정계수): 1 이면 완벽, 0 이면 '평균값으로 찍기'와 같음, 음수면 그보다 못함
  피크 감지: 발행 시점에 '다음 1시간 중 하나라도 기준 이상'을 맞혔는지 (정밀도·재현율·F1·오분류율)
  편향(bias) = 평균(예측 − 실제): 크게 마이너스면 피크를 낮게 예측해 놓치기 쉬움
"""
from __future__ import annotations

import numpy as np


def metrics(a: np.ndarray, p: np.ndarray, low: float) -> dict:
    ok = ~np.isnan(a) & ~np.isnan(p)
    a, p = a[ok], p[ok]
    if len(a) == 0:
        return dict(mae=None, mse=None, rmse=None, r2=None, bias=None, mape=None, n=0, n_mape=0)
    m = a >= low                                       # MAPE 는 저사용량 제외 (FR-EV-003)
    sse, sst = float(np.sum((a - p) ** 2)), float(np.sum((a - a.mean()) ** 2))
    return dict(mae=float(np.mean(np.abs(a - p))), mse=sse / len(a), rmse=float(np.sqrt(sse / len(a))),
                r2=1 - sse / sst if sst > 0 else None,
                bias=float(np.mean(p - a)),
                mape=float(np.mean(np.abs(a[m] - p[m]) / a[m]) * 100) if m.any() else None,
                n=int(len(a)), n_mape=int(m.sum()))


def peak_detection(actual: np.ndarray, pred: np.ndarray, thr: np.ndarray, ok: np.ndarray, ratio: float | None = None) -> dict:
    """actual·pred: (발행, 4) kW, thr: (발행,) 기준값, ok: 평가에 쓸 발행.

    실제 위험 = 다음 1시간 실측 4칸 중 하나라도 피크 기준 이상
    예측 위험 = 다음 1시간 예측 4칸 중 하나라도 피크 기준 × ALERT_RATIO(현재 1.0 = 기준) 이상 (화면 '위험' 판정과 같음)
    """
    from ..config import ALERT_RATIO
    r = ALERT_RATIO if ratio is None else ratio
    pa = (actual >= thr[:, None]).any(1)[ok]
    pp = (pred >= thr[:, None] * r).any(1)[ok]
    tp, fp, fn = int((pa & pp).sum()), int((~pa & pp).sum()), int((pa & ~pp).sum())
    tn = int((~pa & ~pp).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    return dict(precision=prec, recall=rec, f1=2 * prec * rec / (prec + rec) if prec + rec else 0.0,
                tp=tp, fp=fp, fn=fn, tn=tn, n=int(ok.sum()),
                miscls=(fp + fn) / int(ok.sum()) if ok.sum() else None)   # 오분류율

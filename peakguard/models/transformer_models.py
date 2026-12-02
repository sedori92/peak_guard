"""[3] 예측모델 — 시계열 트랜스포머 두 가지: iTransformer · PatchTST

연결 ─ 화면: ① 예측모델 콤보 'iTransformer'·'PatchTST', ③ 표의 같은 이름 줄
       API : —
       DB  : — (models/st_iTransformer.pt · st_PatchTST.pt 파일)

두 모델 모두 Bi-LSTM 과 같은 입력·학습 방식을 씁니다 (공정한 비교):
  입력  : 최근 24시간(96칸)의 [수요전력, 현재전력, 시각 sin·cos, 주말·공휴일, (기상 2개)] 순서열 7개
          + 예측 대상 4구간의 전일·전주 같은 시각 값, 요일, 시각 (보조 입력 18개) + 채널 임베딩
  출력  : 다음 15·30·45·60분 수요전력 4개
  학습  : 전체 합산 + 채널 61개를 한 모델로 함께 학습(전체 8배 가중), 검증기간 MAE 로 조기 종료

  iTransformer (Liu 등, 2024 "Inverted Transformers")
    보통의 트랜스포머는 '시각 하나'를 토큰으로 쓰지만, iTransformer 는 뒤집어서 '변수 하나의 96칸 전체'를
    토큰 하나로 만듭니다. 토큰끼리 주의(attention)를 주고받으며 수요전력·현재전력·시각·휴일 사이 관계를 배우고,
    수요전력 토큰에서 다음 1시간 4칸을 바로 뽑습니다.  토큰 = 변수 7개 + 보조 입력 1개 + 채널 1개 = 9개

  PatchTST (Nie 등, 2023 "A Time Series is Worth 64 Words")
    수요전력 96칸을 8칸(2시간)씩 4칸 간격으로 잘라 '조각(patch)' 23개를 만들고, 조각 하나를 토큰으로 씁니다.
    조각끼리 주의를 주고받으며 하루 흐름의 모양을 배웁니다. 채널마다 따로(channel-independent) 같은 가중치로
    처리하고, 마지막에 보조 입력·채널 임베딩을 붙여 4칸을 예측합니다.
"""
from __future__ import annotations

import copy
import time

import numpy as np

from ..config import H, SEED

SEQ_TF = 96        # 입력 길이 (하루 = 96칸)
N_VAR = 7          # 순서열 변수 수 (bilstm_model.lstm_arrays 와 같음)
N_STAT = 18        # 보조 입력 수


class _Neural:
    """학습·예측 공통 (Bi-LSTM 과 같은 손실·조기 종료 규칙)."""
    kind = ""

    def _build(self, n_series: int):  # pragma: no cover - 하위 클래스에서 구현
        raise NotImplementedError

    def __init__(self, n_series: int, d_model: int = 64, n_heads: int = 4, n_layers: int = 2,
                 seed: int = SEED, **kw):
        import torch
        torch.manual_seed(seed)
        self.seed = seed
        self.params = dict(d_model=d_model, n_heads=n_heads, n_layers=n_layers, seq=SEQ_TF, **kw)
        self.net = self._build(n_series)

    def fit(self, tr, va, epochs: int = 25, patience: int = 4, lr: float = 1e-3, batch: int = 512):
        import torch
        from torch.utils.data import DataLoader, TensorDataset
        torch.set_num_threads(max(1, torch.get_num_threads()))
        seq, stat, y, sid = tr
        ok = ~np.isnan(y).any(1)
        ds = TensorDataset(*(torch.from_numpy(a[ok]) for a in (seq, stat, y)), torch.from_numpy(sid[ok]))
        dl = DataLoader(ds, batch_size=batch, shuffle=True, generator=torch.Generator().manual_seed(self.seed))
        opt = torch.optim.AdamW(self.net.parameters(), lr=lr, weight_decay=1e-4)
        loss_fn = torch.nn.HuberLoss(delta=0.5)
        best, best_state, bad = np.inf, None, 0
        for ep in range(1, epochs + 1):
            t0 = time.time(); self.net.train()
            for a, b, c, d in dl:
                opt.zero_grad(); loss = loss_fn(self.net(a, b, d), c); loss.backward()
                torch.nn.utils.clip_grad_norm_(self.net.parameters(), 1.0); opt.step()
            pv = self.predict(va); m = ~np.isnan(va[2])
            vl = float(np.mean(np.abs(pv - va[2])[m]))
            print(f"    epoch {ep:2d} val MAE(정규화) {vl:.4f} ({time.time() - t0:.0f}s)")
            if vl < best - 1e-4:
                best, best_state, bad = vl, copy.deepcopy(self.net.state_dict()), 0
            else:
                bad += 1
                if bad >= patience:
                    break
        self.net.load_state_dict(best_state)
        return self

    def predict(self, data) -> np.ndarray:
        import torch
        seq, stat, _, sid = data
        self.net.eval(); out = []
        with torch.no_grad():
            for i in range(0, len(seq), 4096):
                out.append(self.net(torch.from_numpy(seq[i:i + 4096]), torch.from_numpy(stat[i:i + 4096]),
                                    torch.from_numpy(sid[i:i + 4096])).numpy())
        return np.clip(np.vstack(out), 0, None)


def _encoder(d: int, heads: int, layers: int):
    from torch import nn
    layer = nn.TransformerEncoderLayer(d, heads, dim_feedforward=2 * d, dropout=0.1, batch_first=True, norm_first=True)
    return nn.TransformerEncoder(layer, layers, enable_nested_tensor=False)


class ITransformer(_Neural):
    kind = "iTransformer"

    def _build(self, n_series: int):
        import torch
        from torch import nn
        d, hd, nl = self.params["d_model"], self.params["n_heads"], self.params["n_layers"]

        class Net(nn.Module):
            def __init__(s):
                super().__init__()
                s.var = nn.Linear(SEQ_TF, d)                 # 변수 하나의 96칸 → 토큰
                s.vid = nn.Parameter(torch.zeros(N_VAR, d))  # 어느 변수인지 표시
                s.stat = nn.Linear(N_STAT, d)                # 보조 입력 → 토큰
                s.emb = nn.Embedding(n_series, d)            # 채널 → 토큰
                s.enc = _encoder(d, hd, nl)
                s.norm = nn.LayerNorm(d)
                s.head = nn.Linear(d, H)                     # 수요전력 토큰 → 다음 4칸

            def forward(s, seq, stat, sid):
                tok = s.var(seq.transpose(1, 2)) + s.vid      # (N, 7, d)
                tok = torch.cat([tok, s.stat(stat)[:, None], s.emb(sid)[:, None]], 1)
                z = s.norm(s.enc(tok))
                return s.head(z[:, 0])

        return Net()


class PatchTST(_Neural):
    kind = "PatchTST"

    def __init__(self, n_series: int, patch: int = 8, stride: int = 4, **kw):
        self._patch, self._stride = patch, stride
        super().__init__(n_series, patch=patch, stride=stride, **kw)

    def _build(self, n_series: int):
        import torch
        from torch import nn
        d, hd, nl = self.params["d_model"], self.params["n_heads"], self.params["n_layers"]
        P, S = self._patch, self._stride
        n_patch = (SEQ_TF - P) // S + 1

        class Net(nn.Module):
            def __init__(s):
                super().__init__()
                s.proj = nn.Linear(P, d)                     # 조각(8칸) → 토큰
                s.pos = nn.Parameter(torch.randn(n_patch, d) * 0.02)
                s.enc = _encoder(d, hd, nl)
                s.norm = nn.LayerNorm(d)
                s.emb = nn.Embedding(n_series, 8)
                s.head = nn.Sequential(nn.Flatten(), nn.Linear(n_patch * d, 128), nn.GELU())
                s.out = nn.Sequential(nn.Linear(128 + N_STAT + 8, 64), nn.ReLU(), nn.Linear(64, H))

            def forward(s, seq, stat, sid):
                x = seq[:, :, 0]                              # 수요전력만 (채널 독립)
                x = x.unfold(1, P, S)                         # (N, 23, 8)
                z = s.norm(s.enc(s.proj(x) + s.pos))
                return s.out(torch.cat([s.head(z), stat, s.emb(sid)], 1))

        return Net()


NETS = {"iTransformer": ITransformer, "PatchTST": PatchTST}


def load(ck: dict):
    """저장 파일(dict) → 학습된 모델."""
    p = dict(ck["params"]); p.pop("seq", None)
    cls = NETS[ck["kind"]]
    net = cls(len(ck["series"]), **p)
    net.net.load_state_dict(ck["state"])
    return net

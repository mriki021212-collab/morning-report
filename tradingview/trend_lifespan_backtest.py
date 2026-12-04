"""トレンド寿命フォーキャスト(trend_lifespan.pine)の検証スクリプト。

Pine版と同じロジック(HMAの傾きでトレンド判定、確定足ベース)をPythonで再現し、
次の3つを実データで測る。

  Q1 「過去N本の平均本数」は次のトレンドの長さを当てられるか
     → 全期間の中央値という素朴な予想と、平均絶対誤差(MAE)を比べる
  Q2 経過本数が予測本数に近づくほど、トレンドは終わりやすくなるか
     → 経過本数/予測本数 の帯ごとに「次の h 本以内に転換する確率」を出す
        (確率が帯で変わらないなら「予測本数に近いから控える」に根拠はない)
  Q3 経過本数ごとの「あと何本続くか」の中央値(条件付き残存本数)
     → Pine版v2の「残り本数の目安」をこの方式にした根拠

使い方(ネットに出られるPCで):
  python tradingview/trend_lifespan_backtest.py GC=F --interval 1h --period 730d
  python tradingview/trend_lifespan_backtest.py 7974.T 5803.T --interval 1d --period 20y
  python tradingview/trend_lifespan_backtest.py --csv data.csv --col Close
"""
from __future__ import annotations

import argparse
import math
import sys

import numpy as np
import pandas as pd


def wma(x: pd.Series, n: int) -> pd.Series:
    w = np.arange(1, n + 1, dtype=float)
    return x.rolling(n).apply(lambda a: np.dot(a, w) / w.sum(), raw=True)


def hma(x: pd.Series, n: int) -> pd.Series:
    # TradingView ta.hma と同じ定義: WMA(2*WMA(n/2) - WMA(n), floor(sqrt(n)))
    return wma(2 * wma(x, n // 2) - wma(x, n), int(math.floor(math.sqrt(n))))


def trends(close: pd.Series, n: int) -> list[tuple[int, int, int]]:
    """(方向, 開始バー, 本数) のリスト。最初(途中参加)と最後(未完)は除く。"""
    m = hma(close, n).to_numpy()
    d = np.zeros(len(m), dtype=int)
    cur = 0
    for i in range(1, len(m)):
        if not (np.isnan(m[i]) or np.isnan(m[i - 1])):
            if m[i] > m[i - 1]:
                cur = 1
            elif m[i] < m[i - 1]:
                cur = -1
        d[i] = cur
    flips = [i for i in range(1, len(d)) if d[i] != d[i - 1] and d[i] != 0]
    out = []
    for a, b in zip(flips[:-1], flips[1:]):
        if d[a - 1] != 0:  # データ先頭から続いていたトレンドは除外
            out.append((int(d[a]), a, b - a))
    return out


def evaluate(name: str, close: pd.Series, n: int, k: int, h: int) -> dict:
    tr = trends(close, n)
    res = {"name": name, "hma": n, "trends": len(tr)}
    if len(tr) < 3 * k:
        res["note"] = f"トレンド数{len(tr)}本は少なすぎて評価不可"
        return res

    lens = np.array([t[2] for t in tr])
    res["mean"] = float(lens.mean())
    res["median"] = float(np.median(lens))
    res["cv"] = float(lens.std() / lens.mean())  # ばらつき/平均

    # Q1: 同方向の直前k本の平均 vs 同方向の直前k本の中央値 vs 過去全体の中央値
    hist = {1: [], -1: []}
    allpast: list[int] = []
    e_mean, e_med, e_naive = [], [], []
    for dirn, _, L in tr:
        hh = hist[dirn]
        if len(hh) >= k and len(allpast) >= 2 * k:
            last = hh[-k:]
            e_mean.append(abs(L - np.mean(last)))
            e_med.append(abs(L - np.median(last)))
            e_naive.append(abs(L - np.median(allpast)))
        hh.append(L)
        allpast.append(L)
    res["mae_mean_k"] = float(np.mean(e_mean))
    res["mae_median_k"] = float(np.mean(e_med))
    res["mae_naive"] = float(np.mean(e_naive))
    res["n_pred"] = len(e_mean)

    # Q2: 経過/予測 の帯ごとに、次h本以内に終わる確率(ハザード)
    hist = {1: [], -1: []}
    rows = []
    for dirn, _, L in tr:
        hh = hist[dirn]
        if len(hh) >= k:
            p = max(1.0, float(np.mean(hh[-k:])))
            for e in range(1, L + 1):  # e=経過本数(開始足=1)
                rows.append((e / p, (L - e) < h))
        hh.append(L)
    df = pd.DataFrame(rows, columns=["ratio", "end_soon"])
    bins = [0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, np.inf]
    df["band"] = pd.cut(df["ratio"], bins, right=False)
    g = df.groupby("band", observed=True)["end_soon"].agg(["mean", "size"])
    res["hazard"] = g

    # Q3: 経過本数 e のとき、残り本数の中央値(生存しているトレンドだけで集計)
    surv = []
    for e in [1, 5, 10, 15, 20, 30, 40]:
        alive = lens[lens >= e]
        if len(alive) >= 10:
            surv.append((e, len(alive), float(np.median(alive - e))))
    res["survival"] = surv

    # Q4: v2方式(同方向の過去全トレンドから、経過e本で生き残った中で h本以内に終わった割合)を
    #     その時点より過去のデータだけで予測し、実際の割合と比べる(キャリブレーション)
    hist = {1: [], -1: []}
    rows = []
    for dirn, _, L in tr:
        past = np.array(hist[dirn])
        for e in range(1, L + 1):
            alive = past[past >= e] if len(past) else past
            if len(alive) >= MIN_N:
                rows.append((float(np.mean(alive - e < h)), (L - e) < h))
        hist[dirn].append(L)
    if rows:
        c = pd.DataFrame(rows, columns=["pred", "real"])
        c["band"] = pd.cut(c["pred"], [0, .3, .4, .5, .6, .7, .8, 1.01], right=False)
        res["calib"] = c.groupby("band", observed=True).agg(pred=("pred", "mean"), real=("real", "mean"), n=("real", "size"))
        base = c["real"].mean()
        res["brier"] = float(((c["pred"] - c["real"]) ** 2).mean())
        res["brier_base"] = float(((base - c["real"]) ** 2).mean())
    return res


MIN_N = 15


def show(r: dict, h: int) -> None:
    print(f"\n=== {r['name']}  HMA{r['hma']}  完結トレンド {r['trends']}本")
    if "note" in r:
        print("  " + r["note"])
        return
    print(f"  本数: 平均 {r['mean']:.1f} / 中央値 {r['median']:.1f} / 変動係数 {r['cv']:.2f}")
    print(f"  Q1 次トレンド本数の誤差(MAE, {r['n_pred']}回):"
          f" 直近平均 {r['mae_mean_k']:.1f} / 直近中央値 {r['mae_median_k']:.1f}"
          f" / 過去全体の中央値 {r['mae_naive']:.1f}")
    print(f"  Q2 経過/予測 の帯別『{h}本以内に転換』確率:")
    for band, row in r["hazard"].iterrows():
        print(f"     {str(band):>12}  {row['mean']*100:5.1f}%  (n={int(row['size'])})")
    print("  Q3 経過本数 → 残り本数の中央値 (生存トレンド数):")
    for e, cnt, m in r["survival"]:
        print(f"     {e:>3}本経過 → あと{m:5.1f}本  (n={cnt})")
    if "calib" in r:
        print(f"  Q4 v2方式の『{h}本以内に転換』予測 → 実際 (Brier {r['brier']:.3f} / 定数予測 {r['brier_base']:.3f}):")
        for band, row in r["calib"].iterrows():
            print(f"     予測{row['pred']*100:5.1f}% → 実際{row['real']*100:5.1f}%  (n={int(row['n'])})")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tickers", nargs="*")
    ap.add_argument("--csv")
    ap.add_argument("--col", action="append", help="CSVで使う列(複数可)")
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--period", default="730d")
    ap.add_argument("--hma", type=int, action="append")
    ap.add_argument("--k", type=int, default=10, help="平均に使う過去トレンド数")
    ap.add_argument("--h", type=int, default=5, help="Q2で見る先の本数")
    a = ap.parse_args()
    lens = a.hma or [20, 50]

    series: list[tuple[str, pd.Series]] = []
    if a.csv:
        df = pd.read_csv(a.csv)
        for c in a.col or [df.columns[-1]]:
            series.append((c, df[c].astype(float).dropna().reset_index(drop=True)))
    for t in a.tickers:
        import yfinance as yf
        d = yf.download(t, period=a.period, interval=a.interval, progress=False, auto_adjust=True)
        if d.empty:
            print(f"{t}: 取得失敗", file=sys.stderr)
            continue
        c = d["Close"]
        c = c.iloc[:, 0] if isinstance(c, pd.DataFrame) else c
        series.append((f"{t} {a.interval}", c.dropna().reset_index(drop=True)))

    for name, s in series:
        for n in lens:
            show(evaluate(name, s, n, a.k, a.h), a.h)


if __name__ == "__main__":
    main()

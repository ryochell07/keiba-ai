"""対戦相手の強さをならした能力値 (レーティング)。

平均タイムとの差で走りを測ると、競馬場・馬場・その日の時計の出方と、相手の強さを分けられない。
ここでは勝ち馬との時計差だけを使い、レースの速さを未知数として消したうえで、馬・騎手・調教師の
能力を同時に推定する (カルマンフィルタ)。強い相手と走った馬ほど同じ時計差でも高く評価され、
その評価は相手の相手まで順に伝わる。

未来情報の混入防止: 更新は開催日ごとにまとめて行い、その日の値は前日までの状態だけで作る。
同じ日のほかのレースの結果も使わない。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# 地方の 2023-01〜2025-02 (探索期間より前) で、レーティングだけの勝率予測が最も良くなる値を選んだ。中央にも同じ値を使う
OBS_VAR = 0.485          # 1走の走りのばらつき
NEW_HORSE_VAR = 2000.0   # 初めて走る馬の不確かさ。大きいほど最初の1走をそのまま信じる
DAILY_VAR = 0.004        # 1日あたりの馬の能力の変化
MARGIN_CAP = 2.43        # 勝ち馬との時計差 (秒/1000m) の上限。大差で流した馬を下げすぎない
MARGIN_POWER = 0.6       # 時計差を縮める指数
JOCKEY_VAR, JOCKEY_DAILY = 0.068, 3e-5
TRAINER_VAR, TRAINER_DAILY = 0.01, 4e-5


def _race_rows(d: pd.DataFrame) -> tuple[list[np.ndarray], np.ndarray]:
    code, uniq = pd.factorize(d["race_id"])
    order = np.argsort(code, kind="stable")
    bounds = np.searchsorted(code[order], np.arange(len(uniq) + 1))
    rows = [order[bounds[i]:bounds[i + 1]] for i in range(len(uniq))]
    day = pd.to_datetime(d["race_date"]).to_numpy().astype("datetime64[D]").astype(np.int64)
    return rows, np.array([day[r[0]] for r in rows])


def _entity(s: pd.Series) -> tuple[np.ndarray, int]:
    code, uniq = pd.factorize(s.astype(object).where(s.notna(), "?"))
    return code, len(uniq)


def horse_ratings(d: pd.DataFrame) -> pd.DataFrame:
    """各行 (出走) の発走前の能力値。horse は初出走なら欠損、var は不確かさ、perf はそのレースでの走り (レース後に決まる値)。"""
    out = np.full((len(d), 5), np.nan)
    cols = ["horse", "var", "jockey", "trainer", "perf"]
    if d.empty:
        return pd.DataFrame(out, index=d.index, columns=cols)
    rows, race_day = _race_rows(d)
    pos = pd.to_numeric(d["finish_pos"], errors="coerce").to_numpy(dtype=float)
    pace = pd.to_numeric(d["time_sec"], errors="coerce").to_numpy(dtype=float) / d["distance"].to_numpy(dtype=float) * 1000
    h_code, n_h = _entity(d["horse_id"])
    j_code, n_j = _entity(d["jockey_id"])
    t_code, n_t = _entity(d["trainer_id"])
    skill, var, last = np.full(n_h, np.nan), np.full(n_h, np.nan), np.zeros(n_h, dtype=np.int64)
    j_skill, j_var = np.zeros(n_j), np.full(n_j, JOCKEY_VAR)
    t_skill, t_var = np.zeros(n_t), np.full(n_t, TRAINER_VAR)
    by_day = np.argsort(race_day, kind="stable")
    i = 0
    while i < len(rows):
        day, k = race_day[by_day[i]], i
        while k < len(rows) and race_day[by_day[k]] == day:
            k += 1
        updates = []
        for ri in by_day[i:k]:
            r = rows[ri]
            h, j, t = h_code[r], j_code[r], t_code[r]
            m, v = skill[h].copy(), var[h].copy()
            known = ~np.isnan(m)
            v[known] = np.minimum(v[known] + DAILY_VAR * (day - last[h[known]]), NEW_HORSE_VAR)
            out[r, 0], out[r, 2], out[r, 3] = m, j_skill[j], t_skill[t]
            m[~known] = m[known].mean() if known.any() else 0.0
            v[~known] = NEW_HORSE_VAR
            out[r, 1] = v
            ok = np.isfinite(pace[r]) & np.isfinite(pos[r])
            if ok.sum() < 2:
                continue
            h, j, t, m, v = h[ok], j[ok], t[ok], m[ok], v[ok]
            behind = pace[r][ok] - pace[r][ok].min()
            seen = -np.power(np.minimum(behind, MARGIN_CAP), MARGIN_POWER)
            jv, tv = j_var[j], t_var[t]
            expect = m + j_skill[j] + t_skill[t]
            w = 1 / (v + jv + tv + OBS_VAR)
            race = (w * (expect - seen)).sum() / w.sum()      # このレースの相手の強さ。未知数として毎回推定する
            err = seen + race - expect
            out[r[ok], 4] = seen + race - j_skill[j] - t_skill[t]
            updates.append((h, m + v * w * err, v * (1 - v * w), j, jv * w * err, jv ** 2 * w, t, tv * w * err, tv ** 2 * w))
        for h, m, v, j, dj, dvj, t, dt, dvt in updates:       # その日の全レースを見終えてから、まとめて更新する
            skill[h], var[h], last[h] = m, v, day
            np.add.at(j_skill, j, dj)
            np.subtract.at(j_var, j, dvj)
            np.add.at(t_skill, t, dt)
            np.subtract.at(t_var, t, dvt)
        j_var = np.clip(j_var + JOCKEY_DAILY, 1e-4, JOCKEY_VAR)
        t_var = np.clip(t_var + TRAINER_DAILY, 1e-5, TRAINER_VAR)
        i = k
    return pd.DataFrame(out, index=d.index, columns=cols)


def within_race(values: pd.Series, race_id: pd.Series, extra=0.0) -> pd.DataFrame:
    """レース内での相対値。欠損 (初出走) は出走馬の平均とみなす。"""
    g = values.groupby(race_id, sort=False)
    total = values.fillna(g.transform("mean")) + extra
    t = total.groupby(race_id, sort=False)
    top = t.transform("max")
    second = total.where(total < top).groupby(race_id, sort=False).transform("max")
    spread = np.log(np.exp(total - top).groupby(race_id, sort=False).transform("sum")) + top
    return pd.DataFrame({"rel": total - t.transform("mean"), "gap": total - second.where(total.eq(top), top),
                         "rank": t.rank(pct=True, ascending=False), "lse": total - spread, "sd": t.transform("std")}, index=values.index)

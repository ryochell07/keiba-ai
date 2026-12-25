"""対戦相手の強さをならした能力値のテスト。"""
import numpy as np
import pandas as pd

from keiba_ai.features import ADOPTED_GROUPS, GROUPS, build_features, load_frame
from keiba_ai.rating import horse_ratings, within_race


def _races(specs):
    """[(日付, {馬: 時計差})] から、能力値の計算に必要な列だけの表を作る。騎手と調教師は全員同じ条件。"""
    rows = []
    for i, (day, gaps) in enumerate(specs):
        order = sorted(gaps, key=lambda h: 999 if gaps[h] is None else gaps[h])
        for h, g in gaps.items():
            rows.append({"race_id": f"R{i}", "race_date": day, "horse_id": h, "jockey_id": f"J{h}", "trainer_id": None, "distance": 1000,
                         "finish_pos": None if g is None else order.index(h) + 1, "time_sec": None if g is None else 60 + g})
    return pd.DataFrame(rows)


def test_強い相手と走った馬を高く評価する():
    # A は C に、C は B に毎回勝つ。X は A と 0.2 秒差、Y は B と 0.2 秒差。X と Y の着差と着順は同じ
    base = [(f"2024-01-{d:02d}", {"A": 0.0, "C": 0.5}) for d in range(1, 6)] + [(f"2024-01-{d:02d}", {"C": 0.0, "B": 0.5}) for d in range(6, 11)]
    d = _races(base + [("2024-02-01", {"A": 0.0, "X": 0.2}), ("2024-02-01", {"B": 0.0, "Y": 0.2}), ("2024-02-10", {"X": 0.0, "Y": 0.0})])
    r = horse_ratings(d).set_index([d["race_id"], d["horse_id"]])["horse"]
    last = d["race_id"].iloc[-1]
    assert r[(last, "X")] > r[(last, "Y")] + 0.5
    assert r.loc[("R9", "C")] > r.loc[("R9", "B")]


def test_初出走は欠損で_相手の平均とみなして相対値を出す():
    d = _races([("2024-01-01", {"A": 0.0, "B": 1.0}), ("2024-01-08", {"A": 0.0, "B": 0.4, "N": 0.8}), ("2024-01-15", {"P": 0.0, "Q": 0.3})])
    r = horse_ratings(d)
    assert r["horse"].isna().tolist() == [True, True, False, False, True, True, True]
    w = within_race(r["horse"], d["race_id"])
    second = d["race_id"].eq("R1").to_numpy()
    assert abs(w["rel"][second].iloc[2]) < 1e-9 and w["rel"][second].iloc[0] > 0 > w["rel"][second].iloc[1]
    assert w["gap"][second].iloc[0] > 0 and w["gap"][second].iloc[1] < 0
    assert w["rel"][d["race_id"].eq("R2").to_numpy()].isna().all()          # 全員が初出走なら比べられない


def test_更新は開催日ごとで_同じ日と先の結果を使わない():
    spec = [("2024-01-01", {"A": 0.0, "B": 0.5, "C": 1.0}), ("2024-01-02", {"A": 0.0, "B": 0.3}), ("2024-01-02", {"C": 0.0, "A2": 0.3}), ("2024-01-03", {"A": 0.0, "B": 0.1, "C": 0.2})]
    d = _races(spec)
    full = horse_ratings(d)
    changed = d.copy()
    same_day = d["race_id"].eq("R1").to_numpy()
    changed.loc[same_day, ["finish_pos", "time_sec"]] = changed.loc[same_day, ["finish_pos", "time_sec"]].to_numpy()[::-1]
    after = horse_ratings(changed)
    pre = ["horse", "var", "jockey", "trainer"]
    until = (d["race_date"] <= "2024-01-02").to_numpy()
    pd.testing.assert_frame_equal(full.loc[until, pre], after.loc[until, pre])
    assert not full.loc[~until, "horse"].equals(after.loc[~until, "horse"])   # 翌日以降には反映される
    part = horse_ratings(d[until].reset_index(drop=True))
    pd.testing.assert_frame_equal(full.loc[until].reset_index(drop=True), part)


def test_完走していない馬は更新に使わない():
    d = _races([("2024-01-01", {"A": 0.0, "B": 0.5, "C": None}), ("2024-01-02", {"A": 0.0, "B": 0.5, "C": 0.1})])
    r = horse_ratings(d)
    assert np.isnan(r["perf"].iloc[2]) and np.isnan(r["horse"].iloc[5]) and np.isfinite(r["horse"].iloc[3])


def test_走りの値は前走以前だけを特徴量にする(filled):
    df = load_frame(filled, "JRA")
    base = build_features(df)
    day = df["race_date"] == "2024-06-15"
    mutated = df.copy()
    for c in ("finish_pos", "time_sec"):
        mutated.loc[day, c] = mutated.loc[day, c].to_numpy()[::-1]
    after = build_features(mutated)
    cols = [c for c in base.columns if c.startswith(GROUPS["rating"])]
    assert len(cols) == 26 and "rating" in ADOPTED_GROUPS
    pd.testing.assert_frame_equal(base.loc[day, cols], after.loc[day, cols])
    later = df["race_date"] > "2024-06-15"
    assert not base.loc[later, "x_rt_perf_last"].equals(after.loc[later, "x_rt_perf_last"])

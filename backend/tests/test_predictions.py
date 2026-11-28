"""Tes GET /predictions: status siap/belum siap, penanganan selisih vs level, dan paritas fitur dengan train_eval.py."""
import math
import os
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import predict

KEY = "kunci-tes"
H = {"X-API-Key": KEY}
ROOT = Path(__file__).resolve().parents[2]
T0 = 1_000_000.0


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SELA_API_KEY", KEY)
    monkeypatch.setenv("SELA_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("SELA_INITIAL_BALANCE_WH", "5")
    monkeypatch.setenv("SELA_MODEL_PATH", str(tmp_path / "model.joblib"))
    return tmp_path


@pytest.fixture
def client(env):
    from app.main import app
    with TestClient(app) as c:
        yield c


def save_model(path, *, delta=True, const_h=2.0, const_mean=30.0, variant="rf_total", features=None,
               horizons=(1, 6, 12, 36), cap_steps=180, source="real"):
    """Model palsu bernilai konstan (DummyRegressor) dengan struktur sama seperti keluaran train_eval.py."""
    pytest.importorskip("sklearn")
    joblib = pytest.importorskip("joblib")
    from sklearn.dummy import DummyRegressor

    feats = features or predict.base_features()
    X = np.zeros((2, len(feats)))

    def const(c):
        return DummyRegressor(strategy="constant", constant=c).fit(X, [c, c])

    models = {f"total_h{h}": const(const_h) for h in horizons}
    models["total_mean"] = const(const_mean)
    joblib.dump({"models": models, "variant": variant, "delta": delta, "features": feats,
                 "horizons": list(horizons), "cap_steps": cap_steps, "dt": 5.0, "source": source,
                 "train": "latih ['s1'], uji ['s3']"}, str(path))


def feed(client, steps, *, start=0, a_w=1.0, b_w=2.0, ok_a=lambda i: True, ok_b=lambda i: True, source="real",
         only=None):
    """Kirim telemetri dua node tiap 5 detik. Node B terlambat 1,3 detik (fase beda)."""
    for i in range(start, start + steps):
        for dev, off, w, ok in (("sela-node-a", 0.0, a_w, ok_a(i)), ("sela-node-b", 1.3, b_w, ok_b(i))):
            if only and dev != only:
                continue
            r = client.post("/telemetry", headers=H, json={
                "device_id": dev, "boot_id": "b1", "seq": i, "ts": T0 + i * 5 + off, "source": source,
                "relay_on": True, "sensor_ok": ok, "power": w if ok else None, "voltage": 220.0})
            assert r.status_code == 200


def get(client):
    r = client.get("/predictions", headers=H)
    assert r.status_code == 200
    return r.json()


def test_requires_key(client):
    assert client.get("/predictions").status_code == 401


def test_model_missing_is_not_ready(client):
    j = get(client)
    assert j["status"] == "belum_siap" and j["reason"] == "model_tidak_ada"


def test_time_features_rejected(client, env):
    save_model(env / "model.joblib", features=predict.base_features() + ["hour_sin"])
    j = get(client)
    assert j["status"] == "belum_siap" and j["reason"] == "model_tidak_valid"
    assert "hour_sin" in j["detail"]


def test_other_variant_rejected(client, env):
    save_model(env / "model.joblib", variant="rf_jumlah_node")
    assert get(client)["reason"] == "model_tidak_valid"


def test_node_offline_when_one_node_silent(client, env):
    save_model(env / "model.joblib")
    feed(client, 40, only="sela-node-a")
    j = get(client)
    assert j["reason"] == "node_offline" and "sela-node-b" in j["detail"]


def test_too_little_history(client, env):
    save_model(env / "model.joblib")
    feed(client, 5)
    assert get(client)["reason"] == "data_kurang"


def test_sensor_failure_in_last_minute(client, env):
    save_model(env / "model.joblib")
    feed(client, 40, ok_a=lambda i: i != 35)
    j = get(client)
    assert j["reason"] == "sensor_gagal" and "sela-node-a" in j["detail"]


def test_old_sensor_failure_does_not_block(client, env):
    save_model(env / "model.joblib")
    feed(client, 60, ok_a=lambda i: i != 10)
    assert get(client)["status"] == "ok"


def test_ok_horizon_is_delta_and_mean_is_level(client, env):
    """Model horizon = daya terakhir + selisih; model rata rata = level langsung (bukan daya terakhir + level)."""
    save_model(env / "model.joblib", const_h=2.0, const_mean=30.0, cap_steps=180)
    feed(client, 40, a_w=1.0, b_w=2.0)
    j = get(client)
    assert j["status"] == "ok", j
    assert j["current"]["total_power_w"] == pytest.approx(3.0)
    assert [p["horizon_s"] for p in j["predictions"]] == [5, 30, 60, 180]
    assert all(p["rf_w"] == pytest.approx(5.0) and p["baseline_w"] == pytest.approx(3.0) for p in j["predictions"])
    d = j["depletion"]
    bal = client.get("/state", headers=H).json()["balance_wh"]
    assert d["cap_min"] == pytest.approx(15.0)
    assert d["rf_mean_power_w"] == pytest.approx(30.0)
    assert d["rf_min"] == pytest.approx(min(15.0, bal / 30.0 * 60.0), abs=0.01)
    assert d["baseline_min"] == pytest.approx(min(15.0, bal / 3.0 * 60.0), abs=0.01)
    assert d["rf_capped"] is False and d["baseline_capped"] is True


def test_negative_prediction_is_clipped(client, env):
    save_model(env / "model.joblib", const_h=-100.0, const_mean=-5.0)
    feed(client, 40)
    j = get(client)
    assert all(p["rf_w"] == 0.0 for p in j["predictions"])
    assert j["depletion"]["rf_mean_power_w"] == 0.0
    assert j["depletion"]["rf_capped"] is True      # daya 0 W: saldo tidak habis dalam batas


def test_level_target_when_not_delta(client, env):
    save_model(env / "model.joblib", delta=False, const_h=7.0)
    feed(client, 40)
    assert all(p["rf_w"] == pytest.approx(7.0) for p in get(client)["predictions"])


def test_source_mismatch_warns(client, env):
    save_model(env / "model.joblib", source="real")
    feed(client, 40, source="synthetic")
    j = get(client)
    assert j["status"] == "ok" and any("synthetic" in w for w in j["warnings"])


def test_model_reloads_when_file_changes(client, env):
    assert get(client)["reason"] == "model_tidak_ada"
    feed(client, 40)
    save_model(env / "model.joblib", const_h=1.0)
    assert get(client)["predictions"][0]["rf_w"] == pytest.approx(4.0)
    save_model(env / "model.joblib", const_h=3.0)
    st = os.stat(env / "model.joblib")
    os.utime(env / "model.joblib", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert get(client)["predictions"][0]["rf_w"] == pytest.approx(6.0)


def test_corrupt_model_file_does_not_crash(client, env):
    (env / "model.joblib").write_bytes(b"bukan joblib")
    j = get(client)
    assert j["status"] == "belum_siap" and j["reason"] == "model_tidak_valid"
    assert client.get("/health").status_code == 200


# ---------------------------------------------------------------- fitur

def test_since_change_does_not_depend_on_window_start():
    rng = np.random.default_rng(1)
    r = (rng.random(600) < 0.02).cumsum() % 2
    full = predict.since_change(r.astype(float))
    for start in (0, 100, 300, 468):
        assert predict.since_change(r[start:].astype(float))[-1] == full[-1]


def test_feature_parity_with_train_eval():
    """Fitur backend (numpy) harus sama dengan make_features di ml/train_eval.py (pandas)."""
    pd = pytest.importorskip("pandas")
    pytest.importorskip("sklearn")
    sys.path.insert(0, str(ROOT / "ml"))
    import train_eval as te
    csvs = sorted((ROOT / "ml" / "data").glob("real_*.csv"))
    if not csvs:
        pytest.skip("tidak ada CSV real di ml/data")
    df = pd.read_csv(csvs[-1])
    df = df[(df["source"] == "real")]
    sid = "s3" if (df["session_id"].astype(str) == "s3").any() else str(df["session_id"].iloc[0])
    df = df[df["session_id"].astype(str) == sid].sort_values("ts")
    t_start, t_end = df["ts"].min(), df["ts"].max()
    checked = 0
    for frac in (0.12, 0.3, 0.45, 0.6, 0.8, 0.95):
        cut = t_start + frac * (t_end - t_start)
        win = df[(df["ts"] <= cut) & (df["ts"] > cut - (predict.HISTORY_STEPS + 1) * 5.0)]
        samples = {"A": [], "B": []}
        for r in win.itertuples():
            key = "A" if r.device_id == "sela-node-a" else "B"
            samples[key].append((float(r.ts), int(r.relay_on), None if pd.isna(r.power) else float(r.power),
                                 bool(r.sensor_ok == 1)))
        g = predict.build_grid(samples)
        assert g is not None
        ours = predict.last_features(g)
        gt = te.build_grid(win)
        X = te.make_features(gt)
        ref = X.iloc[len(g["pT"]) - 1]
        for name in predict.base_features():
            a, b = ours[name], float(ref[name])
            assert (math.isnan(a) and math.isnan(b)) or a == pytest.approx(b, abs=1e-6), (frac, name, a, b)
        checked += 1
    assert checked == 6

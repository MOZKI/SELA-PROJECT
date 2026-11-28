"""Prediksi daya total dan waktu saldo habis untuk GET /predictions.

Model dilatih di laptop (ml/train_eval.py --save-model ... --save-variant rf_total), bukan di server.
Server hanya memuat file joblib, membangun fitur dari telemetri terakhir, lalu memanggil model.

Fitur HARUS identik dengan make_features di ml/train_eval.py (lag daya, rata rata dan simpangan baku
jendela, status relay, lama sejak relay berubah). Tes tests/test_predictions.py membandingkan keduanya.
Modul ini sengaja hanya memakai numpy (tanpa pandas) supaya ringan di server kecil.

Catatan penting tentang file model:
- Model horizon (total_h<n>) memprediksi SELISIH daya terhadap daya terakhir bila payload["delta"] True.
- Model rata rata (total_mean) memprediksi LEVEL daya (rata rata cap menit ke depan), TANPA selisih,
  sesuai evaluate() di train_eval.py. Flag "delta" di file model tidak berlaku untuk model ini.
- Batas waktu habis (cap) dibaca dari file model (cap_steps), bukan dari konfigurasi server.
"""
import math
import os
import sqlite3
import threading
import warnings
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from . import ledger, service

DT = 5.0                                   # detik antar sampel (grid pelatihan)
LAGS = (0, 1, 2, 3, 6, 12)
SINCE_CAP = 120                            # langkah, sama dengan train_eval.SINCE_CAP
HISTORY_STEPS = SINCE_CAP + 12             # riwayat yang dibutuhkan agar fitur "sejak berubah" utuh
MAX_ROW_SPAN = 1500                        # hanya baris telemetri terbaru (berdasarkan id) yang dibaca
MIN_POWER_W = 0.05                         # sama dengan np.maximum(p, 0.05) di train_eval
DEVICES = (("A", "sela-node-a"), ("B", "sela-node-b"))
NAN = float("nan")

# Model dilatih dari DataFrame, server memanggil dengan array urut fitur yang sama (payload["features"]).
warnings.filterwarnings("ignore", message="X does not have valid feature names", category=UserWarning)


def model_path() -> str:
    return os.environ.get("SELA_MODEL_PATH", "./data/model_rf_total.joblib")


# ---------------------------------------------------------------- fitur (cermin train_eval.py)

def base_features() -> List[str]:
    names = [f"{s}_{x}" for s in ("pA", "pB", "pT") for x in [f"lag{L}" for L in LAGS] + ["m6", "m12", "sd12"]]
    return names + ["relayA", "relayB", "sinceA", "sinceB"]


def circular_phase(ts: np.ndarray, t0: float) -> float:
    ang = 2 * np.pi * (((ts - t0) % DT) / DT)
    return float((np.angle(np.mean(np.exp(1j * ang))) % (2 * np.pi)) / (2 * np.pi) * DT)


def since_change(r: np.ndarray) -> np.ndarray:
    out, run, prev = [], SINCE_CAP, None
    for v in r:
        if math.isnan(v):
            out.append(NAN)
            prev, run = None, SINCE_CAP
            continue
        if prev is not None and v != prev:
            run = 0
        elif prev is not None:
            run = min(run + 1, SINCE_CAP)
        out.append(run)
        prev = v
    return np.array(out, dtype=float)


Sample = Tuple[float, int, Optional[float], bool]   # ts, relay_on, power, sensor_ok


def build_grid(samples: Dict[str, List[Sample]]) -> Optional[Dict[str, np.ndarray]]:
    """Grid 5 detik dari sampel kedua node (kunci "A" dan "B"). Cermin build_grid di train_eval.py.

    Perbedaan yang disengaja: grid dipotong sampai indeks terakhir yang dimiliki KEDUA node, supaya
    baris terakhir tidak kosong hanya karena satu node terlambat satu langkah.
    """
    if any(len(v) == 0 for v in samples.values()):
        return None
    t0 = min(s[0] for v in samples.values() for s in v)
    kept: Dict[str, Dict[int, Sample]] = {}
    last_k = []
    for key, v in samples.items():
        v = sorted(v, key=lambda s: s[0])
        ts = np.array([s[0] for s in v], dtype=float)
        ph = circular_phase(ts, t0)
        k = np.rint((ts - t0 - ph) / DT).astype(int)
        m: Dict[int, Sample] = {}
        for kk, s in zip(k, v):
            if kk >= 0:
                m[int(kk)] = s          # duplikat indeks: yang terakhir menang (drop_duplicates keep="last")
        if not m:
            return None
        kept[key] = m
        last_k.append(max(m))
    n = min(last_k) + 1
    g: Dict[str, np.ndarray] = {}
    for key, m in kept.items():
        p = np.full(n, NAN)
        r = np.full(n, NAN)
        bad = np.zeros(n, dtype=bool)
        for kk, (_, relay, power, ok) in m.items():
            if kk >= n:
                continue
            r[kk] = float(relay)
            if ok and power is not None:
                p[kk] = float(power)
            else:
                bad[kk] = True
        g["p" + key], g["r" + key], g["bad" + key] = p, r, bad
    g["pT"] = g["pA"] + g["pB"]
    return g


def last_features(g: Dict[str, np.ndarray]) -> Dict[str, float]:
    """Fitur untuk baris terakhir grid. NaN bila ada nilai hilang di jendela (sama dengan pandas min_periods)."""
    n = len(g["pT"])
    f: Dict[str, float] = {}
    for s in ("pA", "pB", "pT"):
        x = g[s]
        for L in LAGS:
            f[f"{s}_lag{L}"] = float(x[n - 1 - L]) if n - 1 - L >= 0 else NAN
        f[f"{s}_m6"] = float(np.mean(x[n - 6:])) if n >= 6 else NAN
        f[f"{s}_m12"] = float(np.mean(x[n - 12:])) if n >= 12 else NAN
        f[f"{s}_sd12"] = float(np.std(x[n - 12:], ddof=1)) if n >= 12 else NAN
    for key in ("A", "B"):
        f["relay" + key] = float(g["r" + key][-1])
        f["since" + key] = float(since_change(g["r" + key])[-1])
    return f


# ---------------------------------------------------------------- model

class ModelStore:
    """Memuat file model dan memuat ulang otomatis bila file berubah (pelatihan ulang tanpa restart)."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._mtime: Optional[int] = None
        self._payload: Optional[Dict[str, Any]] = None
        self._problem: Tuple[str, str] = ("model_tidak_ada", f"File model belum dimuat: {path}")

    def get(self) -> Tuple[Optional[Dict[str, Any]], Tuple[str, str]]:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            with self._lock:
                self._payload, self._mtime = None, None
                self._problem = ("model_tidak_ada", f"File model tidak ditemukan: {self.path}")
                return None, self._problem
        with self._lock:
            if mtime != self._mtime:
                self._load(mtime)
            return self._payload, self._problem

    def _load(self, mtime: int) -> None:
        self._mtime = mtime
        self._payload = None
        try:
            import joblib
            payload = joblib.load(self.path)
            self._check(payload)
            for m in payload["models"].values():
                if hasattr(m, "n_jobs"):
                    m.n_jobs = 1        # server kecil: tanpa thread tambahan saat predict
            self._payload = payload
            self._problem = ("", "")
        except Exception as e:  # noqa: BLE001  model rusak/beda versi tidak boleh menjatuhkan server
            self._problem = ("model_tidak_valid", f"Model gagal dimuat: {type(e).__name__}: {str(e)[:200]}")

    @staticmethod
    def _check(p: Dict[str, Any]) -> None:
        for k in ("models", "variant", "features", "horizons", "cap_steps", "dt"):
            if k not in p:
                raise ValueError(f"kunci {k} tidak ada di file model")
        if not str(p["variant"]).startswith("rf_total"):
            raise ValueError(f"varian {p['variant']} tidak didukung, simpan dengan --save-variant rf_total")
        unknown = [f for f in p["features"] if f not in set(base_features())]
        if unknown:
            raise ValueError(f"fitur tidak didukung server (mis. fitur waktu): {unknown[:3]}")
        if float(p["dt"]) != DT:
            raise ValueError(f"dt model {p['dt']} berbeda dari {DT}")
        need = [f"total_h{h}" for h in p["horizons"]] + ["total_mean"]
        missing = [k for k in need if k not in p["models"]]
        if missing:
            raise ValueError(f"model tidak lengkap, hilang: {missing}")


# ---------------------------------------------------------------- data dari database

def _fetch_samples(conn: sqlite3.Connection) -> Tuple[Optional[str], Dict[str, List[Sample]]]:
    top = conn.execute("SELECT MAX(id) AS m FROM telemetry").fetchone()["m"]
    if top is None:
        return None, {"A": [], "B": []}
    rows = conn.execute(
        "SELECT device_id, source, ts, relay_on, sensor_ok, power FROM telemetry WHERE id > ? ORDER BY id",
        (top - MAX_ROW_SPAN,)).fetchall()
    if not rows:
        return None, {"A": [], "B": []}
    source = rows[-1]["source"]
    dev_key = {dev: key for key, dev in DEVICES}
    rows = [r for r in rows if r["source"] == source and r["device_id"] in dev_key]
    if not rows:
        return source, {"A": [], "B": []}
    t_max = max(r["ts"] for r in rows)
    t_min = t_max - (HISTORY_STEPS + 1) * DT
    samples: Dict[str, List[Sample]] = {"A": [], "B": []}
    for r in rows:
        if r["ts"] >= t_min:
            samples[dev_key[r["device_id"]]].append(
                (float(r["ts"]), int(r["relay_on"]), r["power"], bool(r["sensor_ok"])))
    return source, samples


def _not_ready(out: Dict[str, Any], reason: str, detail: str) -> Dict[str, Any]:
    out.update(status="belum_siap", reason=reason, detail=detail)
    return out


def _r(x: float, nd: int = 3) -> float:
    return round(float(x), nd)


def get_predictions(conn: sqlite3.Connection, now_s: float, store: ModelStore) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "belum_siap", "reason": None, "detail": None, "server_ts": now_s,
                           "source": None, "model": None, "current": None, "predictions": [],
                           "depletion": None, "warnings": []}
    payload, (reason, detail) = store.get()
    if payload is None:
        return _not_ready(out, reason, detail)
    cap_min = payload["cap_steps"] * payload["dt"] / 60.0
    out["model"] = {"variant": payload["variant"], "trained_on": payload.get("source"),
                    "train": payload.get("train"), "cap_min": cap_min,
                    "horizons_s": [int(h * payload["dt"]) for h in payload["horizons"]]}

    acc = service.get_account(conn)
    last = {r["device_id"]: r for r in conn.execute("SELECT device_id, received_at FROM device_last")}
    offline = [dev for _, dev in DEVICES
               if dev not in last or not ledger.is_online(now_s - last[dev]["received_at"], service.stale_after_s())]
    if offline:
        return _not_ready(out, "node_offline", "Node tidak mengirim data: " + ", ".join(offline))

    source, samples = _fetch_samples(conn)
    out["source"] = source
    g = build_grid(samples)
    if g is None or len(g["pT"]) < 13:
        return _not_ready(out, "data_kurang", "Riwayat telemetri kurang dari 60 detik untuk kedua node")
    f = last_features(g)
    needed = payload["features"]
    if any(math.isnan(f[name]) for name in needed):
        recent = slice(max(0, len(g["pT"]) - 13), None)
        bad = [dev for key, dev in DEVICES if g["bad" + key][recent].any()]
        if bad:
            return _not_ready(out, "sensor_gagal", "Pembacaan sensor gagal dalam 60 detik terakhir: " + ", ".join(bad))
        return _not_ready(out, "data_kurang", "Ada data hilang dalam 60 detik terakhir")

    X = np.array([[f[name] for name in needed]], dtype=float)
    p_now = f["pT_lag0"]
    delta = bool(payload.get("delta"))
    models = payload["models"]
    preds = []
    for h in payload["horizons"]:
        y = float(models[f"total_h{h}"].predict(X)[0])
        rf = max(0.0, y + p_now) if delta else max(0.0, y)
        preds.append({"horizon_s": int(h * payload["dt"]), "rf_w": _r(rf), "baseline_w": _r(p_now)})
    p_mean = max(0.0, float(models["total_mean"].predict(X)[0]))   # level, bukan selisih (lihat docstring)

    balance = float(acc["balance_wh"])

    def minutes(p: float) -> float:
        return 0.0 if balance <= 0 else min(cap_min, balance / max(p, MIN_POWER_W) * 60.0)

    rf_min, base_min = minutes(p_mean), minutes(p_now)
    out.update(
        status="ok", reason=None, detail=None,
        current={"total_power_w": _r(p_now), "node_a_w": _r(f["pA_lag0"]), "node_b_w": _r(f["pB_lag0"]),
                 "relay_a": bool(f["relayA"]), "relay_b": bool(f["relayB"]), "history_steps": int(len(g["pT"]))},
        predictions=preds,
        depletion={"balance_wh": _r(balance, 6), "cap_min": _r(cap_min, 2), "rf_mean_power_w": _r(p_mean),
                   "rf_min": _r(rf_min, 2), "baseline_min": _r(base_min, 2),
                   "rf_capped": rf_min >= cap_min - 1e-9, "baseline_capped": base_min >= cap_min - 1e-9})
    if payload.get("source") and source != payload["source"]:
        out["warnings"].append(f"Data berasal dari source={source}, model dilatih pada source={payload['source']}")
    if len(g["pT"]) < SINCE_CAP + 1:
        out["warnings"].append("Riwayat kurang dari 10 menit, fitur lama sejak relay berubah belum utuh")
    return out

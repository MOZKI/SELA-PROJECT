#!/usr/bin/env python3
"""Pelatihan dan evaluasi ML SELA: baseline vs Random Forest.

Membandingkan, pada data uji yang dipisah berdasarkan waktu:
  baseline_terakhir     daya total terakhir dipertahankan (baseline wajib)
  baseline_rata2        rata rata jendela terakhir (--window langkah, default 12 = 60 detik)
  rf_total              Random Forest prediksi total langsung, fitur tanpa waktu
  rf_jumlah_node        Random Forest per node (A dan B) lalu dijumlahkan, fitur tanpa waktu
  rf_total_waktu        sama dengan rf_total, ditambah jam dan jenis hari simulasi
  rf_jumlah_node_waktu  sama dengan rf_jumlah_node, ditambah jam dan jenis hari simulasi

Keluaran: MAE dan RMSE daya total pada beberapa horizon (semua titik, tanpa dan dengan perpindahan relay
dalam horizon), selisih MAE terhadap baseline_terakhir dengan selang 95% (bootstrap blok), dan selisih
estimasi waktu saldo habis dalam menit terhadap waktu habis yang dihitung dari daya aktual.

Estimasi waktu habis = saldo dibagi daya rata rata yang diprediksi untuk --cap-min menit ke depan, dipotong
pada --cap-min. baseline_konstan (selalu menebak median data latih) ikut ditampilkan: model yang tidak lebih
baik darinya sebenarnya tidak menambah informasi. Hasil sangat bergantung pada --balance-wh dan --cap-min,
jadi jalankan beberapa konfigurasi, misalnya --balance-wh 5 --cap-min 30 dan --balance-wh 2 --cap-min 15.

Aturan data: baris sensor_ok=0 dibuang (tidak dianggap 0 W dan tidak diinterpolasi), jendela yang melintasi
celah dibuang, satu --source per eksekusi (real dan synthetic tidak pernah dicampur), split berdasarkan waktu.

Contoh:
  # data real: latih pada sesi 1 dan 2b, uji pada sesi 3
  python3 ml/train_eval.py --data ml/data/real_s1_s2b_s3.csv --source real --train s1,s2b --test s3 --tag real
  # validasi pipeline pada data sintetis (1 sesi, 25 persen terakhir sebagai uji)
  python3 ml/train_eval.py --data ml/data/synthetic_dataset_*.csv --source synthetic --test-frac 0.25 --tag sintetis

Butuh: pandas, numpy, scikit-learn (matplotlib opsional untuk grafik).
"""
import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor

ROOT = Path(__file__).resolve().parent.parent
DT = 5.0                       # detik antar sampel
LAGS = (0, 1, 2, 3, 6, 12)     # lag daya dalam langkah
SINCE_CAP = 120                # batas durasi sejak perubahan relay (langkah)
TIME_FEATS = ["hour_sin", "hour_cos", "weekend"]
NODE_DEV = {"A": "sela-node-a", "B": "sela-node-b"}


# ---------------------------------------------------------------- data

def load(paths: List[str], source: str) -> pd.DataFrame:
    frames = [pd.read_csv(p) for p in paths]
    df = pd.concat(frames, ignore_index=True)
    df["session_id"] = df["session_id"].astype(str)
    sources = df["source"].value_counts().to_dict()
    df = df[df["source"] == source].copy()
    if df.empty:
        sys.exit(f"Tidak ada baris dengan source={source}. Ada: {sources}")
    if len(sources) > 1:
        print(f"Catatan: file berisi source {sources}, hanya {source} yang dipakai.")
    for c in ("ts", "sim_hour", "power"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["relay_on"] = pd.to_numeric(df["relay_on"], errors="coerce")
    df["sensor_ok"] = pd.to_numeric(df["sensor_ok"], errors="coerce")
    return df.sort_values("ts").reset_index(drop=True)


def circular_phase(ts: np.ndarray, t0: float) -> float:
    ang = 2 * np.pi * (((ts - t0) % DT) / DT)
    return float((np.angle(np.mean(np.exp(1j * ang))) % (2 * np.pi)) / (2 * np.pi) * DT)


def since_change(r: pd.Series) -> pd.Series:
    out, run, prev = [], SINCE_CAP, None
    for v in r.values:
        if np.isnan(v):
            out.append(np.nan)
            prev, run = None, SINCE_CAP
            continue
        if prev is not None and v != prev:
            run = 0
        elif prev is not None:
            run = min(run + 1, SINCE_CAP)
        out.append(run)
        prev = v
    return pd.Series(out, index=r.index)


def build_grid(d: pd.DataFrame) -> pd.DataFrame:
    """Grid 5 detik untuk satu sesi. Daya node gagal baca (sensor_ok=0) atau hilang menjadi NaN."""
    t0 = d["ts"].min()
    n = int(round((d["ts"].max() - t0) / DT)) + 1
    g = pd.DataFrame(index=range(n))
    hours, weekends = [], []
    for key, dev in NODE_DEV.items():
        x = d[d["device_id"] == dev].sort_values("ts")
        if x.empty:
            g["p" + key] = np.nan
            g["r" + key] = np.nan
            continue
        ph = circular_phase(x["ts"].values, t0)
        k = np.rint((x["ts"].values - t0 - ph) / DT).astype(int)
        x = x.assign(k=k).drop_duplicates("k", keep="last").set_index("k")
        x = x[(x.index >= 0) & (x.index < n)]
        g["r" + key] = x["relay_on"]
        g["p" + key] = x["power"].where(x["sensor_ok"] == 1)
        hours.append(x["sim_hour"])
        weekends.append((x["day_type"] == "weekend").astype(float))
    g["hour"] = pd.concat(hours, axis=1).mean(axis=1) if hours else np.nan
    g["weekend"] = pd.concat(weekends, axis=1).max(axis=1) if weekends else np.nan
    g["pT"] = g["pA"] + g["pB"]
    g["ts"] = t0 + g.index * DT
    return g


def make_features(g: pd.DataFrame) -> pd.DataFrame:
    X = pd.DataFrame(index=g.index)
    for s in ("pA", "pB", "pT"):
        for L in LAGS:
            X[f"{s}_lag{L}"] = g[s].shift(L)
        X[f"{s}_m6"] = g[s].rolling(6, min_periods=6).mean()
        X[f"{s}_m12"] = g[s].rolling(12, min_periods=12).mean()
        X[f"{s}_sd12"] = g[s].rolling(12, min_periods=12).std()
    for key in ("A", "B"):
        X["relay" + key] = g["r" + key]
        X["since" + key] = since_change(g["r" + key])
    X["hour_sin"] = np.sin(2 * np.pi * g["hour"] / 24.0)
    X["hour_cos"] = np.cos(2 * np.pi * g["hour"] / 24.0)
    X["weekend"] = g["weekend"]
    return X


def depletion_truth(T: np.ndarray, balance_wh: float, cap_steps: int) -> np.ndarray:
    """Waktu habis sebenarnya (menit, dipotong cap) dari daya aktual. NaN bila tidak bisa dipastikan."""
    n = len(T)
    nan_prefix = np.cumsum(np.isnan(T))
    C = np.cumsum(np.nan_to_num(T) * DT / 3600.0)
    out = np.full(n, np.nan)
    for t in range(n):
        if np.isnan(T[t]):
            continue
        idx = int(np.searchsorted(C, C[t] + balance_wh, side="left"))
        if idx < n and idx - t <= cap_steps:
            if nan_prefix[idx] - nan_prefix[t] == 0:
                out[t] = max(idx - t, 1) * DT / 60.0
        elif t + cap_steps < n:
            if nan_prefix[t + cap_steps] - nan_prefix[t] == 0:
                out[t] = cap_steps * DT / 60.0
    return out


def build_table(df: pd.DataFrame, horizons: List[int], cap_steps: int, balance_wh: float) -> pd.DataFrame:
    parts = []
    for sid, d in df.groupby("session_id", sort=False):
        g = build_grid(d)
        X = make_features(g)
        t = X.copy()
        t["session_id"] = sid
        t["k"] = g.index
        t["ts"] = g["ts"]
        t["pT_now"] = g["pT"]
        for h in horizons:
            for s in ("pT", "pA", "pB"):
                t[f"y{s[1:]}_h{h}"] = g[s].shift(-h)
            t[f"trans_h{h}"] = ((g["rA"].shift(-h) != g["rA"]) | (g["rB"].shift(-h) != g["rB"])).astype(float)
            t.loc[g["rA"].shift(-h).isna() | g["rB"].shift(-h).isna(), f"trans_h{h}"] = np.nan
        for s in ("pT", "pA", "pB"):
            t[f"y{s[1:]}_mean"] = g[s].rolling(cap_steps, min_periods=cap_steps).mean().shift(-cap_steps)
        t["true_min"] = depletion_truth(g["pT"].values, balance_wh, cap_steps)
        parts.append(t)
    return pd.concat(parts, ignore_index=True)


# ---------------------------------------------------------------- model dan metrik

def feature_lists() -> Tuple[List[str], List[str]]:
    base = [f"{s}_{x}" for s in ("pA", "pB", "pT") for x in [f"lag{L}" for L in LAGS] + ["m6", "m12", "sd12"]]
    base += ["relayA", "relayB", "sinceA", "sinceB"]
    return base, base + TIME_FEATS


def fit_rf(X: pd.DataFrame, y: pd.Series, seed: int) -> Optional[RandomForestRegressor]:
    ok = X.notna().all(axis=1) & y.notna()
    if ok.sum() < 50:
        return None
    m = RandomForestRegressor(n_estimators=150, min_samples_leaf=5, n_jobs=-1, random_state=seed)
    m.fit(X[ok], y[ok])
    return m


def mae(e: np.ndarray) -> float:
    return float(np.mean(np.abs(e))) if len(e) else float("nan")


def rmse(e: np.ndarray) -> float:
    return float(np.sqrt(np.mean(e ** 2))) if len(e) else float("nan")


def block_boot_diff(ea: np.ndarray, eb: np.ndarray, block: int, n_boot: int, rng: np.random.Generator):
    """Selisih MAE (model dikurangi baseline) dengan selang 95% lewat bootstrap blok. Negatif = model lebih baik."""
    d = np.abs(ea) - np.abs(eb)
    n = len(d)
    if n < 2 * block:
        return float(d.mean()), float("nan"), float("nan")
    nb = int(np.ceil(n / block))
    starts = np.arange(0, n - block + 1)
    means = np.empty(n_boot)
    for i in range(n_boot):
        pick = rng.choice(starts, size=nb)
        means[i] = np.concatenate([d[s:s + block] for s in pick])[:n].mean()
    return float(d.mean()), float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def _dep_row(name: str, est: np.ndarray, truth: np.ndarray, mask: np.ndarray, cap_min: float) -> dict:
    e = (est - truth)[mask]
    real = truth[mask] < cap_min - 1e-9
    return {"model": name, "n": int(mask.sum()), "n_habis_nyata": int(real.sum()),
            "MAE_menit": mae(e), "RMSE_menit": rmse(e), "bias_menit": float(np.mean(e)) if len(e) else float("nan"),
            "MAE_menit_habis_nyata": mae(e[real])}


def evaluate(train: pd.DataFrame, test: pd.DataFrame, horizons: List[int], cap_steps: int, balance_wh: float,
             window: int, seed: int, models_out: Dict, delta: bool) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    f_base, f_time = feature_lists()
    variants = {"": f_base, "_waktu": f_time}
    rng = np.random.default_rng(seed)
    rows, boots, preds_out = [], [], {}
    pred_cache: Dict[str, Dict[str, np.ndarray]] = {}

    def fit_predict(target: str, delta: bool = False):
        """delta=True: RF memprediksi perubahan daya terhadap daya terakhir, prediksi = daya terakhir + perubahan."""
        out = {}
        for vn, feats in variants.items():
            ys = {}
            for node in ("T", "A", "B"):
                y = train["y" + node + target]
                ys[node] = y - train[f"p{node}_lag0"] if delta else y
            mt, ma, mb = (fit_rf(train[feats], ys[n], seed) for n in ("T", "A", "B"))
            models_out[f"total{vn}{target}"] = mt
            models_out[f"A{vn}{target}"] = ma
            models_out[f"B{vn}{target}"] = mb
            ok = (test[feats].notna().all(axis=1)).values
            Xt = test.loc[ok, feats]
            base = {n: (test.loc[ok, f"p{n}_lag0"].values if delta else 0.0) for n in ("T", "A", "B")}
            p_tot = np.full(len(test), np.nan)
            p_sum = np.full(len(test), np.nan)
            if mt is not None:
                p_tot[ok] = mt.predict(Xt) + base["T"]
            if ma is not None and mb is not None:
                p_sum[ok] = (ma.predict(Xt) + base["A"]) + (mb.predict(Xt) + base["B"])
            out["rf_total" + vn] = p_tot
            out["rf_jumlah_node" + vn] = p_sum
        return out

    # baseline
    def baselines() -> Dict[str, np.ndarray]:
        return {"baseline_terakhir": test["pT_lag0"].values, "baseline_rata2": test[f"pT_m{window}"].values}

    for h in horizons:
        tcol, y = f"trans_h{h}", test[f"yT_h{h}"].values
        pr = {**baselines(), **fit_predict(f"_h{h}", delta)}
        mask = np.isfinite(y) & test[tcol].notna().values
        for name, p in pr.items():
            mask &= np.isfinite(p)
        for name, p in pr.items():
            e = (p - y)[mask]
            tr = test[tcol].values[mask] == 1
            rows.append({"horizon_langkah": h, "horizon_detik": int(h * DT), "model": name, "n": int(mask.sum()),
                         "MAE_semua": mae(e), "RMSE_semua": rmse(e),
                         "n_perpindahan": int(tr.sum()), "MAE_perpindahan": mae(e[tr]), "MAE_stabil": mae(e[~tr])})
            if name.startswith("rf_"):
                eb = (pr["baseline_terakhir"] - y)[mask]
                dm, lo, hi = block_boot_diff(e, eb, 24, 600, rng)
                boots.append({"horizon_detik": int(h * DT), "model": name, "selisih_MAE_vs_terakhir": dm, "CI95_bawah": lo, "CI95_atas": hi})
        if h == horizons[min(2, len(horizons) - 1)]:
            keep = pd.DataFrame({"ts": test["ts"].values, "session_id": test["session_id"].values, "aktual": y})
            for name, p in pr.items():
                keep[name] = p
            preds_out["h"] = (h, keep[mask])

    # estimasi waktu habis
    dep_pred = {**baselines(), **fit_predict("_mean")}
    tr_truth = train["true_min"].dropna().values
    const_min = float(np.median(tr_truth)) if len(tr_truth) else cap_steps * DT / 60.0   # pembanding sepele: selalu menebak median waktu habis data latih
    truth = test["true_min"].values
    cap_min = cap_steps * DT / 60.0
    mask = np.isfinite(truth)
    for p in dep_pred.values():
        mask &= np.isfinite(p)
    drows = []
    for name, p in dep_pred.items():
        est = np.clip(balance_wh / np.maximum(p, 0.05) * 60.0, 0.0, cap_min)
        if name == "baseline_terakhir":
            drows.append(_dep_row("baseline_konstan(median latih)", np.full(len(truth), const_min), truth, mask, cap_min))
        drows.append(_dep_row(name, est, truth, mask, cap_min))
    return pd.DataFrame(rows), pd.DataFrame(boots), pd.DataFrame(drows), preds_out.get("h", (None, pd.DataFrame()))[1]


# ---------------------------------------------------------------- keluaran

def fmt(df: pd.DataFrame) -> str:
    return df.to_string(index=False, float_format=lambda v: f"{v:.3f}")


def to_md(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    out = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for _, r in df.iterrows():
        out.append("| " + " | ".join(f"{v:.3f}" if isinstance(v, float) else str(v) for v in r.values) + " |")
    return "\n".join(out)


def plot(pred: pd.DataFrame, path: Path, title: str) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib tidak ada, grafik dilewati")
        return
    if pred.empty:
        return
    p = pred.sort_values("ts")
    t = (p["ts"].values - p["ts"].values[0]) / 60.0
    fig, ax = plt.subplots(figsize=(11, 4))
    ax.plot(t, p["aktual"], color="black", lw=1.2, label="aktual")
    for name, c in (("baseline_terakhir", "tab:gray"), ("rf_total_waktu", "tab:red"), ("rf_jumlah_node_waktu", "tab:blue")):
        if name in p:
            ax.plot(t, p[name], lw=0.9, alpha=0.85, label=name, color=c)
    ax.set_xlabel("menit sejak awal sesi uji")
    ax.set_ylabel("daya total (W)")
    ax.set_title(title)
    ax.legend(loc="upper right", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Latih dan evaluasi ML SELA")
    ap.add_argument("--data", nargs="+", required=True, help="CSV dari export_dataset.py atau sim.py dataset")
    ap.add_argument("--source", required=True, choices=["real", "synthetic", "replay"])
    ap.add_argument("--train", default=None, help="session_id latih dipisah koma")
    ap.add_argument("--test", default=None, help="session_id uji dipisah koma")
    ap.add_argument("--test-frac", type=float, default=None, help="alternatif: bagian waktu terakhir untuk uji")
    ap.add_argument("--horizons", default="1,6,12,36", help="langkah 5 detik, default 5 dtk, 30 dtk, 1 mnt, 3 mnt")
    ap.add_argument("--window", type=int, default=12, choices=[6, 12], help="jendela baseline rata rata (langkah)")
    ap.add_argument("--balance-wh", type=float, default=5.0, help="saldo untuk evaluasi waktu habis")
    ap.add_argument("--cap-min", type=float, default=30.0, help="batas atas waktu habis (menit), juga jendela rata rata")
    ap.add_argument("--target", default="delta", choices=["delta", "level"],
                    help="delta: RF memprediksi perubahan daya terhadap daya terakhir (default), level: memprediksi daya langsung")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tag", default="eval")
    ap.add_argument("--out-dir", default=str(ROOT / "ml" / "results"))
    ap.add_argument("--save-model", default=None, help="simpan model (joblib, terkompresi) hasil latih pada data latih")
    ap.add_argument("--save-variant", default="rf_total_waktu",
                    choices=["rf_total", "rf_jumlah_node", "rf_total_waktu", "rf_jumlah_node_waktu"],
                    help="varian yang disimpan (server hanya perlu satu, ukuran file kecil)")
    args = ap.parse_args(argv)

    horizons = [int(x) for x in args.horizons.split(",")]
    cap_steps = int(round(args.cap_min * 60 / DT))
    df = load(args.data, args.source)
    table = build_table(df, horizons, cap_steps, args.balance_wh)

    if args.test_frac is not None:
        if args.train or args.test:
            sys.exit("Pilih salah satu: --train/--test atau --test-frac")
        table = table.sort_values("ts").reset_index(drop=True)
        cut = int(len(table) * (1 - args.test_frac))
        train = table.iloc[: max(cut - cap_steps, 0)]       # buang jendela yang menjangkau data uji
        test = table.iloc[cut:]
        split_desc = f"split waktu: {100 * (1 - args.test_frac):.0f}% awal latih, {100 * args.test_frac:.0f}% akhir uji (jeda {cap_steps} langkah)"
    else:
        if not args.train or not args.test:
            sys.exit("Isi --train dan --test (session_id), atau pakai --test-frac")
        tr_ids, te_ids = args.train.split(","), args.test.split(",")
        if set(tr_ids) & set(te_ids):
            sys.exit("Sesi latih dan uji tidak boleh sama")
        avail = set(table["session_id"].unique())
        missing = (set(tr_ids) | set(te_ids)) - avail
        if missing:
            sys.exit(f"Sesi tidak ada di data: {sorted(missing)}. Ada: {sorted(avail)}")
        train = table[table["session_id"].isin(tr_ids)]
        test = table[table["session_id"].isin(te_ids)]
        split_desc = f"latih {tr_ids}, uji {te_ids}"
    test = test.reset_index(drop=True)
    train = train.reset_index(drop=True)

    n_tr = int(train[feature_lists()[0]].notna().all(axis=1).sum())
    n_te = int(test[feature_lists()[0]].notna().all(axis=1).sum())
    print(f"Sumber {args.source}, {split_desc}")
    print(f"Baris grid valid untuk fitur: latih {n_tr}, uji {n_te}. Horizon langkah {horizons} = {[int(h * DT) for h in horizons]} detik.")
    if n_tr < 200 or n_te < 100:
        print("PERINGATAN: data terlalu sedikit, hasil tidak berarti.")

    models: Dict = {}
    met, boot, dep, pred = evaluate(train, test, horizons, cap_steps, args.balance_wh, args.window, args.seed, models, args.target == "delta")

    print("\n== MAE dan RMSE daya total (W) per horizon ==")
    print(fmt(met))
    print("\n== Selisih MAE terhadap baseline_terakhir, selang 95% (negatif = model lebih baik) ==")
    print(fmt(boot))
    print(f"\n== Estimasi waktu saldo habis (saldo {args.balance_wh} Wh, batas {args.cap_min:.0f} menit), galat dalam menit ==")
    print(fmt(dep))

    out = Path(args.out_dir) / args.tag
    out.mkdir(parents=True, exist_ok=True)
    met.to_csv(out / "metrik_daya.csv", index=False)
    boot.to_csv(out / "selisih_vs_baseline.csv", index=False)
    dep.to_csv(out / "estimasi_habis.csv", index=False)
    if not pred.empty:
        pred.to_csv(out / "prediksi_uji.csv", index=False)
        plot(pred, out / "prediksi_vs_aktual.png", f"Daya total, aktual vs prediksi ({args.source}, {args.tag})")
    (out / "ringkasan.md").write_text(
        f"# Evaluasi ML ({args.source}, {args.tag})\n\n{split_desc}\n\nBaris valid: latih {n_tr}, uji {n_te}.\n\n"
        f"## MAE dan RMSE daya total (W)\n\n{to_md(met)}\n\n## Selisih MAE terhadap baseline_terakhir (selang 95%)\n\n{to_md(boot)}\n\n"
        f"## Estimasi waktu saldo habis (menit)\n\n{to_md(dep)}\n")
    (out / "konfigurasi.json").write_text(json.dumps({**vars(args), "horizons": horizons, "cap_steps": cap_steps}, indent=1))
    print(f"\nHasil tersimpan di {out}")

    if args.save_model:
        import joblib
        f_base, f_time = feature_lists()
        v = args.save_variant
        vn = "_waktu" if v.endswith("_waktu") else ""
        keys = [f"total{vn}"] if v.startswith("rf_total") else [f"A{vn}", f"B{vn}"]
        keep = {k: m for k, m in models.items() if m is not None and any(k.startswith(x + "_") or k == x for x in keys)
                and (k.split("_h")[0] in keys or k.split("_mean")[0] in keys)}
        joblib.dump({"models": keep, "variant": v, "delta": args.target == "delta", "features": f_time if vn else f_base,
                     "horizons": horizons, "cap_steps": cap_steps, "dt": DT, "source": args.source, "train": split_desc},
                    args.save_model, compress=3)
        print(f"Model disimpan: {args.save_model} ({Path(args.save_model).stat().st_size / 1e6:.1f} MB, varian {v}, {len(keep)} model)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

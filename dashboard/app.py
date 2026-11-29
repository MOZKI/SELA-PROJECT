"""Dashboard SELA: status listrik prabayar dalam bahasa sehari hari.

Data dari GET /state dan GET /predictions di backend. Konfigurasi lewat environment variable:
  SELA_API_URL, SELA_API_KEY, DASHBOARD_PASSWORD
Tema: .streamlit/config.toml dan style.css.
"""
import hmac
import os
import time
from html import escape as esc
from pathlib import Path
from typing import Optional, Tuple

import altair as alt
import pandas as pd
import requests
import streamlit as st

API_URL = os.environ.get("SELA_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.environ.get("SELA_API_KEY", "")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
REFRESH_S = 5
REQUEST_TIMEOUT_S = 5

SAFE_MIN = 15.0      # estimasi di atas ini dianggap aman
URGENT_MIN = 5.0     # di bawah ini peringatan "hampir habis"
POWER_LOG_MAX = 120  # sekitar 10 menit pada refresh 5 detik
PRED_CHART_H = 60
PRED_LOG_MAX = 240
BUCKET_S = 5
IDLE_W = 0.5

TOPUP_DEFAULT_WH = 5.0
TOPUP_MAX_WH = 50.0

CUTOFF_LABELS = {
    "requested": "Perintah matikan diminta",
    "sent": "Perintah mati terkirim, menunggu node",
    "acknowledged": "Node merespons, menunggu relay mati",
    "confirmed": "Lampu terkonfirmasi mati",
    "failed": "Perintah matikan gagal dikirim",
    "timeout": "Waktu habis, relay belum terkonfirmasi mati",
}

NODE_LABELS = {
    "sela-node-a": "Lampu A (10 W)",
    "sela-node-b": "Lampu B (20 W)",
}

# Hasil uji offline pada data sesi s3 (saldo 2 Wh, batas 15 menit). Perbarui bila model dilatih ulang.
EVAL_ROWS = [
    ("Estimasi saldo habis (rata rata meleset, menit)", "2,27", "4,17"),
    ("Tebakan daya 60 detik ke depan (rata rata meleset, W)", "5,16", "3,99"),
    ("Tebakan daya 180 detik ke depan (rata rata meleset, W)", "8,08", "8,82"),
]

st.set_page_config(page_title="SELA", page_icon=None, layout="wide", initial_sidebar_state="expanded")


def inject_css() -> None:
    css = (Path(__file__).parent / "style.css").read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)


def html(markup: str) -> None:
    """Render HTML. Markup harus satu blok tanpa baris kosong agar tidak jadi code block."""
    st.markdown(markup, unsafe_allow_html=True)


def brand_header() -> None:
    html('<div class="brand"><div class="brand-name">SELA</div>'
         '<div class="brand-sub">Pemantau listrik prabayar</div></div>')


# ---------- Login ----------

def check_login() -> bool:
    """Login satu password. Bila DASHBOARD_PASSWORD kosong, akses ditolak (fail closed)."""
    if st.session_state.get("authed"):
        return True
    if not PASSWORD:
        st.error("DASHBOARD_PASSWORD belum diisi di environment. Dashboard tidak bisa dibuka.")
        return False

    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        st.write("")
        brand_header()
        with st.form("login"):
            pw = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Masuk")
        if submitted:
            if hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                st.session_state["authed"] = True
                st.rerun()
            else:
                st.error("Password salah")
    return False


# ---------- Data ----------

def _get(path: str) -> Tuple[Optional[dict], Optional[str]]:
    if not API_KEY:
        return None, "SELA_API_KEY belum diisi di environment dashboard."
    try:
        r = requests.get(f"{API_URL}{path}", headers={"X-API-Key": API_KEY}, timeout=REQUEST_TIMEOUT_S)
    except requests.RequestException as e:
        return None, f"Backend tidak terjangkau ({API_URL}): {type(e).__name__}"
    if r.status_code == 401:
        return None, "API key ditolak backend. Samakan SELA_API_KEY dashboard dengan backend/.env."
    if r.status_code != 200:
        return None, f"Backend membalas HTTP {r.status_code}"
    try:
        return r.json(), None
    except ValueError:
        return None, "Balasan backend bukan JSON"


def fetch_state() -> Tuple[Optional[dict], Optional[str]]:
    return _get("/state")


def fetch_predictions() -> Tuple[Optional[dict], Optional[str]]:
    return _get("/predictions")


def post_topup(amount_wh: float) -> Tuple[Optional[dict], Optional[str]]:
    """Return (state_baru, error). Memanggil POST /topup di backend."""
    if not API_KEY:
        return None, "SELA_API_KEY belum diisi di environment dashboard."
    try:
        r = requests.post(f"{API_URL}/topup", headers={"X-API-Key": API_KEY}, timeout=REQUEST_TIMEOUT_S,
                          json={"amount_wh": amount_wh, "note": "top-up dari dashboard"})
    except requests.RequestException as e:
        return None, f"Backend tidak terjangkau ({API_URL}): {type(e).__name__}"
    if r.status_code != 200:
        return None, f"Top-up ditolak backend (HTTP {r.status_code})"
    try:
        return r.json(), None
    except ValueError:
        return None, "Balasan backend bukan JSON"


# ---------- Logika status ----------

def estimate_minutes(state: dict, pred: Optional[dict]) -> Optional[float]:
    """Sisa waktu (menit). Pakai yang terpendek dari estimasi RF dan estimasi sederhana (lebih aman).
    Bila prediksi belum siap, hitung saldo dibagi daya sekarang."""
    if pred and pred.get("status") == "ok":
        d = pred.get("depletion") or {}
        vals = [v for v in (d.get("rf_min"), d.get("baseline_min")) if v is not None]
        if vals:
            return min(vals)
    power = state.get("total_power_w")
    if power and power > IDLE_W:
        return state["balance_wh"] / power * 60
    return None


def status_info(state: dict, pred: Optional[dict]) -> Tuple[str, str, str]:
    """(nada, kalimat status, teks sisa waktu)."""
    if state["lockout"]:
        return ("lock", "Saldo habis, lampu dimatikan otomatis. Lakukan top-up untuk menyalakan lagi.", "habis")
    if not any(d["relay_on"] for d in state["devices"]):
        return ("idle", "Semua lampu mati, tidak ada pemakaian.", "tidak ada pemakaian")
    m = estimate_minutes(state, pred)
    if m is None:
        return ("idle", "Lampu menyala. Estimasi sisa waktu belum tersedia.", "belum tersedia")
    if m >= SAFE_MIN:
        return ("ok", "Saldo cukup, lampu aman dipakai.", f"lebih dari {SAFE_MIN:.0f} menit")
    minutes = max(1, round(m))
    if m >= URGENT_MIN:
        return ("warn", f"Pemakaian listrik cukup tinggi. Saldo diperkirakan habis sekitar {minutes} menit lagi.",
                f"sekitar {minutes} menit")
    return ("alert", f"Saldo hampir habis, sekitar {minutes} menit lagi. "
                     "Matikan lampu yang tidak dipakai atau lakukan top-up.", f"sekitar {minutes} menit")


# ---------- Tampilan ----------

def num(value: Optional[float], digits: int = 1) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def cutoff_caption(c: Optional[dict]) -> Optional[Tuple[str, str]]:
    if not c or c["status"] not in CUTOFF_LABELS:
        return None
    extra = []
    if c.get("latency_s") is not None:
        extra.append(f"{c['latency_s']:.1f} dtk")
    if c.get("attempts"):
        extra.append(f"percobaan {c['attempts']}")
    if c.get("last_error"):
        extra.append(str(c["last_error"]))
    text = CUTOFF_LABELS[c["status"]] + (f" ({', '.join(extra)})" if extra else "")
    return c["status"], text


def connection_html(d: dict) -> str:
    if d["age_s"] is None:
        return '<span class="conn"><i class="dot down"></i>Belum pernah mengirim data</span>'
    if d["online"]:
        return f'<span class="conn"><i class="dot up"></i>Online, data {d["age_s"]:.0f} detik lalu</span>'
    return f'<span class="conn"><i class="dot down"></i>Offline, data terakhir {d["age_s"]:.0f} detik lalu</span>'


def node_card_html(d: dict, lockout: bool = False) -> str:
    label = esc(NODE_LABELS.get(d["device_id"], d["device_id"]))
    if d["relay_on"] is None:
        lamp = '<div class="lamp-val unk">tidak diketahui</div>'
    else:
        lamp = f'<div class="lamp-val{" on" if d["relay_on"] else ""}">{"ON" if d["relay_on"] else "OFF"}</div>'
    power = f'{num(d["power_w"])}<small>W</small>' if d["online"] and d["power_w"] is not None else "—"

    parts = [
        '<div class="node">',
        f'<div class="node-head"><div class="node-name">{label}</div>{connection_html(d)}</div>',
        f'<div class="node-main"><div><div class="lbl">Lampu</div>{lamp}</div>',
        f'<div><div class="lbl">Daya</div><div class="power">{power}</div></div></div>',
    ]
    m = d.get("measurements")
    if d["online"] and d["sensor_ok"] and m:
        tiles = [(num(m.get("voltage")), "V"), (num(m.get("current"), 3), "A"),
                 (num(m.get("pf"), 2), "PF"), (num(m.get("freq")), "Hz")]
        parts.append('<div class="meas">' + "".join(f'<div class="tile"><b>{v}</b><span>{u}</span></div>'
                                                    for v, u in tiles) + '</div>')
        parts.append(f'<div class="note">register energi {num(m.get("energy_wh"), 0)} Wh</div>')
    parts.append(f'<div class="note strong">Energi terpakai: {d.get("consumed_wh", 0.0):.3f} Wh</div>')
    if d["sensor_ok"] is False:
        parts.append('<div class="chip bad">Sensor gagal dibaca, daya tidak dihitung</div>')
    if lockout:
        cut = cutoff_caption(d.get("cutoff"))
        if cut:
            bad = " bad" if cut[0] in ("failed", "timeout") else ""
            parts.append(f'<div class="chip{bad}">{esc(cut[1])}</div>')
    parts.append('</div>')
    return "".join(parts)


def meter_html(state: dict, tone: str, remaining: str) -> str:
    cls = "saldo-lock" if tone == "lock" else ("saldo-low" if tone in ("alert",) else "")
    power = state["total_power_w"]
    power_txt = f'{power:.1f}<small>W</small>' if power is not None else "—"
    return (f'<div class="meter {cls}">'
            f'<div><div class="lbl">Saldo</div><div class="big">{state["balance_wh"]:.3f}<small>Wh</small></div></div>'
            f'<div><div class="lbl">Daya total</div><div class="mid">{power_txt}</div></div>'
            f'<div><div class="lbl">Sisa waktu</div><div class="mid" style="font-size:1.15rem">{esc(remaining)}</div></div>'
            '</div>')


# ---------- Grafik ----------

def draw_lines(df: pd.DataFrame, colors: dict) -> None:
    """Grafik garis dengan jam 24 jam. df: indeks waktu (Asia/Jakarta), kolom = nama garis."""
    df = df.copy()
    df.index = df.index.tz_convert("Asia/Jakarta").tz_localize(None)
    long = df.reset_index().melt(id_vars=df.index.name or "index", var_name="seri", value_name="daya")
    long = long.rename(columns={df.index.name or "index": "waktu"}).dropna()
    chart = (alt.Chart(long).mark_line(strokeWidth=2)
             .encode(x=alt.X("waktu:T", axis=alt.Axis(format="%H:%M", title=None)),
                     y=alt.Y("daya:Q", title="Daya (W)"),
                     color=alt.Color("seri:N", legend=alt.Legend(orient="bottom", title=None),
                                     scale=alt.Scale(domain=list(colors), range=list(colors.values()))))
             .properties(height=240))
    st.altair_chart(chart, use_container_width=True)


def to_series(points: list) -> pd.Series:
    bucket = {round(t / BUCKET_S) * BUCKET_S: w for t, w in points}
    return pd.Series(bucket, dtype=float)


def power_chart(state: dict) -> None:
    log = st.session_state.setdefault("pw_log", [])
    if state.get("total_power_w") is not None:
        log.append((time.time(), state["total_power_w"]))
        del log[:-POWER_LOG_MAX]
    if len(log) < 3:
        st.caption("Grafik muncul setelah beberapa menit data terkumpul.")
        return
    df = pd.DataFrame({"Daya total": to_series(log)}).sort_index()
    df.index = pd.to_datetime(df.index, unit="s", utc=True)
    draw_lines(df, {"Daya total": "#22262e"})


def log_prediction(p: dict) -> dict:
    log = st.session_state.setdefault("pred_log", {"actual": [], "rf": [], "base": []})
    ts = p.get("server_ts")
    cur = (p.get("current") or {}).get("total_power_w")
    if ts is None or cur is None:
        return log
    log["actual"].append((ts, cur))
    for item in p.get("predictions", []):
        if item.get("horizon_s") == PRED_CHART_H:
            log["rf"].append((ts + PRED_CHART_H, item["rf_w"]))
            log["base"].append((ts + PRED_CHART_H, item["baseline_w"]))
    for k in log:
        del log[k][:-PRED_LOG_MAX]
    return log


def eval_section(state: dict, pred: Optional[dict]) -> None:
    with st.expander("Evaluasi model prediksi (untuk pengembang dan penguji)"):
        st.markdown(
            "**Apa yang dilakukan model?** Sistem menebak daya total beberapa detik ke depan dan menghitung "
            "kapan saldo habis. Modelnya Random Forest, dilatih dari data nyata lampu menyala dan mati. "
            "Estimasi di banner atas memakai yang terpendek dari tebakan model dan perhitungan sederhana "
            "(saldo dibagi daya sekarang), supaya peringatan tidak telat.")
        table = pd.DataFrame(EVAL_ROWS, columns=["Pengukuran (makin kecil makin baik)", "Model RF",
                                                 "Daya sekarang dianggap tetap"])
        st.table(table.set_index(table.columns[0]))
        st.markdown(
            "Angka di atas dari uji offline pada data yang tidak dipakai melatih model. "
            "**Arti hasilnya:** untuk estimasi saldo habis, model lebih tepat dari perhitungan sederhana. "
            "Untuk tebakan daya jangka pendek, perhitungan sederhana justru lebih baik, karena saat lampu stabil "
            "daya sekarang sudah cukup. Model tidak bisa menebak kapan lampu akan ditekan ON atau OFF, "
            "jadi telat satu menitan saat lampu berubah.")

        if state["lockout"]:
            st.caption("Prediksi langsung tidak ditampilkan saat saldo habis.")
            return
        if not pred or pred.get("status") != "ok":
            st.caption("Prediksi langsung belum tersedia. Model belum siap atau ada node yang offline.")
            return

        st.markdown("**Tebakan saat ini**")
        rows = [(f'{i["horizon_s"]} detik lagi', f'{i["rf_w"]:.1f} W', f'{i["baseline_w"]:.1f} W')
                for i in pred["predictions"]]
        live = pd.DataFrame(rows, columns=["Waktu ke depan", "Tebakan model", "Daya sekarang (dianggap tetap)"])
        st.table(live.set_index("Waktu ke depan"))

        log = log_prediction(pred)
        series = {"Aktual": to_series(log["actual"]),
                  "Tebakan model": to_series(log["rf"]),
                  "Daya sekarang dianggap tetap": to_series(log["base"])}
        df = pd.DataFrame(series).sort_index()
        if len(df) < 3:
            st.caption("Grafik muncul setelah beberapa menit data terkumpul.")
            return
        df.index = pd.to_datetime(df.index, unit="s", utc=True)
        draw_lines(df.interpolate(limit_area="inside"),
                   {"Aktual": "#22262e", "Tebakan model": "#b45309", "Daya sekarang dianggap tetap": "#8a8f98"})
        st.caption(f"Cara membaca: setiap tebakan {PRED_CHART_H} detik ke depan digambar di waktu yang dituju, "
                   "jadi garis tebakan bisa dibandingkan langsung dengan garis aktual. Makin berimpit, makin tepat. "
                   "Saat lampu ditekan ON atau OFF, kedua tebakan telat sekitar satu menit. "
                   "Log hanya ada selama halaman ini terbuka.")


@st.fragment(run_every=REFRESH_S)
def live_view() -> None:
    state, err = fetch_state()
    if err:
        st.error(err)
        return

    pred = None
    if not state["lockout"]:
        pred, _ = fetch_predictions()

    tone, sentence, remaining = status_info(state, pred)
    html(f'<div class="status {tone}">{esc(sentence)}</div>')
    if state["partial"] and not state["lockout"]:
        html('<div class="note-bar">Ada lampu yang offline atau belum mengirim data, '
             'daya total hanya dari lampu yang aktif.</div>')

    html(meter_html(state, tone, remaining))
    html('<div class="nodes">' + "".join(node_card_html(d, state["lockout"]) for d in state["devices"]) + '</div>')

    st.subheader("Daya total, 10 menit terakhir")
    power_chart(state)
    eval_section(state, pred)

    foot = []
    if state["overshoot_wh"]:
        foot.append(f'Kelebihan pemakaian saat pemutusan: {state["overshoot_wh"]:.4f} Wh')
    foot.append(f"Diperbarui tiap {REFRESH_S} detik")
    html('<div class="foot">' + "<br>".join(foot) + '</div>')


def topup_panel() -> None:
    """Form top-up di sidebar (di luar fragment, supaya tidak ikut ter-refresh tiap 5 detik)."""
    with st.sidebar:
        html('<div class="side-brand">SELA</div>')
        st.subheader("Isi saldo")
        with st.form("topup_form"):
            amount = st.number_input("Jumlah (Wh)", min_value=0.1, max_value=TOPUP_MAX_WH,
                                     value=TOPUP_DEFAULT_WH, step=0.5)
            submitted = st.form_submit_button("Top-up", type="primary")
        if submitted:
            new_state, err = post_topup(float(amount))
            if err:
                st.error(err)
            else:
                st.success(f"Top-up {amount:g} Wh berhasil. Saldo {new_state['balance_wh']:.3f} Wh.")
        st.caption("Top-up membuka kunci saldo, tetapi lampu tetap mati sampai ada perintah ON baru lewat Sinric.")


def main() -> None:
    inject_css()
    if not check_login():
        return
    topup_panel()
    brand_header()
    live_view()


main()
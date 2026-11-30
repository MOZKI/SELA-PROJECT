"""Dashboard S.E.L.A: status listrik prabayar dalam bahasa sehari hari.

Data dari GET /state dan GET /predictions di backend. Konfigurasi lewat environment variable:
  SELA_API_URL, SELA_API_KEY, DASHBOARD_PASSWORD
Tema: .streamlit/config.toml dan style.css.
"""
import hmac
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo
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

NODE_RATED_W = {"sela-node-a": 10, "sela-node-b": 20}
SEGMENTS = 15
STATUS_LABELS = {"ok": "AMAN", "warn": "MENIPIS", "alert": "HAMPIR HABIS", "lock": "SALDO HABIS", "idle": "SIAGA"}
BULB_SVG = ('<svg class="bulb" viewBox="0 0 24 24" width="40" height="40" aria-hidden="true">'
            '<path class="glass" d="M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/>'
            '<path d="M9.5 18h5M10.5 21h3"/></svg>')

NODE_LABELS = {
    "sela-node-a": "Lampu A (10 W)",
    "sela-node-b": "Lampu B (20 W)",
}

# Hasil uji offline pada data sesi s3 (saldo 2 Wh, batas 15 menit). Perbarui bila model dilatih ulang.
# Kolom: Random Forest, hitungan sederhana (saldo dibagi daya sekarang / daya dianggap tetap), tebakan tetap 15 menit.
EVAL_ROWS = [
    ("Estimasi saldo habis (rata rata meleset, menit)", "2,27", "4,17", "2,68"),
    ("Tebakan daya 60 detik ke depan (rata rata meleset, W)", "5,16", "3,99", "-"),
    ("Tebakan daya 180 detik ke depan (rata rata meleset, W)", "8,08", "8,82", "-"),
]

st.set_page_config(page_title="S.E.L.A", page_icon=None, layout="wide", initial_sidebar_state="expanded")


def inject_css() -> None:
    css = (Path(__file__).parent / "style.css").read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)


def html(markup: str) -> None:
    """Render HTML. Markup harus satu blok tanpa baris kosong agar tidak jadi code block."""
    st.markdown(markup, unsafe_allow_html=True)


def brand_header(state: Optional[dict] = None) -> None:
    meta = ""
    if state:
        devs = state["devices"]
        up = sum(1 for d in devs if d["online"])
        cls = "up" if up == len(devs) else "down"
        meta = ('<div class="hd-meta"><div class="lbl">Koneksi</div>'
                f'<div class="hd-conn"><i class="dot {cls}"></i>{up} dari {len(devs)} lampu online</div>'
                f'<div class="hd-time">Data pukul {datetime.fromtimestamp(state["server_ts"], ZoneInfo("Asia/Jakarta")):%H:%M:%S}</div></div>')
    html('<div class="hd"><div><div class="hd-name">S.E.L.A</div>'
         f'<div class="hd-sub">Smart Energy and Light Automation</div></div>{meta}</div>')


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


def status_info(state: dict, pred: Optional[dict]) -> Tuple[str, str, str, Optional[float]]:
    """(nada, kalimat status, teks sisa waktu, menit untuk batang waktu)."""
    if state["lockout"]:
        return ("lock", "Saldo habis, lampu dimatikan otomatis. Lakukan top-up untuk menyalakan lagi.", "habis", 0.0)
    if not any(d["relay_on"] for d in state["devices"]):
        return ("idle", "Semua lampu mati, tidak ada pemakaian.", "tidak ada pemakaian", None)
    m = estimate_minutes(state, pred)
    if m is None:
        return ("idle", "Lampu menyala. Estimasi sisa waktu belum tersedia.", "belum tersedia", None)
    if m >= SAFE_MIN:
        return ("ok", "Saldo cukup, lampu aman dipakai.", f"lebih dari {SAFE_MIN:.0f} menit", m)
    minutes = max(1, round(m))
    if m >= URGENT_MIN:
        return ("warn", f"Saldo mulai menipis. Dengan pemakaian sekarang, diperkirakan habis sekitar {minutes} menit lagi.",
                f"sekitar {minutes} menit", m)
    return ("alert", f"Saldo hampir habis, sekitar {minutes} menit lagi. "
                     "Matikan lampu yang tidak dipakai atau lakukan top-up.", f"sekitar {minutes} menit", m)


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
    rated = NODE_RATED_W.get(d["device_id"])
    on = bool(d["relay_on"])
    cls = "on" if on else ("offline" if not d["online"] else "off")
    if d["relay_on"] is None:
        lamp = '<div class="lamp-val unk">tidak diketahui</div>'
    else:
        lamp = f'<div class="lamp-val{" on" if on else ""}">{"ON" if on else "OFF"}</div>'
    w = d["power_w"] if d["online"] else None
    power = f'{num(w)}<small>W</small>' if w is not None else "—"

    parts = [
        f'<div class="node {cls}">',
        f'<div class="node-head"><div class="node-name">{label}</div>{connection_html(d)}</div>',
        f'<div class="node-main"><div class="bulbwrap">{BULB_SVG}</div>',
        f'<div><div class="lbl">Lampu</div>{lamp}</div>',
        f'<div><div class="lbl">Daya</div><div class="power">{power}</div></div></div>',
    ]
    if rated and w is not None:
        pct = min(100, round(w / rated * 100))
        parts.append(f'<div class="load"><i style="width:{pct}%"></i></div>'
                     f'<div class="note">{pct}% dari daya lampu ({rated} W)</div>')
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


def meter_html(state: dict, tone: str, remaining: str, minutes: Optional[float]) -> str:
    power = state["total_power_w"]
    power_txt = f'{power:.1f}<small>W</small>' if power is not None else "—"
    lit = 0 if not minutes or minutes <= 0 else min(SEGMENTS, max(1, round(minutes)))
    segs = "".join(f'<i class="seg{" on" if i < lit else ""}"></i>' for i in range(SEGMENTS))
    return (f'<div class="meter {tone}"><div class="m-top">'
            f'<div class="m-main"><div class="lbl">Saldo</div><div class="big">{state["balance_wh"]:.3f}<small>Wh</small></div></div>'
            f'<div class="m-side"><div class="lbl">Daya total</div><div class="mid">{power_txt}</div></div>'
            f'<div class="m-side"><div class="lbl">Sisa waktu</div><div class="mid sm">{esc(remaining)}</div></div></div>'
            f'<div class="tbar"><div class="segs">{segs}</div>'
            f'<div class="ticks"><span>0</span><span>5</span><span>10</span><span>15+ menit</span></div></div></div>')


# ---------- Grafik ----------

def draw_lines(df: pd.DataFrame, colors: dict, area: bool = False) -> None:
    """Grafik garis dengan jam 24 jam. df: indeks waktu (Asia/Jakarta), kolom = nama garis."""
    df = df.copy()
    df.index = df.index.tz_convert("Asia/Jakarta").tz_localize(None)
    long = df.reset_index().melt(id_vars=df.index.name or "index", var_name="seri", value_name="daya")
    long = long.rename(columns={df.index.name or "index": "waktu"}).dropna()
    base = alt.Chart(long).encode(
        x=alt.X("waktu:T", axis=alt.Axis(format="%H:%M", title=None)),
        y=alt.Y("daya:Q", title="Daya (W)"),
        color=alt.Color("seri:N", legend=alt.Legend(orient="bottom", title=None),
                        scale=alt.Scale(domain=list(colors), range=list(colors.values()))))
    chart = base.mark_line(strokeWidth=2, interpolate="monotone")
    if area:
        chart = base.mark_area(opacity=0.12, interpolate="monotone") + chart
    chart = (chart.properties(height=240)
             .configure_view(strokeWidth=0)
             .configure_axis(gridColor="#e4dfd0", domain=False, tickColor="#e4dfd0", labelColor="#6b6f78",
                             titleColor="#6b6f78", labelFont="IBM Plex Mono", titleFont="IBM Plex Sans")
             .configure_legend(labelFont="IBM Plex Sans", labelColor="#22262e"))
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
    draw_lines(df, {"Daya total": "#b45309"}, area=True)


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
            "**Apa yang dilakukan model?** Random Forest dilatih dari data nyata lampu menyala dan mati. "
            "Dari pola daya beberapa menit terakhir, model menebak daya rata rata beberapa detik sampai "
            "beberapa menit ke depan, lalu dipakai untuk menghitung kapan saldo habis. "
            "Model **tidak** tahu kapan lampu akan ditekan ON atau OFF, jadi yang ditebak hanya pola "
            "rata rata, bukan perilaku pengguna.")
        st.markdown(
            "**Dari mana banner di atas?** Tulisan seperti \"Semua lampu mati\" berasal dari status relay "
            "(aturan biasa, bukan ML). Sisa waktu diambil dari yang terpendek antara estimasi model dan "
            "hitungan sederhana (saldo dibagi daya sekarang), lalu nadanya (aman, menipis, hampir habis) "
            "ditentukan ambang 15 dan 5 menit. Pada data uji, banner sama dengan hitungan sederhana di sekitar "
            "95% pembaruan, jadi pengaruh model pada banner kecil.")
        table = pd.DataFrame(EVAL_ROWS, columns=["Pengukuran (makin kecil makin baik)", "Random Forest",
                                                 "Hitungan sederhana", "Tebakan tetap 15 menit"])
        st.table(table.set_index(table.columns[0]))
        st.markdown(
            "Angka di atas dari uji offline pada satu sesi yang tidak dipakai melatih model. "
            "**Arti hasilnya:**\n"
            "- Estimasi saldo habis: model lebih baik dari hitungan sederhana. Tetapi selisihnya dengan "
            "tebakan tetap 15 menit kecil dan belum bisa dipastikan nyata (selang kepercayaan 95% mencakup nol).\n"
            "- Daya 60 detik: hitungan sederhana lebih baik, karena saat lampu stabil daya sekarang sudah cukup.\n"
            "- Daya 180 detik: model sedikit lebih baik, tetapi selisihnya belum bisa dipastikan nyata.\n\n"
            "**Batasan:** data latih berasal dari skenario lampu yang berganti tiap beberapa menit dengan "
            "jumlah kejadian ON/OFF yang sedikit. Hasilnya belum tentu berlaku untuk pemakaian rumah tangga nyata.")

        if state["lockout"]:
            st.caption("Grafik prediksi tidak ditampilkan saat saldo habis.")
            return
        if not pred or pred.get("status") != "ok":
            st.caption("Grafik prediksi belum tersedia. Model belum siap atau ada node yang offline.")
            return

        st.markdown("**Tebakan model dibanding daya sebenarnya**")
        log = log_prediction(pred)
        series = {"Aktual": to_series(log["actual"]),
                  "Tebakan model": to_series(log["rf"]),
                  "Daya dianggap tetap": to_series(log["base"])}
        df = pd.DataFrame(series).sort_index()
        if len(df) < 3:
            st.caption("Grafik muncul setelah beberapa menit data terkumpul.")
            return
        df.index = pd.to_datetime(df.index, unit="s", utc=True)
        draw_lines(df.interpolate(limit_area="inside"),
                   {"Aktual": "#22262e", "Tebakan model": "#b45309", "Daya dianggap tetap": "#8a8f98"})
        st.caption(f"Cara membaca: setiap tebakan {PRED_CHART_H} detik ke depan digambar di waktu yang dituju, "
                   "jadi bisa dibandingkan langsung dengan garis aktual. Saat lampu stabil, garis abu abu "
                   "berimpit dengan aktual, sedangkan garis tebakan model bergoyang karena menebak rata rata. "
                   "Saat lampu ditekan ON atau OFF, kedua tebakan telat sekitar satu menit. "
                   "Log hanya ada selama halaman ini terbuka.")


@st.fragment(run_every=REFRESH_S)
def live_view() -> None:
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_state, f_pred = ex.submit(fetch_state), ex.submit(fetch_predictions)
        state, err = f_state.result()
        pred, _ = f_pred.result()
    brand_header(None if err else state)
    if err:
        st.error(err)
        return

    if state["lockout"]:
        pred = None

    tone, sentence, remaining, minutes = status_info(state, pred)
    html(f'<div class="status {tone}"><div class="st-tag">{STATUS_LABELS[tone]}</div>'
         f'<div class="st-text">{esc(sentence)}</div></div>')
    if state["partial"] and not state["lockout"]:
        html('<div class="note-bar">Ada lampu yang offline atau belum mengirim data, '
             'daya total hanya dari lampu yang aktif.</div>')

    html(meter_html(state, tone, remaining, minutes))
    html('<div class="nodes">' + "".join(node_card_html(d, state["lockout"]) for d in state["devices"]) + '</div>')

    html('<div class="sec"><span>Daya total</span><span class="sec-sub">10 menit terakhir</span></div>')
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
        html('<div class="side-brand">S.E.L.A</div>')
        html('<div class="sec"><span>Isi saldo</span></div>')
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
    live_view()


main()
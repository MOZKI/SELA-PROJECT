"""Dashboard SELA: login satu password, kartu per node, daya total, saldo.

Data dari GET /state dan GET /predictions di backend. Konfigurasi lewat environment variable:
  SELA_API_URL, SELA_API_KEY, DASHBOARD_PASSWORD

Tampilan: tema ada di style.css dan .streamlit/config.toml. Logika data tidak diubah.
"""
import hmac
import os
from html import escape as esc
from pathlib import Path
from typing import Optional, Tuple

import pandas as pd
import requests
import streamlit as st

API_URL = os.environ.get("SELA_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.environ.get("SELA_API_KEY", "")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
REFRESH_S = 5
REQUEST_TIMEOUT_S = 5
LOW_BALANCE_RATIO = 0.2  # peringatan saldo rendah di 20% kuota acuan

PRED_CHART_H = 60      # horizon (detik) yang digambar di grafik prediksi vs aktual
PRED_LOG_MAX = 240     # jumlah titik log di sesi (sekitar 20 menit pada refresh 5 detik)
PRED_BUCKET_S = 5

PRED_REASONS = {
    "model_tidak_ada": "file model belum ada di server",
    "model_tidak_valid": "file model rusak atau beda versi library",
    "node_offline": "ada node yang offline",
    "data_kurang": "riwayat telemetri belum cukup",
    "sensor_gagal": "sensor PZEM gagal baca",
}

TOPUP_DEFAULT_WH = 5.0
TOPUP_MAX_WH = 50.0

CUTOFF_LABELS = {
    "requested": "⏳ Cut-off diminta",
    "sent": "📤 OFF terkirim, menunggu node",
    "acknowledged": "📥 Node merespons, menunggu relay OFF",
    "confirmed": "✅ OFF terkonfirmasi",
    "failed": "❌ Cut-off gagal dikirim",
    "timeout": "⏱️ Timeout, relay belum terkonfirmasi OFF",
}

NODE_LABELS = {
    "sela-node-a": "Node A (10 W)",
    "sela-node-b": "Node B (20 W)",
}

st.set_page_config(page_title="SELA Dashboard", page_icon="💡", layout="wide", initial_sidebar_state="expanded")


def inject_css() -> None:
    css = (Path(__file__).parent / "style.css").read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)


def html(markup: str) -> None:
    """Render HTML. Markup harus satu blok tanpa baris kosong/indentasi agar tidak jadi code block."""
    st.markdown(markup, unsafe_allow_html=True)


def brand_header() -> None:
    html('<div class="brand"><div class="brand-mark">💡</div><div>'
         '<div class="brand-name">SELA</div>'
         '<div class="brand-sub">Smart Energy Light Automation</div></div></div>')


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

def fetch_state() -> Tuple[Optional[dict], Optional[str]]:
    """Return (state, error). Salah satunya selalu None."""
    if not API_KEY:
        return None, "SELA_API_KEY belum diisi di environment dashboard."
    try:
        r = requests.get(f"{API_URL}/state", headers={"X-API-Key": API_KEY}, timeout=REQUEST_TIMEOUT_S)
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


def fetch_predictions() -> Tuple[Optional[dict], Optional[str]]:
    """Return (prediksi, error). Backend selalu HTTP 200, status ok atau belum_siap ada di badan JSON."""
    if not API_KEY:
        return None, "SELA_API_KEY belum diisi di environment dashboard."
    try:
        r = requests.get(f"{API_URL}/predictions", headers={"X-API-Key": API_KEY}, timeout=REQUEST_TIMEOUT_S)
    except requests.RequestException as e:
        return None, f"Prediksi tidak terjangkau: {type(e).__name__}"
    if r.status_code != 200:
        return None, f"Prediksi membalas HTTP {r.status_code}"
    try:
        return r.json(), None
    except ValueError:
        return None, "Balasan prediksi bukan JSON"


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


# ---------- Format ----------

def num(value: Optional[float], digits: int = 1) -> str:
    """Angka tanpa satuan, atau '—' bila kosong."""
    return "—" if value is None else f"{value:.{digits}f}"


def cutoff_caption(c: Optional[dict]) -> Optional[Tuple[str, str]]:
    """(status, teks) untuk perintah cut-off terakhir sebuah node, atau None bila tidak ada."""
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


# ---------- Tampilan ----------

def connection_pill(d: dict) -> str:
    if d["age_s"] is None:
        return '<span class="pill down">🔴 Belum pernah mengirim data</span>'
    if d["online"]:
        return f'<span class="pill up">🟢 Online · data {d["age_s"]:.0f} detik lalu</span>'
    return f'<span class="pill down">🔴 Offline · data terakhir {d["age_s"]:.0f} detik lalu</span>'


def lamp_block(relay_on: Optional[bool]) -> str:
    if relay_on is None:
        val = '<div class="lamp-val unk">tidak diketahui</div>'
    else:
        val = f'<div class="lamp-val">{"ON" if relay_on else "OFF"}</div>'
    return f'<div class="lamp"><div class="bulb">💡</div><div><div class="lbl">Lampu</div>{val}</div></div>'


def node_card_html(d: dict, lockout: bool = False) -> str:
    label = esc(NODE_LABELS.get(d["device_id"], d["device_id"]))
    state_cls = "is-on" if d["relay_on"] else ("is-offline" if not d["online"] else "is-off")

    power = num(d["power_w"]) if d["online"] else "—"
    power_html = f'{power}<small>W</small>' if power != "—" else "—"

    parts = [
        f'<div class="node {state_cls}">',
        f'<div class="node-head"><div class="node-name">{label}</div>{connection_pill(d)}</div>',
        f'<div class="node-main">{lamp_block(d["relay_on"])}',
        f'<div><div class="lbl">Daya</div><div class="power-val">{power_html}</div></div></div>',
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
        parts.append('<div class="chip bad">⚠️ Sensor gagal dibaca, daya tidak dihitung</div>')

    if lockout:   # status cut-off hanya relevan selama lockout aktif
        cut = cutoff_caption(d.get("cutoff"))
        if cut:
            bad = " bad" if cut[0] in ("failed", "timeout") else ""
            parts.append(f'<div class="chip{bad}">Cut-off: {esc(cut[1])}</div>')

    parts.append('</div>')
    return "".join(parts)


def balance_html(state: dict) -> str:
    ref = state["reference_wh"] or 0
    bal = state["balance_wh"]
    ratio = max(0.0, min(1.0, bal / ref)) if ref > 0 else 0.0

    if state["lockout"]:
        tone = "lock"
    elif ref > 0 and ratio <= LOW_BALANCE_RATIO:
        tone = "low"
    else:
        tone = "ok"

    deg = ratio * 360
    ring_bg = f"conic-gradient(var(--c) 0deg {deg:.1f}deg, rgba(255,255,255,.09) {deg:.1f}deg 360deg)"
    stats = [("Energi terpakai", f'{state.get("consumed_wh", 0.0):.3f}<small>Wh</small>'),
             ("Daya total", f'{num(state["total_power_w"])}<small>W</small>' if state["total_power_w"] is not None else "—"),
             ("Kuota acuan", f"{ref:.2f}<small>Wh</small>")]
    return (
        f'<div class="hero {tone}">'
        f'<div class="ring" style="background:{ring_bg}"><div class="ring-in">'
        f'<div class="ring-lbl">Saldo</div><div class="ring-val">{bal:.3f}</div><div class="ring-unit">Wh</div>'
        f'</div></div>'
        f'<div class="hero-body"><div class="hero-title">Sisa {ratio * 100:.0f}% dari kuota acuan</div>'
        f'<div class="stats">' + "".join(
            f'<div class="stat"><div class="stat-lbl">{k}</div><div class="stat-val">{v}</div></div>'
            for k, v in stats) + '</div></div></div>'
    )


def depletion_text(minutes: Optional[float], capped: bool, cap_min: float) -> str:
    if minutes is None:
        return "—"
    return f"> {cap_min:g} menit" if capped else f"{minutes:.1f} menit"


def log_prediction(p: dict) -> dict:
    """Simpan daya aktual dan prediksi horizon PRED_CHART_H ke log sesi, lalu kembalikan log."""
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


def prediction_chart(log: dict) -> None:
    """Garis aktual dan prediksi diletakkan di waktu TARGET prediksi, jadi bisa dibandingkan langsung."""
    series = {}
    for name, key in (("Aktual", "actual"), (f"Prediksi RF ({PRED_CHART_H} dtk)", "rf"),
                      (f"Baseline daya terakhir ({PRED_CHART_H} dtk)", "base")):
        bucket = {}
        for t, w in log[key]:
            bucket[round(t / PRED_BUCKET_S) * PRED_BUCKET_S] = w
        series[name] = pd.Series(bucket, dtype=float)
    df = pd.DataFrame(series).sort_index()
    if len(df) < 3:
        st.caption("Grafik muncul setelah beberapa menit data terkumpul.")
        return
    df.index = pd.to_datetime(df.index, unit="s", utc=True).tz_convert("Asia/Jakarta")
    df = df.interpolate(limit_area="inside")
    st.line_chart(df, height=260)
    st.caption(f"Daya total (W). Garis prediksi digeser ke waktu targetnya ({PRED_CHART_H} detik setelah dibuat), "
               "jadi saling menimpa dengan aktual hanya setelah sekitar satu menit data. "
               "Log hanya ada selama halaman ini terbuka.")


def prediction_view() -> None:
    p, err = fetch_predictions()
    if err:
        html(f'<div class="band warn">Prediksi tidak tersedia: {esc(err)}</div>')
        return
    if p.get("status") != "ok":
        alasan = PRED_REASONS.get(p.get("reason"), p.get("reason") or "tidak diketahui")
        html(f'<div class="band warn">Model prediksi belum siap: {esc(alasan)}.</div>')
        return

    st.subheader("Prediksi daya total")
    cols = st.columns(len(p["predictions"]))
    for col, item in zip(cols, p["predictions"]):
        col.metric(f'{item["horizon_s"]} detik', f'{item["rf_w"]:.1f} W')
        col.caption(f'Baseline {item["baseline_w"]:.1f} W')

    d = p.get("depletion") or {}
    cap = d.get("cap_min", 15)
    c1, c2, c3 = st.columns(3)
    c1.metric("Estimasi saldo habis (RF)", depletion_text(d.get("rf_min"), d.get("rf_capped", False), cap))
    c2.metric("Estimasi saldo habis (sederhana)", depletion_text(d.get("baseline_min"), d.get("baseline_capped", False), cap))
    c3.metric("Rata rata daya prediksi RF", f'{d.get("rf_mean_power_w", 0):.1f} W')
    st.caption(f"Batas estimasi {cap:g} menit. Tanda > berarti saldo diperkirakan bertahan lebih lama dari batas itu. "
               "Prediksi RF belum tentu lebih akurat dari baseline untuk horizon pendek, lihat evaluasi di laporan.")

    prediction_chart(log_prediction(p))


@st.fragment(run_every=REFRESH_S)
def live_view() -> None:
    state, err = fetch_state()
    if err:
        st.error(err)
        return

    if state["lockout"]:
        html('<div class="band lock">🔒 LOCKOUT aktif: saldo habis, ON ditolak sampai top-up.</div>')
    if state["partial"]:
        html('<div class="band warn">Data parsial: ada node offline atau belum mengirim data. '
             'Daya total hanya dari node yang online.</div>')

    ref = state["reference_wh"] or 0
    ratio = max(0.0, min(1.0, state["balance_wh"] / ref)) if ref > 0 else 0.0
    if not state["lockout"] and ref > 0 and ratio <= LOW_BALANCE_RATIO:
        html('<div class="band warn">Saldo rendah (≤ 20% kuota acuan).</div>')

    html(balance_html(state))
    html('<div class="nodes">' + "".join(node_card_html(d, state["lockout"]) for d in state["devices"]) + '</div>')

    prediction_view()

    foot = []
    if state["overshoot_wh"]:
        foot.append(f'Overshoot tercatat: {state["overshoot_wh"]:.4f} Wh')
    foot.append(f"Diperbarui tiap {REFRESH_S} detik · backend {esc(API_URL)}")
    html('<div class="foot">' + "<br>".join(foot) + '</div>')


def topup_panel() -> None:
    """Form top-up di sidebar (di luar fragment, supaya tidak ikut ter-refresh tiap 5 detik)."""
    with st.sidebar:
        html('<div class="side-brand"><i>💡</i>SELA</div>')
        st.subheader("Top-up saldo")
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
        st.caption("Top-up melepas lockout, tetapi kedua lampu tetap OFF sampai ada perintah ON baru (Sinric).")


def main() -> None:
    inject_css()
    if not check_login():
        return
    topup_panel()
    brand_header()
    live_view()


main()
#!/usr/bin/env python3
"""Ekspor telemetri REAL dari database SELA menjadi CSV untuk ML.

Memotong database berdasarkan catatan sesi dari simulator/scenario_runner.py (ml/data/sessions/<nama>.json).
Kolom CSV sama dengan keluaran sim.py dataset, jadi pipeline training bisa membaca keduanya. Perbedaannya
hanya kolom source: real di sini, synthetic di sim.py. Jangan campur keduanya saat evaluasi.

Baris sensor_ok=0 TETAP diekspor (supaya laporan kualitas jujur). Pembuangan untuk training dilakukan di
pipeline ML. Laporan kualitas dicetak per sesi dan per node.

Sumber database (pilih satu):
  --db PATH                      salinan lokal sela.db
  --ssh USER@HOST                ambil dari EC2: salinan konsisten lewat sqlite backup di server, lalu scp
                                 (env: SELA_SSH, SELA_SSH_KEY, SELA_REMOTE_DB)

Contoh:
  export SELA_SSH=ubuntu@<elastic-ip> SELA_SSH_KEY=~/.ssh/sela-key.pem
  export SELA_REMOTE_DB=/home/ubuntu/<repo>/backend/data/sela.db        (cari: find ~ -name sela.db)
  python3 ml/export_dataset.py --session s1
  python3 ml/export_dataset.py --session s1 --session s2 --out ml/data/real_train.csv
  python3 ml/export_dataset.py --db /tmp/sela.db            (semua sesi di ml/data/sessions)

Hanya memakai pustaka standar Python.
"""
import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "simulator"))
from sim import CSV_COLUMNS  # noqa: E402  kolom yang sama dengan dataset sintetis

SESSIONS_DIR = ROOT / "ml" / "data" / "sessions"

# Dijalankan di server lewat stdin. sudo dipakai karena file database dibuat oleh container (root).
REMOTE_BACKUP = """
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=20)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
"""


def fetch_db_via_ssh(host: str, key: str, remote_db: str, local: Path) -> None:
    remote_tmp = f"/tmp/sela_export_{os.getpid()}.db"
    base = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + (["-i", os.path.expanduser(key)] if key else [])
    try:
        # remote_db sengaja tanpa kutip supaya ~ diperluas oleh shell di server
        r = subprocess.run(["ssh", *base, host, f"sudo python3 - {remote_db} {remote_tmp} && sudo chmod 644 {remote_tmp}"],
                           input=REMOTE_BACKUP, text=True, capture_output=True)
        if r.returncode != 0:
            sys.exit(f"Backup di server gagal (kode {r.returncode}): {r.stderr.strip()[:300]}")
        r = subprocess.run(["scp", "-q", *base, f"{host}:{remote_tmp}", str(local)], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"scp gagal: {r.stderr.strip()[:300]}")
    finally:
        subprocess.run(["ssh", *base, host, f"sudo rm -f {remote_tmp}"], capture_output=True, text=True)


def load_sessions(names: List[str], directory: Path) -> List[dict]:
    files = [directory / f"{n}.json" for n in names] if names else sorted(directory.glob("*.json"))
    if not files:
        sys.exit(f"Tidak ada catatan sesi di {directory}")
    out = []
    for f in files:
        if not f.exists():
            sys.exit(f"Catatan sesi tidak ada: {f}")
        s = json.loads(f.read_text())
        if s.get("end_ts") is None:
            print(f"PERINGATAN: sesi {s['session_id']} belum selesai (status {s.get('status')}), dilewati", file=sys.stderr)
            continue
        if s.get("status") != "done":
            print(f"PERINGATAN: sesi {s['session_id']} berstatus {s['status']}, data parsial tetap diekspor", file=sys.stderr)
        out.append(s)
    out.sort(key=lambda s: s["start_ts"])
    for a, b in zip(out, out[1:]):
        if b["start_ts"] < a["end_ts"]:
            print(f"PERINGATAN: sesi {a['session_id']} dan {b['session_id']} saling tumpang tindih", file=sys.stderr)
    return out


def export_session(conn: sqlite3.Connection, s: dict, source: str, pad: float) -> List[dict]:
    day_s = s["day_minutes"] * 60.0
    rows = conn.execute(
        "SELECT device_id, boot_id, seq, ts, relay_on, sensor_ok, voltage, current, power, pf, freq, energy_wh "
        "FROM telemetry WHERE source = ? AND ts >= ? AND ts <= ? ORDER BY ts, device_id",
        (source, s["start_ts"] - pad, s["end_ts"])).fetchall()
    out = []
    for r in rows:
        el = max(0.0, r["ts"] - s["start_ts"])
        day_idx = s["day_offset"] + int(el // day_s)
        out.append({
            "session_id": s["session_id"], "scenario": "dataset", "source": source,
            "device_id": r["device_id"], "boot_id": r["boot_id"], "seq": r["seq"], "ts": r["ts"],
            "iso_utc": datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sim_day": day_idx, "sim_hour": round((el % day_s) / day_s * 24.0, 3),
            "day_type": "weekend" if day_idx % 7 >= 5 else "weekday",
            "relay_on": r["relay_on"], "sensor_ok": r["sensor_ok"],
            "voltage": "" if r["voltage"] is None else r["voltage"],
            "current": "" if r["current"] is None else r["current"],
            "power": "" if r["power"] is None else r["power"],
            "pf": "" if r["pf"] is None else r["pf"],
            "freq": "" if r["freq"] is None else r["freq"],
            "energy_wh": "" if r["energy_wh"] is None else r["energy_wh"],
            "balance_wh": "", "lockout": "",
        })
    return out


def quality_report(sid: str, rows: List[dict], s: dict) -> None:
    dur = s["end_ts"] - s["start_ts"]
    print(f"\nSesi {sid}: {dur / 60:.0f} menit nyata, {s['days']} hari dipercepat mulai indeks {s['day_offset']}, status {s.get('status')}")
    by_dev: Dict[str, List[dict]] = {}
    for r in rows:
        by_dev.setdefault(r["device_id"], []).append(r)
    if not by_dev:
        print("  TIDAK ADA baris telemetri real pada rentang waktu ini. Cek source, jam laptop, dan jam ESP32.")
        return
    expected = dur / 5.0
    for dev, rs in sorted(by_dev.items()):
        bad = sum(1 for r in rs if not r["sensor_ok"])
        boots: Dict[str, List[int]] = {}
        for r in rs:
            boots.setdefault(r["boot_id"], []).append(r["seq"])
        missing = sum((max(q) - min(q) + 1) - len(q) for q in boots.values())
        on_rows = [r for r in rs if r["sensor_ok"] and r["relay_on"] and r["power"] != ""]
        off_rows = [r for r in rs if r["sensor_ok"] and not r["relay_on"] and r["power"] != ""]
        p_on = sum(r["power"] for r in on_rows) / len(on_rows) if on_rows else float("nan")
        p_off = max((r["power"] for r in off_rows), default=float("nan"))
        print(f"  {dev}: {len(rs)} baris ({len(rs) / expected * 100:.0f}% dari {expected:.0f} yang diharapkan), "
              f"sensor_ok=0: {bad} ({bad / len(rs) * 100:.1f}%), seq hilang: {missing}, boot: {len(boots)}, "
              f"ON {len(on_rows) / len(rs) * 100:.0f}% waktu, rata rata daya ON {p_on:.1f} W, maks daya OFF {p_off:.1f} W")
        if bad / len(rs) > 0.05:
            print(f"    PERINGATAN: lebih dari 5 persen baris {dev} dibuang saat training. Periksa catu dan jumper PZEM.")
        if len(boots) > 1:
            print(f"    PERINGATAN: {dev} restart {len(boots) - 1} kali selama sesi.")
    missing_nodes = {"sela-node-a", "sela-node-b"} - set(by_dev)
    if missing_nodes:
        print(f"  PERINGATAN: tidak ada data dari {', '.join(sorted(missing_nodes))}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Ekspor telemetri real SELA ke CSV")
    ap.add_argument("--session", action="append", default=[], help="nama sesi (boleh berulang); default semua")
    ap.add_argument("--sessions-dir", default=str(SESSIONS_DIR))
    ap.add_argument("--db", default=None, help="salinan lokal sela.db")
    ap.add_argument("--ssh", default=os.environ.get("SELA_SSH"), help="USER@HOST EC2 (env SELA_SSH)")
    ap.add_argument("--key", default=os.environ.get("SELA_SSH_KEY", ""), help="file kunci SSH (env SELA_SSH_KEY)")
    ap.add_argument("--remote-db", default=os.environ.get("SELA_REMOTE_DB", "~/SELA-PROJECT/backend/data/sela.db"))
    ap.add_argument("--source", default="real", choices=["real", "synthetic", "replay"])
    ap.add_argument("--pad", type=float, default=3.0, help="toleransi di awal sesi untuk selisih jam laptop dan ESP32 (detik)")
    ap.add_argument("--out", default=None, help="default ml/data/real_<waktu>.csv")
    args = ap.parse_args(argv)

    sessions = load_sessions(args.session, Path(args.sessions_dir))
    if not sessions:
        print("Tidak ada sesi yang bisa diekspor.", file=sys.stderr)
        return 2

    tmp_dir = None
    if args.db:
        db_path = Path(args.db)
        if not db_path.exists():
            sys.exit(f"Database tidak ada: {db_path}")
    elif args.ssh:
        tmp_dir = tempfile.TemporaryDirectory()
        db_path = Path(tmp_dir.name) / "sela_copy.db"
        print(f"Mengambil salinan database dari {args.ssh}:{args.remote_db} ...")
        fetch_db_via_ssh(args.ssh, args.key, args.remote_db, db_path)
    else:
        sys.exit("Isi --db atau --ssh (atau env SELA_SSH).")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        all_rows: List[dict] = []
        for s in sessions:
            rows = export_session(conn, s, args.source, args.pad)
            quality_report(s["session_id"], rows, s)
            all_rows.extend(rows)
    finally:
        conn.close()
        if tmp_dir is not None:
            tmp_dir.cleanup()

    out = Path(args.out) if args.out else ROOT / "ml" / "data" / f"real_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(all_rows)
    print(f"\nCSV: {out} ({len(all_rows)} baris, source={args.source}, sesi {', '.join(s['session_id'] for s in sessions)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
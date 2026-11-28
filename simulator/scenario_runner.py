#!/usr/bin/env python3
"""Pelaksana skenario terjadwal untuk sesi data REAL SELA.

Menyalakan dan mematikan kedua lampu asli lewat Sinric Pro REST mengikuti profil jam yang sama dengan
sim.py (diimpor langsung, bukan salinan). Satu hari dipercepat = --day-minutes menit (default 30), jadi
satu jam simulasi = 75 detik nyata. Telemetri tersimpan otomatis oleh backend (source=real). Skrip ini
hanya menggerakkan lampu dan menulis catatan sesi ml/data/sessions/<nama>.json, yang dipakai
ml/export_dataset.py untuk memotong sesi dari database.

Env:
  SINRIC_API_KEY, SINRIC_DEVICE_A_ID, SINRIC_DEVICE_B_ID   (nilai sama dengan .env backend)
  SELA_URL, SELA_API_KEY                                    (backend: reset saldo, preflight, verifikasi)

Contoh:
  python3 simulator/scenario_runner.py s1 --days 4 --day-offset 0 --dry-run     (lihat rencana saja)
  python3 simulator/scenario_runner.py s1 --days 4 --day-offset 0               (sesi 1, sekitar 2 jam)
  python3 simulator/scenario_runner.py s2 --days 4 --day-offset 4               (mencakup Sabtu dan Minggu)

Ctrl+C aman: kedua lampu dimatikan sebelum keluar, catatan sesi ditandai interrupted.
Setelah semua sesi selesai, kembalikan saldo demo: POST /admin/reset {"balance_wh": 5}.
Hanya memakai pustaka standar Python.
"""
import argparse
import json
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sim import NODES, Api, profile_probs  # noqa: E402  profil jam dan klien backend yang sama dengan simulator

ROOT = Path(__file__).resolve().parent.parent
SESSIONS_DIR = ROOT / "ml" / "data" / "sessions"
# Sinric membalas 403 untuk User-Agent bawaan urllib (terbukti 26 Nov), jadi meniru curl seperti sinric_probe.py
USER_AGENT = "curl/8.7.1"
CONDITIONS = {(False, False): "0 W", (True, False): "10 W", (False, True): "20 W", (True, True): "30 W"}


# ---------------------------------------------------------------- rencana

def build_plan(days: int, day_offset: int, seed: int) -> List[dict]:
    """Satu blok per jam simulasi. Aturan acak sama dengan Runner.dataset_apply_profile di sim.py:
    tiap jam, tiap node 50 persen mempertahankan kondisi, sisanya ON dengan peluang profil."""
    rng = random.Random(seed)
    state = {"A": False, "B": False}
    plan = []
    for d in range(days):
        gday = day_offset + d
        weekend = gday % 7 >= 5
        for hour in range(24):
            pa, pb = profile_probs(hour, weekend)
            for key, p in (("A", pa), ("B", pb)):
                if rng.random() < 0.5:
                    continue
                state[key] = rng.random() < p
            plan.append({"block": d * 24 + hour, "sim_day": gday, "sim_hour": hour,
                         "day_type": "weekend" if weekend else "weekday",
                         "A": state["A"], "B": state["B"]})
    return plan


def plan_summary(plan: List[dict]) -> Tuple[Dict[str, float], int]:
    counts = {v: 0 for v in CONDITIONS.values()}
    changes, prev = 0, (False, False)
    for b in plan:
        cur = (b["A"], b["B"])
        counts[CONDITIONS[cur]] += 1
        changes += (cur[0] != prev[0]) + (cur[1] != prev[1])
        prev = cur
    return {k: v / len(plan) for k, v in counts.items()}, changes


def pick_seed(name: str, days: int, day_offset: int, min_share: float = 0.10) -> int:
    """Seed turunan dari nama sesi, dicari maju sampai keempat kondisi beban masing masing >= 10 persen."""
    base = zlib.crc32(name.encode())
    best, best_min = base, -1.0
    for i in range(500):
        share, _ = plan_summary(build_plan(days, day_offset, base + i))
        if min(share.values()) >= min_share:
            return base + i
        if min(share.values()) > best_min:
            best, best_min = base + i, min(share.values())
    return best


# ---------------------------------------------------------------- Sinric REST

class Sinric:
    def __init__(self):
        self.key = os.environ.get("SINRIC_API_KEY", "")
        self.base = os.environ.get("SINRIC_API_BASE", "https://api.sinric.pro").rstrip("/")
        self.ids = {"A": os.environ.get("SINRIC_DEVICE_A_ID", ""), "B": os.environ.get("SINRIC_DEVICE_B_ID", "")}
        missing = [n for n, v in (("SINRIC_API_KEY", self.key), ("SINRIC_DEVICE_A_ID", self.ids["A"]),
                                  ("SINRIC_DEVICE_B_ID", self.ids["B"])) if not v]
        if missing:
            sys.exit(f"Env belum diisi: {', '.join(missing)}")

    def set_power(self, node: str, on: bool, tries: int = 3) -> Tuple[bool, str]:
        body = json.dumps({"type": "request", "action": "setPowerState",
                           "value": json.dumps({"state": "On" if on else "Off"})}).encode()
        detail = ""
        for i in range(tries):
            req = urllib.request.Request(f"{self.base}/api/v1/devices/{self.ids[node]}/action", data=body,
                                         method="POST", headers={"X-SINRIC-API-KEY": self.key,
                                                                 "Content-Type": "application/json",
                                                                 "User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read() or b"{}")
                    if resp.status == 200 and data.get("success") is True:
                        return True, "ok"
                    detail = f"HTTP {resp.status}: {str(data)[:100]}"
            except urllib.error.HTTPError as e:
                detail = f"HTTP {e.code}"
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                detail = type(e).__name__
            if i < tries - 1:
                time.sleep(1.5)
        return False, detail


# ---------------------------------------------------------------- pelaksana

class Session:
    def __init__(self, args, sinric: Sinric, api: Optional[Api], plan: List[dict], seed: int):
        self.args, self.sinric, self.api, self.plan, self.seed = args, sinric, api, plan, seed
        self.hour_s = args.day_minutes * 60.0 / 24.0
        self.desired = {"A": False, "B": False}
        self.pending: Dict[str, dict] = {}
        self.mismatch = {"A": 0, "B": 0}
        self.cooldown_until = {"A": 0.0, "B": 0.0}
        self.offline_polls = {"A": 0, "B": 0}
        self.bad_sensor_polls = {"A": 0, "B": 0}
        self.polls = 0
        self.events: List[dict] = []
        self.t0 = 0.0
        self.meta: Dict[str, Any] = {}
        self.path = SESSIONS_DIR / f"{args.name}.json"

    # --- catatan sesi
    def save(self) -> None:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self.meta["events"] = self.events
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.meta, indent=1))
        tmp.replace(self.path)

    def log(self, msg: str) -> None:
        el = time.time() - self.t0 if self.t0 else 0.0
        print(f"[{self.args.name} {int(el // 60):3d}:{int(el % 60):02d}] {msg}", flush=True)

    def event(self, node: str, on: bool, why: str, ok: bool, detail: str) -> None:
        self.events.append({"wall_ts": round(time.time(), 3), "node": node, "state": int(on), "why": why,
                            "sinric_ok": ok, "detail": detail})

    # --- perintah
    def command(self, node: str, on: bool, why: str) -> None:
        ok, detail = self.sinric.set_power(node, on)
        self.event(node, on, why, ok, detail)
        self.log(f"Node {node} {'ON ' if on else 'OFF'} ({why}) Sinric {'ok' if ok else 'GAGAL ' + detail}")
        self.pending[node] = {"want": on, "sent": time.time(), "retries": 0}

    def apply_block(self, k: int) -> None:
        b = self.plan[k]
        self.log(f"blok {k + 1}/{len(self.plan)}: hari {b['sim_day']} jam {b['sim_hour']:02d} {b['day_type']}, "
                 f"rencana A={'ON' if b['A'] else 'OFF'} B={'ON' if b['B'] else 'OFF'}")
        for node in ("A", "B"):
            if b[node] != self.desired[node]:
                self.desired[node] = b[node]
                self.command(node, b[node], "jadwal")
        self.save()

    # --- pemantauan lewat /state
    def poll(self) -> Optional[dict]:
        if self.api is None:
            return None
        self.polls += 1
        try:
            st = self.api.state()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            self.log(f"PERINGATAN /state gagal: {type(e).__name__}")
            return None
        devs = {d["device_id"]: d for d in st["devices"]}
        now = time.time()
        for node in ("A", "B"):
            d = devs.get(NODES[node][0])
            if d is None or not d["online"]:
                self.offline_polls[node] += 1
                if self.offline_polls[node] in (3, 12, 60):
                    self.log(f"PERINGATAN Node {node} offline {self.offline_polls[node]} poll berturut turut")
                continue
            self.offline_polls[node] = 0
            if d["sensor_ok"] is False:
                self.bad_sensor_polls[node] += 1
            obs, want = bool(d["relay_on"]), self.desired[node]
            if obs == want:
                p = self.pending.pop(node, None)
                if p is not None:
                    self.log(f"Node {node} terverifikasi {'ON' if want else 'OFF'} dalam {now - p['sent']:.1f} detik")
                    self.events.append({"wall_ts": round(now, 3), "node": node, "verified_s": round(now - p["sent"], 2)})
                self.mismatch[node] = 0
            elif node in self.pending:
                p = self.pending[node]
                if now - p["sent"] > 12:
                    if p["retries"] < 2:
                        p["retries"] += 1
                        p["sent"] = now
                        ok, detail = self.sinric.set_power(node, want)
                        self.event(node, want, f"ulang{p['retries']}", ok, detail)
                        self.log(f"Node {node} belum {'ON' if want else 'OFF'}, kirim ulang {p['retries']}")
                    else:
                        self.log(f"PERINGATAN Node {node} tetap tidak sesuai setelah 2 ulang, dicoba lagi 60 detik lagi")
                        self.pending.pop(node)
                        self.cooldown_until[node] = now + 60
            elif now >= self.cooldown_until[node]:
                self.mismatch[node] += 1
                if self.mismatch[node] >= 2:       # relay tidak sesuai rencana, misalnya ESP32 restart (relay OFF saat boot)
                    self.mismatch[node] = 0
                    self.command(node, want, "rekonsiliasi")
        if st["lockout"]:
            self.log("PERINGATAN lockout aktif (saldo habis). Naikkan saldo lewat /topup, ON akan ditolak")
        return st

    def status_line(self, st: Optional[dict], k: int) -> None:
        b = self.plan[min(k, len(self.plan) - 1)]
        head = f"hari {b['sim_day']} jam {b['sim_hour']:02d} {'WE' if b['day_type'] == 'weekend' else 'WD'} rencana A={int(self.desired['A'])} B={int(self.desired['B'])}"
        if st is None:
            self.log(head)
            return
        devs = {d["device_id"]: d for d in st["devices"]}
        parts = []
        for node in ("A", "B"):
            d = devs.get(NODES[node][0])
            if d is None or not d["online"]:
                parts.append(f"{node} OFFLINE")
            else:
                pw = "gagal baca" if d["power_w"] is None else f"{d['power_w']:.1f} W"
                parts.append(f"{node} relay={int(bool(d['relay_on']))} {pw}")
        self.log(f"{head} | {' | '.join(parts)} | saldo {st['balance_wh']:.1f} Wh | poll sensor gagal A={self.bad_sensor_polls['A']} B={self.bad_sensor_polls['B']}")

    # --- alur utama
    def preflight(self) -> bool:
        if self.api is None:
            return True
        self.log("preflight: menunggu kedua node online dan PZEM terbaca")
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                devs = {d["device_id"]: d for d in self.api.state()["devices"]}
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                time.sleep(2)
                continue
            if all((devs.get(NODES[n][0]) or {}).get("online") and devs[NODES[n][0]].get("sensor_ok") for n in ("A", "B")):
                self.log("preflight lulus")
                return True
            time.sleep(2)
        self.log("preflight GAGAL: salah satu node offline atau PZEM belum terbaca")
        return False

    def run(self) -> str:
        a = self.args
        if self.api is not None and not a.no_reset:
            self.api.reset(a.balance)
            print(f"saldo backend di-reset ke {a.balance} Wh (kembalikan ke 5 Wh sebelum demo)")
        if not a.skip_preflight and not self.preflight():
            return "aborted"
        for node in ("A", "B"):                   # keadaan awal dipastikan OFF
            self.command(node, False, "awal")
        if self.api is not None:
            end = time.time() + 30
            while time.time() < end and self.pending:
                self.poll()
                time.sleep(2)
        self.t0 = time.time()
        total_s = len(self.plan) * self.hour_s
        self.meta = {"session_id": a.name, "status": "running", "start_ts": round(self.t0, 3), "end_ts": None,
                     "planned_end_ts": round(self.t0 + total_s, 3), "day_minutes": a.day_minutes, "days": a.days,
                     "day_offset": a.day_offset, "seed": self.seed, "balance_wh": a.balance,
                     "started_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "plan": self.plan}
        self.save()
        self.log(f"mulai, {len(self.plan)} blok x {self.hour_s:.0f} detik = {total_s / 60:.0f} menit")
        k, next_poll, next_print = 0, self.t0, self.t0
        status = "done"
        try:
            while True:
                now = time.time()
                if k < len(self.plan) and now >= self.t0 + k * self.hour_s:
                    self.apply_block(k)
                    k += 1
                    continue
                if now >= self.t0 + total_s:
                    break
                if now >= next_poll:
                    st = self.poll()
                    next_poll = now + a.poll
                    if now >= next_print:
                        self.status_line(st, k - 1)
                        next_print = now + a.print_every
                time.sleep(0.2)
        except KeyboardInterrupt:
            status = "interrupted"
            print("\nDihentikan, mematikan kedua lampu...")
        self.meta["end_ts"] = round(min(time.time(), self.t0 + total_s), 3)
        self.meta["status"] = status
        self.save()
        return status

    def shutdown(self) -> None:
        for node in ("A", "B"):
            ok, detail = self.sinric.set_power(node, False)
            self.event(node, False, "akhir", ok, detail)
            print(f"Node {node} OFF akhir: {'ok' if ok else 'GAGAL ' + detail}")
        if self.meta:
            self.save()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Skenario terjadwal untuk sesi data real SELA")
    ap.add_argument("name", help="nama sesi, misalnya s1 (jadi nama file catatan dan session_id)")
    ap.add_argument("--days", type=int, default=4, help="jumlah hari dipercepat (default 4, sekitar 2 jam)")
    ap.add_argument("--day-minutes", type=float, default=30.0, help="menit nyata per hari dipercepat")
    ap.add_argument("--day-offset", type=int, default=0, help="indeks hari awal; hari ke 5 dan 6 (mod 7) = akhir pekan")
    ap.add_argument("--seed", type=int, default=None, help="default: dicari dari nama sesi sampai 4 kondisi beban tiap kali >= 10 persen")
    ap.add_argument("--balance", type=float, default=200.0, help="saldo backend selama sesi (Wh), besar supaya tidak lockout")
    ap.add_argument("--no-reset", action="store_true", help="jangan reset saldo backend")
    ap.add_argument("--skip-preflight", action="store_true")
    ap.add_argument("--no-backend", action="store_true", help="tanpa backend: tanpa reset, preflight, verifikasi")
    ap.add_argument("--poll", type=float, default=5.0, help="selang cek /state (detik)")
    ap.add_argument("--print-every", type=float, default=15.0, help="selang cetak status (detik)")
    ap.add_argument("--url", default=os.environ.get("SELA_URL", "http://localhost:8000"))
    ap.add_argument("--api-key", default=os.environ.get("SELA_API_KEY", ""))
    ap.add_argument("--dry-run", action="store_true", help="cetak rencana lalu keluar, tanpa menyentuh lampu")
    ap.add_argument("--force", action="store_true", help="timpa catatan sesi dengan nama yang sama")
    args = ap.parse_args(argv)

    seed = args.seed if args.seed is not None else pick_seed(args.name, args.days, args.day_offset)
    plan = build_plan(args.days, args.day_offset, seed)
    share, changes = plan_summary(plan)
    print(f"Rencana {args.name}: {args.days} hari mulai indeks {args.day_offset}, seed {seed}, "
          f"{len(plan) * args.day_minutes / 24:.0f} menit, {changes} perpindahan relay")
    print("Porsi kondisi: " + ", ".join(f"{k} {v * 100:.0f}%" for k, v in share.items()))
    if min(share.values()) < 0.10:
        print("PERINGATAN: ada kondisi di bawah 10 persen. Coba --seed lain agar keempat kondisi cukup terwakili.")
    if args.dry_run:
        for b in plan:
            print(f"  hari {b['sim_day']:2d} jam {b['sim_hour']:02d} {b['day_type']:7s} A={int(b['A'])} B={int(b['B'])}")
        return 0

    if (SESSIONS_DIR / f"{args.name}.json").exists() and not args.force:
        print(f"Catatan sesi {args.name} sudah ada. Pakai nama lain atau --force.", file=sys.stderr)
        return 2
    sinric = Sinric()
    api = None
    if not args.no_backend:
        if not args.api_key:
            print("SELA_API_KEY belum diisi (atau pakai --no-backend).", file=sys.stderr)
            return 2
        api = Api(args.url, args.api_key)
        try:
            urllib.request.urlopen(args.url.rstrip("/") + "/health", timeout=8).read()
        except OSError as e:
            print(f"Backend tidak terjangkau di {args.url}: {e}", file=sys.stderr)
            return 2

    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    sess = Session(args, sinric, api, plan, seed)
    status = "aborted"
    try:
        status = sess.run()
    finally:
        sess.shutdown()
    print(f"\nSelesai: {status}. Catatan sesi: {sess.path}")
    if status == "done":
        print(f"Ekspor: python3 ml/export_dataset.py --session {args.name} ...")
    return 0 if status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
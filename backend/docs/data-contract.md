# Kontrak data SELA

Semua pihak (firmware, simulator, dashboard) mengacu ke file ini. Ubah di sini dulu, baru ubah kode.

## Telemetri: ESP32 ke backend

`POST /telemetry` dengan header `X-API-Key: <kunci>` dan `Content-Type: application/json`

```json
{
  "device_id": "sela-node-a",
  "boot_id": "b3f1a9",
  "seq": 1042,
  "ts": 1793000000.0,
  "source": "real",
  "relay_on": true,
  "sensor_ok": true,
  "voltage": 220.1,
  "current": 0.045,
  "power": 10.2,
  "pf": 0.98,
  "freq": 50.0,
  "energy_wh": 0.12
}
```

| Field       | Arti                                                                                 |
| ----------- | ------------------------------------------------------------------------------------ |
| `device_id` | `sela-node-a` (10 W) atau `sela-node-b` (20 W)                                       |
| `boot_id`   | String acak baru setiap ESP32 boot. Integrasi tidak melewati pergantian boot         |
| `seq`       | Nomor urut paket, naik 1 tiap kirim, mulai 0 setiap boot                             |
| `ts`        | Waktu perangkat (detik epoch, dari NTP). Dipakai untuk integrasi energi              |
| `source`    | `real`, `synthetic`, atau `replay`                                                   |
| `relay_on`  | Status relay sekarang                                                                |
| `sensor_ok` | `false` bila PZEM gagal dibaca. Daya diabaikan dan celah dicatat, bukan dihitung 0 W |
| `power`     | Daya aktif (W). Boleh `null` saat `sensor_ok` false                                  |
| lainnya     | Opsional, disimpan apa adanya                                                        |

Paket dengan kombinasi `device_id` + `boot_id` + `seq` yang sama dianggap duplikat dan energinya tidak dihitung lagi.

## Balasan backend

```json
{
  "ack_seq": 1042,
  "balance_wh": 4.2,
  "lockout": false,
  "duplicate": false,
  "server_ts": 1793000001.2
}
```

ESP32 wajib membaca `lockout`. Bila `true`, tolak perintah ON baru secara lokal.

## Endpoint lain

| Endpoint            | Fungsi                                                                                                              |
| ------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `GET /state`        | Saldo, lockout, daya total, status tiap node (online bila ada data dalam 15 detik), `partial` bila ada node offline |
| `POST /topup`       | `{"amount_wh": 5}`: saldo bertambah, lockout lepas, lampu tetap OFF                                                 |
| `POST /admin/reset` | `{"balance_wh": 5}`: untuk pengembangan dan demo, mengembalikan saldo dan menghapus status node                     |
| `GET /alerts`       | Peringatan terbaru dulu. Opsional `?since=<epoch server>&limit=N`                                                   |
| `GET /predictions`  | Prediksi daya total dan waktu saldo habis dari model ML. Selalu HTTP 200; `status` `ok` atau `belum_siap` (lihat bawah)  |
| `GET /health`       | Cek hidup, tanpa API key                                                                                            |

### `GET /predictions`

Butuh API key. Model Random Forest tanpa fitur waktu, dilatih di laptop (`ml/train_eval.py --save-model`), dimuat dari
`SELA_MODEL_PATH`. File model yang diganti dimuat ulang otomatis pada permintaan berikutnya.

`status` = `belum_siap` dengan `reason`: `model_tidak_ada`, `model_tidak_valid`, `node_offline`, `data_kurang` (riwayat
kurang dari 60 detik atau ada data hilang), `sensor_gagal` (ada `sensor_ok=false` dalam 60 detik terakhir). `detail` berisi
penjelasan. Dashboard menampilkan banner "model belum siap" untuk status ini.

`status` = `ok`:

```json
{
  "status": "ok", "source": "real",
  "model": {"variant": "rf_total", "trained_on": "real", "cap_min": 15.0, "horizons_s": [5, 30, 60, 180]},
  "current": {"total_power_w": 19.3, "node_a_w": 0.0, "node_b_w": 19.3, "relay_a": false, "relay_b": true, "history_steps": 133},
  "predictions": [{"horizon_s": 30, "rf_w": 19.959, "baseline_w": 19.3}],
  "depletion": {"balance_wh": 2.1, "cap_min": 15.0, "rf_mean_power_w": 14.9, "rf_min": 8.45, "baseline_min": 6.52,
                "rf_capped": false, "baseline_capped": false},
  "warnings": []
}
```

- `baseline_w` adalah daya total terakhir. Pada horizon 5 sampai 60 detik baseline ini lebih akurat daripada model
  (hasil evaluasi di ml/results), jadi tampilkan keduanya dan jangan sembunyikan baseline.
- `rf_min` dan `baseline_min` = saldo dibagi daya rata rata prediksi, dipotong di `cap_min` (`*_capped` true berarti
  "lebih dari `cap_min` menit"). `cap_min` mengikuti model, bukan konfigurasi server.
- `warnings` terisi bila `source` data berbeda dari `trained_on`.

## Tabel database (SQLite)

| Tabel         | Isi                                                                             |
| ------------- | ------------------------------------------------------------------------------- |
| `telemetry`   | Semua paket mentah, unik per `device_id, boot_id, seq`                          |
| `ledger`      | Energi per paket (`delta_wh`), penanda celah (`gap`) dan alasannya              |
| `device_last` | Sampel terakhir tiap node, dipakai untuk integrasi berikutnya dan status online |
| `account`     | Satu baris: saldo, kuota acuan, overshoot, lockout                              |
| `topups`      | Riwayat top-up                                                                  |
| `commands`    | Perintah OFF saat saldo nol (status awal `requested`, dilacak per node)         |
| `alerts`      | Peringatan saldo rendah, saldo habis, top-up                                    |

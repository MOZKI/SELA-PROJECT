# SELA Backend

FastAPI + SQLite. Jalankan di laptop dulu, deploy ke server paling akhir.

## 1. Setup di laptop

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Buka `.env`, isi `SELA_API_KEY` dengan string acak panjang. Cara membuat:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

## 2. Jalankan tes

```bash
python -m pytest -q
```

Semua harus hijau sebelum lanjut.

## 3. Jalankan server lokal

```bash
set -a; source .env; set +a
uvicorn app.main:app --reload
```

Coba dari terminal lain (ganti KUNCI dengan isi `.env`):

```bash
curl -s localhost:8000/health

curl -s -X POST localhost:8000/telemetry -H "X-API-Key: $SELA_API_KEY" -H "Content-Type: application/json" -d '{"device_id":"sela-node-a","boot_id":"b1","seq":0,"ts":1000,"source":"synthetic","relay_on":true,"sensor_ok":true,"power":10}'

curl -s localhost:8000/state -H "X-API-Key: $SELA_API_KEY"
```

Dokumentasi interaktif otomatis ada di http://localhost:8000/docs

## 4. Docker Compose (masih di laptop)

```bash
docker compose up --build
```

Database tersimpan di folder `data/` sehingga tetap ada setelah container restart.

## 5. Deploy ke server

1. Salin folder ini ke server (git clone dari repo, tanpa `.env`).
2. Di server, buat `.env` sendiri dengan API key baru.
3. `docker compose up -d --build`
4. Di Security Group, buka port 8000 hanya untuk IP lu.
5. Tes dari laptop: `curl http://IP_SERVER:8000/health`

## 6. Model ML untuk `GET /predictions`

Model dilatih di laptop, bukan di server (t3 mudah kehabisan tenaga). Server hanya memuat file `.joblib`.

1. Latih dan simpan dari folder induk repo (`--save-variant rf_total` wajib; defaultnya varian dengan fitur waktu,
   yang ditolak server). `--cap-min` menentukan batas waktu habis yang dilayani, pakai konfigurasi yang
   hasil evaluasinya informatif (bukan 5 Wh/30 menit):
   ```bash
   python3 ml/train_eval.py --data ml/data/real_20261127T034242Z.csv --source real --train s1,s2b --test s3 \
     --balance-wh 2 --cap-min 15 --tag real_2wh15 --save-model backend/data/model_rf_total.joblib --save-variant rf_total
   ```
2. Samakan versi library server dengan laptop (model joblib peka versi scikit-learn). Dari venv yang dipakai melatih:
   ```bash
   python3 -c "import numpy, sklearn, joblib; print(f'numpy=={numpy.__version__}\nscikit-learn=={sklearn.__version__}\njoblib=={joblib.__version__}')"
   ```
   Ganti tiga baris `numpy`, `scikit-learn`, `joblib` di `requirements.txt` dengan keluarannya.
3. Salin `backend/data/model_rf_total.joblib` ke folder `data/` di server (volume `/data` di Docker), lalu
   `docker compose up -d --build`. Cek log: `[predict] model siap: rf_total`.
4. Pelatihan ulang: ulangi langkah 1 dan salin file baru. Server memuat ulang otomatis tanpa restart.

`*.joblib` tidak ada di `.gitignore` bawaan; putuskan sendiri apakah model (sekitar 6 MB) ikut di-commit.


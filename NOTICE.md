# NOTICE: komponen pihak ketiga

CCTV AI Kit memakai komponen di bawah ini tanpa mengubah isinya. Lisensi tiap komponen tetap milik pembuatnya
masing-masing. Daftar ini dijaga oleh tes (`tests/test_notice.py`), jadi komponen baru wajib ditambahkan di sini.

## Diunduh saat `python -m cctvai pasang`

| Komponen | Kegunaan | Lisensi | Sumber |
|---|---|---|---|
| MediaMTX v1.22.1 | Meneruskan siaran kamera di dalam komputer | MIT | https://github.com/bluenviron/mediamtx |
| Model YOLOX-Tiny dan YOLOX-S (ONNX) | Mengenali orang, kendaraan, dan hewan | Apache-2.0, (c) Megvii Inc. | https://github.com/Megvii-BaseDetection/YOLOX |

Berkasnya diunduh dari halaman rilis resmi masing-masing dan dicocokkan sidik jarinya (SHA-256) sebelum dipakai.

## Dipasang sendiri oleh pemakai

| Komponen | Kegunaan | Lisensi | Sumber |
|---|---|---|---|
| FFmpeg | Merekam, memeriksa, dan mengubah format siaran | LGPL-2.1 atau GPL, tergantung paket yang dipasang | https://ffmpeg.org |
| Python 3.12 atau lebih baru | Menjalankan kit | PSF-2.0 | https://www.python.org |

## Pustaka Python, dipasang lewat `python -m pip install -r requirements.txt`

| Pustaka | Kegunaan | Lisensi |
|---|---|---|
| python-telegram-bot | Mengirim klip dan pesan ke Telegram | LGPL-3.0-only |
| APScheduler | Penjadwal pesan rutin bot (ikut terpasang lewat ekstra job-queue python-telegram-bot) | MIT |
| httpx | Sambungan HTTP ke kamera (ONVIF), unduhan alat, dan dashboard | BSD-3-Clause |
| numpy | Mengolah gambar dan keluaran model | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| onnxruntime | Menjalankan model deteksi di prosesor | MIT |
| pillow | Mengubah ukuran gambar dan menggambar kotak deteksi | MIT-CMU |
| fastapi | Halaman dashboard | MIT |
| uvicorn | Server untuk halaman dashboard | BSD-3-Clause |
| pytest | Hanya untuk menjalankan tes (`requirements-dev.txt`) | MIT |

Pustaka turunan yang ikut terpasang otomatis (misalnya starlette, pydantic, anyio, h11, certifi, dan tzlocal) memakai
lisensinya masing-masing.

## Video contoh (`contoh/video-contoh.mp4`)

Video contoh 45 detik disusun dari pola uji buatan FFmpeg dan potongan dua rekaman yang dilepas pembuatnya ke
domain publik (CC0 1.0). Potongan itu dikecilkan lalu dibesarkan lagi supaya wajah dan pelat nomor tidak terbaca.

| Bagian | Judul di Wikimedia Commons | Pembuat | Lisensi | Halaman sumber |
|---|---|---|---|---|
| Detik 12 sampai 23 | 20260720 183051 Xuetian Road Level Crossing | Saimmx | CC0 1.0 | https://commons.wikimedia.org/wiki/File:20260720_183051_Xuetian_Road_Level_Crossing.webm |
| Detik 35 sampai 45 | Queen Victoria Street (Fremantle Traffic Bridge) south | Evad37 | CC0 1.0 | https://commons.wikimedia.org/wiki/File:Queen_Victoria_Street_(Fremantle_Traffic_Bridge)_south.ogv |

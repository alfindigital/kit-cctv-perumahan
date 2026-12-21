# Kit CCTV Perumahan

Program Python untuk memeriksa kamera CCTV IP, merekam klip, mendeteksi orang, kendaraan, dan hewan dengan model AI di komputer sendiri, lalu mengirim alarm, klip, dan rekap harian ke Telegram. Cocok untuk dicoba di rumah atau lingkungan perumahan.

Kode ini terbuka (MIT). Mau belajar pemasangan dan penyetelannya dari nol, ada kursusnya: <https://kursuscctv.pages.dev>

## Fitur

- `cek`: cari kamera di jaringan, uji siaran RTSP/ONVIF, cetak laporan dan potongan pengaturan.
- `rekam`: rekam semua kamera per klip dan kirim ke Telegram.
- `deteksi`: deteksi orang, mobil, motor, dan hewan dengan model YOLOX (ONNX) di prosesor, tanpa cloud.
- `jalan`: rekam, deteksi, alarm berfoto, rekap harian (teks dan video), dashboard, dan bot Telegram sekaligus.
- `dashboard`: halaman web untuk tayangan langsung, kejadian hari ini, dan tombol gerak kamera (PTZ via ONVIF).
- `tiruan`: kamera tiruan dari video contoh, untuk latihan tanpa kamera.
- `ukur`: ukur kecepatan deteksi di komputer Anda.

Daftar lengkap: `python -m cctvai --help`.

## Menjalankan di komputer sendiri

Butuh Python 3.12 atau lebih baru dan FFmpeg (dipasang sendiri, lihat [NOTICE.md](NOTICE.md)).

```
python -m pip install -r requirements.txt
python -m cctvai pasang        # unduh MediaMTX dan model deteksi, cocokkan sidik jari SHA-256
copy contoh\pengaturan.contoh.ini pengaturan.ini    # di Linux/macOS: cp contoh/pengaturan.contoh.ini pengaturan.ini
```

Isi `pengaturan.ini` (token bot Telegram, ID chat, kamera), lalu:

```
python -m cctvai tiruan        # latihan tanpa kamera, di jendela terpisah
python -m cctvai cek --ip ALAMAT-KAMERA --simpan
python -m cctvai jalan
```

Alamat, nama pengguna, dan kata sandi di `contoh/pengaturan.contoh.ini` hanyalah contoh. `pengaturan.ini` dan folder `data/` sudah masuk `.gitignore`: jangan pernah di-commit.

## Menjalankan tes

```
python -m pip install -r requirements-dev.txt
python -m pytest -q
python -m pytest -q -m integrasi   # opsional: butuh FFmpeg dan MediaMTX sungguhan
```

## Privasi dan izin merekam

Merekam orang di area umum atau bersama (jalan perumahan, pos satpam, lorong, parkiran) menyangkut data pribadi warga dan tamu.

- Minta persetujuan pengurus lingkungan dan warga terdampak sebelum memasang. Pasang tanda pemberitahuan CCTV yang terlihat.
- Arahkan kamera ke area yang memang perlu. Jangan merekam ke dalam rumah, kamar mandi, atau halaman tetangga.
- Batasi siapa yang bisa melihat klip dan atur lama simpan (`simpan_lokal_jam`). Hapus rekaman yang tidak lagi perlu.
- Jangan menyebar klip yang memperlihatkan orang ke media sosial atau grup umum.
- Aturan hukum berbeda di tiap wilayah. Anda bertanggung jawab memastikan pemakaian sesuai aturan setempat.

Repositori ini tidak memuat rekaman, foto, alamat kamera, atau kata sandi sungguhan. `contoh/video-contoh.mp4` disusun dari pola uji dan potongan video CC0 yang dikecilkan hingga wajah dan pelat nomor tidak terbaca (rincian di [NOTICE.md](NOTICE.md)).

## Keterbatasan

- Dashboard hanya memakai satu kata sandi bersama, tidak ada login per pengguna dan tidak ada pembagian hak akses. Biarkan `buka_ke_lan = tidak` kecuali Anda paham risikonya, dan jangan buka ke internet.
- Pengujian kamera sungguhan hanya dengan satu merek (Bardi). Pola alamat merek lain (misalnya V380, Tapo) berasal dari sumber publik dan belum diuji di perangkat nyata.
- Gerak kamera (PTZ) lewat ONVIF diuji pada satu kamera dan belum terbukti mengubah gambar.
- Perintah `pasang` baru mendukung Windows 64-bit. Di sistem lain, MediaMTX dan model diunduh dan dipasang manual.
- Deteksi berjalan di prosesor dan hanya mengenali kelas bawaan model. Tidak ada pengenalan wajah dan tidak ada pengenalan pelat nomor.
- Notifikasi hanya lewat Telegram.
- Tanpa jaminan akurasi: alarm bisa meleset (kelewat atau salah tangkap). Jangan jadikan satu-satunya sistem keamanan.

## Lisensi

MIT, lihat [LICENSE](LICENSE). Komponen pihak ketiga dan lisensinya ada di [NOTICE.md](NOTICE.md).

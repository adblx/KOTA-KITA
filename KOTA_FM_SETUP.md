# KOTA FM

Bot radio Discord mandiri. Tidak diimpor oleh `main.py` dan tidak mengubah lifecycle empat bot KOTA KITA.

## Menjalankan

1. Gunakan dependency yang sudah ada di `requirements.txt` (discord.py, PyNaCl, python-dotenv).
2. Pastikan FFmpeg tersedia di environment hosting dan perintah `ffmpeg` bisa dipanggil.
3. Tambahkan variabel dari `kota_fm.env.example` ke Environment Variables hosting.
4. Isi `KOTA_FM_TOKEN` dengan token bot KOTA FM.
5. Isi URL stream untuk saluran yang sudah diuji dan mendapat izin relay.
6. Startup command: `python kota_fm_bot.py`.

## Izin Discord

Bot membutuhkan scope `bot` dan `applications.commands`, dengan permission:
- View Channels
- Send Messages
- Embed Links
- Connect
- Speak

## Cara menggunakan

1. Masuk ke Voice Channel.
2. Jalankan `/radio` di channel teks.
3. Tekan tombol saluran.
4. Gunakan Pause, Resume, Vol −, Vol +, atau Stop & Leave.

## Batasan MVP

- Satu koneksi radio aktif per server Discord; semua pendengar di server itu mendengar saluran yang sama.
- KOTA HITS, KOTA INDONESIA, dan KOTA NOSTALGIA belum diaktifkan sampai URL streaming dan izin relay dikonfirmasi.
- Tombol panel tetap terdaftar setelah restart, tetapi koneksi Voice Channel tidak otomatis dipulihkan. Jalankan `/radio` lagi.
- FFmpeg harus tersedia di hosting. PyNaCl sudah tercantum di requirements proyek.
- URL stream harus berupa endpoint audio langsung, bukan halaman web pemutar radio.

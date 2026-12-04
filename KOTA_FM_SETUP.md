# KOTA FM

KOTA FM berjalan sebagai bot kelima di dalam service Wispbyte KOTA KITA. Kode, token, koneksi Discord, dan supervisornya tetap terpisah dari empat bot lain. Jika KOTA FM gagal, supervisor hanya mencoba ulang KOTA FM.

## Menjalankan

1. Gunakan dependency yang sudah ada di `requirements.txt` (discord.py, PyNaCl, python-dotenv).
2. Pastikan FFmpeg tersedia di environment hosting dan perintah `ffmpeg` bisa dipanggil.
3. Gunakan `env.example` sebagai daftar environment utama proyek, lalu tambahkan variabel KOTA FM ke Environment Variables hosting.
4. Isi `KOTA_FM_TOKEN` dengan token bot KOTA FM.
5. Isi URL stream untuk saluran yang sudah diuji dan mendapat izin relay.
6. Jalankan service menggunakan startup command KOTA KITA yang sudah ada: `python main.py`. Jangan buat service kedua dan jangan mengganti startup command menjadi `python kota_fm_bot.py`.
7. Jika Telegram Monitor/Healthchecks.io dipakai, buat satu check Healthchecks baru khusus KOTA FM dan isi `HEALTHCHECKS_PING_KOTAFM_URL` dengan Ping URL unik. Monitor sekarang mengawasi kelima bot.

## Izin Discord

Bot membutuhkan scope `bot`, dengan permission:
- View Channels
- Send Messages (termasuk izin mengirim pesan di Voice Channel)
- Read Message History (untuk membersihkan panel lama setelah restart)
- Embed Links
- Connect
- Speak

## Cara menggunakan

1. Member masuk ke Voice Channel khusus dengan ID `1578255816929312859`.
2. KOTA FM otomatis masuk dan mengirim panel ke chat bawaan Voice Channel tersebut.
3. Pilih saluran melalui tombol panel.
4. Gunakan Pause, Resume, Vol −, Vol +, atau Stop Radio.
5. Saat semua member keluar, KOTA FM menunggu 60 detik. Jika tetap kosong, bot keluar dan panel dihapus.
6. Setelah keluar, bot cooldown selama 2 menit. Jika ada member masuk saat cooldown, bot mengirim sisa waktu tunggu di chat Voice Channel dan masuk otomatis setelah cooldown berakhir jika masih ada member di sana.

Bot hanya akan masuk ke Voice Channel dengan ID tersebut. Tidak diperlukan ID channel teks terpisah.

## Batasan MVP

- Satu koneksi radio aktif per server Discord; semua pendengar di server itu mendengar saluran yang sama.
- KOTA HITS, KOTA INDONESIA, dan KOTA NOSTALGIA belum diaktifkan sampai URL streaming dan izin relay dikonfirmasi.
- Timer idle dan cooldown disimpan di memori proses. Jika bot restart, timer yang sedang berjalan akan dimulai ulang dari kondisi awal.
- FFmpeg harus tersedia di hosting. PyNaCl sudah tercantum di requirements proyek.
- URL stream harus berupa endpoint audio langsung, bukan halaman web pemutar radio.

## Testing KOTA FM only

Untuk menguji KOTA FM tanpa membuat empat bot lain login, set environment sementara: `TEST_MODE=true` dan `TEST_BOTS=kotafm`. KOTA FM sekarang termasuk dalam pemilihan bot terisolasi. Setelah pengujian, kembalikan `TEST_MODE=false` (atau hapus variabel tersebut) agar kelima bot berjalan normal.

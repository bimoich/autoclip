# Prompt siap tempel — Rotasi slot + override per clip di Smart Batch Schedule AutoClip

Tempel blok di bawah ini ke Antigravity / coding agent yang membuka fork AutoClip lo.
Ini implementasi minimalnya saja (bukan antrean lintas project/global queue).

---

```text
Implementasikan fitur rotasi slot + override jadwal per clip pada Smart Batch Schedule di fork AutoClip ini.

KONTEKS
- Upstream: zhouxiaoka/autoclip. Fork ini punya kustomisasi yang TIDAK boleh regresi: konektor YouTube Data API v3 dan custom description. Jangan ubah perilaku keduanya.
- Masalah sekarang: batch dari satu video utama tersebar satu clip per hari terpilih, semuanya di jam yang sama. Saya mau jamnya berotasi antar-slot, dan clip tertentu tetap bisa digeser manual.
- Sudah dicek terhadap upstream main commit fbd7c616 (23 Des 2026): perhitungan slot seluruhnya di frontend, dan backend sudah menerima scheduled_date + timezone terpisah per item. Jadi fitur ini frontend-only. JANGAN ubah API, schema, atau database. Kalau ternyata fork ini sudah divergen dari upstream di area publish, laporkan divergensinya dulu sebelum mengubah pendekatan.

FILE YANG RELEVAN (verifikasi dulu, jangan percaya buta)
- frontend/src/features/publish/BatchScheduleDrawer.tsx — komponen drawer, helper lokal nextMatchingSlots(startRaw, weekdays, count), scheduleSlots, handleSubmit, preflight.
- frontend/src/features/publish/publishHelpers.ts — defaultWhen() (besok 09.00 lokal) dan formatDateTime.
- frontend/src/publish/publishRecordsApi.ts — BatchScheduleItemInput dan publishRecordsApi.batchSchedule(items) ke POST /publish/batch-schedule. Payload per item sudah membawa scheduled_date dan timezone sendiri; handleSubmit seharusnya tidak perlu diubah.
- frontend/src/features/publish/publishCapabilities.ts — validateSchedule, PLATFORM_CAPS, scheduleIssueLabel untuk preflight.
- Backend (hanya untuk dibaca, jangan diubah): backend/api/v1/publish_records.py, backend/services/publish_records.py, backend/services/publish_capabilities.py.

YANG HARUS DIBANGUN
1. Mode jadwal di BatchScheduleDrawer: "fixed" (perilaku sekarang, jadi default agar tidak ada perubahan diam-diam) dan "rotating".
2. Daftar slot jam untuk mode rotating, default: 07:00, 10:00, 12:30, 15:30, 18:30, 21:00 (waktu lokal browser). Slot bisa diedit user (ubah jam, tambah, hapus; minimal satu slot). Validasi format HH:MM dan tolak slot duplikat dengan pesan yang jelas.
3. Pilihan starting slot / offset: user memilih slot mana yang dipakai clip pertama (dropdown berisi daftar slot). Ini yang membuat enam batch dari enam sumber bisa diberi offset berbeda 0-5.
4. Generator slot: pindahkan/ekspor logika nextMatchingSlots ke publishHelpers.ts sebagai fungsi murni yang bisa di-unit-test. Semantiknya:
   - Tanggal mengikuti hari terpilih (selectedWeekdays) berikutnya seperti sekarang, mulai dari tanggal startAt.
   - Di mode fixed: semua clip memakai jam dari startAt, persis perilaku sekarang.
   - Di mode rotating: clip ke-k (k mulai 0, urutan sesuai urutan clip terpilih) memakai jam slotTimes[(offset + k) % slotTimes.length] pada tanggal hari terpilihnya. Detik dan milidetik nol.
   - Rotasi maju per clip yang mendapat slot, BUKAN per hari kalender. Kalau weekday tertentu tidak dipilih, clip berikutnya memakai slot rotasi berikutnya pada hari terpilih berikutnya.
   - startAt di mode rotating hanya menyumbang tanggal mulai; jamnya diabaikan untuk clip (tapi tetap dipakai di mode fixed).
5. Override per clip: di daftar preview slot, tiap clip punya input datetime-local sendiri plus tombol reset ke otomatis.
   - Override disimpan dengan key stabil output_variant_id ?? clip_id, bukan index array, supaya tidak tertukar saat urutan berubah.
   - Override menang atas hasil fixed/rotating. Mengubah start, weekdays, mode, slot, atau offset me-regenerate slot dasar tapi TIDAK menghapus override yang sudah ada. Reset menghapus override clip itu saja.
   - Override yang tidak valid / sudah lewat ditandai inline di baris clip tersebut dan memblokir submit.
6. Preflight diperbaiki: periksa SEMUA slot efektif (setelah override) x semua platform terpilih dengan validateSchedule, bukan hanya slot pertama dan terakhir seperti sekarang. Pesan error harus menyebut clip mana yang bermasalah. Ini wajib: dengan jam berbeda-beda, clip tengah bisa melanggar lead time walau clip pertama dan terakhir aman.
7. Kebijakan slot yang sudah lewat: BLOKIR lewat preflight dengan pesan yang menyebut clipnya. Jangan diam-diam menggeser tanggal, melewati slot, atau mengubah urutan rotasi.
8. Peringatan visibility: kalau jadwal masa depan dibuat dengan visibility "Only me"/private, tampilkan peringatan yang terlihat (bukan blokir) bahwa clip tidak akan auto-public, supaya tidak terkirim diam-diam sebagai private padahal maksudnya publish terjadwal. Reserve private yang disengaja tetap boleh lanjut.
9. i18n: semua string UI baru masuk ke file locale yang ada (minimal en dan zh, ikuti aturan paritas di frontend/tests/i18n.test.cjs). Jangan hardcode string di komponen.
10. Timezone tidak berubah: tetap kirim scheduled_date sebagai ISO UTC instant (toISOString) dan timezone IANA browser yang sama untuk semua item. Jangan tambah pilihan timezone per clip.

DI LUAR SCOPE (jangan dikerjakan)
- Antrean lintas project / global publish queue, drag-and-drop Publish Calendar, reserve management, rollover otomatis.
- Perubahan backend, API, schema, database.
- Mengubah konektor YouTube Data API v3 dan custom description.
- Commit atau push. Berhenti di working tree dan laporkan diff-nya.

TEST YANG HARUS ADA / LULUS
- Unit test generator slot (di publishHelpers): rotasi wrap-around (7 clip, 6 slot), offset bukan nol (mis. offset 3 -> clip pertama 15:30), filter weekday dengan rotasi (rotasi maju per clip, bukan per hari), batas bulan dan tahun, start tidak valid / weekdays kosong, mode fixed tidak berubah dari perilaku lama.
- Test komponen/override: override hanya mengganti clip itu, override bertahan saat start/weekdays/mode berubah, reset mengembalikan slot otomatis, payload submit membawa scheduled_date dan timezone yang benar per item.
- Test preflight: slot tengah yang melanggar lead time memblokir submit dan menyebut clipnya.
- Jalankan test frontend yang relevan (termasuk frontend/tests/publish-composer-batch.test.cjs dan i18n) dan laporkan hasilnya apa adanya. Kalau ada test yang gagal sebelum perubahan saya (pre-existing), sebutkan terpisah, jangan diam-diam memperbaikinya di luar scope.

LAPORAN AKHIR KE SAYA
- Daftar file yang diubah dan ringkasan perubahan per file.
- Hasil test yang dijalankan (perintah + lulus/gagal).
- Langkah tes manual singkat: buat batch 8 clip mode rotating offset 0, cek preview jamnya berurutan 07:00, 10:00, 12:30, 15:30, 18:30, 21:00, lalu balik 07:00, 10:00 di hari-hari terpilih berikutnya; override satu clip, pastikan hanya clip itu yang berubah; coba override ke waktu lewat, pastikan submit terblokir.
- Apa pun yang divergen dari asumsi upstream di atas.
```

---

## Cara pakai operasional setelah fiturnya jadi

- Enam video sumber, enam clip utama per sumber. Sisa 2–3 clip bagus per sumber jangan ikut batch — simpan sebagai reserve/private.
- Buat enam batch, satu per sumber, semuanya mode **rotating** dengan slot yang sama (07.00, 10.00, 12.30, 15.30, 18.30, 21.00 WIB) tapi **starting slot berbeda**: sumber A mulai 07.00, B mulai 10.00, C mulai 12.30, D mulai 15.30, E mulai 18.30, F mulai 21.00.
- Hasilnya tiap hari keenam slot terisi sumber berbeda, dan dalam enam hari tiap sumber pernah masuk semua slot — data jam publish jadi bisa dibaca tanpa tercampur kualitas sumber.
- Pastikan visibility **Public** untuk batch terjadwal. Private/Only me cuma buat reserve.
- Clip yang mau dimajukan karena tren: pakai override per clip, dan tandai sebagai pengecualian — jangan ikut disimpulkan ke tes slot.
- Evaluasi setelah 48 jam pakai median views per slot, viewed vs swiped away, average percentage viewed, share, dan subscriber per 1.000 views. Satu clip viral bukan bukti slotnya bagus.

Spec lengkap (termasuk versi antrean lintas project kalau nanti mau naik kelas): `workspace/your_files/autoclip-publish-queue-rotation-spec.md`

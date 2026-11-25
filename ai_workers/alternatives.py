
from __future__ import annotations

import json
import logging
import re
from typing import Any

from .approval import submit_approval
from .config import Settings
from .database import Database
from .local_model import OllamaClient
from .inference import InferenceClient


STOP_PHRASES = (
    "batalkan semua",
    "jangan cari alternatif",
    "hentikan saja",
    "stop total",
    "tidak usah dilanjutkan",
)


class AlternativeService:
    """Create alternative proposals after an owner rejects a task."""

    def __init__(
        self,
        bot,
        db: Database,
        settings: Settings,
    ):
        self.bot = bot
        self.db = db
        self.settings = settings
        self.model = OllamaClient(settings)
        self.remote_model = InferenceClient()

    async def on_rejected(
        self,
        interaction,
        approval_id: str,
        reason: str,
    ) -> None:
        row = self.db.get_approval(approval_id)

        if not row:
            await self._notify(
                interaction,
                "Data pengajuan tidak ditemukan.",
            )
            return

        reason = (reason or "").strip()

        if len(reason) < 3:
            self.db.audit(
                str(interaction.user.id),
                "ALTERNATIVE_SKIPPED_NO_REASON",
                row["task_id"],
                approval_id,
            )
            await self._notify(
                interaction,
                "Alasan penolakan terlalu singkat. Jelaskan alasanmu terlebih dahulu.",
            )
            return

        lowered = reason.casefold()

        if any(phrase in lowered for phrase in STOP_PHRASES):
            self.db.audit(
                str(interaction.user.id),
                "ALTERNATIVE_HALTED_BY_OWNER",
                row["task_id"],
                approval_id,
                {"reason": reason},
            )
            await self._notify(
                interaction,
                "AI menghentikan alur alternatif sesuai alasan penolakanmu.",
            )
            return

        if self.settings.alternative_max_attempts <= 0:
            await self._notify(
                interaction,
                "Pencarian alternatif otomatis dinonaktifkan oleh konfigurasi.",
            )
            return

        lineage_count = self.db.count_task_lineage(row["task_id"])
        attempts_used = max(0, lineage_count - 1)

        if attempts_used >= self.settings.alternative_max_attempts:
            self.db.audit(
                "system",
                "ALTERNATIVE_LIMIT_REACHED",
                row["task_id"],
                approval_id,
                {"attempts": attempts_used},
            )
            await self._notify(
                interaction,
                f"Batas {self.settings.alternative_max_attempts} alternatif "
                "tercapai. Aku berhenti agar tidak membuat loop tanpa akhir.",
            )
            return

        attempt = attempts_used + 1

        # 1. Buat alternatif dengan AI.
        try:
            title, description, method, deliverable_type = await self._draft_alternative(
                title=row["title"],
                description=row["description"],
                reason=reason,
                attempt=attempt,
            )

        # 2. Jika AI gagal, gunakan fallback lokal.
        except Exception as exc:
            logging.exception(
                "Gagal membuat alternatif dengan AI. Menggunakan fallback."
            )

            title, description = self._fallback(
                title=row["title"],
                description=row["description"],
                reason=reason,
                attempt=attempt,
            )

            method = f"fallback:{type(exc).__name__}"
            deliverable_type = "TEXT_PUBLICATION"

        # 3. Ajukan alternatif untuk persetujuan Owner.
        # Format publikasi ditetapkan eksplisit oleh generator alternatif; fallback
        # lokal tetap berupa satu pesan teks.
        if (
            row["worker"] == "AI Manager Proposal"
            and "PUBLISH_COMMUNITY_CONTENT" in str(row["description"] or "")
        ):
            description = re.sub(
                r"(?m)^DELIVERABLE_TYPE=.*$",
                "",
                str(description or ""),
            ).strip()
            description = (
                "PUBLISH_COMMUNITY_CONTENT\n"
                f"DELIVERABLE_TYPE={deliverable_type}\n"
                + description
            )

        try:
            new_task_id, new_approval_id = await submit_approval(
                self.bot,
                self.db,
                self.settings,
                title=title,
                description=description,
                worker=row["worker"],
                requested_by="ai_alternative_engine",
                parent_task_id=row["task_id"],
                on_rejected=self.on_rejected,
            )

            self.db.audit(
                "system",
                "ALTERNATIVE_SUBMITTED",
                new_task_id,
                new_approval_id,
                {
                    "parent_task_id": row["task_id"],
                    "rejected_approval_id": approval_id,
                    "reason": reason,
                    "method": method,
                    "attempt": attempt,
                },
            )

            await self._notify(
                interaction,
                f"Penolakan dicatat. Alternatif #{attempt} sudah diajukan "
                f"untuk ditinjau. Metode: {method}.",
            )

        except Exception as exc:
            logging.exception(
                "Gagal mengirim pengajuan alternatif."
            )

            try:
                self.db.audit(
                    "system",
                    "ALTERNATIVE_SUBMISSION_FAILED",
                    row["task_id"],
                    approval_id,
                    {"error": type(exc).__name__},
                )
            except Exception:
                logging.exception(
                    "Gagal mencatat audit kegagalan alternatif."
                )

            await self._notify(
                interaction,
                "Pengajuan alternatif gagal dikirim. Periksa log dan "
                "channel approval.",
            )

    async def _draft_alternative(
        self,
        title: str,
        description: str,
        reason: str,
        attempt: int,
    ) -> tuple[str, str, str, str]:

        
        system = (
            "Kamu adalah AI perencana alternatif untuk komunitas Discord. "
            "Tugasmu membuat satu alternatif rencana berdasarkan pengajuan yang "
            "ditolak dan alasan penolakan Owner.\n\n"

            "ATURAN WAJIB:\n"
            "1. Pahami alasan penolakan Owner dan atasi masalah tersebut secara nyata.\n"
            "2. Jangan mengarang tanggal, jam, jadwal, jumlah anggota, biaya, "
            "data, atau informasi yang tidak tersedia dalam konteks.\n"
            "3. Jika jadwal bentrok, jangan menentukan jadwal pengganti. "
            "Ajukan beberapa pilihan waktu untuk dipilih Owner terlebih dahulu.\n"
            "4. Jika informasi penting belum tersedia, tuliskan bahwa informasi "
            "tersebut masih perlu dikonfirmasi.\n"
            "5. Jangan menganggap usulan sudah disetujui atau dilaksanakan.\n"
            "6. Jangan membuat event, mengirim DM, mengirim pengumuman, "
            "atau mengubah server. Kamu hanya menyusun proposal.\n"
            "7. Alternatif harus benar-benar menjawab alasan penolakan, "
            "bukan sekadar mengganti judul atau kalimat.\n"
            "8. Sertakan tujuan, perubahan alternatif, risiko/biaya, "
            "dan keputusan yang masih dibutuhkan dari Owner.\n"
            "9. Isi deliverable_type dengan NATIVE_POLL hanya jika alternatif "
            "benar-benar berupa polling Discord dengan pilihan jawaban tetap; "
            "selain itu TEXT_PUBLICATION.\n\n"

            "Jawab hanya dengan JSON valid tanpa Markdown, menggunakan format:\n"
            '{"title":"Judul alternatif","description":"Deskripsi alternatif",'
            '"deliverable_type":"NATIVE_POLL atau TEXT_PUBLICATION"}'
        )


        prompt = json.dumps(
            {
                "rejected_title": title,
                "rejected_plan": description,
                "owner_rejection_reason": reason,
                "alternative_number": attempt,
                "required_json_format": {
                    "title": "Judul alternatif",
                    "description": (
                        "Tujuan, perubahan, risiko/biaya, "
                        "dan hal yang perlu disetujui Owner"
                    ),
                },
            },
            ensure_ascii=False,
        )

        from . import config as runtime_config

        if not runtime_config.INFERENCE_BASE_URL:
            raise RuntimeError("Gemini INFERENCE_BASE_URL belum dikonfigurasi.")

        if not runtime_config.INFERENCE_MODEL:
            raise RuntimeError("Gemini INFERENCE_MODEL belum dikonfigurasi.")

        if not runtime_config.INFERENCE_API_KEY:
            raise RuntimeError("Gemini INFERENCE_API_KEY belum dikonfigurasi.")

        logging.info(
            "Mengirim alternatif ke Gemini: model=%s",
            runtime_config.INFERENCE_MODEL,
        )

        raw = await self.remote_model.chat(system, prompt)
        method = "gemini"

        # Pastikan respons berupa teks.
        if not isinstance(raw, str):
            raise ValueError(
                f"Respons AI bukan string: {type(raw).__name__}"
            )

        raw = raw.strip()

        # Catat respons secara terbatas untuk diagnosis.
        # Jangan mencatat API key atau header autentikasi.
        logging.info(
            "Respons alternatif AI: method=%s, length=%d, preview=%r",
            method,
            len(raw),
            raw[:500],
        )

        if not raw:
            raise ValueError(
                "Model mengembalikan respons kosong"
            )

        # Hapus pembungkus Markdown bila ada.
        raw = re.sub(
            r"^\s*```(?:json)?\s*",
            "",
            raw,
            count=1,
            flags=re.IGNORECASE,
        )
        raw = re.sub(
            r"\s*```\s*$",
            "",
            raw,
            count=1,
        ).strip()

        # Coba membaca seluruh respons sebagai JSON terlebih dahulu.
        data: dict[str, Any] | None = None

        try:
            parsed = json.loads(raw)

            if isinstance(parsed, dict):
                data = parsed
            else:
                raise ValueError(
                    "JSON respons AI bukan objek"
                )

        except json.JSONDecodeError:
            # Jika ada teks tambahan, coba ambil objek JSON pertama.
            match = re.search(
                r"\{.*\}",
                raw,
                flags=re.DOTALL,
            )

            if not match:
                logging.error(
                    "Respons AI tidak mengandung objek JSON. "
                    "Preview=%r",
                    raw[:1000],
                )
                raise ValueError(
                    "Model tidak mengembalikan JSON valid"
                )

            try:
                parsed = json.loads(match.group(0))

                if not isinstance(parsed, dict):
                    raise ValueError(
                        "JSON hasil ekstraksi bukan objek"
                    )

                data = parsed

            except json.JSONDecodeError as exc:
                logging.error(
                    "JSON hasil ekstraksi tidak valid: %s; preview=%r",
                    exc,
                    raw[:1000],
                )
                raise ValueError(
                    "JSON respons AI tidak dapat diproses"
                ) from exc

        if data is None:
            raise ValueError(
                "Data alternatif tidak berhasil dibaca"
            )

        new_title = str(
            data.get("title", "")
        ).strip()[:180]

        new_description = str(
            data.get("description", "")
        ).strip()[:3500]
        deliverable_type = (
            "NATIVE_POLL"
            if str(data.get("deliverable_type", "")).upper().strip() == "NATIVE_POLL"
            else "TEXT_PUBLICATION"
        )

        if len(new_title) < 4:
            raise ValueError(
                "Judul alternatif dari model tidak lengkap"
            )

        if len(new_description) < 20:
            raise ValueError(
                "Deskripsi alternatif dari model tidak lengkap"
            )

        return new_title, new_description, method, deliverable_type

    @staticmethod
    def _fallback(
        title: str,
        description: str,
        reason: str,
        attempt: int,
    ) -> tuple[str, str]:

        r = reason.casefold()

        if any(
            keyword in r
            for keyword in (
                "biaya",
                "mahal",
                "budget",
                "uang",
                "bayar",
            )
        ):
            change = (
                "Versi tanpa biaya: gunakan fitur Discord yang sudah "
                "tersedia, tanpa hadiah berbayar atau layanan tambahan."
            )

        elif any(
            keyword in r
            for keyword in (
                "jadwal",
                "waktu",
                "bentrok",
                "tanggal",
                "weekend",
                "akhir pekan",
            )
        ):
            change = (
                "Versi jadwal alternatif: ajukan beberapa pilihan waktu "
                "terlebih dahulu. Jangan mengumumkan tanggal sebelum "
                "Owner menyetujuinya."
            )

        elif any(
            keyword in r
            for keyword in (
                "spam",
                "dm",
                "promosi",
                "mengganggu",
                "massal",
            )
        ):
            change = (
                "Versi non-invasif: ganti DM massal dengan satu "
                "pengumuman yang menunggu persetujuan Owner, atau "
                "konten opt-in di channel yang relevan."
            )

        elif any(
            keyword in r
            for keyword in (
                "risiko",
                "aman",
                "izin",
                "permission",
                "role",
                "channel",
            )
        ):
            change = (
                "Versi risiko rendah: lakukan uji coba terbatas di "
                "channel yang sudah ada, dengan izin minimum dan tanpa "
                "perubahan permanen sebelum disetujui."
            )

        else:
            change = (
                "Versi lingkup lebih kecil: kurangi cakupan, gunakan "
                "sumber daya yang sudah tersedia, lakukan uji coba "
                "terbatas, lalu evaluasi sebelum diperluas."
            )

        new_title = f"Alternatif {attempt}: {title}"[:180]

        new_description = (
            "Rencana awal ditolak oleh Owner. "
            f"Alasan yang dicatat: {reason[:700]}\n\n"
            f"Perubahan alternatif: {change}\n\n"
            f"Tujuan awal: {description[:1000]}\n\n"
            "Batas pelaksanaan: ini hanya usulan. Tidak ada pengumuman, "
            "DM, event, atau perubahan server yang dilakukan sampai Owner "
            "menyetujui pengajuan alternatif ini. Jika alasan penolakan "
            "belum benar-benar teratasi, Owner dapat menolak lagi."
        )

        return new_title, new_description

    @staticmethod
    async def _notify(
        interaction,
        content: str,
    ) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    content,
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    content,
                    ephemeral=True,
                )

        except Exception:
            logging.exception(
                "Gagal mengirim notifikasi Discord"
            )

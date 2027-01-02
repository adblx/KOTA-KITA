
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import types

import discord
from discord.ext import commands, tasks

from .approval import ApprovalView, ManagerProposalApprovalView, submit_approval
from .alternatives import AlternativeService
from .config import Settings
from .database import Database
from .inference import InferenceClient


class ManagerChannelSelectionView(discord.ui.View):
    """Owner-only, paginated destination picker for direct Marketing tasks."""

    PAGE_SIZE = 25

    def __init__(self, cog, guild_id: int, owner_id: int, instruction: str, channels):
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id = int(guild_id)
        self.owner_id = int(owner_id)
        self.instruction = instruction
        self.channels = list(channels)
        self.page = 0
        self.message = None
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        start = self.page * self.PAGE_SIZE
        page_channels = self.channels[start:start + self.PAGE_SIZE]
        options = []
        for channel in page_channels:
            category = getattr(getattr(channel, "category", None), "name", "Tanpa kategori")
            options.append(discord.SelectOption(
                label=f"#{channel.name}"[:100],
                value=str(channel.id),
                description=f"Kategori: {category}"[:100],
            ))

        select = discord.ui.Select(
            placeholder="Pilih kanal tujuan publikasi...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        select.callback = self._select_channel
        self.add_item(select)

        total_pages = (len(self.channels) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
        if total_pages > 1:
            previous = discord.ui.Button(
                label="Sebelumnya", style=discord.ButtonStyle.secondary,
                row=1, disabled=self.page <= 0,
            )
            previous.callback = self._previous_page
            self.add_item(previous)

            next_button = discord.ui.Button(
                label="Berikutnya", style=discord.ButtonStyle.secondary,
                row=1, disabled=self.page >= total_pages - 1,
            )
            next_button.callback = self._next_page
            self.add_item(next_button)

        cancel = discord.ui.Button(
            label="Batal", style=discord.ButtonStyle.danger, row=1,
        )
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Menu ini hanya dapat digunakan oleh Owner.", ephemeral=True
            )
            return False
        if interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                "Menu ini hanya berlaku di server asal.", ephemeral=True
            )
            return False
        return True

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        total_pages = (len(self.channels) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
        self.page = min(total_pages - 1, self.page + 1)
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content="Pemilihan kanal dibatalkan. Tidak ada tugas yang dibuat.",
            view=None,
        )
        self.stop()

    async def _select_channel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        selected_id = int(interaction.data["values"][0])

        # Re-check against Marketing's live cache and effective permissions.
        channel = await self.cog.get_marketing_publish_channel(
            self.guild_id, selected_id
        )
        if channel is None:
            await interaction.followup.send(
                "Kanal tidak lagi tersedia atau izin Bot Marketing berubah. "
                "Buka ulang menu dan pilih kanal yang masih bisa digunakan.",
                ephemeral=True,
            )
            if self.message:
                await self.message.edit(view=None)
            self.stop()
            return

        try:
            task_id = self.cog.create_direct_owner_marketing_task(
                guild_id=self.guild_id,
                owner_id=self.owner_id,
                instruction=self.instruction,
                channel=channel,
            )
        except Exception as exc:
            logging.exception("Gagal membuat tugas Direct Owner Marketing.")
            await interaction.followup.send(
                f"Gagal membuat tugas: {type(exc).__name__}. Belum ada publikasi.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "Instruksi Owner berhasil diteruskan ke antrean Marketing.\n"
            f"Task: `{task_id}`\n"
            f"Kanal tujuan: {channel.mention} (`{channel.id}`)\n"
            "Mode: **Direct Owner — tanpa approval tambahan**\n"
            "Batas: satu pesan teks. Marketing akan memeriksa ulang izin dan "
            "mencegah publikasi duplikat sebelum mengirim.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if self.message:
            await self.message.edit(view=None)
        self.stop()

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


def describe_failure(stage: str, error) -> str:
    """Ringkas penyebab kegagalan Manager untuk Log aplikasi, tanpa membocorkan kunci."""
    failures = getattr(error, "failures", None)
    if failures:
        detail = " | ".join(
            f"{item.get('provider', 'Provider')}: {str(item.get('reason', 'tanpa alasan'))[:500]}"
            for item in failures if isinstance(item, dict)
        )
    elif isinstance(error, BaseException):
        detail = f"{type(error).__name__}: {error}"
    else:
        detail = str(error)
    for name, value in os.environ.items():
        if len(value) >= 8 and any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            detail = detail.replace(value, "[DISEMBUNYIKAN]")
    return f"{stage}. {detail}"


def record_manager_failure(ctx, report_id, stage: str, error) -> None:
    if ctx is not None:
        ctx.failure_recorded = True
    try:
        from control_center_api import _record_diagnostic

        _record_diagnostic(
            "error", "ai_manager", "analisis_laporan", "MANAGER_ANALYSIS_FAILED",
            f"Manager gagal (laporan #{report_id}): {describe_failure(stage, error)}",
        )
    except Exception:
        logging.exception("Penyebab kegagalan Manager tidak bisa disimpan ke log aplikasi.")


class _AutomaticManagerContext:
    """Minimal Context adapter for running the existing Manager analysis from a task."""

    def __init__(self, guild, channel, owner_id: int, report_id: int):
        self.guild = guild
        self.channel = channel
        self.author = discord.Object(id=int(owner_id))
        self.manager_report_id = int(report_id)
        self.manager_auto = True
        self.messages = []

    async def reply(self, content=None, **kwargs):
        kwargs.pop("mention_author", None)
        self.messages.append(str(content or ""))
        return await self.channel.send(content=content, **kwargs)

    async def send(self, content=None, **kwargs):
        kwargs.pop("mention_author", None)
        self.messages.append(str(content or ""))
        return await self.channel.send(content=content, **kwargs)

    @property
    def failed(self) -> bool:
        failure_markers = (
            "analisis manager gagal",
            "gagal membaca database",
            "gagal membaca laporan",
            "proposal gagal dikirim",
            "respons ai tidak valid",
            "format laporan tidak valid",
            "tidak dapat dibaca sebagai json",
            "belum ada laporan marketing",
        )
        combined = "\n".join(self.messages).casefold()
        return any(marker in combined for marker in failure_markers)


class AIWorkerCog(commands.Cog):

    def __init__(
        self,
        bot: commands.Bot,
        settings: Settings,
        db: Database,
    ):
        self.bot = bot
        self.settings = settings
        self.db = db
        self.alternatives = AlternativeService(bot, db, settings)
        self.inference = InferenceClient(role="manager")
        self._auto_processing_reports: set[tuple[str, int]] = set()

    async def cog_load(self) -> None:
        for approval_id in self.db.list_pending_approvals():
            approval_row = self.db.get_approval(approval_id)
            has_marketing_choice = (
                approval_row is not None
                and approval_row["worker"] == "AI Manager Proposal"
                and "<<<MARKETING_ORIGINAL_START>>>" in str(approval_row["description"])
                and "Tidak ada usulan spesifik Marketing yang tercatat"
                    not in str(approval_row["description"])
            )
            view_class = (
                ManagerProposalApprovalView
                if has_marketing_choice
                else ApprovalView
            )
            self.bot.add_view(
                view_class(
                    self.db,
                    self.settings,
                    approval_id,
                    self.alternatives.on_rejected,
                )
            )
        if not self.monitor_marketing_reports.is_running():
            self.monitor_marketing_reports.start()

    async def cog_unload(self) -> None:
        task = self.monitor_marketing_reports.get_task()
        if task is not None:
            self.monitor_marketing_reports.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ==================================================
    # HELPERS
    # ==================================================

    def is_owner(self, ctx: commands.Context) -> bool:
        return ctx.author.id == self.settings.owner_id

    async def owner_only(self, ctx: commands.Context) -> bool:
        if not self.is_owner(ctx):
            await ctx.reply(
                "Perintah ini khusus Owner.",
                mention_author=False,
            )
            return False

        return True

    async def send_long(
        self,
        ctx: commands.Context,
        content: str,
    ) -> None:

        limit = 1800
        chunks = []

        while content:
            if len(content) <= limit:
                chunks.append(content)
                break

            split_at = content.rfind("\n", 0, limit)

            if split_at < 500:
                split_at = limit

            chunks.append(content[:split_at])
            content = content[split_at:].lstrip()

        for index, chunk in enumerate(chunks):
            if index == 0:
                await ctx.reply(
                    chunk,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await ctx.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

    @staticmethod
    def parse_json(raw: str) -> dict:
        raw = raw.strip()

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
        ).strip()

        try:
            data = json.loads(raw)

        except json.JSONDecodeError:
            match = re.search(
                r"\{.*\}",
                raw,
                flags=re.DOTALL,
            )

            if not match:
                raise ValueError(
                    "Respons AI bukan JSON valid."
                )

            data = json.loads(match.group(0))

        if not isinstance(data, dict):
            raise ValueError(
                "Respons AI harus berupa objek JSON."
            )

        return data

    # ==================================================
    # MARKETING DATABASE HELPERS
    # ==================================================

    def get_latest_report(self, guild_id: int):
        with self.db.connect() as con:
            return con.execute(
                """
                SELECT report_id, created_at, report_json
                FROM marketing_reports
                WHERE guild_id = ?
                ORDER BY report_id DESC
                LIMIT 1
                """,
                (str(guild_id),),
            ).fetchone()

    def get_report_by_id(self, guild_id: int, report_id: int):
        with self.db.connect() as con:
            return con.execute(
                """
                SELECT report_id, created_at, report_json
                FROM marketing_reports
                WHERE guild_id = ? AND report_id = ?
                LIMIT 1
                """,
                (str(guild_id), int(report_id)),
            ).fetchone()

    def get_recent_marketing_history(self, limit: int = 12) -> list[dict]:
        """Return recent approved Marketing outcomes for Manager context."""
        with self.db.connect() as con:
            rows = con.execute(
                """
                SELECT t.task_id, t.title, t.description, t.status,
                       t.result, t.created_at, t.updated_at,
                       p.title AS parent_title
                FROM tasks t
                LEFT JOIN tasks p ON p.task_id = t.parent_task_id
                WHERE t.worker = 'Marketing'
                ORDER BY t.updated_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 30)),),
            ).fetchall()
        history = []
        for row in rows:
            item = dict(row)
            item["description"] = str(item.get("description") or "")[:700]
            item["result"] = str(item.get("result") or "")[:900]
            history.append(item)
        return history

    @staticmethod
    def get_marketing_original_proposal_items(report: dict) -> list[dict]:
        """Build a selectable, deduplicated list from every original Marketing source."""
        items: list[dict] = []
        seen: set[str] = set()

        ai_analysis = report.get("ai_analysis")
        if isinstance(ai_analysis, dict):
            priorities = ai_analysis.get("prioritas_tindakan", [])
            if isinstance(priorities, list):
                ranked = sorted(
                    (item for item in priorities[:3] if isinstance(item, dict)),
                    key=lambda item: int(item.get("skor_total", 0)),
                    reverse=True,
                )
                for item in ranked:
                    if not isinstance(item, dict):
                        continue
                    action = str(item.get("tindakan", "")).strip()
                    if not action:
                        continue
                    key = action.casefold()
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append({
                        "source": "Prioritas AI Marketing",
                        "priority": str(item.get("prioritas", "UNASSESSED")),
                        "proposal": action,
                        "context": "",
                        "evidence": "",
                        "goal": str(item.get("tujuan", "")).strip(),
                        "measure": str(item.get("cara_ukur", "")).strip(),
                        "duration": str(item.get("durasi_uji", "")).strip(),
                        "score": int(item.get("skor_total", 0)),
                        "deliverable_type": (
                            "NATIVE_POLL"
                            if str(item.get("deliverable_type", "")).upper().strip() == "NATIVE_POLL"
                            else "TEXT_PUBLICATION"
                        ),
                    })

        return items[:7]

    @staticmethod
    def format_marketing_original_proposals(report: dict) -> str:
        """Render Marketing source recommendations without rewriting their meaning."""
        lines = []
        ai_analysis = report.get("ai_analysis")
        if isinstance(ai_analysis, dict):
            priorities = ai_analysis.get("prioritas_tindakan", [])
            if isinstance(priorities, list):
                for index, item in enumerate(priorities[:3], start=1):
                    if isinstance(item, dict):
                        action = str(item.get("tindakan", "")).strip()
                        if action:
                            lines.append(
                                f"Prioritas AI Marketing {index} [{item.get('skor_total', 0)}/100]: {action}\n"
                                f"Tujuan: {str(item.get('tujuan', '')).strip()}\n"
                                f"Ukuran keberhasilan: {str(item.get('cara_ukur', '')).strip()}\n"
                                f"Durasi uji: {str(item.get('durasi_uji', '')).strip()}"
                            )
            elif ai_analysis.get("isi"):
                lines.append("Analisis teks Marketing (asli): " + str(ai_analysis["isi"]).strip()[:1200])

        return "\n\n".join(lines)[:5000] if lines else (
            "Tidak ada usulan spesifik Marketing yang tercatat dalam laporan ini."
        )

    def get_marketing_execution_capabilities(self, guild: discord.Guild) -> dict:
        """Describe only capabilities confirmed by the current Marketing code."""
        from ai_workers.marketing_settings import publish_channel_id as chosen_channel

        publish_channel_id = chosen_channel()
        if publish_channel_id:
            configuration_source = "pengaturan aplikasi atau MARKETING_PUBLISH_CHANNEL_ID"
        else:
            publish_channel_id = None
            configuration_source = "belum dikonfigurasi; publikasi dinonaktifkan"

        channel = guild.get_channel(publish_channel_id) if publish_channel_id else None

        can_members_reply = False
        channel_name = None
        channel_visible = False
        permission_note = (
            "MARKETING_PUBLISH_CHANNEL_ID belum dikonfigurasi; publikasi dinonaktifkan."
            if not publish_channel_id
            else "Kanal publikasi tidak ditemukan di cache Manager."
        )

        if channel is not None:
            channel_name = getattr(channel, "name", None)
            try:
                everyone_permissions = channel.permissions_for(guild.default_role)
                channel_visible = bool(
                    getattr(everyone_permissions, "view_channel", False)
                )
                can_members_reply = bool(
                    channel_visible
                    and getattr(everyone_permissions, "send_messages", False)
                )
                permission_note = (
                    "Pengecekan berdasarkan izin @everyone; izin khusus role "
                    "dapat berbeda."
                )
            except Exception:
                permission_note = (
                    "Izin kanal tidak dapat diverifikasi; anggap balasan "
                    "anggota tidak tersedia."
                )

        return {
            "allowed_action": "Satu publikasi pesan teks atau Discord Poll native setelah approval Owner",
            "native_poll_supported": True,
            "native_poll_permission_verified_by_manager": False,
            "publish_channel_configured": bool(publish_channel_id),
            "publish_channel_id": str(publish_channel_id) if publish_channel_id else None,
            "publish_channel_name": channel_name,
            "publish_channel_configuration_source": configuration_source,
            "publish_channel_visible_to_everyone": channel_visible,
            "members_can_reply_by_default": can_members_reply,
            "marketing_bot_effective_permissions_verified_by_manager": False,
            "marketing_bot_permission_check_instruction": (
                "Run market destination using the Marketing bot to verify its own "
                "View Channel and Send Messages permissions; for NATIVE_POLL, "
                "also verify Send Polls in the configured channel."
            ),
            "reaction_tracking_supported": False,
            "reaction_survey_supported": False,
            "per_post_reply_attribution_supported": False,
            "available_aggregate_metrics": [
                "member_messages",
                "unique_active_members",
                "staff_messages",
                "joins",
                "leaves",
                "net_growth",
            ],
            "message_content_is_stored": False,
            "permission_check_note": permission_note,
        }

    def report_already_proposed(self, report_id: int) -> bool:
        marker = f"SUMBER: Laporan Marketing #{report_id}"
        with self.db.connect() as con:
            row = con.execute(
                """
                SELECT 1 FROM tasks
                WHERE worker = 'AI Manager Proposal'
                  AND description LIKE ?
                LIMIT 1
                """,
                (f"%{marker}%",),
            ).fetchone()
        return row is not None

    @staticmethod
    def format_marketing_report(report: dict) -> str:

        lines = [
            f"**LAPORAN MARKETING — "
            f"{report.get('guild_name', 'Server')}**",
            f"Report ID: `{report.get('report_id', '-')}`",
            f"Waktu UTC: {report.get('created_at', 'Tidak tersedia')}",
            f"Periode: {report.get('period_hours', 'Tidak tersedia')} jam",
            "",
            "**1. DATA KOMUNITAS**",
            f"Anggota saat ini: {report.get('member_count_current', 'n/a')}",
            f"Join: {report.get('joins', 0)}",
            f"Keluar: {report.get('leaves', 0)}",
            f"Pertumbuhan bersih: {report.get('net_growth', 0)}",
            f"Pesan anggota: {report.get('member_messages', 0)}",
        ]

        active_channels = report.get("active_channels", [])

        if active_channels:
            lines.append("Channel aktif:")

            for channel in active_channels:
                if isinstance(channel, dict):
                    name = channel.get(
                        "name",
                        "Tidak diketahui",
                    )

                    count = channel.get(
                        "messages",
                        channel.get("count", 0),
                    )

                    lines.append(
                        f"• {name}: {count} pesan"
                    )

                else:
                    lines.append(f"• {channel}")

        lines.extend([
            "",
            "**2. REKOMENDASI BERDASARKAN DATA**",
        ])

        recommendations = report.get(
            "recommendations",
            [],
        )

        if recommendations:
            for item in recommendations:
                if not isinstance(item, dict):
                    continue

                lines.extend([
                    f"• Prioritas: {item.get('priority', 'LOW')}",
                    f"  Temuan: {item.get('finding', '-')}",
                    f"  Tindakan: {item.get('action', '-')}",
                ])

        else:
            lines.append("Belum ada rekomendasi.")

        ai_analysis = report.get("ai_analysis")

        lines.extend([
            "",
            "**3. ANALISIS AI MARKETING**",
        ])

        if isinstance(ai_analysis, dict):

            lines.append(
                f"Analisis: {ai_analysis.get('analisis', '-')}"
            )

            for heading, key in (
                ("Temuan", "temuan"),
                ("Peluang", "peluang"),
                ("Data tambahan yang dibutuhkan", "data_tambahan"),
            ):
                lines.append(f"**{heading}:**")

                values = ai_analysis.get(key, [])

                if isinstance(values, list) and values:
                    lines.extend(
                        f"• {value}"
                        for value in values
                    )

                else:
                    lines.append("• Tidak tersedia.")

            lines.append("**Prioritas tindakan:**")

            actions = ai_analysis.get(
                "prioritas_tindakan",
                [],
            )

            if isinstance(actions, list) and actions:
                for action in actions:
                    if isinstance(action, dict):
                        lines.append(
                            f"• [{action.get('prioritas', '-')}] "
                            f"{action.get('tindakan', '-')}"
                        )

                        lines.append(
                            f"  Tujuan: {action.get('tujuan', '-')}"
                        )

                        lines.append(
                            f"  Ukuran keberhasilan: "
                            f"{action.get('cara_ukur', '-')}"
                        )

                        lines.append(
                            f"  Durasi uji: "
                            f"{action.get('durasi_uji', '-')}"
                        )

            else:
                lines.append("• Tidak tersedia.")

            lines.append(
                f"Keterbatasan analisis: "
                f"{ai_analysis.get('keterbatasan', '-')}"
            )

        elif isinstance(ai_analysis, str) and ai_analysis.strip():
            lines.append(ai_analysis)

        else:
            lines.append(
                "Analisis AI Marketing belum tersedia."
            )

        lines.extend([
            "",
            "**4. KETERBATASAN DATA**",
            str(
                report.get(
                    "limitations",
                    "Tidak tersedia.",
                )
            ),
            "",
            f"Metode analisis: "
            f"{report.get('ai_analysis_method', 'Tidak diketahui')}",
        ])

        return "\n".join(lines)

    # ==================================================
    # SYSTEM TEST
    # ==================================================

    @commands.command(name="managertest")
    @commands.guild_only()
    async def ai_proposal_test(
        self,
        ctx: commands.Context,
    ) -> None:

        if not await self.owner_only(ctx):
            return

        try:
            task_id, approval_id = await submit_approval(
                self.bot,
                self.db,
                self.settings,
                title="Uji sistem persetujuan AI Worker",
                description=(
                    "Ini hanya pengajuan uji. Tidak akan membuat event, "
                    "mengirim DM, atau mengubah server. Jika ditolak, "
                    "sistem akan membuat alternatif uji."
                ),
                worker="System Test",
                requested_by=str(ctx.author.id),
                on_rejected=self.alternatives.on_rejected,
            )

        except Exception as exc:
            logging.exception(
                "Gagal membuat pengajuan uji."
            )

            await ctx.reply(
                f"Gagal membuat pengajuan: {type(exc).__name__}.",
                mention_author=False,
            )
            return

        await ctx.reply(
            f"Pengajuan uji dikirim. Task `{task_id[:8]}` · "
            f"Approval `{approval_id[:8]}`.",
            mention_author=False,
        )

    # ==================================================
    # OWNER DIRECT INSTRUCTION -> MARKETING (NO SECOND APPROVAL)
    # ==================================================

    async def get_marketing_publish_channels(self, guild_id: int):
        """Return text channels where the Marketing bot can view and send."""
        marketing_bot = getattr(self.bot, "marketing_bot", None)
        if marketing_bot is None:
            raise RuntimeError(
                "Koneksi Bot Marketing belum dipasang di main.py."
            )

        await marketing_bot.wait_until_ready()
        if marketing_bot.user is None:
            raise RuntimeError("Bot Marketing belum berhasil login.")

        marketing_guild = marketing_bot.get_guild(int(guild_id))
        if marketing_guild is None:
            raise RuntimeError(
                "Bot Marketing tidak ditemukan di server ini. Pastikan kedua bot "
                "bergabung di server yang sama."
            )

        marketing_member = marketing_guild.me or marketing_guild.get_member(
            marketing_bot.user.id
        )
        if marketing_member is None:
            try:
                marketing_member = await marketing_guild.fetch_member(
                    marketing_bot.user.id
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                raise RuntimeError(
                    "Identitas Bot Marketing atau izin keanggotaan tidak dapat diverifikasi."
                ) from exc

        marketing_cog = marketing_bot.get_cog("MarketingCog")
        excluded_ids = getattr(marketing_cog, "excluded_channel_ids", set())
        available = []
        for channel in marketing_guild.text_channels:
            if channel.id in excluded_ids:
                continue
            permissions = channel.permissions_for(marketing_member)
            if (
                getattr(permissions, "view_channel", False)
                and getattr(permissions, "send_messages", False)
            ):
                available.append(channel)

        return sorted(
            available,
            key=lambda channel: (
                getattr(getattr(channel, "category", None), "position", -1),
                channel.position,
                channel.name.casefold(),
            ),
        )

    async def get_marketing_publish_channel(self, guild_id: int, channel_id: int):
        """Resolve one selected channel only if Marketing can still post there."""
        channels = await self.get_marketing_publish_channels(guild_id)
        return next((channel for channel in channels if channel.id == int(channel_id)), None)

    def create_direct_owner_marketing_task(
        self, *, guild_id: int, owner_id: int, instruction: str, channel
    ) -> str:
        normalized = " ".join(instruction.split())
        digest = hashlib.sha256(normalized.casefold().encode("utf-8")).hexdigest()[:10]
        short_title = normalized[:65].strip() or "Publikasi Owner"
        title = f"Instruksi langsung Owner: {short_title} [{digest}]"

        description = (
            "PUBLISH_COMMUNITY_CONTENT\n"
            "DIRECT_OWNER_INSTRUCTION\n"
            f"DIRECT_OWNER_CHANNEL_ID={channel.id}\n"
            f"DIRECT_OWNER_GUILD_ID={guild_id}\n"
            f"DIRECT_OWNER_DISCORD_ID={owner_id}\n\n"
            "OTORISASI: Instruksi ini diberikan langsung oleh Owner Bot Manager. "
            "Tidak memerlukan approval tambahan.\n"
            "TINDAKAN: Buat dan publikasikan tepat SATU pesan teks ke kanal tujuan "
            "yang ditentukan di atas.\n"
            f"TARGET KANAL: #{channel.name} (ID: {channel.id}).\n\n"
            "INSTRUKSI OWNER (ikuti maksudnya tanpa memperluas ruang lingkup):\n"
            f"{normalized}\n\n"
            "BATAS KEWENANGAN WAJIB: hanya satu pesan teks. Jangan mengirim DM, "
            "mention massal, membuat event/hadiah, membuat atau mengubah role/channel/permission, "
            "membuat jadwal atau rangkaian pesan, maupun melakukan tindakan server lain. "
            "Jangan mengubah kanal tujuan. Marketing wajib memeriksa izin efektif bot sendiri. "
            "Jika instruksi tidak dapat dipenuhi sebagai satu pesan teks yang jelas, "
            "gagalkan tugas dan laporkan alasannya; jangan menebak atau memperluas instruksi.\n"
        )
        return self.db.create_direct_task(
            title=title,
            description=description,
            worker="Marketing",
            requested_by=str(owner_id),
        )

    @commands.command(name="managerkirim", aliases=["managerdirect"])
    @commands.guild_only()
    async def manager_direct_publish(
        self, ctx: commands.Context, *, instruction: str = ""
    ) -> None:
        """Owner gives the instruction; destination is chosen from a live dropdown."""
        if not await self.owner_only(ctx):
            return

        instruction = str(instruction or "").strip()
        if len(instruction) < 15:
            await ctx.reply(
                "Instruksi terlalu singkat. Gunakan `managerkirim <instruksi publikasi>` "
                "dan jelaskan isi/tujuan pesan dengan cukup spesifik.",
                mention_author=False,
            )
            return
        if len(instruction) > 1200:
            await ctx.reply(
                "Instruksi maksimal 1.200 karakter.",
                mention_author=False,
            )
            return

        try:
            channels = await self.get_marketing_publish_channels(ctx.guild.id)
        except Exception as exc:
            logging.exception("Gagal mengambil daftar kanal Bot Marketing.")
            await ctx.reply(
                f"Tidak bisa memuat pilihan kanal: {type(exc).__name__}. "
                "Pastikan Bot Marketing online dan sudah berada di server ini.",
                mention_author=False,
            )
            return

        if not channels:
            await ctx.reply(
                "Tidak ada kanal teks yang memenuhi izin Bot Marketing. "
                "Berikan izin **View Channel** dan **Send Messages** pada bot "
                "Marketing di minimal satu kanal.",
                mention_author=False,
            )
            return

        view = ManagerChannelSelectionView(
            self,
            guild_id=ctx.guild.id,
            owner_id=ctx.author.id,
            instruction=instruction,
            channels=channels,
        )
        view.message = await ctx.reply(
            f"**Pilih kanal tujuan untuk instruksi Owner**\n"
            f"Ditemukan {len(channels)} kanal yang dapat dikirimi pesan oleh Bot Marketing.\n"
            "Kanal privat juga ditampilkan jika Marketing memiliki izin.",
            view=view,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ==================================================
    # MANAGER -> MARKETING APPROVAL-GATED PROPOSAL
    # ==================================================

    @commands.command(
        name="managerpublish",
        aliases=["managerdraft"],
    )
    @commands.guild_only()
    async def manager_publish_announcement(
        self,
        ctx: commands.Context,
    ) -> None:

        if not await self.owner_only(ctx):
            return

        title = "Publikasi pengumuman ajakan undang teman"
        description = (
            "PUBLISH_COMMUNITY_CONTENT\n"
            "JENIS TUGAS: BUAT DAN PUBLIKASIKAN SATU PENGUMUMAN.\\n\\n"
            "TUJUAN: mengajak anggota mengundang teman secara organik.\\n"
            "INSTRUKSI: buat satu pengumuman yang santai, ramah, "
            "jelas, dan tidak memaksa. Jangan mengarang event, hadiah, "
            "fasilitas, atau keuntungan. Jangan membuat tautan undangan palsu.\\n\\n"
            "BATAS IZIN: hanya satu pesan di channel publikasi tetap "
            "yang dikonfigurasi pada Bot Marketing. Tidak ada DM massal, "
            "perubahan role, channel, permission, konfigurasi server, "
            "atau tindakan lain.\\n"
            "HASIL WAJIB: simpan isi konten, channel, message ID, URL, "
            "dan status tugas ke database bersama."
        )

        try:
            task_id, approval_id = await submit_approval(
                self.bot,
                self.db,
                self.settings,
                title=title,
                description=description,
                worker="AI Manager Proposal",
                requested_by=str(ctx.author.id),
            )
        except Exception as exc:
            logging.exception("Gagal mengirim proposal publikasi.")
            await ctx.reply(
                f"Gagal membuat proposal approval: {type(exc).__name__}.",
                mention_author=False,
            )
            return

        await ctx.reply(
            "Proposal publikasi dikirim ke Owner untuk persetujuan. "
            f"Task: `{task_id[:8]}` · Approval: `{approval_id[:8]}`. "
            "Marketing belum menjalankan apa pun.",
            mention_author=False,
        )

    async def notify_owner_manager_failure(
        self,
        guild_id: str,
        report_id: int,
        error: str,
    ) -> None:
        """Notify the configured Owner when automatic report handling fails."""
        try:
            owner = self.bot.get_user(self.settings.owner_id)
            if owner is None:
                owner = await self.bot.fetch_user(self.settings.owner_id)
            await owner.send(
                "⚠️ **Manager gagal memproses laporan Marketing**\n"
                f"Server ID: `{guild_id}`\n"
                f"Report ID: `{report_id}`\n"
                "Detail: periksa log internal AI Manager. Detail error tidak dikirim lewat DM.\n"
                "Laporan belum dinyatakan selesai. Sistem akan mencoba ulang setelah jeda."
            )
        except Exception:
            logging.exception(
                "Manager gagal mengirim notifikasi kegagalan kepada Owner."
            )

    async def handle_app_rejections(self) -> None:
        from . import app_approvals

        for approval_id, reason in app_approvals.take_rejections():
            channel = None
            if self.settings.approval_channel_id:
                channel = self.bot.get_channel(self.settings.approval_channel_id)

            async def send(content, _channel=channel, **kwargs):
                if _channel is not None:
                    await _channel.send(content)

            # Pengganti interaksi Discord: pemberitahuan masuk ke channel approval.
            interaction = types.SimpleNamespace(
                user=discord.Object(id=self.settings.owner_id),
                response=types.SimpleNamespace(is_done=lambda: True),
                followup=types.SimpleNamespace(send=send),
            )
            await self.alternatives.on_rejected(interaction, approval_id, reason)

    # ==================================================
    # AUTOMATIC MARKETING REPORT MONITOR
    # ==================================================

    @tasks.loop(seconds=30)
    async def monitor_marketing_reports(self):
        """Pick up finalized Marketing reports without requiring an Owner command."""
        try:
            await self.handle_app_rejections()
        except Exception:
            logging.exception("Manager gagal memproses penolakan dari aplikasi.")
        try:
            with self.db.connect() as con:
                rows = con.execute(
                    """
                    SELECT report_id, guild_id, created_at, report_json
                    FROM marketing_reports
                    ORDER BY report_id ASC
                    """
                ).fetchall()
        except Exception:
            # Marketing may not have created its table yet during startup.
            logging.debug("Marketing report table belum siap untuk dipantau.", exc_info=True)
            return

        # First activation: avoid generating approvals for an entire old history.
        # Keep each guild's newest existing report eligible; future reports are all processed.
        for guild_key in {str(row["guild_id"]) for row in rows}:
            try:
                self.db.bootstrap_manager_report_history(guild_key)
            except Exception:
                logging.exception(
                    "Manager gagal melakukan bootstrap histori laporan: guild=%s",
                    guild_key,
                )

        for row in rows:
            guild_id = str(row["guild_id"])
            report_id = int(row["report_id"])
            try:
                report = json.loads(row["report_json"])
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                record_manager_failure(
                    None, report_id, "Data laporan Marketing rusak", exc
                )
                logging.error(
                    "Manager menemukan laporan Marketing dengan JSON rusak: guild=%s report=%s",
                    guild_id, report_id,
                )
                try:
                    if self.db.claim_manager_report(guild_id, report_id):
                        failure = "report_json rusak atau tidak dapat diparse."
                        self.db.finish_manager_report(
                            guild_id, report_id, success=False, error=failure
                        )
                        await self.notify_owner_manager_failure(
                            guild_id, report_id, failure
                        )
                except Exception:
                    logging.exception(
                        "Gagal mencatat laporan Marketing yang JSON-nya rusak."
                    )
                continue

            # Marketing inserts the raw report before its AI analysis finishes.
            # ai_analysis_method is written only in the final UPDATE in send_report().
            if not isinstance(report, dict) or "ai_analysis_method" not in report:
                continue

            guild = self.bot.get_guild(int(guild_id))
            if guild is None:
                continue

            key = (guild_id, report_id)
            if key in self._auto_processing_reports:
                continue

            try:
                claimed = self.db.claim_manager_report(guild_id, report_id)
            except Exception:
                logging.exception(
                    "Manager gagal mengunci laporan untuk diproses: guild=%s report=%s",
                    guild_id, report_id,
                )
                continue
            if not claimed:
                continue

            self._auto_processing_reports.add(key)
            auto_ctx = None
            try:
                channel = None
                if self.settings.approval_channel_id:
                    channel = self.bot.get_channel(self.settings.approval_channel_id)
                    if channel is None:
                        channel = await self.bot.fetch_channel(
                            self.settings.approval_channel_id
                        )

                if channel is None or not hasattr(channel, "send"):
                    raise RuntimeError(
                        "APPROVAL_CHANNEL_ID belum dikonfigurasi atau channel tidak tersedia."
                    )

                auto_ctx = _AutomaticManagerContext(
                    guild=guild,
                    channel=channel,
                    owner_id=self.settings.owner_id,
                    report_id=report_id,
                )
                await self.manager_analyze.callback(self, auto_ctx)

                if auto_ctx.failed:
                    if not getattr(auto_ctx, "failure_recorded", False):
                        record_manager_failure(
                            auto_ctx, report_id, "Analisis tidak selesai",
                            auto_ctx.messages[-1] if auto_ctx.messages else "tanpa keterangan",
                        )
                    failure = "Manager analysis melaporkan kegagalan; periksa log/channel approval."
                    self.db.finish_manager_report(
                        guild_id, report_id, success=False,
                        error=failure,
                    )
                    await self.notify_owner_manager_failure(
                        guild_id, report_id, failure
                    )
                else:
                    self.db.finish_manager_report(
                        guild_id, report_id, success=True,
                    )
                    logging.info(
                        "Manager otomatis selesai memproses laporan Marketing: guild=%s report=%s",
                        guild_id, report_id,
                    )
            except Exception as exc:
                logging.error(
                    "Pemrosesan otomatis laporan Marketing gagal: guild=%s report=%s error_type=%s",
                    guild_id, report_id, type(exc).__name__,
                )
                failure = type(exc).__name__
                if not getattr(auto_ctx, "failure_recorded", False):
                    record_manager_failure(
                        auto_ctx, report_id,
                        "Pemrosesan otomatis terhenti", exc,
                    )
                self.db.finish_manager_report(
                    guild_id, report_id, success=False,
                    error=failure,
                )
                await self.notify_owner_manager_failure(
                    guild_id, report_id, failure
                )
            finally:
                self._auto_processing_reports.discard(key)

    @monitor_marketing_reports.before_loop
    async def before_monitor_marketing_reports(self):
        await self.bot.wait_until_ready()

    # ==================================================
    # FULL MARKETING REPORT
    # ==================================================

    @commands.command(name="managerreports")
    @commands.guild_only()
    async def manager_marketing_reports(
        self,
        ctx: commands.Context,
    ) -> None:

        if not await self.owner_only(ctx):
            return

        try:
            row = self.get_latest_report(
                ctx.guild.id
            )

        except Exception as exc:
            logging.exception(
                "Gagal membaca laporan Marketing."
            )

            await ctx.reply(
                "Gagal membaca laporan Marketing. Pastikan kedua bot "
                "menggunakan database yang sama. "
                f"Detail: {type(exc).__name__}.",
                mention_author=False,
            )
            return

        if row is None:
            await ctx.reply(
                "Belum ada laporan Marketing. Jalankan "
                "`market audit` dari Bot Marketing terlebih dahulu.",
                mention_author=False,
            )
            return

        try:
            report = json.loads(
                row["report_json"]
            )

        except (ValueError, TypeError):
            await ctx.reply(
                "Data laporan ditemukan, tetapi JSON-nya rusak "
                "atau tidak dapat dibaca.",
                mention_author=False,
            )
            return

        if not isinstance(report, dict):
            await ctx.reply(
                "Format laporan Marketing tidak valid.",
                mention_author=False,
            )
            return

        report["report_id"] = row["report_id"]

        report.setdefault(
            "created_at",
            row["created_at"],
        )

        await self.send_long(
            ctx,
            self.format_marketing_report(report),
        )

    # ==================================================
    # INDEPENDENT MANAGER ANALYSIS
    # ==================================================

    @commands.command(name="manageranalyze")
    @commands.guild_only()
    async def manager_analyze(
        self,
        ctx: commands.Context,
    ) -> None:

        if not await self.owner_only(ctx):
            return

        try:
            requested_report_id = getattr(ctx, "manager_report_id", None)
            if requested_report_id is not None:
                row = self.get_report_by_id(ctx.guild.id, requested_report_id)
            else:
                row = self.get_latest_report(ctx.guild.id)

        except Exception as exc:
            logging.exception(
                "Gagal mengambil laporan untuk Manager."
            )
            record_manager_failure(
                ctx, getattr(ctx, "manager_report_id", "?"), "Database tidak bisa dibaca", exc
            )

            await ctx.reply(
                f"Gagal membaca database: {type(exc).__name__}.",
                mention_author=False,
            )
            return

        if row is None:
            await ctx.reply(
                "Belum ada laporan Marketing. Jalankan "
                "`market audit` terlebih dahulu.",
                mention_author=False,
            )
            return

        try:
            report = json.loads(
                row["report_json"]
            )

        except (ValueError, TypeError):
            await ctx.reply(
                "Laporan Marketing tidak dapat dibaca sebagai JSON.",
                mention_author=False,
            )
            return

        if not isinstance(report, dict):
            await ctx.reply(
                "Format laporan tidak valid.",
                mention_author=False,
            )
            return

        status_report = report.get("marketing_status_report")
        provider_failures = report.get("ai_provider_failures", [])
        provider_lines = []
        for failure in provider_failures if isinstance(provider_failures, list) else []:
            if isinstance(failure, dict):
                provider_lines.append(
                    f"- {failure.get('provider', 'Provider')}: {failure.get('reason', 'Alasan tidak tersedia')}\n"
                    f"  Solusi: {failure.get('remedy', 'Periksa konfigurasi dan status provider.')}"
                )
        provider_diagnostic = (
            "\n\nProvider berhasil: " + str(report.get("ai_analysis_method", "tidak ada")) +
            "\nProvider gagal:\n" + "\n".join(provider_lines)
            if provider_lines else ""
        )

        if isinstance(status_report, dict):
            if status_report.get("status") == "AI_PROVIDER_FAILURE":
                record_manager_failure(
                    ctx, row["report_id"], "Audit Marketing gagal karena semua AI gagal",
                    " | ".join(provider_lines) or "Marketing tidak mencatat alasannya.",
                )
                await self.send_long(
                    ctx,
                    "**LAPORAN KEGAGALAN PROVIDER AI MARKETING → AI MANAGER**\n"
                    f"Server: {ctx.guild.name}\n"
                    f"Report ID: {row['report_id']}\n"
                    "Status: Semua 3 provider gagal. Audit dihentikan; tidak ada retry hari ini.\n"
                    + "\n".join(provider_lines)
                    + "\n\nAI Marketing hanya melapor ke AI Manager. AI Manager meneruskan laporan kepada Owner."
                )
                return

            highest = status_report.get("highest_score")
            score_text = f"{highest}/100" if highest is not None else "tidak ada kandidat"
            await self.send_long(
                ctx,
                "**LAPORAN INTERNAL AI MARKETING → AI MANAGER**\n"
                f"Server: {ctx.guild.name}\n"
                f"Report ID: {row['report_id']}\n"
                "Status: Audit selesai; tidak ada proposal yang diteruskan.\n"
                f"Skor tertinggi: {score_text}\n"
                f"Ambang minimum: {status_report.get('threshold', 75)}/100\n"
                f"Alasan: {status_report.get('reason', 'INSUFFICIENT_EVIDENCE')}\n"
                f"Penjelasan: {status_report.get('explanation', 'Tidak ada kandidat yang memenuhi syarat.')}"
                + provider_diagnostic + "\n\n"
                "Laporan ini diteruskan oleh AI Manager. AI Marketing tidak menghubungi Owner secara langsung."
            )
            return

        if provider_lines:
            await self.send_long(
                ctx,
                "**DIAGNOSTIK PROVIDER AI MARKETING → AI MANAGER**\n"
                f"Server: {ctx.guild.name}\n"
                f"Provider berhasil: {report.get('ai_analysis_method', 'tidak diketahui')}\n"
                + "\n".join(provider_lines)
                + "\n\nAI Marketing melaporkan kegagalan dan provider pengganti kepada AI Manager untuk diteruskan kepada Owner."
            )

        report_key = (str(ctx.guild.id), int(row["report_id"]))
        if report_key in self._auto_processing_reports and not getattr(ctx, "manager_auto", False):
            await ctx.reply(
                "Laporan ini sedang diproses otomatis oleh Manager. Tunggu hasilnya.",
                mention_author=False,
            )
            return

        if self.report_already_proposed(row["report_id"]):
            await ctx.reply(
                f"Laporan Marketing #{row['report_id']} sudah pernah menghasilkan "
                "proposal Manager. Analisis dihentikan agar proposal yang sama "
                "tidak dibuat berulang. Jalankan audit Marketing baru jika ingin "
                "menilai perkembangan terbaru.",
                mention_author=False,
            )
            return

        history = self.get_recent_marketing_history()
        marketing_original_items = self.get_marketing_original_proposal_items(report)
        marketing_original_proposals = self.format_marketing_original_proposals(report)
        execution_capabilities = self.get_marketing_execution_capabilities(
            ctx.guild
        )

        system = """
Kamu adalah AI Manager strategis untuk perusahaan pengelola komunitas Discord.
Tugasmu mengevaluasi laporan Marketing secara independen, membaca riwayat, lalu
memutuskan apakah ada SATU eksperimen kecil yang layak diajukan kepada Owner.

PRINSIP ANALISIS:
1. Pisahkan fakta, interpretasi, hipotesis, dan rekomendasi.
2. Jangan mengarang angka, penyebab, minat anggota, hasil, atau kemampuan bot.
3. Gunakan community_profile sebagai identitas/arahan Owner, bukan bukti bahwa
   semua anggota menyukai seluruh pilar komunitas.
4. Bedakan pesan anggota, pesan staf, dan penulis anggota unik bila tersedia.
5. Baca recent_marketing_history. Nilai strategi terdahulu berdasarkan hasil,
   bukan sekadar melihat bahwa tugas pernah dibuat.
6. Jangan mengulang kampanye ajakan undang teman jika riwayat menunjukkan telah
   dicoba berulang tanpa hasil terukur. Strategi baru harus berbeda secara nyata.
7. Aktivitas rendah dan data minim bukan alasan otomatis untuk diam. Data minim
   dapat mendukung eksperimen LOW yang kecil, aman, dan menghasilkan sinyal baru
   selama eksperimen itu benar-benar dapat dijalankan oleh kemampuan Marketing.
PRINSIP KEWENANGAN MANAGER–MARKETING–OWNER:
- Perlakukan usulan asli Marketing sebagai masukan yang harus dinilai secara adil,
  bukan bahan yang harus diganti agar terlihat berbeda.
- Jika usulan Marketing layak, relevan, aman, dan feasible, pertahankan inti
  usulan tersebut. Manager boleh memperjelas detail atau menambahkan perbaikan kecil.
- Jika ingin mengubah substansi atau menolak usulan Marketing, wajib jelaskan
  alasan spesifik berbasis bukti/kemampuan teknis dan berikan alternatif Manager.
- Jangan menyamarkan usulan Manager sebagai usulan asli Marketing. Keduanya
  harus ditampilkan terpisah agar Owner dapat memilih.
- Jika ada marketing_original_proposal_candidates, pilih kandidat paling relevan
  dan isi marketing_proposal_index memakai nomor indeks 1-based dari daftar.
  Jangan menulis ulang teks sumber kandidat. Jika daftar kosong, isi 0.
- Owner berhak memilih usulan asli Marketing. Jika Owner memilih Marketing,
  Manager tidak boleh memaksakan alternatifnya dan harus meneruskan keputusan itu.

BATAS KEMAMPUAN MARKETING (WAJIB DIPATUHI):
8. Marketing dapat membuat dan mengirim tepat SATU publikasi yang disetujui Owner:
   pesan teks (TEXT_PUBLICATION) atau Discord Poll native (NATIVE_POLL), ke kanal
   publikasi yang ditentukan MARKETING_PUBLISH_CHANNEL_ID. Jika variabel belum
   diatur, publikasi dinonaktifkan.
9. Untuk NATIVE_POLL, Marketing memerlukan izin efektif Send Messages dan Send Polls.
   Marketing memeriksa izin tersebut lagi sebelum mengirim.
10. Marketing belum memiliki listener/penghitungan reaksi emoji. Jangan menyamakan
    reaction poll atau ajakan mengetik komentar dengan Discord Poll native.
    Polling pilihan jawaban tetap harus memakai NATIVE_POLL; pertanyaan terbuka
    yang meminta komentar harus memakai TEXT_PUBLICATION.
11. Marketing tidak dapat membuat event, hadiah, role, channel, permission,
    DM massal, jadwal kampanye, rangkaian banyak post, atau mengubah konfigurasi.
12. Pesan pembuka/pertanyaan teks satu kali hanya boleh dipertimbangkan bila
    publish_channel_configured dan members_can_reply_by_default bernilai true.
    Bila kanal belum dikonfigurasi, tidak ditemukan, atau izin tidak diketahui,
    jangan mengusulkan publikasi; minta konfigurasi/validasi kanal terlebih dahulu.
13. Metrik aktivitas yang tersedia bersifat agregat; bot tidak bisa memastikan
    bahwa setiap pesan setelah publikasi disebabkan oleh satu post tertentu.

ATURAN KEPUTUSAN:
14. Owner wajib menerima usulan setiap hari. Skor kandidat Marketing adalah bahan
    penilaian, bukan alasan untuk tidak mengajukan. Jelaskan kelemahannya bila skornya rendah.
15. Tepat satu proposal. Pilih tindakan baru paling sederhana yang sesuai data,
    berbeda dari riwayat, dan masuk dalam batas kemampuan di atas.
16. Jika usulan berupa polling dengan pilihan jawaban tetap, pertahankan sebagai
    NATIVE_POLL dan jangan mengubahnya menjadi instruksi memberi reaksi/komentar.
    Jika usulan meminta jawaban bebas melalui komentar, gunakan TEXT_PUBLICATION.
17. Prioritas LOW tetap BOLEH dan dapat menghasilkan proposal. Jika ada eksperimen
    baru yang feasible, jelas, terukur secara agregat, dan risikonya rendah,
    ajukan proposal LOW agar Owner yang memutuskan.
18. NONE tidak boleh dipakai. Bila data lemah, ajukan eksperimen LOW paling sederhana
    (misalnya satu pertanyaan obrolan) yang berbeda dari riwayat.
19. Manager tidak dapat memverifikasi izin efektif Bot Marketing karena botnya
    terpisah. Untuk pesan teks, market destination harus menunjukkan View Channel
    dan Send Messages = YA. Untuk NATIVE_POLL, Marketing juga wajib memverifikasi
    Send Polls = YA sebelum mengirim; jika tidak, publikasi dibatalkan.
20. Jangan menyatakan tindakan sudah disetujui atau sudah dilaksanakan.

Jika membuat proposal, jelaskan tujuan, bukti, konsep konten satu pesan,
perbedaan dari strategi terdahulu, batas izin, metrik agregat yang akan diamati,
risiko, dan keterbatasan atribusi. Jangan menjanjikan pertumbuhan.

KONSISTENSI OUTPUT:
- Jika priority LOW, MEDIUM, atau HIGH: proposal_title dan proposal_description
  WAJIB terisi jelas; owner_decision_needed harus meminta Owner menyetujui atau
  menolak publikasi satu pesan tersebut.
- Jangan gunakan LOW hanya sebagai label observasi tanpa proposal.

Balas hanya JSON valid:
{
  "assessment": "Kesimpulan Manager",
  "marketing_evaluation": "Evaluasi kritis dan kelayakan rekomendasi Marketing",
  "marketing_proposal_index": 1,
  "priority": "HIGH, MEDIUM, atau LOW",
  "reason": "Alasan berdasarkan data, kemampuan bot, dan riwayat",
  "risks": ["risiko 1"],
  "proposal_title": "Judul atau string kosong",
  "proposal_description": "Rencana satu publikasi atau string kosong",
  "deliverable_type": "NATIVE_POLL atau TEXT_PUBLICATION",
  "owner_decision_needed": "Keputusan Owner atau tidak ada"
}
"""

        prompt = json.dumps(
            {
                "server": str(ctx.guild.name),
                "report_id": row["report_id"],
                "marketing_report": report,
                "marketing_original_proposals_exact_source": marketing_original_proposals,
                "marketing_original_proposal_candidates": marketing_original_items,
                "recent_marketing_history": history,
                "marketing_execution_capabilities": execution_capabilities,
                "instruction": (
                    "Evaluasi laporan secara independen. Pertahankan usulan asli "
                    "Marketing bila layak. Jika mengubah substansi atau menolak, "
                    "jelaskan alasan dan tawarkan alternatif Manager secara terpisah. "
                    "Owner harus dapat memilih versi Marketing atau Manager. "
                    "Bandingkan dengan riwayat dan kemampuan teknis aktual. "
                    "Discord Poll native sudah didukung: pertahankan usulan polling "
                    "pilihan tetap sebagai NATIVE_POLL, bukan reaction atau komentar."
                ),
            },
            ensure_ascii=False,
        )

        await ctx.reply(
            "Manager sedang mengevaluasi laporan Marketing...",
            mention_author=False,
        )

        try:
            raw = await self.inference.chat(
                system,
                prompt,
                max_tokens=1400,
            )

            analysis = self.parse_json(raw)

            required = (
                "assessment",
                "marketing_evaluation",
                "priority",
                "reason",
                "risks",
                "proposal_title",
                "proposal_description",
                "deliverable_type",
                "owner_decision_needed",
            )

            if any(
                key not in analysis
                for key in required
            ):
                raise ValueError(
                    "Struktur analisis Manager tidak lengkap."
                )

            priority = str(
                analysis["priority"]
            ).upper().strip()

            if priority not in {
                "HIGH",
                "MEDIUM",
                "LOW",
                "NONE",
            }:
                raise ValueError(
                    "Prioritas Manager tidak valid."
                )

            title = str(
                analysis["proposal_title"]
            ).strip()[:180]

            description = str(
                analysis["proposal_description"]
            ).strip()[:3500]

            risks = analysis["risks"]

            if not isinstance(risks, list):
                raise ValueError(
                    "Format risiko Manager tidak valid."
                )

            # Minta Gemini memperbaiki keputusan yang tidak konsisten:
            # prioritas aktif tetapi tidak ada proposal untuk Owner.
            if priority != "NONE" and (
                not title or len(description) < 20
            ):
                repair_prompt = json.dumps(
                    {
                        "original_context": {
                            "report_id": row["report_id"],
                            "marketing_report": report,
                            "marketing_original_proposal_candidates": marketing_original_items,
                            "recent_marketing_history": history,
                            "marketing_execution_capabilities": execution_capabilities,
                        },
                        "previous_manager_response": analysis,
                        "correction": (
                            "Keputusan sebelumnya tidak konsisten: prioritas "
                            f"{priority} tetapi proposal kosong/tidak lengkap. "
                            "Evaluasi ulang. Jika ada satu eksperimen publikasi "
                            "yang feasible dan berbeda dari riwayat, isi judul, "
                            "rencana, metrik, risiko, dan permintaan approval Owner. "
                            "Jika tidak ada tindakan feasible, ubah priority menjadi "
                            "NONE serta kosongkan kedua field proposal. Jangan "
                            "mengubah polling pilihan tetap menjadi reaction/komentar. "
                            "Jika proposal berupa polling pilihan tetap, gunakan "
                            "NATIVE_POLL. Balas JSON sesuai skema."
                        ),
                    },
                    ensure_ascii=False,
                )

                try:
                    repaired_raw = await self.inference.chat(
                        system,
                        repair_prompt,
                        max_tokens=1200,
                    )
                    repaired = self.parse_json(repaired_raw)
                    repaired_priority = str(
                        repaired.get("priority", "")
                    ).upper().strip()
                    repaired_title = str(
                        repaired.get("proposal_title", "")
                    ).strip()[:180]
                    repaired_description = str(
                        repaired.get("proposal_description", "")
                    ).strip()[:3500]
                    repaired_risks = repaired.get("risks", [])
                    required_repair_fields = (
                        "assessment",
                        "marketing_evaluation",
                        "reason",
                        "deliverable_type",
                        "owner_decision_needed",
                    )
                    if (
                        repaired_priority in {"HIGH", "MEDIUM", "LOW", "NONE"}
                        and all(key in repaired for key in required_repair_fields)
                        and isinstance(repaired_risks, list)
                        and (
                            repaired_priority == "NONE"
                            or (repaired_title and len(repaired_description) >= 20)
                        )
                    ):
                        analysis = repaired
                        priority = repaired_priority
                        title = repaired_title
                        description = repaired_description
                        risks = repaired_risks
                    else:
                        logging.warning(
                            "Manager repair response masih tidak konsisten; "
                            "proposal tidak akan dibuat."
                        )
                except Exception:
                    logging.exception(
                        "Manager gagal memperbaiki keputusan yang tidak konsisten."
                    )

            # NONE berarti tidak ada approval. Jika model tetap mengirim LOW
            # tanpa rencana setelah satu kali perbaikan, koreksi ke NONE agar
            # laporan keputusan tidak menjanjikan proposal yang tidak ada.
            if priority == "NONE":
                title = ""
                description = ""
            elif not title or len(description) < 20:
                priority = "NONE"
                title = ""
                description = ""
                analysis["assessment"] = (
                    str(analysis.get("assessment", ""))
                    + " Keputusan akhir: tidak ada proposal karena Gemini "
                    "belum menghasilkan rencana yang lengkap dan dapat dinilai."
                )
                analysis["reason"] = (
                    str(analysis.get("reason", ""))
                    + " Prioritas dikoreksi menjadi NONE karena proposal tidak lengkap."
                )
                analysis["owner_decision_needed"] = (
                    "Tidak ada keputusan yang diperlukan dari Owner saat ini."
                )

        except Exception as exc:
            logging.exception(
                "Analisis independen Manager gagal."
            )
            record_manager_failure(
                ctx, row["report_id"], "AI tidak menghasilkan analisis yang valid", exc
            )

            await ctx.send(
                "Analisis Manager gagal atau respons AI tidak valid. "
                f"Detail: {type(exc).__name__}. "
                "Tidak ada proposal yang dibuat."
            )
            return

        # Manager tidak boleh membuat hari tanpa usulan: pakai kandidat terbaik Marketing.
        if (priority == "NONE" or not title or len(description) < 20) and marketing_original_items:
            best = marketing_original_items[0]
            priority = "LOW"
            title = best["proposal"][:180]
            description = (
                f"{best['proposal']}\nTujuan: {best['goal'] or '-'}\n"
                f"Ukuran keberhasilan: {best['measure'] or '-'}"
            )[:3500]
            analysis["reason"] = (
                str(analysis.get("reason", ""))
                + " Manager tidak menyusun alternatif, jadi usulan terbaik Marketing tetap diajukan."
            )
            analysis["owner_decision_needed"] = "Setujui atau tolak usulan hari ini."

        selected_marketing_proposal = marketing_original_items[0] if marketing_original_items else None
        requested_marketing_index = analysis.get("marketing_proposal_index", 1)
        try:
            requested_marketing_index = int(requested_marketing_index)
        except (TypeError, ValueError):
            requested_marketing_index = 1
        if marketing_original_items and 1 <= requested_marketing_index <= len(marketing_original_items):
            selected_marketing_proposal = marketing_original_items[requested_marketing_index - 1]

        if selected_marketing_proposal:
            marketing_deliverable_type = (
                "NATIVE_POLL"
                if selected_marketing_proposal.get("deliverable_type") == "NATIVE_POLL"
                else "TEXT_PUBLICATION"
            )
            selected_marketing_text = (
                f"DELIVERABLE_TYPE={marketing_deliverable_type}\n"
                f"Sumber: {selected_marketing_proposal['source']}\n"
                f"Prioritas: {selected_marketing_proposal['priority']}\n"
                f"Usulan asli: {selected_marketing_proposal['proposal']}\n"
                f"Konteks: {selected_marketing_proposal['context']}\n"
                f"Bukti: {selected_marketing_proposal['evidence']}\n"
                f"Tujuan: {selected_marketing_proposal['goal']}\n"
                f"Ukuran keberhasilan: {selected_marketing_proposal['measure']}\n"
                f"Durasi uji: {selected_marketing_proposal['duration']}"
            ).strip()
        else:
            selected_marketing_text = "Tidak ada usulan spesifik Marketing yang tercatat dalam laporan ini."

        manager_deliverable_type = (
            "NATIVE_POLL"
            if str(analysis.get("deliverable_type", "")).upper().strip() == "NATIVE_POLL"
            else "TEXT_PUBLICATION"
        )

        risk_text = "\n".join(
            f"• {str(item)[:400]}"
            for item in risks[:8]
        ) or "Tidak ada risiko yang dicatat."

        result = (
            "**HASIL EVALUASI INDEPENDEN MANAGER**\n"
            f"Prioritas: **{priority}**\n\n"
            f"**Penilaian:**\n{analysis['assessment']}\n\n"
            f"**Usulan asli Marketing:**\n{marketing_original_proposals}\n\n"
            f"**Evaluasi Marketing:**\n"
            f"{analysis['marketing_evaluation']}\n\n"
            f"**Alasan prioritas:**\n{analysis['reason']}\n\n"
            f"**Risiko:**\n{risk_text}\n\n"
            f"**Keputusan Owner yang dibutuhkan:**\n"
            f"{analysis['owner_decision_needed']}"
        )

        await self.send_long(
            ctx,
            result,
        )

        if (
            priority == "NONE"
            or not title
            or len(description) < 20
        ):
            record_manager_failure(
                ctx, row["report_id"], "Tidak ada usulan hari ini",
                "Jawaban AI Marketing dan AI Manager tidak berisi usulan yang bisa dibaca.",
            )
            await ctx.send(
                "Manager tidak membuat proposal karena belum ada "
                "tindakan yang cukup didukung data. "
                "Tidak ada pengajuan approval."
            )
            return

        proposal_description = (
            "PUBLISH_COMMUNITY_CONTENT\n"
            "TINDAKAN YANG DIMINTA: OWNER MEMILIH SATU USULAN UNTUK DITERUSKAN KE MARKETING.\n"
            f"SUMBER: Laporan Marketing #{row['report_id']}\n"
            f"PRIORITAS MANAGER: {priority}\n\n"
            "<<<MARKETING_ORIGINAL_START>>>\n"
            f"{selected_marketing_text}\n"
            "<<<MARKETING_ORIGINAL_END>>>\n\n"
            "<<<MANAGER_PROPOSAL_START>>>\n"
            f"DELIVERABLE_TYPE={manager_deliverable_type}\n"
            f"Judul: {title}\n{description}\n"
            "<<<MANAGER_PROPOSAL_END>>>\n\n"
            f"PENILAIAN MANAGER:\n{analysis['assessment']}\n\n"
            f"EVALUASI MARKETING:\n{analysis['marketing_evaluation']}\n\n"
            f"ALASAN MANAGER MENGUSULKAN PENYESUAIAN:\n{analysis['reason']}\n\n"
            f"RISIKO:\n{risk_text}\n\n"
            f"TARGET KANAL: {execution_capabilities.get('publish_channel_name') or 'belum teridentifikasi'} "
            f"(ID: {execution_capabilities.get('publish_channel_id') or 'belum dikonfigurasi'}).\n"
            "BATAS IZIN: hanya satu pesan teks atau satu Discord Poll native sesuai "
            "DELIVERABLE_TYPE pada kanal publikasi yang dikonfigurasi. "
            "Tidak ada DM massal, reaction poll, penghitungan reaction, event, hadiah, "
            "role/channel/permission baru, jadwal, atau rangkaian pesan.\n\n"
            f"KEPUTUSAN OWNER YANG DIMINTA:\n{analysis['owner_decision_needed']}\n\n"
            "Owner dapat memilih usulan asli Marketing atau alternatif Manager. "
            "Manager wajib meneruskan pilihan Owner apa adanya. Tidak ada publikasi "
            "atau tindakan server sebelum persetujuan."
        )[:3900]

        try:
            task_id, approval_id = await submit_approval(
                self.bot,
                self.db,
                self.settings,
                title=title,
                description=proposal_description,
                worker="AI Manager Proposal",
                requested_by=str(ctx.author.id),
                on_rejected=self.alternatives.on_rejected,
            )

        except Exception as exc:
            logging.exception(
                "Gagal mengirim proposal Manager."
            )
            record_manager_failure(
                ctx, row["report_id"], "Proposal gagal dikirim ke channel approval", exc
            )

            await ctx.send(
                "Analisis selesai, tetapi proposal gagal dikirim "
                "ke channel approval. "
                f"Detail: {type(exc).__name__}."
            )
            return

        await ctx.send(
            "Proposal Manager berhasil dikirim kepada Owner.\n"
            f"Task: `{task_id[:8]}`\n"
            f"Approval: `{approval_id[:8]}`\n"
            f"Prioritas: **{priority}**\n"
            "Status: Menunggu keputusan Owner."
        )

    # ==================================================
    # MARKETING TASK RESULT
    # ==================================================

    @commands.command(name="managerdraftresult")
    @commands.guild_only()
    async def manager_draft_result(
        self,
        ctx: commands.Context,
    ) -> None:

        if not await self.owner_only(ctx):
            return

        with self.db.connect() as con:
            row = con.execute(
                """
                SELECT task_id, title, status, result, updated_at
                FROM tasks
                WHERE worker = ?
                  AND title = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (
                    "Marketing",
                    "Publikasi pengumuman ajakan undang teman",
                ),
            ).fetchone()

        if row is None:
            await ctx.reply(
                "Belum ada tugas publikasi dari Manager.",
                mention_author=False,
            )
            return

        result = (
            row["result"]
            or "Marketing belum memberikan hasil."
        )

        await self.send_long(
            ctx,
            f"**Judul:** {row['title']}\n"
            f"**Status:** `{row['status']}`\n"
            f"**Task:** `{row['task_id'][:8]}`\n"
            f"**Terakhir diperbarui:** {row['updated_at']}\n\n"
            f"**Hasil Marketing:**\n{result[:6000]}",
        )


# ==================================================
# COG SETUP
# ==================================================

async def setup(bot: commands.Bot) -> None:

    settings = Settings.from_env()
    db = Database(settings.database_path)

    await bot.add_cog(
        AIWorkerCog(
            bot,
            settings,
            db,
        )
    )

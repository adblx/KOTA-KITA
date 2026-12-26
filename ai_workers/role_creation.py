
from __future__ import annotations

import json
import logging

import discord

from .camat_welcome import fill, setting
from .config import Settings
from .database import Database

WORKER_NAME = "Discord Role Creation"

# Permission biasa. Administrator ditangani melalui konfirmasi khusus.
PERMISSION_LABELS = {
    "view_channel": "Lihat kanal",
    "send_messages": "Kirim pesan",
    "read_message_history": "Baca riwayat pesan",
    "add_reactions": "Tambah reaksi",
    "embed_links": "Sematkan tautan",
    "attach_files": "Lampirkan file",
    "use_external_emojis": "Gunakan emoji eksternal",
    "use_external_stickers": "Gunakan stiker eksternal",
    "use_application_commands": "Gunakan slash command",
    "connect": "Terhubung ke voice",
    "speak": "Berbicara di voice",
    "stream": "Berbagi video / stream",
    "use_voice_activation": "Voice activation",
    "create_public_threads": "Buat thread publik",
    "send_messages_in_threads": "Kirim pesan di thread",
}


def recommend_permissions(purpose: str) -> list[str]:
    text = purpose.lower()

    selected = [
        "view_channel",
        "send_messages",
        "read_message_history",
    ]

    if any(
        word in text
        for word in ("stream", "kreator", "content", "konten", "video")
    ):
        selected += ["attach_files", "embed_links", "stream"]

    if any(
        word in text
        for word in ("voice", "musik", "mabar", "game", "gaming")
    ):
        selected += ["connect", "speak", "use_voice_activation"]

    if any(
        word in text
        for word in ("diskusi", "komunitas", "forum", "event")
    ):
        selected += [
            "add_reactions",
            "create_public_threads",
            "send_messages_in_threads",
        ]

    if any(word in text for word in ("developer", "pengurus")):
        selected += [
            "attach_files",
            "embed_links",
            "add_reactions",
            "create_public_threads",
            "send_messages_in_threads",
        ]

    return list(dict.fromkeys(selected))


class AdministratorConfirmationView(discord.ui.View):
    """Konfirmasi terpisah sebelum Administrator penuh diaktifkan."""

    def __init__(self, parent: "RolePermissionView"):
        super().__init__(timeout=180)
        self.parent = parent

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id != self.parent.service.settings.owner_id:
            await interaction.response.send_message(
                "Konfirmasi ini khusus Owner.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Ya, Aktifkan Administrator",
        style=discord.ButtonStyle.danger,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.parent.administrator_enabled = True
        self.parent.admin_button.label = "Cabut Administrator Penuh"

        await interaction.response.edit_message(
            content=self.parent.render_summary(),
            view=self.parent,
        )

        self.stop()

    @discord.ui.button(
        label="Batal",
        style=discord.ButtonStyle.secondary,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.edit_message(
            content=self.parent.render_summary(),
            view=self.parent,
        )

        self.stop()


class RolePurposeModal(discord.ui.Modal, title="Tujuan Role Baru"):
    purpose = discord.ui.TextInput(
        label="Role ini digunakan untuk apa?",
        style=discord.TextStyle.paragraph,
        min_length=5,
        max_length=500,
        placeholder=(
            "Contoh: anggota yang rutin membuat konten "
            "dan membagikannya di server."
        ),
    )

    def __init__(
        self,
        service: "RoleCreationService",
        guild_id: int,
        role_name: str,
    ):
        super().__init__(timeout=300)
        self.service = service
        self.guild_id = guild_id
        self.role_name = role_name

    async def on_submit(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Fitur ini khusus Owner.",
                ephemeral=True,
            )
            return

        purpose = str(self.purpose.value).strip()

        view = RolePermissionView(
            self.service,
            self.guild_id,
            self.role_name,
            purpose,
            recommend_permissions(purpose),
        )

        await interaction.response.send_message(
            view.render_summary(),
            view=view,
            ephemeral=True,
        )


class RolePermissionView(discord.ui.View):
    def __init__(
        self,
        service: "RoleCreationService",
        guild_id: int,
        role_name: str,
        purpose: str,
        selected: list[str],
    ):
        super().__init__(timeout=600)

        self.service = service
        self.guild_id = guild_id
        self.role_name = role_name
        self.purpose = purpose

        self.administrator_enabled = False

        self.selected = [
            key for key in selected
            if key in PERMISSION_LABELS
        ]

        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=key in self.selected,
            )
            for key, label in PERMISSION_LABELS.items()
        ]

        self.permission_select = discord.ui.Select(
            placeholder="Atur permission role (pilih beberapa)",
            min_values=0,
            max_values=len(options),
            options=options,
            row=0,
        )

        self.permission_select.callback = self.on_permissions_changed
        self.add_item(self.permission_select)

    def render_summary(self) -> str:
        perms = "\n".join(
            f"• {PERMISSION_LABELS[p]}"
            for p in self.selected
        ) or "Tidak ada permission tambahan."

        if self.administrator_enabled:
            admin_status = (
                "\n\n"
                "🔴 **ADMINISTRATOR PENUH: AKTIF**\n"
                "Role ini memiliki kendali hampir penuh atas server "
                "dan dapat melewati sebagian besar pembatasan permission."
            )
        else:
            admin_status = (
                "\n\n"
                "Administrator penuh: **Tidak aktif**."
            )

        return (
            f"**Pratinjau Role**\n"
            f"Nama: **{self.role_name}**\n"
            f"Tujuan: {self.purpose}\n\n"
            f"**Permission yang dipilih:**\n"
            f"{perms}"
            f"{admin_status}\n\n"
            "Gunakan tombol Administrator Penuh jika memang diperlukan. "
            "Setelah selesai, tekan **Ajukan ke Owner**."
        )

    async def on_permissions_changed(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Menu ini khusus Owner.",
                ephemeral=True,
            )
            return

        self.selected = list(
            interaction.data.get("values", [])
        )

        self.clear_items()

        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=key in self.selected,
            )
            for key, label in PERMISSION_LABELS.items()
        ]

        self.permission_select = discord.ui.Select(
            placeholder="Atur permission role (pilih beberapa)",
            min_values=0,
            max_values=len(options),
            options=options,
            row=0,
        )

        self.permission_select.callback = self.on_permissions_changed

        self.add_item(self.permission_select)
        self.add_item(self.submit_button)
        self.add_item(self.admin_button)
        self.add_item(self.cancel_button)

        await interaction.response.edit_message(
            content=self.render_summary(),
            view=self,
        )

    @discord.ui.button(
        label="Ajukan ke Owner",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def submit_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Hanya Owner yang dapat mengajukan role.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        permissions = {
            key: key in self.selected
            for key in PERMISSION_LABELS
        }

        permissions["administrator"] = self.administrator_enabled

        try:
            task_id, approval_id = await self.service.submit(
                interaction.guild,
                self.role_name,
                self.purpose,
                permissions,
            )

        except Exception as exc:
            logging.exception("Gagal mengajukan pembuatan role")

            await interaction.edit_original_response(
                content=f"Pengajuan gagal dibuat: {str(exc)[:500]}",
                view=self,
            )
            return

        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logging.exception(
                "Gagal menghapus pesan pratinjau role"
            )

        await interaction.followup.send(
            f"Pengajuan role **{self.role_name}** "
            "dikirim ke channel approval.\n"
            f"Task: `{task_id[:12]}` · "
            f"Approval: `{approval_id[:12]}`\n"
            "Role belum dibuat; menunggu keputusan Owner.",
            ephemeral=True,
        )

        self.stop()

    @discord.ui.button(
        label="Atur Administrator Penuh",
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def admin_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Hanya Owner yang dapat mengatur Administrator.",
                ephemeral=True,
            )
            return

        if self.administrator_enabled:
            self.administrator_enabled = False
            self.admin_button.label = "Atur Administrator Penuh"

            await interaction.response.edit_message(
                content=self.render_summary(),
                view=self,
            )
            return

        warning = (
            "🔴 **PERINGATAN: ADMINISTRATOR PENUH**\n\n"
            "Permission ini memberikan kendali hampir penuh atas server.\n\n"
            "Role dengan Administrator dapat mengelola hampir seluruh "
            "bagian server dan melewati sebagian besar pembatasan "
            "permission kanal.\n\n"
            "**Risiko:** Jika diberikan kepada orang yang salah, "
            "server, kanal, role, dan anggota dapat terkena dampak serius.\n\n"
            "Apakah kamu yakin ingin mengaktifkan Administrator penuh "
            "untuk role ini?"
        )

        await interaction.response.edit_message(
            content=warning,
            view=AdministratorConfirmationView(self),
        )

    @discord.ui.button(
        label="Batal",
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Menu ini khusus Owner.",
                ephemeral=True,
            )
            return

        await interaction.response.edit_message(
            content=(
                "Pembuatan role dibatalkan. "
                "Tidak ada perubahan server."
            ),
            view=None,
        )

        self.stop()


class RoleApprovalView(discord.ui.View):
    def __init__(
        self,
        service: "RoleCreationService",
        approval_id: str,
    ):
        super().__init__(timeout=None)

        self.service = service
        self.approval_id = approval_id

        self.approve.custom_id = f"camatrole:approve:{approval_id}"
        self.reject.custom_id = f"camatrole:reject:{approval_id}"

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Tombol ini khusus Owner server.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Setujui & Buat Role",
        style=discord.ButtonStyle.success,
    )
    async def approve(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        ok, message = self.service.db.decide_approval(
            self.approval_id,
            owner_id=self.service.settings.owner_id,
            actor_id=interaction.user.id,
            decision="APPROVED",
        )

        if not ok:
            await interaction.response.send_message(
                message,
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Persetujuan tercatat. Camat sedang membuat role…",
            ephemeral=True,
        )

        if interaction.message:
            await interaction.message.edit(view=None)

        await self.service.execute_approved(
            self.approval_id,
            interaction.guild,
        )

    @discord.ui.button(
        label="Tolak",
        style=discord.ButtonStyle.danger,
    )
    async def reject(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        row = self.service.db.get_approval(self.approval_id)

        if row is None or row["status"] != "PENDING":
            await interaction.response.send_message(
                "Pengajuan tidak lagi menunggu keputusan.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            RoleRejectModal(self.service, self.approval_id)
        )


class RoleRejectModal(
    discord.ui.Modal,
    title="Alasan Penolakan Role",
):
    reason = discord.ui.TextInput(
        label="Alasan penolakan",
        min_length=3,
        max_length=500,
        style=discord.TextStyle.paragraph,
    )

    def __init__(
        self,
        service: "RoleCreationService",
        approval_id: str,
    ):
        super().__init__(timeout=300)

        self.service = service
        self.approval_id = approval_id

    async def on_submit(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Hanya Owner yang dapat menolak.",
                ephemeral=True,
            )
            return

        ok, message = self.service.db.decide_approval(
            self.approval_id,
            owner_id=self.service.settings.owner_id,
            actor_id=interaction.user.id,
            decision="REJECTED",
            reason=str(self.reason.value),
        )

        await interaction.response.send_message(
            message,
            ephemeral=True,
        )

        if ok and interaction.message:
            await interaction.message.edit(view=None)


class RoleCreationService:
    def __init__(
        self,
        bot: discord.Client,
        settings: Settings,
        db: Database,
    ):
        self.bot = bot
        self.settings = settings
        self.db = db
        self._recovery_done = False

    async def start(
        self,
        message: discord.Message,
        role_name: str,
    ) -> None:
        if message.author.id != self.settings.owner_id:
            await message.reply(
                "⛔ Perintah ini khusus Owner."
            )
            return

        if message.guild is None:
            return

        role_name = role_name.strip()

        if not role_name or len(role_name) > 100:
            await message.reply(
                "Format: `brole Nama Role` "
                "(maksimal 100 karakter)."
            )
            return

        if discord.utils.get(message.guild.roles, name=role_name):
            await message.reply(
                f"Role **{role_name}** sudah ada. "
                "Tidak ada pengajuan dibuat."
            )
            return

        text = await setting("role_creation")
        if not text["enabled"]:
            await message.reply("Fitur buat role sedang dinonaktifkan di Pengaturan.")
            return

        await message.reply(
            fill(text["message"], role=role_name),
            allowed_mentions=discord.AllowedMentions.none(),
            view=RolePurposeLaunchView(
                self,
                message.guild.id,
                role_name,
            ),
        )

    async def submit(
        self,
        guild: discord.Guild | None,
        role_name: str,
        purpose: str,
        permissions: dict[str, bool],
    ) -> tuple[str, str]:
        if guild is None:
            raise RuntimeError(
                "Server asal tidak ditemukan."
            )

        if discord.utils.get(guild.roles, name=role_name):
            raise RuntimeError(
                "Nama role sudah digunakan. "
                "Periksa ulang sebelum mengajukan."
            )

        if not self.settings.approval_channel_id:
            raise RuntimeError(
                "APPROVAL_CHANNEL_ID belum diatur di .env."
            )

        channel = self.bot.get_channel(
            self.settings.approval_channel_id
        )

        if channel is None:
            channel = await self.bot.fetch_channel(
                self.settings.approval_channel_id
            )

        if not hasattr(channel, "send"):
            raise RuntimeError(
                "Approval channel tidak dapat menerima pesan."
            )

        selected = [
            PERMISSION_LABELS[key]
            for key, enabled in permissions.items()
            if enabled and key in PERMISSION_LABELS
        ]

        if permissions.get("administrator", False):
            selected.append(
                "🔴 ADMINISTRATOR PENUH — AKSES HAMPIR SELURUH SERVER"
            )

        description = (
            f"**Server:** {guild.name} (`{guild.id}`)\n"
            f"**Nama Role:** {role_name}\n"
            f"**Tujuan:** {purpose}\n"
            f"**Permission:** "
            + (
                ", ".join(selected)
                if selected
                else "Tidak ada"
            )
        )

        if permissions.get("administrator", False):
            description += (
                "\n\n🔴 **PERINGATAN: Role ini meminta "
                "Administrator penuh.**"
            )

        task_id, approval_id = self.db.create_role_approval(
            title=f"Buat role: {role_name}",
            description=description,
            requested_by=self.settings.owner_id,
            ttl_hours=self.settings.approval_ttl_hours,
            guild_id=guild.id,
            role_name=role_name,
            purpose=purpose,
            permissions=permissions,
        )

        embed = discord.Embed(
            title="Pengajuan Pembuatan Role",
            description=description[:4000],
            color=(
                discord.Color.red()
                if permissions.get("administrator", False)
                else discord.Color.orange()
            ),
        )

        embed.add_field(
            name="Task ID",
            value=task_id,
            inline=True,
        )
        embed.add_field(
            name="Approval ID",
            value=approval_id,
            inline=True,
        )
        embed.add_field(
            name="Status",
            value="Menunggu keputusan Owner",
            inline=False,
        )

        try:
            await channel.send(
                content=(
                    f"<@{self.settings.owner_id}> "
                    "Mohon tinjau pengajuan role ini."
                ),
                embed=embed,
                view=RoleApprovalView(self, approval_id),
                allowed_mentions=discord.AllowedMentions(
                    users=True
                ),
            )

        except Exception:
            self.db.audit(
                "system",
                "ROLE_APPROVAL_DELIVERY_FAILED",
                task_id,
                approval_id,
            )
            raise

        return task_id, approval_id

    async def restore_views(self) -> None:
        for approval_id in self.db.list_pending_role_approvals():
            self.bot.add_view(
                RoleApprovalView(self, approval_id)
            )

    async def recover_approved(self) -> None:
        if self._recovery_done:
            return

        self._recovery_done = True

        # Approval yang tercatat sebelum Camat sempat mengeksekusi
        # akan dilanjutkan.
        # Status CREATING yang terputus dikarantina FAILED,
        # bukan diulang otomatis untuk menghindari role ganda.
        for approval_id in self.db.recover_role_creation_jobs():
            await self.execute_approved(
                approval_id,
                None,
            )

    async def execute_approved(
        self,
        approval_id: str,
        guild: discord.Guild | None,
    ) -> None:
        job = self.db.claim_role_creation(approval_id)

        if job is None:
            return

        try:
            if guild is None or str(guild.id) != job["guild_id"]:
                guild = self.bot.get_guild(
                    int(job["guild_id"])
                )

            if guild is None:
                raise RuntimeError(
                    "Server asal tidak tersedia pada Camat."
                )

            # Periksa ulang sebelum pembuatan role.
            if discord.utils.get(
                guild.roles,
                name=job["role_name"],
            ):
                raise RuntimeError(
                    "Nama role sudah dipakai sebelum eksekusi. "
                    "Role tidak dibuat."
                )

            me = guild.get_member(self.bot.user.id)

            if me is None:
                raise RuntimeError(
                    "Data member Pak Camat tidak ditemukan di server."
                )

            logging.info(
                "[ROLE DEBUG] Bot=%s | Bot ID=%s | Manage Roles=%s | "
                "Administrator=%s | Top Role=%s | Top Position=%s",
                me.name,
                me.id,
                me.guild_permissions.manage_roles,
                me.guild_permissions.administrator,
                me.top_role.name,
                me.top_role.position,
            )

            if me.top_role <= guild.default_role:
                raise RuntimeError(
                    "Posisi role tertinggi Pak Camat tidak memadai."
                )

            raw = json.loads(job["permissions_json"])
            perms = discord.Permissions.none()

            for key, enabled in raw.items():
                if key in PERMISSION_LABELS or key == "administrator":
                    setattr(
                        perms,
                        key,
                        bool(enabled),
                    )

            fresh_member = await guild.fetch_member(
                self.bot.user.id
            )

            logging.info(
                "[ROLE PERMISSION CHECK] "
                "Guild=%s | Guild ID=%s | "
                "Bot ID=%s | "
                "Manage Roles Cached=%s | "
                "Manage Roles Fresh=%s | "
                "Administrator Fresh=%s | "
                "Permissions Value=%s | "
                "Roles=%s",
                guild.name,
                guild.id,
                self.bot.user.id,
                me.guild_permissions.manage_roles,
                fresh_member.guild_permissions.manage_roles,
                fresh_member.guild_permissions.administrator,
                fresh_member.guild_permissions.value,
                [
                    (role.name, role.id, role.position)
                    for role in fresh_member.roles
                ],
            )

            role = await guild.create_role(
                name=job["role_name"],
                permissions=perms,
                mentionable=False,
                hoist=False,
                reason=(
                    f"Disetujui Owner {self.settings.owner_id}; "
                    f"approval {approval_id}"
                ),
            )

            self.db.finish_role_creation(
                approval_id,
                success=True,
                role_id=role.id,
            )

            logging.info(
                "Role %s (%s) dibuat dari approval %s",
                role.name,
                role.id,
                approval_id,
            )

        except Exception as exc:
            logging.error(
                "Eksekusi pembuatan role gagal: approval=%s error_type=%s",
                approval_id, type(exc).__name__,
            )

            self.db.finish_role_creation(
                approval_id,
                success=False,
                error=type(exc).__name__,
            )


class RolePurposeLaunchView(discord.ui.View):
    def __init__(
        self,
        service: RoleCreationService,
        guild_id: int,
        role_name: str,
    ):
        super().__init__(timeout=300)

        self.service = service
        self.guild_id = guild_id
        self.role_name = role_name

    @discord.ui.button(
        label="Isi Tujuan Role",
        style=discord.ButtonStyle.primary,
    )
    async def open_modal(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if interaction.user.id != self.service.settings.owner_id:
            await interaction.response.send_message(
                "Fitur ini khusus Owner.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            RolePurposeModal(
                self.service,
                self.guild_id,
                self.role_name,
            )
        )

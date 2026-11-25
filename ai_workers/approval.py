from __future__ import annotations
import re
import discord
from typing import Awaitable, Callable
from .database import Database
from .config import Settings

class RejectionReasonModal(discord.ui.Modal, title="Alasan penolakan"):
    reason = discord.ui.TextInput(label="Kenapa pengajuan ditolak?", style=discord.TextStyle.paragraph,
                                  min_length=3, max_length=1000, required=True,
                                  placeholder="Contoh: jadwal bentrok; cari waktu alternatif.")
    def __init__(
        self,
        db: Database,
        settings: Settings,
        approval_id: str,
        on_rejected=None,
        audit_action: str | None = None,
    ):
        super().__init__(timeout=300)
        self.db, self.settings, self.approval_id = db, settings, approval_id
        self.on_rejected = on_rejected
        self.audit_action = audit_action

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.settings.owner_id:
            await interaction.response.send_message("Hanya Owner yang dapat menolak pengajuan.", ephemeral=True)
            return
        ok, message = self.db.decide_approval(
            self.approval_id,
            owner_id=self.settings.owner_id,
            actor_id=interaction.user.id,
            decision="REJECTED",
            reason=str(self.reason.value),
            audit_action=self.audit_action,
        )
        await interaction.response.send_message(message, ephemeral=True)
        if ok and interaction.message:
            await interaction.message.edit(view=None)
        if ok and self.on_rejected:
            await self.on_rejected(interaction, self.approval_id, str(self.reason.value))

class ApprovalView(discord.ui.View):
    def __init__(self, db: Database, settings: Settings, approval_id: str, on_rejected=None):
        super().__init__(timeout=None)
        self.db, self.settings, self.approval_id = db, settings, approval_id
        self.on_rejected = on_rejected
        self.approve.custom_id = f"aiworker:approve:{approval_id}"
        self.reject.custom_id = f"aiworker:reject:{approval_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.settings.owner_id:
            await interaction.response.send_message("Tombol ini khusus Owner server.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Setujui", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        ok, message = self.db.decide_approval(self.approval_id, owner_id=self.settings.owner_id,
                                             actor_id=interaction.user.id, decision="APPROVED")
        await interaction.response.send_message(message, ephemeral=True)
        if ok and interaction.message:
            await interaction.message.edit(view=None)

    @discord.ui.button(label="Tolak", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        row = self.db.get_approval(self.approval_id)
        if row is None or row["status"] != "PENDING":
            await interaction.response.send_message("Pengajuan ini tidak lagi menunggu keputusan.", ephemeral=True)
            return
        await interaction.response.send_modal(RejectionReasonModal(self.db, self.settings, self.approval_id, self.on_rejected))

class ManagerProposalApprovalView(discord.ui.View):
    """Owner chooses the original Marketing proposal or Manager's alternative."""

    def __init__(self, db: Database, settings: Settings, approval_id: str, on_rejected=None):
        super().__init__(timeout=None)
        self.db, self.settings, self.approval_id = db, settings, approval_id
        self.on_rejected = on_rejected
        self.choose_marketing.custom_id = f"aiworker:choose_marketing:{approval_id}"
        self.choose_manager.custom_id = f"aiworker:choose_manager:{approval_id}"
        self.reject.custom_id = f"aiworker:reject_choice:{approval_id}"
        self.reject_and_halt.custom_id = f"aiworker:reject_choice_halt:{approval_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.settings.owner_id:
            await interaction.response.send_message(
                "Tombol ini khusus Owner server.", ephemeral=True
            )
            return False
        return True

    async def _choose(self, interaction: discord.Interaction, choice: str) -> None:
        ok, message = self.db.decide_approval(
            self.approval_id,
            owner_id=self.settings.owner_id,
            actor_id=interaction.user.id,
            decision="APPROVED",
            reason=choice,
        )
        await interaction.response.send_message(message, ephemeral=True)
        if ok and interaction.message:
            await interaction.message.edit(view=None)

    @discord.ui.button(label="Pilih Usulan Marketing", style=discord.ButtonStyle.primary)
    async def choose_marketing(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._choose(interaction, "OWNER_SELECTED_MARKETING")

    @discord.ui.button(label="Pilih Usulan Manager", style=discord.ButtonStyle.success)
    async def choose_manager(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._choose(interaction, "OWNER_SELECTED_MANAGER")

    @discord.ui.button(label="Tolak Keduanya", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        row = self.db.get_approval(self.approval_id)
        if row is None or row["status"] != "PENDING":
            await interaction.response.send_message(
                "Pengajuan ini tidak lagi menunggu keputusan.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            RejectionReasonModal(
                self.db, self.settings, self.approval_id, self.on_rejected
            )
        )

    @discord.ui.button(
        label="Tolak Keduanya & Hentikan",
        style=discord.ButtonStyle.secondary,
    )
    async def reject_and_halt(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        row = self.db.get_approval(self.approval_id)
        if row is None or row["status"] != "PENDING":
            await interaction.response.send_message(
                "Pengajuan ini tidak lagi menunggu keputusan.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            RejectionReasonModal(
                self.db,
                self.settings,
                self.approval_id,
                audit_action="MANAGER_PROPOSAL_REJECTED_AND_HALTED",
            )
        )


async def submit_approval(bot: discord.Client, db: Database, settings: Settings, *,
                          title: str, description: str, worker: str = "AI Manager",
                          requested_by: str = "ai_worker", parent_task_id: str | None = None, on_rejected=None) -> tuple[str, str]:
    """Create a pending proposal and post it. Does NOT execute the proposed action."""
    if not settings.approval_channel_id:
        raise RuntimeError("AI_APPROVAL_CHANNEL_ID belum dikonfigurasi; pengajuan tidak dibuat.")
    channel = bot.get_channel(settings.approval_channel_id)
    if channel is None:
        channel = await bot.fetch_channel(settings.approval_channel_id)
    if not hasattr(channel, "send"):
        raise RuntimeError("Approval channel tidak mendukung pengiriman pesan.")
    task_id, approval_id = db.create_approval_task(title=title, description=description, worker=worker,
        requested_by=requested_by, ttl_hours=settings.approval_ttl_hours, parent_task_id=parent_task_id)
    row = db.get_approval(approval_id)
    display_description = re.sub(
        r"(?m)^DELIVERABLE_TYPE=(NATIVE_POLL|TEXT_PUBLICATION)$",
        lambda match: (
            "Format publikasi: Discord Poll asli"
            if match.group(1) == "NATIVE_POLL"
            else "Format publikasi: Pesan teks"
        ),
        description,
    )
    embed = discord.Embed(
        title=f"Pengajuan AI: {title}",
        description=display_description[:4000],
        color=discord.Color.orange(),
    )
    embed.add_field(name="Worker", value=worker[:256], inline=True)
    embed.add_field(name="Task ID", value=task_id, inline=True)
    embed.add_field(name="Approval ID", value=approval_id, inline=False)
    embed.add_field(name="Status", value="Menunggu keputusan Owner", inline=False)
    embed.set_footer(text=f"Berlaku hingga {row['expires_at']} UTC · Persetujuan hanya untuk rencana ini")
    has_marketing_choice = (
        worker == "AI Manager Proposal"
        and "<<<MARKETING_ORIGINAL_START>>>" in description
        and "Tidak ada usulan spesifik Marketing yang tercatat" not in description
    )
    approval_view = (
        ManagerProposalApprovalView(db, settings, approval_id, on_rejected)
        if has_marketing_choice
        else ApprovalView(db, settings, approval_id, on_rejected)
    )
    try:
        await channel.send(content=f"<@{settings.owner_id}> Pengajuan baru memerlukan keputusan Owner.",
                           embed=embed, view=approval_view, allowed_mentions=discord.AllowedMentions(users=True))
    except Exception:
        # Preserve the record for audit/recovery, but do not pretend it was delivered.
        db.audit("system", "APPROVAL_DELIVERY_FAILED", task_id, approval_id)
        raise
    return task_id, approval_id

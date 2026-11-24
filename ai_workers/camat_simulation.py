from __future__ import annotations

import discord
from ai_workers.camat_config import (
    CREATOR_ROLE_NAME, TEST_CHANNEL_ID,
)

class SimulasiMemberView(discord.ui.View):

    def __init__(self, guild):
        super().__init__(timeout=180)
        self.guild = guild

    async def interaction_check(self, interaction):

        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "Simulasi ini hanya bisa digunakan administrator.",
                ephemeral=True
            )
            return False

        if interaction.channel_id != TEST_CHANNEL_ID:
            await interaction.response.send_message(
                "Tombol ini hanya berlaku di channel moderator.",
                ephemeral=True
            )
            return False

        return True

    @discord.ui.button(
        label="Ya, saya streamer",
        style=discord.ButtonStyle.success
    )
    async def pilih_ya(self, interaction, button):

        role = discord.utils.get(
            self.guild.roles,
            name=CREATOR_ROLE_NAME
        )

        status_role = (
            "✅ Role Konten Kreator tersedia."
            if role
            else "⚠️ Role Konten Kreator belum ditemukan."
        )

        await interaction.response.edit_message(
            content=(
                "**🧪 HASIL SIMULASI: MEMBER MEMILIH YA**\n\n"
                "👤 Member contoh: `ContohMember`\n"
                "🎥 Jawaban: Ya, saya streamer.\n"
                f"{status_role}\n"
                "✅ Alur pemberian role berhasil disimulasikan.\n"
                "📢 Alur pengumuman sambutan berhasil disimulasikan.\n\n"
                "⚠️ Simulasi saja: tidak ada role yang diberikan "
                "dan tidak ada pengumuman asli yang dikirim."
            ),
            view=None
        )

    @discord.ui.button(
        label="Tidak",
        style=discord.ButtonStyle.secondary
    )
    async def pilih_tidak(self, interaction, button):

        await interaction.response.edit_message(
            content=(
                "**🧪 HASIL SIMULASI: MEMBER MEMILIH TIDAK**\n\n"
                "👤 Member contoh: `ContohMember`\n"
                "🎥 Jawaban: Bukan streamer.\n"
                "ℹ️ Role Konten Kreator tidak diberikan.\n"
                "📢 Alur pengumuman sambutan berhasil disimulasikan.\n\n"
                "⚠️ Simulasi saja: tidak ada role yang diubah "
                "dan tidak ada pengumuman asli yang diposting."
            ),
            view=None
        )

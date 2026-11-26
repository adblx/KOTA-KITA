
from __future__ import annotations

import logging
import os

import discord
from ai_workers.config import env_int


log = logging.getLogger(__name__)

COMMAND_NAME = "camatkirim"
ALLOWED_ROLE_IDS = {
    int(value.strip())
    for value in os.getenv("CAMAT_MESSAGE_ALLOWED_ROLE_IDS", "").split(",")
    if value.strip().isdigit()
}
OWNER_ID = env_int("DISCORD_OWNER_ID", 0, minimum=0)
PAGE_SIZE = 25
VIEW_TIMEOUT = 180
EMBED_COLOR = discord.Color.blurple()


def _is_authorized(member: discord.Member) -> bool:
    if OWNER_ID and member.id == OWNER_ID:
        return True
    return any(role.id in ALLOWED_ROLE_IDS for role in member.roles)


def _text_channels(guild: discord.Guild) -> list[discord.TextChannel]:
    return sorted(
        guild.text_channels,
        key=lambda channel: (
            channel.category.name.casefold() if channel.category else "",
            channel.name.casefold(),
        ),
    )


def _create_embed(content: str) -> discord.Embed:
    return discord.Embed(
        description=content,
        color=EMBED_COLOR,
    )


class _ChannelSelect(discord.ui.Select):
    def __init__(self, view: "_ChannelPicker", channels: list[discord.TextChannel]):
        self.picker = view
        options = [
            discord.SelectOption(
                label=channel.name[:100],
                value=str(channel.id),
                description=(
                    f"{channel.category.name} • #{channel.name}"
                    if channel.category
                    else f"#{channel.name}"
                )[:100],
            )
            for channel in channels
        ]
        super().__init__(
            placeholder="Pilih channel tujuan...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.picker.send_to_selected_channel(
            interaction, int(self.values[0])
        )


class _ChannelPicker(discord.ui.View):
    def __init__(
        self,
        *,
        requester_id: int,
        channels: list[discord.TextChannel],
        content: str,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.requester_id = requester_id
        self.channels = channels
        self.content = content
        self.page = 0
        self.message: discord.Message | None = None
        self._refresh_items()

    def _refresh_items(self) -> None:
        self.clear_items()
        start = self.page * PAGE_SIZE
        page_channels = self.channels[start : start + PAGE_SIZE]
        self.add_item(_ChannelSelect(self, page_channels))

        if len(self.channels) > PAGE_SIZE:
            previous_button = discord.ui.Button(
                label="Sebelumnya",
                style=discord.ButtonStyle.secondary,
                disabled=self.page == 0,
                row=1,
            )
            next_button = discord.ui.Button(
                label="Berikutnya",
                style=discord.ButtonStyle.secondary,
                disabled=(start + PAGE_SIZE) >= len(self.channels),
                row=1,
            )
            previous_button.callback = self.previous_page
            next_button.callback = self.next_page
            self.add_item(previous_button)
            self.add_item(next_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Menu ini hanya bisa digunakan oleh orang yang menjalankan perintah.",
                ephemeral=True,
            )
            return False

        if not isinstance(interaction.user, discord.Member) or not _is_authorized(
            interaction.user
        ):
            await interaction.response.send_message(
                "Akses kamu sudah tidak berlaku.",
                ephemeral=True,
            )
            return False

        return True

    async def previous_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self._refresh_items()
        await interaction.response.edit_message(view=self)

    async def next_page(self, interaction: discord.Interaction) -> None:
        last_page = max(0, (len(self.channels) - 1) // PAGE_SIZE)
        self.page = min(last_page, self.page + 1)
        self._refresh_items()
        await interaction.response.edit_message(view=self)

    async def send_to_selected_channel(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "Server tidak ditemukan.", ephemeral=True
            )
            return

        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Channel tujuan sudah tidak tersedia.", ephemeral=True
            )
            return

        bot_member = guild.me
        if bot_member is None:
            await interaction.response.send_message(
                "Data bot di server tidak ditemukan.", ephemeral=True
            )
            return

        permissions = channel.permissions_for(bot_member)
        if not permissions.view_channel or not permissions.send_messages:
            await interaction.response.send_message(
                f"Pak Camat tidak punya izin melihat atau mengirim pesan di {channel.mention}.",
                ephemeral=True,
            )
            return

        if not permissions.embed_links:
            await interaction.response.send_message(
                f"Pak Camat tidak memiliki izin Embed Links di {channel.mention}.",
                ephemeral=True,
            )
            return

        try:
            await channel.send(embed=_create_embed(self.content))
        except discord.Forbidden:
            await interaction.response.send_message(
                "Discord menolak pengiriman Embed. Periksa izin Pak Camat di channel tersebut.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            log.exception("Gagal mengirim Embed melalui fitur %s", COMMAND_NAME)
            await interaction.response.send_message(
                "Pesan gagal dikirim karena terjadi kesalahan Discord.",
                ephemeral=True,
            )
            return

        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(
            content=f"Embed berhasil dikirim ke {channel.mention}.",
            view=self,
        )
        self.stop()


async def handle_message_command(
    message: discord.Message,
    command: str,
    raw_content: str,
) -> bool:
    """Handle camatkirim <pesan>; return True when the command was consumed."""
    if command.lower() != COMMAND_NAME:
        return False

    if message.guild is None or not isinstance(message.author, discord.Member):
        return True

    if not _is_authorized(message.author):
        await message.channel.send(
            "Kamu tidak punya izin menggunakan fitur pengiriman pesan Pak Camat.",
            mention_author=False,
        )
        return True

    _, separator, content = raw_content.partition(" ")
    content = content.strip() if separator else ""

    if not content:
        await message.channel.send(
            "Format: `camatkirim <isi pesan>`",
            mention_author=False,
        )
        return True

    if len(content) > 2000:
        await message.channel.send(
            "Pesan terlalu panjang. Batas pesan adalah 2.000 karakter.",
            mention_author=False,
        )
        return True

    channels = _text_channels(message.guild)
    if not channels:
        await message.channel.send(
            "Tidak ada channel teks yang tersedia di server ini.",
            mention_author=False,
        )
        return True

    view = _ChannelPicker(
        requester_id=message.author.id,
        channels=channels,
        content=content,
    )
    page_count = (len(channels) + PAGE_SIZE - 1) // PAGE_SIZE

    try:
        view.message = await message.channel.send(
            f"Pilih channel tujuan untuk Embed-mu. "
            f"({len(channels)} channel, {page_count} halaman)",
            view=view,
            mention_author=False,
        )
    except discord.HTTPException:
        log.exception("Gagal menampilkan pemilih channel Pak Camat")
        await message.channel.send(
            "Menu pemilihan channel gagal ditampilkan. Periksa izin bot.",
            mention_author=False,
        )

    return True

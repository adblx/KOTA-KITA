from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

from ai_workers.config import (
    CAMAT_SUGGESTION_CHANNEL_ID,
    CAMAT_SUGGESTION_INTAKE_CHANNEL_ID,
)

log = logging.getLogger(__name__)

_PANEL_MARKER = "KOTA_KITA_SARAN_PANEL"
_PANEL_CUSTOM_ID = "kota_kita:open_suggestion"


def _safe_name(value: str) -> str:
    value = discord.utils.escape_markdown(value.strip(), as_needed=True)
    return value.replace("@", "@\u200b")[:80] or "Anonim"


async def _get_text_channel(bot: discord.Client, channel_id: int):
    if channel_id <= 0:
        return None

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            log.exception("[CAMAT SARAN] Gagal mengambil channel %s.", channel_id)
            return None

    return channel if isinstance(channel, discord.TextChannel) else None


async def _send_suggestion_message(
    channel: discord.TextChannel,
    *,
    display_name: str,
    suggestion: str,
) -> discord.Message | None:
    created_at = datetime.now(ZoneInfo("Asia/Jakarta"))
    timestamp_text = (
        f"{created_at.strftime('%d/%m/%Y')} "
        f"{created_at.hour}:{created_at.strftime('%M')}"
    )
    embed = discord.Embed(
        title="💡 SARAN WARGA KOTA KITA",
        description=suggestion,
        color=discord.Color.gold(),
    )
    embed.add_field(name="Pengirim", value=display_name, inline=False)
    embed.set_footer(
        text=f"KOTA KITA | Kotak Saran • {timestamp_text}"
    )

    try:
        sent = await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        log.exception("[CAMAT SARAN] Gagal mengirim saran ke channel %s.", channel.id)
        return None

    try:
        await sent.create_thread(
            name="Berikan tanggapan",
            auto_archive_duration=1440,
        )
    except discord.Forbidden:
        log.error(
            "[CAMAT SARAN] Tidak punya izin membuat thread di channel %s.",
            channel.id,
        )
    except discord.HTTPException:
        log.exception("[CAMAT SARAN] Gagal membuat thread di channel %s.", channel.id)

    for emoji in ("✅", "❌"):
        try:
            await sent.add_reaction(emoji)
        except discord.HTTPException:
            log.exception("[CAMAT SARAN] Gagal memasang reaksi %s.", emoji)

    return sent


async def publish_suggestion(
    bot: discord.Client,
    *,
    sender_name: str,
    suggestion: str,
    anonymous: bool = False,
) -> discord.Message | None:
    """Publish publicly; privately record the real sender for anonymous suggestions."""
    public_channel = await _get_text_channel(
        bot, CAMAT_SUGGESTION_INTAKE_CHANNEL_ID
    )
    if public_channel is None:
        log.error("[CAMAT SARAN] Channel publik belum tersedia.")
        return None

    clean_suggestion = suggestion.strip()
    if not clean_suggestion or len(clean_suggestion) > 500:
        return None

    real_name = _safe_name(sender_name)
    public_name = "Anonim" if anonymous else real_name

    # Public channel always follows the sender's anonymity choice.
    public_message = await _send_suggestion_message(
        public_channel,
        display_name=public_name,
        suggestion=clean_suggestion,
    )
    if public_message is None:
        return None

    # Only anonymous submissions are copied to the private owner/admin archive.
    if anonymous:
        archive_channel = await _get_text_channel(
            bot, CAMAT_SUGGESTION_CHANNEL_ID
        )
        if archive_channel is None:
            log.error(
                "[CAMAT SARAN] Saran anonim sudah tampil secara publik, "
                "tetapi channel arsip tidak tersedia."
            )
        else:
            archive_message = await _send_suggestion_message(
                archive_channel,
                display_name=real_name,
                suggestion=clean_suggestion,
            )
            if archive_message is None:
                log.error(
                    "[CAMAT SARAN] Saran anonim tampil secara publik, "
                    "tetapi gagal dicatat di channel arsip."
                )

    return public_message


class SuggestionModal(discord.ui.Modal, title="Kirim Saran"):
    nama = discord.ui.TextInput(
        label="Nama (opsional)",
        placeholder="Kosongkan jika ingin anonim",
        required=False,
        max_length=50,
    )
    saran = discord.ui.TextInput(
        label="Saran",
        placeholder="Tulis saran kamu (maksimal 500 karakter)",
        style=discord.TextStyle.paragraph,
        required=True,
        min_length=1,
        max_length=500,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.channel_id != CAMAT_SUGGESTION_INTAKE_CHANNEL_ID:
            await interaction.response.send_message(
                "❌ Formulir ini hanya berlaku dari channel Kirim Saran.",
                ephemeral=True,
            )
            return

        name = str(self.nama.value or "").strip()
        suggestion = str(self.saran.value or "").strip()
        if not suggestion:
            await interaction.response.send_message(
                "❌ Saran tidak boleh kosong.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "✅ Saran kamu berhasil dikirim. Terima kasih sudah membantu KOTA KITA!",
            ephemeral=True,
        )
        await asyncio.sleep(4)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            log.debug("[CAMAT SARAN] Pesan konfirmasi sudah tidak tersedia untuk dihapus.")

        sent = await publish_suggestion(
            interaction.client,
            sender_name=name or interaction.user.display_name,
            suggestion=suggestion,
            anonymous=not bool(name),
        )
        if sent is None:
            try:
                await interaction.followup.send(
                    "❌ Saran gagal dipublikasikan. Silakan coba lagi.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                log.exception("[CAMAT SARAN] Gagal mengirim notifikasi kegagalan.")


class SuggestionPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Tambah Saran",
        emoji="💡",
        style=discord.ButtonStyle.primary,
        custom_id=_PANEL_CUSTOM_ID,
    )
    async def open_suggestion(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if interaction.guild is None or interaction.channel_id != CAMAT_SUGGESTION_INTAKE_CHANNEL_ID:
            await interaction.response.send_message(
                "❌ Tombol ini hanya bisa digunakan di channel Kirim Saran.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(SuggestionModal())


async def ensure_suggestion_panel(bot: discord.Client) -> None:
    """Create or update the suggestion panel without duplicating it."""
    channel = await _get_text_channel(bot, CAMAT_SUGGESTION_INTAKE_CHANNEL_ID)
    if channel is None:
        log.warning(
            "[CAMAT SARAN] Channel intake belum tersedia. Periksa CAMAT_SUGGESTION_INTAKE_CHANNEL_ID."
        )
        return

    try:
        existing_panel = None
        async for message in channel.history(limit=50):
            if message.author.id == bot.user.id and any(
                embed.footer and _PANEL_MARKER in embed.footer.text
                for embed in message.embeds
            ):
                existing_panel = message
                break

        created_at = datetime.now(ZoneInfo("Asia/Jakarta"))
        timestamp_text = (
            f"{created_at.strftime('%d/%m/%Y')} "
            f"{created_at.hour}:{created_at.strftime('%M')}"
        )
        embed = discord.Embed(
            title="💡 SARAN WARGA KOTA KITA",
            description=(
                "Punya saran untuk KOTA KITA?\\n"
                "Tekan tombol **Tambah Saran** di bawah pesan ini.\\n\\n"
                "Nama boleh dikosongkan untuk mengirim secara anonim. "
                "Saran maksimal 500 karakter."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(name="Pengirim", value="KOTA KITA", inline=False)
        embed.set_footer(
            text=f"KOTA KITA | Kotak Saran • {timestamp_text} | {_PANEL_MARKER}"
        )

        if existing_panel:
            await existing_panel.edit(
                embed=embed,
                view=SuggestionPanelView(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            log.info("[CAMAT SARAN] Panel kirim saran berhasil diperbarui.")
        else:
            await channel.send(
                embed=embed,
                view=SuggestionPanelView(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            log.info("[CAMAT SARAN] Panel kirim saran berhasil dipasang.")
    except discord.Forbidden:
        log.error("[CAMAT SARAN] Tidak punya izin membaca riwayat atau mengirim pesan di channel intake.")
    except discord.HTTPException:
        log.exception("[CAMAT SARAN] Gagal memasang panel kirim saran.")


async def handle_owner_suggestion(
    bot: discord.Client,
    message: discord.Message,
    content: str,
) -> bool:
    """Handle the owner's plain-text 'saran <message>' command."""
    suggestion = content.partition(" ")[2].strip()
    if not suggestion:
        await message.reply(
            "Format: `saran isi pesan` (maksimal 500 karakter).",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if len(suggestion) > 500:
        await message.reply(
            "❌ Saran maksimal 500 karakter.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    sent = await publish_suggestion(
        bot,
        sender_name=message.author.display_name,
        suggestion=suggestion,
    )
    if sent is None:
        await message.reply(
            "❌ Saran gagal dikirim. Periksa konfigurasi channel tujuan dan izin Pak Camat.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    return True

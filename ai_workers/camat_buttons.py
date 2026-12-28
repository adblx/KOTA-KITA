"""Tombol pada pesan embed: balas pribadi, link, minta role, dan lepas role.

Isi tiap tombol disimpan di database, sehingga tombol tetap berfungsi setelah restart.
"""
import asyncio
import logging
import os

import discord

# Nama role dicocokkan tanpa emoji, spasi, dan huruf besar/kecil.
STAFF_ROLES = {"owner", "walikota", "wakilwalikota", "sekretaris", "eventorganizer",
               "pengurus", "developer", "satpol", "humas"}
CASE_ROLES = {"pelapor", "terlapor", "saksi", "narapidana"}  # diatur oleh alur kasus
VERIFIER_ROLES = {"owner", "walikota", "wakilwalikota", "sekretaris", "pengurus"}
_DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages",
              "manage_webhooks", "manage_nicknames", "manage_threads", "kick_members", "ban_members",
              "moderate_members", "mention_everyone", "view_audit_log", "move_members",
              "mute_members", "deafen_members")
STYLES = {"blue": discord.ButtonStyle.primary, "grey": discord.ButtonStyle.secondary,
          "green": discord.ButtonStyle.success, "red": discord.ButtonStyle.danger}


def name_key(name: str) -> str:
    return "".join(char for char in name.lower() if char.isalpha())


def is_self_service(role, guild) -> bool:
    """Role yang boleh diminta atau dilepas lewat tombol."""
    return (not role.is_default() and not role.managed and role < guild.me.top_role
            and not any(getattr(role.permissions, name) for name in _DANGEROUS)
            and name_key(role.name) not in STAFF_ROLES | CASE_ROLES)


def is_verifier(member, guild) -> bool:
    if member.id == guild.owner_id or str(member.id) == os.getenv("DISCORD_OWNER_ID", "").strip():
        return True
    return any(name_key(role.name) in VERIFIER_ROLES for role in member.roles)


def build_view(buttons, ids) -> discord.ui.View | None:
    """Susun tombol; `ids` adalah nomor simpanan untuk tiap tombol."""
    if not buttons:
        return None
    view = discord.ui.View(timeout=None)
    for index, (config, button_id) in enumerate(zip(buttons, ids)):
        if config["action"] == "link":
            view.add_item(discord.ui.Button(label=config["label"], url=config["url"], row=index // 5))
        else:
            view.add_item(ActionButton(button_id, config["label"], STYLES[config["style"]], index // 5))
    return view


def read_buttons(message):
    """(daftar tombol buatan aplikasi, True bila pesan punya komponen lain)."""
    from control_center_api import get_button

    buttons, foreign = [], False
    for row in message.components:
        for component in getattr(row, "children", [row]):
            custom_id = getattr(component, "custom_id", None) or ""
            url = getattr(component, "url", None)
            if url:
                buttons.append({"label": component.label or "Link", "style": "grey", "action": "link", "url": url})
                continue
            config = get_button(int(custom_id[7:])) if custom_id.startswith("kk:btn:") else None
            if config:
                buttons.append(config)
            else:
                foreign = True
    return buttons, foreign


REPLY_SECONDS = 10  # balasan pribadi hilang sendiri setelah ini
LONG_REPLY_SECONDS = 30  # teks panjang diberi waktu baca lebih lama
LONG_TEXT = 200  # lebih dari sekian karakter dianggap panjang
_timers = {}  # nomor pesan pribadi -> tugas penghapusnya
_waiting = {}  # nomor balasan bertombol -> cara menghapusnya setelah tombol ditekan


def _cancel_delete(key):
    task = _timers.pop(key, None)
    if task:
        task.cancel()


def _delete_later(key, delete, seconds=None):
    _cancel_delete(key)

    async def run():
        await asyncio.sleep(seconds or REPLY_SECONDS)
        _timers.pop(key, None)
        try:
            await delete()
        except discord.HTTPException:
            pass  # sudah ditutup member atau kedaluwarsa

    _timers[key] = asyncio.create_task(run())


def _used(message):
    """Tombol pada balasan pribadi ditekan: mulai hitungan hapus balasan itu."""
    waiting = _waiting.pop(getattr(message, "id", None), None)
    if waiting:
        _delete_later(message.id, *waiting)


async def _private(interaction, text, **kwargs):
    """Balasan yang hanya dilihat penekan.

    Tanpa tombol: hitungan hapus mulai saat muncul. Bertombol: mulai setelah tombolnya dipakai.
    Lamanya 10 detik, atau 30 detik untuk teks panjang.
    """
    kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
    seconds = LONG_REPLY_SECONDS if len(text) > LONG_TEXT else None
    if interaction.response.is_done():
        sent = await interaction.followup.send(text, ephemeral=True, wait=True, **kwargs)
        delete = sent.delete
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)
        delete = interaction.delete_original_response
        sent = await interaction.original_response() if "view" in kwargs else interaction
    if "view" not in kwargs:
        _delete_later(sent.id, delete, seconds)
        return
    if len(_waiting) > 500:  # buang catatan lama yang tombolnya tidak pernah ditekan
        _waiting.pop(next(iter(_waiting)))
    _waiting[sent.id] = (delete, seconds)


class RolePicker(discord.ui.View):
    def __init__(self, placeholder, roles, on_pick):
        super().__init__(timeout=180)
        select = discord.ui.Select(
            placeholder=placeholder,
            options=[discord.SelectOption(label=role.name[:100], value=str(role.id)) for role in roles[:25]])

        async def picked(interaction):
            _used(interaction.message)
            await on_pick(interaction, int(select.values[0]))

        select.callback = picked
        self.add_item(select)


async def request_role(interaction, role_id: int, channel_id: int):
    """Kirim permintaan role ke channel verifikasi."""
    from control_center_api import create_role_request, drop_role_request

    await interaction.response.defer(ephemeral=True, thinking=True)
    guild, member = interaction.guild, interaction.user
    role, channel = guild.get_role(role_id), guild.get_channel(channel_id)
    if role is None or not is_self_service(role, guild):
        await _private(interaction, "Role ini tidak bisa diminta.")
        return
    if channel is None:
        await _private(interaction, "Channel verifikasi tidak ditemukan. Hubungi admin.")
        return
    request_id = await asyncio.to_thread(create_role_request, guild.id, member.id, role.id)
    if request_id is None:
        await _private(interaction, f"Permintaanmu untuk **{role.name}** masih menunggu verifikasi.")
        return
    embed = discord.Embed(title="Permintaan Role", color=0xC993BE)
    embed.add_field(name="Member", value=member.mention)
    embed.add_field(name="Role", value=role.mention)
    embed.add_field(name="Status", value="Menunggu verifikasi", inline=False)
    view = discord.ui.View(timeout=None)
    view.add_item(DecisionButton(request_id, "ok"))
    view.add_item(DecisionButton(request_id, "no"))
    try:
        await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        await asyncio.to_thread(drop_role_request, request_id)
        await _private(interaction, "Permintaan gagal dikirim. Hubungi admin.")
        return
    await _private(interaction, f"Permintaan role **{role.name}** terkirim. Tunggu verifikasi admin.")


ROLES_PER_PAGE = 20


class RoleRemover(discord.ui.View):
    """Satu tombol per role yang bisa dilepas, dengan halaman bila jumlahnya banyak."""

    def __init__(self, guild, roles, page=0):
        super().__init__(timeout=300)
        self.guild, self.roles = guild, list(roles)
        self.pages = max(1, -(-len(self.roles) // ROLES_PER_PAGE))
        self.page = max(0, min(page, self.pages - 1))
        start = self.page * ROLES_PER_PAGE
        for index, role in enumerate(self.roles[start:start + ROLES_PER_PAGE]):
            self._button(role.name[:80], discord.ButtonStyle.secondary, index // 5, self._remove(role.id))
        if self.pages > 1:
            self._button("\u25c0 Sebelumnya", discord.ButtonStyle.primary, 4, self._turn(-1), self.page == 0)
            self._button("Berikutnya \u25b6", discord.ButtonStyle.primary, 4, self._turn(1),
                         self.page == self.pages - 1)

    def _button(self, label, style, row, callback, disabled=False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        button.callback = callback
        self.add_item(button)

    def _turn(self, step):
        async def turn(interaction):
            _cancel_delete(getattr(interaction.message, "id", None))
            view = RoleRemover(self.guild, self.roles, self.page + step)
            await interaction.response.edit_message(content=view.title(), view=view)
        return turn

    def title(self, note=""):
        page = f" (halaman {self.page + 1}/{self.pages})" if self.pages > 1 else ""
        return f"{note}Tekan role yang mau dilepas{page}:"

    def _remove(self, role_id):
        async def remove(interaction):
            key = getattr(interaction.message, "id", None)
            _cancel_delete(key)
            _waiting.pop(key, None)
            await interaction.response.defer()
            role = self.guild.get_role(role_id)
            if role is None or not is_self_service(role, self.guild):
                note = "Role ini tidak bisa dilepas.\n"
            else:
                try:
                    await interaction.user.remove_roles(role, reason="Dilepas sendiri lewat tombol")
                    self.roles = [item for item in self.roles if item.id != role_id]
                    note = f"Role **{role.name}** sudah dilepas.\n"
                except discord.HTTPException:
                    note = "Role gagal dilepas. Hubungi admin.\n"
            if self.roles:
                view = RoleRemover(self.guild, self.roles, self.page)
                await interaction.edit_original_response(content=view.title(note), view=view)
            else:
                await interaction.edit_original_response(content=note + "Tidak ada role lain.", view=None)
            _delete_later(key, interaction.delete_original_response)
        return remove


async def handle_button(interaction, button_id: int):
    from control_center_api import get_button

    config = await asyncio.to_thread(get_button, button_id)
    guild, member = interaction.guild, interaction.user
    if config is None or guild is None:
        await _private(interaction, "Tombol ini sudah tidak aktif.")
        return
    if config["action"] == "reply":
        follow_up = build_view(config.get("buttons"), config.get("ids", []))
        await _private(interaction, config["text"][:2000], **({"view": follow_up} if follow_up else {}))
    elif config["action"] == "role_add":
        offered = [role for role in (guild.get_role(int(value)) for value in config["roles"])
                   if role and is_self_service(role, guild) and role not in member.roles]
        if not offered:
            await _private(interaction, "Tidak ada role yang bisa kamu minta di tombol ini.")
            return

        async def picked(inter, role_id):
            await request_role(inter, role_id, int(config["channel_id"]))

        await _private(interaction, "Pilih role yang diminta:", view=RolePicker("Pilih role", offered, picked))
    elif config["action"] == "role_remove":
        owned = sorted((role for role in member.roles if is_self_service(role, guild)), reverse=True)
        if not owned:
            await _private(interaction, "Kamu tidak punya role yang bisa dilepas.")
            return
        view = RoleRemover(guild, owned)
        await _private(interaction, view.title(), view=view)


async def decide(interaction, request_id: int, approve: bool):
    from control_center_api import decide_role_request, get_role_request, reopen_role_request

    guild, staff = interaction.guild, interaction.user
    if guild is None or not is_verifier(staff, guild):
        await _private(interaction, "Khusus Walikota, Wakil Walikota, Sekretaris, atau Pengurus.")
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    request = await asyncio.to_thread(get_role_request, request_id)
    status = "DISETUJUI" if approve else "DITOLAK"
    if not request or not await asyncio.to_thread(decide_role_request, request_id, status, staff.id):
        await _private(interaction, "Permintaan ini sudah diproses.")
        return
    role = guild.get_role(int(request["role_id"]))
    member = guild.get_member(int(request["user_id"]))
    try:
        if member is None:
            member = await guild.fetch_member(int(request["user_id"]))
        if approve:
            if role is None or not is_self_service(role, guild):
                await asyncio.to_thread(reopen_role_request, request_id)
                await _private(interaction, "Role sudah tidak ada atau tidak boleh diberikan. Tekan Tolak.")
                return
            await member.add_roles(role, reason=f"Disetujui {staff}")
    except discord.NotFound:
        await _private(interaction, "Member sudah keluar dari server.")
        member = None
    except discord.HTTPException:
        await asyncio.to_thread(reopen_role_request, request_id)
        await _private(interaction, "Gagal memberi role. Cek izin dan posisi role Pak Camat.")
        return
    result = f"{status.title()} oleh {staff.mention}" if member else "Member sudah keluar"
    try:
        embed = interaction.message.embeds[0].copy()
        embed.set_field_at(2, name="Status", value=result, inline=False)
        await interaction.message.edit(embed=embed, view=None)
    except (discord.HTTPException, IndexError):
        logging.warning("Pesan verifikasi role tidak bisa diperbarui")
    if member:
        try:
            await member.send(f"Permintaan role **{role.name if role else '-'}** di {guild.name} "
                              f"{'disetujui' if approve else 'ditolak'}.")
        except discord.HTTPException:
            pass  # DM member tertutup
        await _private(interaction, "Selesai.")


class ActionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"kk:btn:(?P<id>[0-9]+)"):
    def __init__(self, button_id, label="Tombol", style=discord.ButtonStyle.secondary, row=None):
        self.button_id = button_id
        super().__init__(discord.ui.Button(label=label, style=style, row=row, custom_id=f"kk:btn:{button_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["id"]), item.label, item.style)

    async def callback(self, interaction):
        _used(interaction.message)
        await handle_button(interaction, self.button_id)


class DecisionButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r"kk:req:(?P<id>[0-9]+):(?P<choice>ok|no)"):
    def __init__(self, request_id, choice):
        self.request_id, self.choice = request_id, choice
        super().__init__(discord.ui.Button(
            label="Setujui" if choice == "ok" else "Tolak",
            style=discord.ButtonStyle.success if choice == "ok" else discord.ButtonStyle.danger,
            custom_id=f"kk:req:{request_id}:{choice}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["id"]), match["choice"])

    async def callback(self, interaction):
        await decide(interaction, self.request_id, self.choice == "ok")

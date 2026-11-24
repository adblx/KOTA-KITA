from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path

import discord

from ai_workers.rank import EXP_DB

def init_ktp_database():
    db_path = Path(EXP_DB)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ktp_profiles (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                gender TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                family_json TEXT NOT NULL DEFAULT '[]',
                relationships_json TEXT NOT NULL DEFAULT '[]',
                updated_at REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            )
        """)


def get_ktp_profile(guild_id: int, user_id: int):
    with sqlite3.connect(str(EXP_DB)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("""
            SELECT gender, description, family_json, relationships_json
            FROM ktp_profiles
            WHERE guild_id = ? AND user_id = ?
        """, (guild_id, user_id)).fetchone()

    if row is None:
        return None

    try:
        family = json.loads(row["family_json"])
        relationships = json.loads(row["relationships_json"])
    except (TypeError, json.JSONDecodeError):
        logging.exception("Data profil KTP rusak untuk user %s.", user_id)
        family = []
        relationships = []

    return {
        "gender": row["gender"],
        "description": row["description"],
        "family": family,
        "relationships": relationships,
    }


def save_ktp_profile(
    guild_id: int,
    user_id: int,
    gender: str,
    description: str,
    family: list,
    relationships: list,
):
    with sqlite3.connect(str(EXP_DB)) as conn:
        conn.execute("""
            INSERT INTO ktp_profiles (
                guild_id,
                user_id,
                gender,
                description,
                family_json,
                relationships_json,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                gender = excluded.gender,
                description = excluded.description,
                family_json = excluded.family_json,
                relationships_json = excluded.relationships_json,
                updated_at = excluded.updated_at
        """, (
            guild_id,
            user_id,
            gender,
            description,
            json.dumps(family, ensure_ascii=False),
            json.dumps(relationships, ensure_ascii=False),
            time.time(),
        ))



async def resolve_ktp_members(guild, member_ids: list[int]):
    resolved = []

    for member_id in member_ids:
        if member_id == guild.me.id:
            raise ValueError("Akun bot tidak bisa dimasukkan ke profil.")

        try:
            member = guild.get_member(member_id)
            if member is None:
                member = await guild.fetch_member(member_id)
        except discord.NotFound:
            raise ValueError("Member yang dipilih tidak ditemukan.")
        except discord.Forbidden:
            raise ValueError("Bot tidak memiliki izin memeriksa member.")
        except discord.HTTPException:
            raise ValueError("Gagal mengambil data member dari Discord.")

        if member.bot:
            raise ValueError("Akun bot tidak bisa dimasukkan ke profil.")

        resolved.append(member)

    return resolved


class KTPMemberSelect(discord.ui.UserSelect):
    def __init__(self, select_type: str, placeholder: str, max_values: int):
        super().__init__(
            placeholder=placeholder,
            min_values=0,
            max_values=max_values,
        )
        self.select_type = select_type

    async def callback(self, interaction: discord.Interaction):
        selected_ids = [member.id for member in self.values]

        if self.select_type == "family":
            self.view.family_ids = selected_ids
        elif self.select_type == "spouse":
            self.view.spouse_ids = selected_ids
        elif self.select_type == "siblings":
            self.view.sibling_ids = selected_ids
        elif self.select_type == "friends":
            self.view.friend_ids = selected_ids

        await interaction.response.defer()


class KTPProfileModal(discord.ui.Modal, title="PROFIL KTP WARGA"):
    def __init__(
        self,
        gender: str,
        owner_id: int,
        family_ids: list[int],
        relationship_entries: list[dict],
        source_message: discord.Message,
    ):
        super().__init__()

        self.gender = gender
        self.owner_id = owner_id
        self.family_ids = family_ids
        self.relationship_entries = relationship_entries
        self.source_message = source_message

        self.description = discord.ui.TextInput(
            label="Deskripsi diri",
            placeholder="Ceritakan sedikit tentang dirimu...",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=300,
        )

        self.add_item(self.description)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        if interaction.user.id != self.owner_id:
            await interaction.followup.send(
                "❌ Modal ini bukan milikmu.",
                ephemeral=True,
            )
            return

        guild = interaction.guild

        if guild is None:
            await interaction.followup.send(
                "❌ Server tidak ditemukan.",
                ephemeral=True,
            )
            return

        try:
            # ==========================================
            # VALIDASI DAN AMBIL DATA KELUARGA
            # ==========================================

            family_members = await resolve_ktp_members(
                guild,
                self.family_ids,
            )

            family_data = [
                {
                    "member_id": member.id,
                    "name": member.display_name,
                }
                for member in family_members
            ]

            # ==========================================
            # VALIDASI DAN AMBIL DATA HUBUNGAN
            # ==========================================

            relationship_ids = [
                entry["member_id"]
                for entry in self.relationship_entries
            ]

            relationship_members = await resolve_ktp_members(
                guild,
                relationship_ids,
            )

            relationship_data = []

            for entry, member in zip(
                self.relationship_entries,
                relationship_members,
            ):
                relationship_data.append({
                    "member_id": member.id,
                    "name": member.display_name,
                    "type": entry["relationship"],
                })

            # ==========================================
            # SIMPAN PROFIL KTP
            # ==========================================

            await asyncio.to_thread(
                save_ktp_profile,
                guild.id,
                interaction.user.id,
                self.gender,
                self.description.value,
                family_data,
                relationship_data,
            )

        except ValueError as error:
            await interaction.followup.send(
                f"❌ {error}",
                ephemeral=True,
            )
            return

        except Exception:
            logging.exception(
                "Gagal menyimpan profil KTP untuk user %s.",
                interaction.user.id,
            )

            await interaction.followup.send(
                "❌ Terjadi kesalahan saat menyimpan KTP. "
                "Silakan coba lagi.",
                ephemeral=True,
            )
            return

        # ==========================================
        # PERBARUI PESAN PILIHAN HUBUNGAN
        # ==========================================

        try:
            if self.source_message is not None:
                await self.source_message.edit(
                    content="✅ **Pendaftaran KTP berhasil disimpan.**",
                    view=None,
                )

        except discord.HTTPException:
            logging.exception(
                "Gagal memperbarui pesan pendaftaran hubungan KTP."
            )

        # ==========================================
        # KONFIRMASI PENDAFTARAN
        # ==========================================

        await interaction.followup.send(
            "✅ **Pendaftaran KTP berhasil disimpan.**\n"
            "Ketik `ktpku` di channel KTP untuk melihat kartu identitasmu.",
            ephemeral=True,
        )

class KTPFamilyView(discord.ui.View):
    def __init__(self, owner_id: int, gender: str):
        super().__init__(timeout=300)

        self.owner_id = owner_id
        self.gender = gender
        self.family_ids = []

        self.add_item(
            KTPMemberSelect(
                select_type="family",
                placeholder="Pilih maksimal 2 anggota keluarga",
                max_values=2,
            )
        )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Pilihan ini bukan untuk akunmu.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Lanjut",
        style=discord.ButtonStyle.primary,
    )
    async def lanjut(self, interaction, button):
        await interaction.response.edit_message(
            content=(
                "👥 **PILIH HUBUNGAN WARGA**\n"
                "Pilih pasangan, saudara, dan sahabat.\n"
                "Total seluruh hubungan maksimal 4 orang."
            ),
            view=KTPRelationshipView(
                self.owner_id,
                self.gender,
                self.family_ids,
            ),
        )


class KTPRelationshipView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        gender: str,
        family_ids: list[int],
    ):
        super().__init__(timeout=300)

        self.owner_id = owner_id
        self.gender = gender
        self.family_ids = list(family_ids)

        self.spouse_ids = []
        self.sibling_ids = []
        self.friend_ids = []

        spouse_label = "Istri" if gender == "Tuan" else "Suami"

        self.add_item(
            KTPMemberSelect(
                select_type="spouse",
                placeholder=f"Pilih {spouse_label} (maksimal 1)",
                max_values=1,
            )
        )

        self.add_item(
            KTPMemberSelect(
                select_type="siblings",
                placeholder="Pilih Saudara (maksimal 3)",
                max_values=3,
            )
        )

        self.add_item(
            KTPMemberSelect(
                select_type="friends",
                placeholder="Pilih Sahabat (maksimal 3)",
                max_values=3,
            )
        )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Pilihan ini bukan untuk akunmu.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Lanjut ke Deskripsi",
        style=discord.ButtonStyle.success,
    )
    async def lanjut_deskripsi(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        relationship_entries = []

        # Pasangan
        for member_id in self.spouse_ids:
            relationship_entries.append({
                "member_id": member_id,
                "relationship": (
                    "Istri" if self.gender == "Tuan" else "Suami"
                ),
            })

        # Saudara
        for member_id in self.sibling_ids:
            relationship_entries.append({
                "member_id": member_id,
                "relationship": "Saudara",
            })

        # Sahabat
        for member_id in self.friend_ids:
            relationship_entries.append({
                "member_id": member_id,
                "relationship": "Sahabat",
            })

        # Maksimal 4 orang untuk seluruh hubungan
        if len(relationship_entries) > 4:
            await interaction.response.send_message(
                "❌ Total hubungan maksimal 4 orang.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            KTPProfileModal(
                gender=self.gender,
                owner_id=self.owner_id,
                family_ids=self.family_ids,
                relationship_entries=relationship_entries,
                source_message=interaction.message,
            )
        )

class KTPGenderView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=180)
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Pilihan ini bukan untuk akunmu.",
                ephemeral=True,
            )
            return False

        return True

    async def open_registration(
        self,
        interaction: discord.Interaction,
        gender: str,
    ):
        await interaction.response.send_message(
            (
                "👥 **PILIH KELUARGA**\n"
                "Pilih maksimal 2 anggota keluarga. "
                "Jika tidak ada, langsung tekan Lanjut."
            ),
            view=KTPFamilyView(
                self.owner_id,
                gender,
            ),
            ephemeral=True,
        )

        if interaction.message:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                logging.exception(
                    "Gagal menghapus tombol gender KTP."
                )

    @discord.ui.button(
        label="Tuan",
        style=discord.ButtonStyle.primary,
    )
    async def pilih_tuan(self, interaction, button):
        await self.open_registration(interaction, "Tuan")

    @discord.ui.button(
        label="Nona",
        style=discord.ButtonStyle.success,
    )
    async def pilih_nona(self, interaction, button):
        await self.open_registration(interaction, "Nona")

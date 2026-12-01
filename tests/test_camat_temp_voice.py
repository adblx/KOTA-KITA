import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import ai_workers.camat_temp_voice as temp_voice


class FakeVoiceChannel:
    def __init__(self, channel_id, guild_id=1, members=None):
        self.id = channel_id
        self.guild = SimpleNamespace(id=guild_id)
        self.members = members or []
        self.delete = AsyncMock()


class FakeMember:
    def __init__(self, member_id, guild=None, voice=None):
        self.id = member_id
        self.guild = guild
        self.voice = voice


def use_test_database(monkeypatch, tmp_path):
    database = tmp_path / "temp_voice.sqlite3"
    monkeypatch.setattr(temp_voice, "_database_path", lambda: database)
    return database


def test_existing_registry_rows_are_migrated_as_legacy(monkeypatch, tmp_path):
    database = use_test_database(monkeypatch, tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE camat_temp_voice_rooms (
                channel_id TEXT PRIMARY KEY,
                guild_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            INSERT INTO camat_temp_voice_rooms (channel_id, guild_id, owner_id)
            VALUES ('300', '1', '123')
            """
        )

    with temp_voice._connect_registry() as connection:
        row = connection.execute(
            "SELECT managed_by FROM camat_temp_voice_rooms WHERE channel_id = '300'"
        ).fetchone()

    assert row == ("legacy",)
    assert temp_voice._list_temp_rooms(1) == []
    assert temp_voice._get_temp_room_owner(1, 300) is None


def test_only_registered_bot_v2_channel_ids_are_temporary(monkeypatch, tmp_path):
    use_test_database(monkeypatch, tmp_path)
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)

    temp_voice._register_temp_room(1, 300, 123)

    generated = FakeVoiceChannel(300)
    permanent_same_category = FakeVoiceChannel(400)
    trigger = FakeVoiceChannel(100)

    assert temp_voice._is_temp_room(generated)
    assert not temp_voice._is_temp_room(permanent_same_category)
    assert not temp_voice._is_temp_room(trigger)
    assert temp_voice._room_owner(generated) == 123


def test_cleanup_deletes_only_empty_bot_v2_rooms(monkeypatch, tmp_path):
    use_test_database(monkeypatch, tmp_path)
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)

    temp_voice._register_temp_room(1, 300, 123)
    temp_voice._register_temp_room(1, 301, 124)
    with temp_voice._registry_connection() as connection:
        connection.execute(
            """
            INSERT INTO camat_temp_voice_rooms
                (channel_id, guild_id, owner_id, managed_by)
            VALUES ('400', '1', '999', 'legacy')
            """
        )

    empty_room = FakeVoiceChannel(300)
    occupied_room = FakeVoiceChannel(301, members=[object()])
    permanent_room = FakeVoiceChannel(400)
    channels = {300: empty_room, 301: occupied_room, 400: permanent_room}
    guild = SimpleNamespace(
        id=1,
        get_channel=lambda channel_id: channels.get(channel_id),
    )
    bot = SimpleNamespace(guilds=[guild])

    asyncio.run(temp_voice.cleanup_temp_voice_rooms(bot))

    empty_room.delete.assert_awaited_once()
    occupied_room.delete.assert_not_awaited()
    permanent_room.delete.assert_not_awaited()
    assert temp_voice._list_temp_rooms(1) == [301]
    assert temp_voice._get_temp_room_owner(1, 400) is None


def test_room_commands_reject_unregistered_permanent_channel(monkeypatch, tmp_path):
    use_test_database(monkeypatch, tmp_path)
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice.discord, "Member", FakeMember)

    guild = SimpleNamespace(id=1)
    permanent = FakeVoiceChannel(400)
    author = FakeMember(123, guild=guild, voice=SimpleNamespace(channel=permanent))
    message = SimpleNamespace(
        author=author,
        guild=guild,
        channel=SimpleNamespace(send=AsyncMock()),
        content="roomnama Nama Baru",
    )

    handled = asyncio.run(
        temp_voice.handle_temp_voice_command(message, "roomnama", ["roomnama", "Nama", "Baru"])
    )

    assert handled is True
    message.channel.send.assert_awaited_once_with(
        "Kamu harus berada di room voice sementara untuk memakai perintah ini."
    )

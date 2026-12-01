import asyncio
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        self.bot = False
        self.guild = guild
        self.voice = voice


class TempVoiceRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database = Path(self.temp_dir.name) / "temp_voice.sqlite3"
        self.database_patch = patch.object(temp_voice, "_database_path", return_value=database)
        self.database_patch.start()
        self.addCleanup(self.database_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

        self.voice_patch = patch.object(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
        self.member_patch = patch.object(temp_voice.discord, "Member", FakeMember)
        self.voice_patch.start()
        self.member_patch.start()
        self.addCleanup(self.voice_patch.stop)
        self.addCleanup(self.member_patch.stop)

    def test_existing_registry_rows_are_migrated_as_legacy(self):
        database = Path(self.temp_dir.name) / "temp_voice.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            with connection:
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

        connection = temp_voice._connect_registry()
        try:
            row = connection.execute(
                "SELECT managed_by FROM camat_temp_voice_rooms WHERE channel_id = '300'"
            ).fetchone()
        finally:
            connection.close()

        self.assertEqual(row, ("legacy",))
        self.assertEqual(temp_voice._list_temp_rooms(1), [])
        self.assertIsNone(temp_voice._get_temp_room_owner(1, 300))

    def test_only_registered_bot_v2_channel_ids_are_temporary(self):
        temp_voice._register_temp_room(1, 300, 123)

        generated = FakeVoiceChannel(300)
        permanent = FakeVoiceChannel(400)
        trigger = FakeVoiceChannel(100)

        self.assertTrue(temp_voice._is_temp_room(generated))
        self.assertFalse(temp_voice._is_temp_room(permanent))
        self.assertFalse(temp_voice._is_temp_room(trigger))
        self.assertEqual(temp_voice._room_owner(generated), 123)

    def test_cleanup_deletes_only_empty_bot_v2_rooms(self):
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
        self.assertEqual(temp_voice._list_temp_rooms(1), [301])
        self.assertIsNone(temp_voice._get_temp_room_owner(1, 400))

    def test_room_commands_reject_unregistered_permanent_channel(self):
        guild = SimpleNamespace(id=1)
        permanent = FakeVoiceChannel(400)
        author = FakeMember(
            123,
            guild=guild,
            voice=SimpleNamespace(channel=permanent),
        )
        message = SimpleNamespace(
            author=author,
            guild=guild,
            channel=SimpleNamespace(send=AsyncMock()),
            content="roomnama Nama Baru",
        )

        handled = asyncio.run(
            temp_voice.handle_temp_voice_command(
                message, "roomnama", ["roomnama", "Nama", "Baru"]
            )
        )

        self.assertTrue(handled)
        message.channel.send.assert_awaited_once_with(
            "Kamu harus berada di room voice sementara untuk memakai perintah ini."
        )


    def test_leaving_room_for_trigger_still_cleans_old_room_during_create_cooldown(self):
        temp_voice._register_temp_room(1, 300, 123)
        old_room = FakeVoiceChannel(300)
        trigger = SimpleNamespace(id=999, name="Create Room")
        member = FakeMember(123, guild=SimpleNamespace(id=1))

        with (
            patch.object(temp_voice, "CREATE_CHANNEL_ID", 999),
            patch.object(
                temp_voice,
                "_CREATE_COOLDOWN_UNTIL",
                temp_voice.time.monotonic() + 60,
            ),
        ):
            asyncio.run(temp_voice.on_temp_voice_state_update(
                member,
                SimpleNamespace(channel=old_room),
                SimpleNamespace(channel=trigger),
            ))

        old_room.delete.assert_awaited_once_with(
            reason="Temporary voice room kosong"
        )
        self.assertEqual(temp_voice._list_temp_rooms(1), [])


if __name__ == "__main__":
    unittest.main()

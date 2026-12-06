import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import ai_workers.camat_temp_voice as temp_voice


class FakeVoiceChannel:
    def __init__(self, channel_id, guild=None, members=None):
        self.id = channel_id
        self.guild = guild or SimpleNamespace(id=1)
        self.members = members or []
        self.delete = AsyncMock()
        self.overwrites = {}
        self.name = "Room"


class FakeMember:
    def __init__(self, member_id, guild=None):
        self.id = member_id
        self.guild = guild
        self.bot = False
        self.display_name = "Tester"
        self.move_to = AsyncMock()


def test_temp_room_detection_uses_registered_channel_id(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(
        temp_voice, "_get_temp_room_owner",
        lambda guild_id, channel_id: 123 if channel_id == 300 else None,
    )
    guild = SimpleNamespace(id=1)
    assert temp_voice._is_temp_room(FakeVoiceChannel(300, guild))
    assert not temp_voice._is_temp_room(FakeVoiceChannel(400, guild))


def test_room_commands_reject_unregistered_voice_channel(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice.discord, "Member", FakeMember)
    monkeypatch.setattr(temp_voice, "_is_temp_room", lambda channel: False)
    owner = FakeMember(123)
    permanent = FakeVoiceChannel(200)
    message = SimpleNamespace(
        author=owner,
        guild=SimpleNamespace(),
        content="roomnama",
        reply=AsyncMock(),
    )
    owner.voice = SimpleNamespace(channel=permanent)

    handled = asyncio.run(temp_voice.handle_temp_voice_command(
        message, "roomnama", ["roomnama"]
    ))

    assert handled is True
    message.reply.assert_awaited_once()


def test_cleanup_deletes_only_registered_empty_rooms(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    guild = SimpleNamespace(id=1)
    registered = FakeVoiceChannel(300, guild)
    unrelated = FakeVoiceChannel(400, guild)
    guild.voice_channels = [registered, unrelated]
    guild.get_channel = lambda channel_id: {
        300: registered, 400: unrelated
    }.get(channel_id)
    bot = SimpleNamespace(guilds=[guild])
    monkeypatch.setattr(temp_voice, "_temp_room_category_id", lambda guild: None)
    monkeypatch.setattr(temp_voice, "_list_temp_rooms", lambda guild_id: [300])
    monkeypatch.setattr(temp_voice, "_delete_temp_room", lambda channel_id: None)

    asyncio.run(temp_voice.cleanup_temp_voice_rooms(bot))

    registered.delete.assert_awaited_once()
    unrelated.delete.assert_not_awaited()


def test_temp_voice_creates_room_and_moves_member(monkeypatch):
    class FakeCategory:
        id = 10
        def permissions_for(self, member):
            return SimpleNamespace(manage_channels=True, manage_roles=True)

    monkeypatch.setattr(temp_voice.discord, "CategoryChannel", FakeCategory)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setattr(temp_voice, "TEMP_CATEGORY_ID", 0)
    monkeypatch.setattr(temp_voice, "_CREATE_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(temp_voice, "_CREATE_RATE_LIMIT_HITS", 0)
    monkeypatch.setattr(temp_voice, "_register_temp_room", lambda *args: None)
    category = FakeCategory()
    trigger = SimpleNamespace(
        id=100, name="Join to Create", category=category, category_id=10,
        bitrate=64000, permissions_for=lambda member: SimpleNamespace(move_members=True),
    )
    room = SimpleNamespace(id=300, delete=AsyncMock())
    guild = SimpleNamespace(
        id=42, me=object(),
        get_channel=lambda channel_id: trigger if channel_id == 100 else None,
        create_voice_channel=AsyncMock(return_value=room),
    )
    member = FakeMember(123, guild)

    asyncio.run(temp_voice.on_temp_voice_state_update(
        member, SimpleNamespace(channel=None), SimpleNamespace(channel=trigger)
    ))

    guild.create_voice_channel.assert_awaited_once()
    member.move_to.assert_awaited_once_with(
        room, reason="Memindahkan pemilik ke room sementara"
    )


def test_temp_voice_stops_when_category_permissions_are_missing(monkeypatch):
    class FakeCategory:
        id = 10
        def permissions_for(self, member):
            return SimpleNamespace(manage_channels=False, manage_roles=False)

    monkeypatch.setattr(temp_voice.discord, "CategoryChannel", FakeCategory)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setattr(temp_voice, "TEMP_CATEGORY_ID", 0)
    category = FakeCategory()
    trigger = SimpleNamespace(
        id=100, name="Join to Create", category=category, category_id=10,
        bitrate=64000, permissions_for=lambda member: SimpleNamespace(move_members=True),
    )
    guild = SimpleNamespace(
        id=42, me=object(),
        get_channel=lambda channel_id: trigger if channel_id == 100 else None,
        create_voice_channel=AsyncMock(),
    )
    member = FakeMember(123, guild)

    asyncio.run(temp_voice.on_temp_voice_state_update(
        member, SimpleNamespace(channel=None), SimpleNamespace(channel=trigger)
    ))

    guild.create_voice_channel.assert_not_awaited()

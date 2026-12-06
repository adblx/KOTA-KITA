import asyncio
from types import SimpleNamespace

import ai_workers.camat_temp_voice as temp_voice


class FakeVoiceChannel:
    def __init__(self, channel_id, category_id, overwrites=None, members=None, name="Lounge"):
        self.id = channel_id
        self.category_id = category_id
        self.overwrites = overwrites or {}
        self.members = members or []
        self.name = name
        self.guild = SimpleNamespace(id=1)


class FakeMember:
    def __init__(self, member_id):
        self.id = member_id


def owner_overwrite():
    owner = FakeMember(12345)
    return owner, SimpleNamespace(manage_channels=True)


def test_only_rooms_in_configured_trigger_category_are_temporary(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setenv("CAMAT_VOICE_CHANNEL_ID", "200")
    owner, overwrite = owner_overwrite()

    generated = FakeVoiceChannel(300, 10, {owner: overwrite}, name="🔊・Generated room")
    permanent_other_category = FakeVoiceChannel(400, 20, {owner: overwrite})
    permanent_same_category = FakeVoiceChannel(500, 10, {owner: overwrite})
    permanent_camat_voice = FakeVoiceChannel(200, 10, {owner: overwrite}, name="🔊・Office")
    trigger = FakeVoiceChannel(100, 10, {owner: overwrite}, name="🔊・Join")

    monkeypatch.setattr(temp_voice, "_get_temp_room_owner", lambda guild_id, channel_id: 123 if channel_id == generated.id else None)
    assert temp_voice._is_temp_room(generated)
    assert not temp_voice._is_temp_room(permanent_other_category)
    assert not temp_voice._is_temp_room(permanent_same_category)
    assert not temp_voice._is_temp_room(permanent_camat_voice)
    assert not temp_voice._is_temp_room(trigger)


def test_temp_room_detection_fails_closed_without_trigger_category(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    owner, overwrite = owner_overwrite()
    channel = FakeVoiceChannel(300, 10, {owner: overwrite}, name="🔊・Generated")

    monkeypatch.setattr(temp_voice, "_get_temp_room_owner", lambda guild_id, channel_id: None)
    assert not temp_voice._is_temp_room(channel)


def test_temp_room_detection_disabled_without_trigger_channel(monkeypatch):
    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 0)
    owner, overwrite = owner_overwrite()
    channel = FakeVoiceChannel(300, 10, {owner: overwrite})

    monkeypatch.setattr(temp_voice, "_get_temp_room_owner", lambda guild_id, channel_id: None)
    assert not temp_voice._is_temp_room(channel)

def test_room_commands_reject_permanent_voice_channel_without_error(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice.discord, "Member", FakeMember)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setenv("CAMAT_VOICE_CHANNEL_ID", "200")
    owner = FakeMember(12345)
    permanent = FakeVoiceChannel(200, 10, {})
    trigger = FakeVoiceChannel(100, 10, {})
    guild = type("FakeGuild", (), {
        "id": 1,
        "get_channel": lambda self, channel_id: trigger if channel_id == 100 else permanent if channel_id == 200 else None,
    })()
    permanent.guild = guild
    trigger.guild = guild
    message = type("FakeMessage", (), {})()
    message.author = owner
    message.author.voice = SimpleNamespace(channel=permanent)
    message.guild = guild
    message.reply = AsyncMock()

    handled = asyncio.run(temp_voice.handle_temp_voice_command(
        message, "roomnama", ["roomnama"]
    ))

    assert handled is True
    message.reply.assert_awaited_once()

def test_cleanup_deletes_only_marked_empty_rooms_in_trigger_category(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(temp_voice.discord, "VoiceChannel", FakeVoiceChannel)
    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setenv("CAMAT_VOICE_CHANNEL_ID", "200")
    owner, overwrite = owner_overwrite()
    trigger = FakeVoiceChannel(100, 10)
    generated = FakeVoiceChannel(300, 10, {owner: overwrite}, name="🔊・Generated")
    permanent_same_category = FakeVoiceChannel(400, 10, {owner: overwrite})
    permanent_camat_voice = FakeVoiceChannel(200, 10, {owner: overwrite}, name="🔊・Office")
    for channel in (generated, permanent_same_category, permanent_camat_voice):
        channel.delete = AsyncMock()

    channels = {channel.id: channel for channel in (trigger, generated, permanent_same_category, permanent_camat_voice)}
    guild = type("FakeGuild", (), {
        "id": 1,
        "voice_channels": list(channels.values()),
        "get_channel": lambda self, channel_id: channels.get(channel_id),
    })()
    for channel in channels.values():
        channel.guild = guild
    monkeypatch.setattr(temp_voice, "_get_temp_room_owner", lambda guild_id, channel_id: 123 if channel_id == generated.id else None)
    monkeypatch.setattr(temp_voice, "_register_temp_room", lambda guild_id, channel_id, owner_id: None)
    monkeypatch.setattr(temp_voice, "_list_temp_rooms", lambda guild_id: [generated.id])
    monkeypatch.setattr(temp_voice, "_delete_temp_room", lambda channel_id: None)
    bot = type("FakeBot", (), {"guilds": [guild]})()

    asyncio.run(temp_voice.cleanup_temp_voice_rooms(bot))

    generated.delete.assert_awaited_once()
    permanent_same_category.delete.assert_not_awaited()
    permanent_camat_voice.delete.assert_not_awaited()


def test_temp_voice_creates_room_and_moves_member_when_permissions_allow(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    monkeypatch.setattr(temp_voice, "_CREATE_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(temp_voice, "_CREATE_RATE_LIMIT_HITS", 0)
    class FakeCategory:
        id = 10
        def permissions_for(self, member):
            return SimpleNamespace(manage_channels=True, manage_roles=True)
    monkeypatch.setattr(temp_voice.discord, "CategoryChannel", FakeCategory)
    category = FakeCategory()
    trigger = SimpleNamespace(
        id=100,
        name="Join to Create",
        category=category,
        bitrate=64000,
        overwrites={},
        permissions_for=lambda member: SimpleNamespace(move_members=True),
    )
    room = SimpleNamespace(id=300)
    monkeypatch.setattr(temp_voice, "_register_temp_room", lambda guild_id, channel_id, owner_id: None)
    guild = SimpleNamespace(
        id=42,
        me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_channels=True)),
        get_channel=lambda channel_id: trigger if channel_id == 100 else None,
        create_voice_channel=AsyncMock(return_value=room),
    )
    member = FakeMember(123)
    member.bot = False
    member.guild = guild
    member.display_name = "Tester"
    member.move_to = AsyncMock()

    asyncio.run(temp_voice.on_temp_voice_state_update(
        member, SimpleNamespace(channel=None), SimpleNamespace(channel=trigger)
    ))

    guild.create_voice_channel.assert_awaited_once()
    member.move_to.assert_awaited_once_with(
        room, reason="Memindahkan pemilik ke room sementara"
    )


def test_temp_voice_creation_stops_before_discord_call_when_permissions_missing(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(temp_voice, "CREATE_CHANNEL_ID", 100)
    class FakeCategory:
        id = 10
        def permissions_for(self, member):
            return SimpleNamespace(manage_channels=False, manage_roles=False)
    monkeypatch.setattr(temp_voice.discord, "CategoryChannel", FakeCategory)
    trigger = type("FakeTrigger", (), {
        "id": 100,
        "category": FakeCategory(),
        "bitrate": 64000,
        "permissions_for": lambda self, member: SimpleNamespace(
            manage_channels=False, move_members=True
        ),
    })()
    guild = type("FakeGuild", (), {
        "id": 42,
        "me": SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_channels=False)
        ),
        "create_voice_channel": AsyncMock(),
    })()
    member = type("FakeMember", (), {
        "bot": False,
        "guild": guild,
        "id": 123,
        "display_name": "Tester",
    })()
    before = SimpleNamespace(channel=None)
    after = SimpleNamespace(channel=trigger)

    asyncio.run(temp_voice.on_temp_voice_state_update(member, before, after))

    guild.create_voice_channel.assert_not_awaited()

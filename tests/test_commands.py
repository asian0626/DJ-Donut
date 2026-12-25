"""Regression tests for slash command bug fixes, interaction safety, and dispatch locks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from commands import admin as admin_cmds
from commands import audio as audio_cmds
from commands import music as music_cmds
from core import audio_controls
from core.models import GuildMusicState, Song
from ui.views import MusicControllerView


class _StrictResponse:
    """Mimics discord.InteractionResponse by failing if responded to more than once."""

    def __init__(self) -> None:
        self._done = False
        self.deferred = False
        self.deferred_ephemeral: bool | None = None
        self.sent: list[tuple[tuple, dict]] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        if self._done:
            raise RuntimeError("Interaction already responded to")
        self._done = True
        self.deferred = True
        self.deferred_ephemeral = ephemeral

    async def send_message(self, *args, **kwargs) -> None:
        if self._done:
            raise RuntimeError("Interaction already responded to")
        self._done = True
        self.sent.append((args, kwargs))


def _make_interaction(
    *,
    guild_id: int = 123,
    user_id: int = 42,
    channel: object | None = None,
    admin: bool = True,
    guild: object | None = None,
):
    response = _StrictResponse()
    followup = NS(send=AsyncMock(return_value=NS(edit=AsyncMock(), delete=AsyncMock())))
    user = NS(
        id=user_id,
        display_name="Tester",
        mention=f"<@{user_id}>",
        voice=NS(channel=channel) if channel is not None else None,
        roles=[],
        guild_permissions=NS(administrator=admin),
    )
    return NS(
        guild_id=guild_id,
        guild=guild or NS(id=guild_id, bitrate_limit=96000, voice_client=None, voice_channels=[], get_member=lambda uid: None),
        channel=NS(send=AsyncMock()),
        user=user,
        locale="zh-TW",
        response=response,
        followup=followup,
        original_response=AsyncMock(return_value=NS(edit=AsyncMock(), delete=AsyncMock())),
    )


async def test_bitrate_clamping_responds_once_without_double_send(monkeypatch):
    voice_channel = NS(id=99, name="Lounge", mention="<#99>", bitrate=64000, edit=AsyncMock())
    guild = NS(id=123, bitrate_limit=96000)
    interaction = _make_interaction(channel=voice_channel, guild=guild)
    monkeypatch.setattr(audio_cmds, "get_user_voice_channel", AsyncMock(return_value=voice_channel))

    await audio_cmds._handle_bitrate(interaction, kbps=512)

    voice_channel.edit.assert_awaited_once_with(bitrate=96000)
    assert interaction.response.deferred is True
    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "96 kbps" in str(embed.to_dict())


async def test_history_numbering_matches_replay_order(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    older = Song({"title": "Older Song", "webpage_url": "https://example.com/1", "duration": 120}, NS(id=1))
    newer = Song({"title": "Newer Song", "webpage_url": "https://example.com/2", "duration": 180}, NS(id=2))
    # core/player.py appends newest song to the left of state.history.
    state.history.appendleft(older)
    state.history.appendleft(newer)

    bot = NS(node_id=1, node_name="音樂 1 號", get_state=lambda gid: state)
    vch = NS(id=99)
    interaction = _make_interaction(channel=vch)
    monkeypatch.setattr(admin_cmds, "get_user_voice_channel", AsyncMock(return_value=vch))
    monkeypatch.setattr(admin_cmds, "get_bot_in_user_room", Mock(return_value=bot))

    await admin_cmds._handle_history(interaction)

    assert len(interaction.response.sent) == 1
    embed = interaction.response.sent[0][1]["embed"]
    lines = embed.description.splitlines()
    assert lines[0].startswith("`1.`") and "Newer Song" in lines[0]
    assert lines[1].startswith("`2.`") and "Older Song" in lines[1]


async def test_apply_player_bassboost_locks_persists_and_rolls_back(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    state.current = Song({"title": "Song", "webpage_url": "https://example.com/a", "duration": 180}, NS(id=1))
    state.is_playing = True
    vc = NS(is_connected=lambda: True, is_playing=lambda: True, is_paused=lambda: False, channel=NS(id=99))
    guild = NS(id=123, voice_client=vc)
    bot = NS(get_guild=lambda gid: guild, voice_clients=[])

    save = Mock()
    monkeypatch.setattr(audio_controls, "save_guild_setting", save)
    swap = AsyncMock(return_value=True)
    monkeypatch.setattr(audio_controls, "hot_swap_current_stream", swap)

    await audio_controls.apply_player_bassboost(bot, state, vc, "high")
    assert state.bassboost == "high"
    save.assert_called_once_with(123, "bassboost", "high")

    # Failure rolls back bassboost and does not persist.
    save.reset_mock()
    monkeypatch.setattr(audio_controls, "hot_swap_current_stream", AsyncMock(return_value=False))
    with pytest.raises(RuntimeError):
        await audio_controls.apply_player_bassboost(bot, state, vc, "extreme")
    assert state.bassboost == "high"
    save.assert_not_called()

    # Invalid preset rejected.
    with pytest.raises(ValueError):
        await audio_controls.apply_player_bassboost(bot, state, vc, "bass=g=99")

    # Idle room still saves preference cleanly without requiring an active track.
    state.current = None
    state.is_playing = False
    await audio_controls.apply_player_bassboost(bot, state, None, "low")
    assert state.bassboost == "low"
    save.assert_called_once_with(123, "bassboost", "low")


async def test_stop_and_force_stop_all_defer_before_stopping_voice(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    state.current = Song({"title": "Song", "webpage_url": "https://example.com/a"}, NS(id=1))
    state.is_playing = True
    vch = NS(id=99)
    vc = NS(channel=vch, is_connected=lambda: True, is_playing=lambda: True, is_paused=lambda: False)
    guild = NS(id=123, voice_client=vc)
    bot = NS(node_id=1, node_name="音樂 1 號", get_state=lambda gid: state, voice_clients=[vc])

    events = []

    async def record_stop(*args, **kwargs):
        assert interaction.response.deferred, "interaction must defer before awaiting safe_stop"
        events.append("stop")

    async def record_disconnect(*args, **kwargs):
        assert interaction.response.deferred, "interaction must defer before awaiting safe_disconnect"
        events.append("disconnect")

    monkeypatch.setattr(music_cmds, "safe_stop", record_stop)
    monkeypatch.setattr(music_cmds, "safe_disconnect", record_disconnect)
    monkeypatch.setattr(music_cmds, "get_user_voice_channel", AsyncMock(return_value=vch))
    monkeypatch.setattr(music_cmds, "get_bot_in_user_room", Mock(return_value=bot))
    monkeypatch.setattr(music_cmds, "get_bot_guild", Mock(return_value=guild))
    monkeypatch.setattr(music_cmds, "NODE_BOTS", [bot])

    interaction = _make_interaction(channel=vch, guild=guild)
    await music_cmds._handle_stop(interaction, force_all=False)
    assert events == ["stop", "disconnect"]
    interaction.followup.send.assert_awaited_once()

    events.clear()
    interaction = _make_interaction(channel=vch, guild=guild)
    await music_cmds._handle_stop(interaction, force_all=True)
    assert events == ["stop", "disconnect"]
    interaction.followup.send.assert_awaited_once()


async def test_skip_and_view_skip_defer_before_safe_stop(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    state.current = Song({"title": "Song", "webpage_url": "https://example.com/a"}, NS(id=42))
    state.is_playing = True
    vch = NS(id=99)
    state.voice_channel = vch
    vc = NS(channel=vch, is_connected=lambda: True, is_playing=lambda: True, is_paused=lambda: False)
    guild = NS(id=123, voice_client=vc)
    bot = NS(node_id=1, node_name="音樂 1 號", get_state=lambda gid: state, get_guild=lambda gid: guild, voice_clients=[vc])

    interaction = _make_interaction(channel=vch, guild=guild)

    async def check_defer_stop(*args, **kwargs):
        assert interaction.response.deferred, "interaction must defer before awaiting safe_stop"

    monkeypatch.setattr(music_cmds, "get_user_voice_channel", AsyncMock(return_value=vch))
    monkeypatch.setattr(music_cmds, "get_bot_in_user_room", Mock(return_value=bot))
    monkeypatch.setattr(music_cmds, "get_bot_guild", Mock(return_value=guild))
    monkeypatch.setattr(music_cmds, "safe_stop", AsyncMock(side_effect=check_defer_stop))

    await music_cmds._handle_skip(interaction)
    interaction.followup.send.assert_awaited_once()

    # MusicControllerView.skip and replay should also defer before safe_stop.
    view = MusicControllerView(bot, state, lang="en")
    state.current_view = view
    interaction = _make_interaction(channel=vch, guild=guild)
    monkeypatch.setattr("ui.views.safe_stop", AsyncMock(side_effect=check_defer_stop))
    await view.skip(interaction)
    interaction.followup.send.assert_awaited_once()

    interaction = _make_interaction(channel=vch, guild=guild)
    await view.replay(interaction)
    assert interaction.response.deferred_ephemeral is True
    interaction.followup.send.assert_awaited_once()


async def test_nowplaying_defers_and_restarts_progress_updater(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    state.current = Song({"title": "Song", "webpage_url": "https://example.com/a", "duration": 180}, NS(id=42))
    state.is_playing = True
    vch = NS(id=99)
    state.voice_channel = vch
    guild = NS(id=123, voice_client=NS(channel=vch))
    bot = NS(node_id=1, node_name="音樂 1 號", get_state=lambda gid: state, get_guild=lambda gid: guild, voice_clients=[])

    interaction = _make_interaction(channel=vch, guild=guild)

    async def check_defer_delete():
        assert interaction.response.deferred, "interaction must defer before awaiting old_msg.delete()"

    state.nowplaying_message = NS(delete=AsyncMock(side_effect=check_defer_delete))
    monkeypatch.setattr(music_cmds, "get_user_voice_channel", AsyncMock(return_value=vch))
    monkeypatch.setattr(music_cmds, "get_bot_in_user_room", Mock(return_value=bot))
    monkeypatch.setattr(music_cmds, "get_bot_guild", Mock(return_value=guild))

    started = asyncio.Event()

    async def fake_updater(*args):
        started.set()

    monkeypatch.setattr("core.player._progress_updater", fake_updater)

    await music_cmds._handle_nowplaying(interaction)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert state.progress_task is not None
    state.cancel_progress_task()


async def test_concurrent_search_in_different_rooms_cannot_double_assign_same_bot(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    room_a = NS(id=101, name="Room A", guild=NS(id=123))
    room_b = NS(id=202, name="Room B", guild=NS(id=123))
    guild = NS(id=123, me=NS(id=999), voice_client=None, get_channel=lambda cid: room_a if cid == 101 else room_b)
    bot = NS(
        node_id=1,
        node_name="音樂 1 號",
        user=NS(id=999),
        guilds=[guild],
        voice_clients=[],
        lavalink_connected=False,
        get_state=lambda gid: state,
        get_guild=lambda gid: guild,
    )

    connecting = asyncio.Event()
    release_connect = asyncio.Event()

    async def slow_connect(selected_bot, ch, timeout=20.0, cls=None):
        connecting.set()
        await release_connect.wait()
        vc = NS(channel=ch, is_connected=lambda: True, is_playing=lambda: False, is_paused=lambda: False)
        guild.voice_client = vc
        selected_bot.voice_clients = [vc]
        state.voice_channel = ch
        return vc

    monkeypatch.setattr("core.dispatcher.NODE_BOTS", [bot])
    monkeypatch.setattr(music_cmds, "NODE_BOTS", [bot])
    monkeypatch.setattr(music_cmds, "safe_voice_connect", slow_connect)
    monkeypatch.setattr(
        music_cmds,
        "run_media",
        AsyncMock(return_value={"entries": [{"title": "Hit", "id": "abcdefghijk", "duration": 100}]}),
    )

    inter_a = _make_interaction(channel=room_a, guild=guild)
    inter_b = _make_interaction(channel=room_b, guild=guild)

    async def get_vch(inter):
        return inter.user.voice.channel

    monkeypatch.setattr(music_cmds, "get_user_voice_channel", get_vch)

    task_a = asyncio.create_task(music_cmds._handle_search(inter_a, "test"))
    await asyncio.wait_for(connecting.wait(), timeout=1.0)
    task_b = asyncio.create_task(music_cmds._handle_search(inter_b, "test"))
    await asyncio.sleep(0.05)
    release_connect.set()
    await asyncio.gather(task_a, task_b)

    # Room A connects and gets search results; Room B must NOT hijack Room A's bot.
    assert guild.voice_client.channel.id == 101
    assert isinstance(inter_a.followup.send.await_args.kwargs.get("embed"), discord.Embed)
    assert "embed" not in (inter_b.followup.send.await_args.kwargs or {})

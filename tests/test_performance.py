"""Behavioral tests for latency and throughput optimizations."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord

import cache
import core.dispatcher as dispatcher
import core.player as player
import lyrics
from commands import music as music_cmds
from core.models import BufferedAudioSource, GuildMusicState, Song
from platforms import youtube


def test_search_resolution_uses_flat_list_and_resolves_only_first_playable_candidate(monkeypatch):
    cache.clear_caches()
    flat_queries = []
    full_queries = []

    class _FakeFlatYDL:
        def extract_info(self, query, download=False):
            flat_queries.append(query)
            return {
                "entries": [
                    {"id": "bad00000001", "title": "Broken"},
                    {"id": "good0000002", "title": "Working"},
                    {"id": "skip0000003", "title": "Never touched 1"},
                    {"id": "skip0000004", "title": "Never touched 2"},
                    {"id": "skip0000005", "title": "Never touched 3"},
                ]
            }

    class _FakeFullYDL:
        def extract_info(self, query, download=False):
            full_queries.append(query)
            if "bad00000001" in query:
                return None
            if "good0000002" in query:
                return {
                    "id": "good0000002",
                    "title": "Working",
                    "url": "https://cdn.example/audio.webm",
                    "thumbnail": "https://cdn.example/thumb.jpg",
                    "duration": 210,
                }
            raise AssertionError(f"Should not have extracted extra candidate: {query}")

    monkeypatch.setattr(
        youtube,
        "get_thread_ytdl",
        lambda extract_flat=False, noplaylist=True: _FakeFlatYDL() if extract_flat else _FakeFullYDL(),
    )

    entry = youtube.resolve_search_query_sync("ytsearch5:demo song")
    assert entry is not None
    assert entry["url"] == "https://cdn.example/audio.webm"
    assert flat_queries == ["ytsearch5:demo song"]
    assert full_queries == [
        "https://www.youtube.com/watch?v=bad00000001",
        "https://www.youtube.com/watch?v=good0000002",
    ]


def test_soundcloud_flat_entry_is_resolved_not_treated_as_raw_stream(monkeypatch):
    full_queries = []

    class _FlatSC:
        def extract_info(self, query, download=False):
            return {"entries": [{"_type": "url", "url": "https://soundcloud.com/artist/track", "title": "SC"}]}

    class _FullSC:
        def extract_info(self, query, download=False):
            full_queries.append(query)
            return {
                "title": "SC",
                "url": "https://cf-hls-media.sndcdn.com/media/audio.mp3",
                "ext": "mp3",
                "duration": 150,
            }

    monkeypatch.setattr(
        youtube,
        "get_thread_ytdl",
        lambda extract_flat=False, noplaylist=True: _FlatSC() if extract_flat else _FullSC(),
    )

    entry = youtube.resolve_search_query_sync("scsearch3:sc track")
    assert entry is not None
    assert entry["url"] == "https://cf-hls-media.sndcdn.com/media/audio.mp3"
    assert full_queries == ["https://soundcloud.com/artist/track"]


def test_extract_stream_skips_direct_ytdl_on_netease_and_apple_urls(monkeypatch):
    cache.clear_caches()
    seen_queries = []

    class _FakeYDL:
        def __init__(self, flat: bool):
            self.flat = flat

        def extract_info(self, query, download=False):
            seen_queries.append((self.flat, query))
            assert "music.163.com" not in query
            assert "music.apple.com" not in query
            if self.flat:
                return {"entries": [{"id": "vid12345678", "title": "Demo"}]}
            return {
                "url": "https://cdn.example/stream.opus",
                "thumbnail": "https://cdn.example/t.jpg",
                "duration": 180,
            }

    monkeypatch.setattr(
        youtube,
        "get_thread_ytdl",
        lambda extract_flat=False, noplaylist=True: _FakeYDL(extract_flat),
    )

    url1, _, _ = youtube.extract_stream_url_sync("https://music.163.com/#/song?id=12345", "Song One")
    url2, _, _ = youtube.extract_stream_url_sync("https://music.apple.com/tw/song/demo/98765", "Song Two")
    assert url1 == "https://cdn.example/stream.opus"
    assert url2 == "https://cdn.example/stream.opus"
    assert any(flat and query.startswith("ytsearch5:Song One") for flat, query in seen_queries)
    assert any(flat and query.startswith("ytsearch5:Song Two") for flat, query in seen_queries)


async def test_enqueuing_first_song_while_playing_schedules_immediate_preload(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    current = Song({"title": "Now", "webpage_url": "https://example.com/now", "duration": 200}, NS(id=1))
    upcoming = Song({"title": "Next", "webpage_url": "https://example.com/next", "duration": 180}, NS(id=1))
    third = Song({"title": "Third", "webpage_url": "https://example.com/third", "duration": 190}, NS(id=1))
    state.current = current
    state.is_playing = True
    state.active_engine = "🔥 Native Studio Engine (384k VBR)"

    preloaded = asyncio.Event()
    calls = []

    def fake_extract(url, title):
        calls.append((url, title))
        return ("https://cdn.example/next.opus", "https://cdn.example/next.jpg", 180)

    async def fake_run_media(fn, timeout=60):
        res = fn()
        preloaded.set()
        return res

    monkeypatch.setattr(player, "extract_stream_url_sync", fake_extract)
    monkeypatch.setattr(player, "run_media", fake_run_media)

    vc = NS(is_connected=lambda: True, is_playing=lambda: True, is_paused=lambda: False)
    bot = NS(node_id=1, node_name="音樂 1 號", get_state=lambda gid: state)
    guild = NS(id=123, voice_client=vc)
    inter = NS(
        guild_id=123,
        locale="zh-TW",
        user=NS(id=1, mention="<@1>"),
        followup=NS(send=AsyncMock()),
    )

    await music_cmds._enqueue_or_start_single_song(inter, bot, guild, vc, state, NS(id=99, mention="<#99>"), upcoming, True)
    await asyncio.wait_for(preloaded.wait(), timeout=1.0)
    assert state.preload_task is not None
    await state.preload_task
    assert upcoming.stream_url == "https://cdn.example/next.opus"
    assert len(calls) == 1

    # Adding another song after the first is already preloaded should not redundantly re-extract.
    await music_cmds._enqueue_or_start_single_song(inter, bot, guild, vc, state, NS(id=99, mention="<#99>"), third, True)
    await asyncio.sleep(0)
    assert len(calls) == 1


async def test_wait_first_audio_wakes_immediately_without_polling(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    state = GuildMusicState(123)
    song = Song({"title": "FastStart", "webpage_url": "https://example.com/fast"}, NS(id=1))
    state.current = song
    state.is_playing = True

    gate = threading.Event()

    class _DelayedSource(discord.AudioSource):
        def __init__(self):
            self.sent = False

        def read(self):
            gate.wait(2.0)
            if not self.sent:
                self.sent = True
                return b"\x01" * 3840
            return b""

    sleep_spy = AsyncMock(side_effect=AssertionError("Real BufferedAudioSource should not poll with asyncio.sleep"))
    monkeypatch.setattr(player.asyncio, "sleep", sleep_spy)

    buf = BufferedAudioSource(_DelayedSource(), prefetch_frames=5, max_frames=20)
    try:
        # Use event loop call_later so sleep_spy stays untouched.
        asyncio.get_running_loop().call_later(0.015, gate.set)
        started = time.monotonic()
        ok = await player._wait_first_audio(buf, state, song, state.playback_generation)
        elapsed = time.monotonic() - started
        assert ok is True
        assert elapsed < 0.5
        sleep_spy.assert_not_awaited()
    finally:
        gate.set()
        buf.cleanup()


async def test_find_best_bot_for_channel_fetches_guilds_in_parallel(monkeypatch):
    monkeypatch.setattr(GuildMusicState, "load_persisted_settings", lambda self: None)
    arrived = 0
    all_arrived = asyncio.Event()

    def make_bot(node_id: int, in_guild: bool):
        state = GuildMusicState(123)
        guild = NS(id=123, me=NS(id=node_id), voice_client=None)

        async def fetch_guild(gid):
            nonlocal arrived
            arrived += 1
            if arrived == 3:
                all_arrived.set()
            await asyncio.wait_for(all_arrived.wait(), timeout=0.5)
            return guild if in_guild else None

        return NS(
            node_id=node_id,
            user=NS(id=node_id),
            guilds=[],
            voice_clients=[],
            get_guild=lambda gid: None,
            fetch_guild=fetch_guild,
            get_state=lambda gid: state,
        )

    b1 = make_bot(1, False)
    b2 = make_bot(2, True)
    b3 = make_bot(3, True)
    monkeypatch.setattr(dispatcher, "NODE_BOTS", [b1, b2, b3])

    selected, in_room = await dispatcher.find_best_bot_for_channel(123, NS(id=99), interaction_guild=None)
    assert selected is b2
    assert in_room is False


def test_parse_lrc_lines_caches_results_and_returns_isolated_copies():
    lrc = "[00:05.00]Line 1\n[00:12.50]Line 2\n[00:25.00]Line 3"
    lyrics._parse_lrc_cached.cache_clear()

    first = lyrics.parse_lrc_lines(lrc)
    first.append((99.0, "mutated"))
    second = lyrics.parse_lrc_lines(lrc)

    assert len(second) == 3
    assert lyrics._parse_lrc_cached.cache_info().hits >= 1
    assert lyrics._find_active_lrc_index(second, 0.0) == 0
    assert lyrics._find_active_lrc_index(second, 12.0) == 1
    assert lyrics._find_active_lrc_index(second, 24.4) == 1
    assert lyrics._find_active_lrc_index(second, 30.0) == 2

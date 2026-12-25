"""Tests for SSRF URL allowlists, cache TTL enforcement, clean shutdown, and metrics."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord

import cache
import main as app_main
from commands import music as music_cmds
from core.models import BufferedAudioSource, GuildMusicState
from core.node import MusicNodeBot
from metrics import inc, render_prometheus
from platforms import apple_music, netease
from storage import Storage


async def test_netease_rejects_untrusted_short_url_and_bad_redirect(monkeypatch):
    cache.clear_caches()
    session = NS(get=Mock())
    monkeypatch.setattr(netease, "get_http_session", AsyncMock(return_value=session))

    assert await netease.resolve_netease("http://127.0.0.1:8080/s/?music.163.com") is None
    assert await netease.resolve_netease("https://evil.example/s/abc?163cn.tv") is None
    assert await netease.resolve_netease("https://evil.example/music.163.com/song?id=123") is None
    session.get.assert_not_called()

    # Official short host may expand, but redirecting to an untrusted host must be rejected.
    class _FakeResp:
        url = "http://127.0.0.1:8080/song?id=123"
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    session.get = Mock(return_value=_FakeResp())
    assert await netease.resolve_netease("https://163cn.tv/abc123") is None
    assert session.get.call_count == 1


async def test_apple_music_rejects_untrusted_host_and_unsafe_redirect(monkeypatch):
    cache.clear_caches()
    session = NS(get=Mock())
    monkeypatch.setattr(apple_music, "get_http_session", AsyncMock(return_value=session))

    assert await apple_music.resolve_apple_music("http://127.0.0.1:8080/x?apple.co") is None
    assert await apple_music.resolve_apple_music("https://evil.example/music.apple.com/tw/playlist/foo/pl.123") is None
    session.get.assert_not_called()

    class _FakeResp:
        url = "http://127.0.0.1:8080/tw/playlist/foo/pl.123"
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    session.get = Mock(return_value=_FakeResp())
    assert await apple_music.resolve_apple_music("https://apple.co/abc123") is None
    assert session.get.call_count == 1


def test_external_service_url_detection_checks_hostname():
    assert not music_cmds._is_netease_url("http://127.0.0.1:8080/s/?music.163.com")
    assert not music_cmds._is_apple_music_url("http://127.0.0.1:8080/x?apple.co")
    assert not music_cmds._is_netease_url("https://evil.example/?ref=163cn.tv")
    assert music_cmds._is_netease_url("https://163cn.tv/abc123")
    assert music_cmds._is_netease_url("https://music.163.com/#/song?id=12345")
    assert music_cmds._is_apple_music_url("https://apple.co/abc123")
    assert music_cmds._is_apple_music_url("https://music.apple.com/tw/song/demo/12345")


def test_stream_and_metadata_cache_honor_custom_ttl_and_zero_invalidation(monkeypatch):
    cache.clear_caches()
    now = [1000.0]
    monkeypatch.setattr(cache.time, "monotonic", lambda: now[0])

    cache.set_cached_stream("k1", "https://example.com/audio.webm", None, 180, ttl=5)
    now[0] += 4.0
    assert cache.get_cached_stream("k1") == ("https://example.com/audio.webm", None, 180)
    now[0] += 1.0
    assert cache.get_cached_stream("k1") is None

    cache.set_cached_stream("k1", "https://example.com/audio.webm", None, 180, ttl=10)
    cache.set_cached_stream("k1", "https://example.com/audio.webm", None, 180, ttl=0)
    assert cache.get_cached_stream("k1") is None

    cache.set_cached_metadata("m1", {"title": "Song"}, ttl=3)
    now[0] += 2.0
    assert cache.get_cached_metadata("m1") == {"title": "Song"}
    now[0] += 1.0
    assert cache.get_cached_metadata("m1") is None

    cache.set_cached_metadata("m1", {"title": "Song"}, ttl=10)
    cache.set_cached_metadata("m1", {"title": "Song"}, ttl=0)
    assert cache.get_cached_metadata("m1") is None


async def test_state_cleanup_cancels_auto_leave_task_and_uses_single_guild_lookup(tmp_path, monkeypatch):
    store = Storage(str(tmp_path / "settings.db"), debounce=0.05)
    try:
        store.save_guild_setting(100, "volume", 0.75)
        store.save_guild_setting(200, "volume", 0.50)
        assert store.get_guild_settings(100) == {"volume": 0.75}
        assert store.get_guild_settings(999) == {}

        monkeypatch.setattr("core.models.get_guild_settings", store.get_guild_settings)
        state = GuildMusicState(100)
        assert state.volume == 0.75

        cancelled = asyncio.Event()

        async def sleeper():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        state._auto_leave_task = asyncio.create_task(sleeper())
        await asyncio.sleep(0)
        state.cleanup()
        assert state._auto_leave_task is None
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
    finally:
        store.close()


def test_buffered_audio_source_reuses_silence_frame_and_cleans_up_once():
    cleanup_calls = 0

    class _BlockedSource(discord.AudioSource):
        def __init__(self):
            self._gate = asyncio.Event()

        def read(self):
            import time

            time.sleep(0.2)
            return b""

        def cleanup(self):
            nonlocal cleanup_calls
            cleanup_calls += 1

    buf = BufferedAudioSource(_BlockedSource(), prefetch_frames=5, max_frames=20, max_silence_frames=5)
    try:
        frame1 = buf.read()
        frame2 = buf.read()
        assert frame1 == bytes(3840)
        assert frame1 is frame2
    finally:
        buf.cleanup()
        buf.cleanup()
    assert cleanup_calls == 1


async def test_bot_close_cancels_tracked_background_tasks():
    bot = MusicNodeBot(1)
    cancelled = asyncio.Event()

    async def bg_loop():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = bot._spawn_bg_task(bg_loop())
    await asyncio.sleep(0)
    await bot.close()
    assert task.done()
    assert cancelled.is_set()


async def test_shutdown_cluster_awaits_cancelled_tasks_and_shuts_down_executors(monkeypatch):
    finished = asyncio.Event()

    async def worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            finished.set()
            raise

    task = asyncio.create_task(worker())
    await asyncio.sleep(0)

    cleanup_runner = AsyncMock()
    close_http = AsyncMock()
    close_db = Mock()
    shutdown_pools = Mock()
    monkeypatch.setattr(app_main, "NODE_BOTS", [])
    monkeypatch.setattr(app_main, "close_http_session", close_http)
    monkeypatch.setattr(app_main, "close_storage", close_db)
    monkeypatch.setattr(app_main, "shutdown_executors", shutdown_pools)

    await app_main._shutdown_cluster([task], NS(cleanup=cleanup_runner))
    assert task.done()
    assert finished.is_set()
    cleanup_runner.assert_awaited_once()
    close_http.assert_awaited_once()
    close_db.assert_called_once()
    shutdown_pools.assert_called_once()


def test_prometheus_metrics_exports_voice_recovery_and_timeout_counters():
    inc("background_timeouts_total")
    inc("voice_reconnects_total")
    inc("voice_recoveries_total")
    inc("voice_recovery_failures_total")

    output = render_prometheus([])
    assert "donut_background_timeouts_total " in output
    assert "donut_voice_reconnects_total " in output
    assert "donut_voice_recoveries_total " in output
    assert "donut_voice_recovery_failures_total " in output

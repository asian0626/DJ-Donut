import asyncio
import contextlib
import time
from typing import Any, Optional

import discord

from config import (
    APPLE_MUSIC_URL_REGEX,
    HAS_WAVELINK,
    NETEASE_URL_REGEX,
    SPOTIFY_URL_REGEX,
    get_ffmpeg_options,
    invalidate_cached_stream,
    is_stream_url_expired,
    logger,
    run_media,
    stream_cache_key,
    wavelink,
)
from core.models import (
    BufferedAudioSource,
    GuildMusicState,
    Song,
    apply_encoder_bitrate,
    get_playback_elapsed,
    is_vc_connected,
    is_vc_paused,
    is_vc_playing,
    make_after_callback,
    safe_disconnect,
    safe_stop,
    safe_voice_connect,
    set_playback_position,
)
from core.audio_controls import build_wavelink_filters
from core.voice_status import clear_voice_status, sync_voice_status
from i18n import t
from lyrics import get_lyrics_async
from metrics import inc
from platforms.youtube import extract_stream_url_sync, fetch_autoplay_recommendation
from ui.views import MusicControllerView, refresh_nowplaying_message


async def _refresh_progress_card(bot: Any, state: GuildMusicState) -> bool:
    message = state.nowplaying_message
    if not message:
        return True
    try:
        await refresh_nowplaying_message(bot, state)
    except discord.NotFound:
        return state.nowplaying_message is not message
    except discord.Forbidden:
        return False
    except Exception:
        logger.debug("Ignored exception in _progress_updater", exc_info=True)
    return True


async def _progress_updater(bot: Any, guild: discord.Guild, state: GuildMusicState, song: Song) -> None:
    try:
        while state.is_playing and state.current == song:
            synced = state.current_lyrics and state.current_lyrics[2]
            await asyncio.sleep(5 if state.sing_along and synced else 15)
            if not state.is_playing or state.current != song:
                break
            vc = guild.voice_client or discord.utils.get(getattr(bot, 'voice_clients', []), guild__id=guild.id)
            if not vc or not is_vc_connected(vc) or is_vc_paused(vc):
                continue
            if not await _refresh_progress_card(bot, state):
                break
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("Ignored exception in _progress_updater", exc_info=True)


async def _preload_upcoming_stream(state: GuildMusicState, song: Song) -> None:
    if not state.is_playing or state.current != song or not state.queue:
        return
    upcoming = state.queue[0]
    if not upcoming or (upcoming.stream_url and not is_stream_url_expired(upcoming.stream_url)):
        return
    u_url, u_title = upcoming.url, upcoming.title
    s_url, s_thumb, s_dur = await run_media(lambda u=u_url, ti=u_title: extract_stream_url_sync(u, ti))
    if s_url:
        upcoming.stream_url = s_url
        if s_thumb and not upcoming.thumbnail:
            upcoming.thumbnail = s_thumb
        if s_dur and not upcoming.duration:
            upcoming.duration = s_dur


async def _lyrics_worker(bot: Any, guild: discord.Guild, state: GuildMusicState, song: Song) -> None:
    try:
        await asyncio.sleep(0.8)
        if not state.is_playing or state.current != song:
            return
        lyrics_res = await get_lyrics_async(song.title, song.uploader or "")
        if state.is_playing and state.current == song and lyrics_res:
            state.current_lyrics = lyrics_res
            if lyrics_res[2] and state.sing_along and state.nowplaying_message:
                try:
                    await refresh_nowplaying_message(bot, state)
                except Exception:
                    logger.debug("Ignored exception in _preload_and_lyrics_worker", exc_info=True)

    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("Ignored exception in _preload_and_lyrics_worker", exc_info=True)


async def _preload_upcoming_stream_safe(state: GuildMusicState, song: Song) -> None:
    try:
        await _preload_upcoming_stream(state, song)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug('Next-track preload failed', exc_info=True)


def schedule_next_preload(state: GuildMusicState, vc: Any = None) -> None:
    """Trigger immediate background preloading for the next queued song on the native engine."""
    if not state.is_playing or not state.current or not state.queue:
        return
    if (vc is not None and hasattr(vc, 'filters')) or 'Lavalink' in state.active_engine:
        return
    upcoming = state.queue[0]
    if not upcoming or (upcoming.stream_url and not is_stream_url_expired(upcoming.stream_url)):
        return
    if state.preload_task and not state.preload_task.done():
        return
    state.preload_task = asyncio.create_task(_preload_upcoming_stream_safe(state, state.current))


async def _preload_after_delay(state: GuildMusicState, song: Song) -> None:
    await asyncio.sleep(3)
    await _preload_upcoming_stream_safe(state, song)


async def _preload_and_lyrics_worker(bot: Any, guild: discord.Guild, state: GuildMusicState, song: Song) -> None:
    await asyncio.gather(_lyrics_worker(bot, guild, state, song), _preload_after_delay(state, song))


def _resolve_target_text_channel(guild: Optional[discord.Guild], state: GuildMusicState) -> Optional[Any]:
    if state.text_channel:
        return state.text_channel
    if not guild:
        return None
    if state.voice_channel and hasattr(state.voice_channel, 'send'):
        state.text_channel = state.voice_channel
        return state.voice_channel
    state.text_channel = guild.system_channel or next(
        (c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None
    )
    return state.text_channel


async def _send_clean_nowplaying(
    bot: Any, guild: discord.Guild, state: GuildMusicState, song: Song, *, preload_native_stream: bool = True,
) -> None:
    if state.current_view:
        with contextlib.suppress(Exception):
            state.current_view.stop()
        state.current_view = None
    state.cancel_progress_task()
    state.cancel_preload_task()

    old_msg = state.nowplaying_message
    state.nowplaying_message = None
    generation = state.playback_generation
    prepare_media = _preload_and_lyrics_worker if preload_native_stream else _lyrics_worker
    state.preload_task = asyncio.create_task(prepare_media(bot, guild, state, song))

    await sync_voice_status(state)
    if old_msg:
        with contextlib.suppress(Exception):
            await old_msg.delete()

    if not _playback_is_current(state, song, generation):
        return
    target_channel = _resolve_target_text_channel(guild, state)
    if not target_channel:
        logger.warning(f"[{bot.node_name}] 未能為伺服器【{guild.name}】找到可發送 Now Playing 卡片的文字頻道")
        return

    view = MusicControllerView(bot, state)
    state.current_view = view

    msg = None
    try:
        msg = await target_channel.send(view=view)
    except Exception as e:
        logger.warning(f"[{bot.node_name}] 發送 Now Playing 卡片失敗至 {getattr(target_channel, 'name', target_channel)}: {e}")
        vch = state.voice_channel
        if vch and vch != target_channel and hasattr(vch, 'send'):
            with contextlib.suppress(Exception):
                msg = await vch.send(view=view)
                state.text_channel = vch

    if msg and _playback_is_current(state, song, generation):
        state.nowplaying_message = msg
        state.progress_task = asyncio.create_task(_progress_updater(bot, guild, state, song))


async def _announce_playback(
    bot: Any, guild: discord.Guild, state: GuildMusicState, song: Song, *, preload_native_stream: bool = True,
) -> None:
    try:
        await _send_clean_nowplaying(bot, guild, state, song, preload_native_stream=preload_native_stream)
    except Exception:
        logger.warning('[%s] Could not update the playback display for guild %s', bot.node_name, guild.id, exc_info=True)


def _failure_backoff(failures: int) -> float:
    """連續失敗的指數退避秒數：0.5, 1, 2, 4, 8 (上限 8 秒)。"""
    return float(min(0.5 * (2 ** max(0, failures - 1)), 8.0))


async def _ensure_connected_vc(bot: Any, guild: discord.Guild, state: GuildMusicState, vc: Any) -> Any:
    if vc and is_vc_connected(vc):
        return vc
    target_ch = state.voice_channel or (getattr(vc, 'channel', None) if vc else None)
    if not target_ch:
        return None
    for _ in range(5):
        await asyncio.sleep(0.5)
        vc = guild.voice_client or discord.utils.get(getattr(bot, 'voice_clients', []), guild__id=guild.id)
        if vc and is_vc_connected(vc):
            return vc
    try:
        return await safe_voice_connect(bot, target_ch, timeout=20.0)
    except Exception as reconn_err:
        logger.warning(f"[{bot.node_name}] 語音自動重連失敗: {reconn_err}")
        return None


def _prepare_queue_for_next(state: GuildMusicState) -> int:
    interrupted_song: Optional[Song] = None
    interrupted_sec: int = 0
    if state.current and not state.skip_requested:
        elapsed = get_playback_elapsed(state)
        dur = state.current.duration or 0
        if dur > 30 and 5 <= elapsed < (dur - 12) and state.resume_attempts < 2:
            interrupted_song = state.current
            interrupted_sec = elapsed

    state.skip_requested = False

    if interrupted_song:
        state.resume_attempts += 1
        invalidate_cached_stream(stream_cache_key(interrupted_song.url, interrupted_song.title))
        interrupted_song.stream_url = ''
        state.queue.appendleft(interrupted_song)
        return interrupted_sec

    state.resume_attempts = 0
    if state.current:
        state.last_played = state.current
        state.history.appendleft(state.current)
        if state.loop_mode == 'single':
            state.queue.appendleft(state.current)
        elif state.loop_mode == 'queue':
            state.queue.append(state.current)
    return 0


async def _ensure_queue_or_finish(bot: Any, guild: discord.Guild, state: GuildMusicState) -> bool:
    if not state.queue and state.autoplay and state.last_played:
        try:
            history_titles = [s.title for s in state.history if s and s.title]
            rec_song = await fetch_autoplay_recommendation(state.last_played, bot.loop, history_titles=history_titles)
            if rec_song and state.queue_space() > 0:
                state.queue.append(rec_song)
                if state.text_channel:
                    try:
                        await state.text_channel.send(t('autoplay_next_song', guild_id=guild.id, title=rec_song.title, url=rec_song.url))
                    except Exception:
                        logger.debug("Ignored exception in _ensure_queue_or_finish", exc_info=True)
        except Exception as e:
            logger.error(f"[{bot.node_name} Autoplay Error] {e}")

    if state.queue:
        return True

    state.current = None
    state.current_lyrics = None
    state.is_playing = False
    await clear_voice_status(state)
    state.last_active = time.time()
    state.cancel_progress_task()
    state.cancel_preload_task()
    if state.text_channel:
        try:
            await state.text_channel.send(t('queue_finished', guild_id=guild.id, bot_name=bot.node_name))
        except Exception:
            logger.debug("Ignored exception in _ensure_queue_or_finish", exc_info=True)
    return False


def _is_external_music_url(url: str) -> bool:
    return bool(SPOTIFY_URL_REGEX.search(url) or NETEASE_URL_REGEX.search(url) or APPLE_MUSIC_URL_REGEX.search(url))


async def _resolve_wavelink_track(bot: Any, song: Song) -> None:
    if song.wavelink_track:
        return
    candidates: list[tuple[str, str | None]] = [(song.title, "ytmsearch"), (song.title, "ytsearch")]
    if song.url.startswith(('https://', 'http://')) and not _is_external_music_url(song.url):
        candidates.insert(0, (song.url, None))
    for query, source in candidates:
        try:
            tracks = await wavelink.Playable.search(query, source=source)
        except Exception as search_err:
            logger.warning("[%s] Lavalink 搜尋音軌略過 (%s): %s", bot.node_name, source or 'URL', search_err)
            continue
        if tracks:
            song.wavelink_track = tracks[0]
            return


async def _try_play_wavelink(
    bot: Any, guild: discord.Guild, state: GuildMusicState, vc: Any, song: Song, seek_offset: int = 0,
) -> bool:
    if not (bot.lavalink_connected and HAS_WAVELINK and hasattr(vc, 'play') and hasattr(vc, 'filters')):
        return False
    generation = state.playback_generation
    await _resolve_wavelink_track(bot, song)
    if state.playback_generation != generation or state.current is not song:
        return True
    if not song.wavelink_track:
        return False
    try:
        state.active_engine = "⚡ Lavalink v4 (Opus Passthrough)"
        filters = build_wavelink_filters(state)
        volume = int(state.volume * 100)
        # Wavelink's play() uses the current volume when its volume argument is 0.
        if volume == 0 and vc.volume != 0:
            await vc.set_volume(0)
        if state.playback_generation != generation or state.current is not song:
            return True
        await vc.play(song.wavelink_track, start=seek_offset * 1000, filters=filters, volume=volume)
    except Exception as e:
        logger.warning(f"[{bot.node_name}] Lavalink 播放異常 ({e})，自動切換至極限原生獨立引擎...")
        return False

    if state.playback_generation != generation or state.current is not song:
        await safe_stop(vc, reason="cancelled_request")
        return True
    state.consecutive_failures = 0
    set_playback_position(state, seek_offset)
    logger.info(f"[{bot.node_name}] 🎶 正在播放 (Lavalink): {song.title} (伺服器: {guild.name})")
    await _announce_playback(bot, guild, state, song, preload_native_stream=False)
    return True


async def _handle_consecutive_failure(bot: Any, guild: discord.Guild, state: GuildMusicState, song: Optional[Song] = None, notify_single: bool = False) -> bool:
    """回傳 True 代表已達連續失敗上限並終止播放。"""
    state.consecutive_failures += 1
    inc('play_failures_total')
    if song and state.loop_mode == 'single' and state.queue and state.queue[0] == song:
        state.queue.popleft()
    if state.consecutive_failures >= 5:
        state.is_playing = False
        state.current = None
        await clear_voice_status(state)
        state.cancel_progress_task()
        state.cancel_preload_task()
        if state.text_channel:
            try:
                await state.text_channel.send(t('stream_consecutive_failed', guild_id=guild.id))
            except Exception:
                logger.debug("Ignored exception in _handle_consecutive_failure", exc_info=True)
        return True
    if notify_single and song and state.text_channel:
        try:
            await state.text_channel.send(t('stream_failed', guild_id=guild.id, bot_name=bot.node_name, title=song.title))
        except Exception:
            logger.debug("Ignored exception in _handle_consecutive_failure", exc_info=True)
    await asyncio.sleep(_failure_backoff(state.consecutive_failures))
    return False


def _playback_is_current(state: GuildMusicState, song: Song, generation: int) -> bool:
    return state.playback_generation == generation and state.current is song and state.is_playing


async def _wait_first_audio_event(wait_ready: Any, state: GuildMusicState, song: Song, generation: int) -> bool:
    deadline = time.monotonic() + 5.0
    while True:
        if not _playback_is_current(state, song, generation):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('FFmpeg produced no audio within 5 seconds')
        try:
            if await wait_ready(timeout=min(0.5, remaining)):
                return _playback_is_current(state, song, generation)
            raise RuntimeError('FFmpeg ended without producing audio frames')
        except asyncio.TimeoutError:
            continue


async def _wait_first_audio(source: BufferedAudioSource, state: GuildMusicState, song: Song, generation: int) -> bool:
    wait_ready = getattr(source, 'wait_ready', None)
    if callable(wait_ready):
        return await _wait_first_audio_event(wait_ready, state, song, generation)
    for _ in range(50):
        if not _playback_is_current(state, song, generation):
            return False
        if source.first_frame.is_set():
            return True
        if source._finished:
            raise RuntimeError('FFmpeg ended without producing audio frames')
        await asyncio.sleep(0.1)
    raise RuntimeError('FFmpeg produced no audio within 5 seconds')


async def _start_native_ffmpeg_playback(bot: Any, guild: discord.Guild, state: GuildMusicState, vc: Any, song: Song, seek_offset: int) -> bool:
    generation = state.playback_generation
    buffered_source: Optional[BufferedAudioSource] = None
    try:
        ffmpeg_opts = get_ffmpeg_options(state, seek_seconds=seek_offset if seek_offset > 0 else None)
        source = discord.FFmpegPCMAudio(song.stream_url, **ffmpeg_opts)
        buffered_source = BufferedAudioSource(source, prefetch_frames=50, max_frames=500)
        audio_source = discord.PCMVolumeTransformer(buffered_source, volume=state.volume)

        if not vc or not is_vc_connected(vc):
            logger.warning(f"[{bot.node_name}] 語音客戶端未連線，無法播放")
            buffered_source.cleanup()
            state.is_playing = False
            await clear_voice_status(state)
            return True

        if not await _wait_first_audio(buffered_source, state, song, generation):
            buffered_source.cleanup()
            return True
        apply_encoder_bitrate(vc)

        if is_vc_playing(vc) or is_vc_paused(vc):
            state.is_seeking = True
            await safe_stop(vc, reason="track_transition")
            await asyncio.sleep(0.05)
            state.is_seeking = False

        if not _playback_is_current(state, song, generation):
            buffered_source.cleanup()
            return True
        if asyncio.iscoroutinefunction(getattr(vc, 'play', None)):
            raise RuntimeError('Native playback requires a synchronous voice client')
        vc.play(audio_source, after=make_after_callback(bot, guild, state))
    except Exception as e:
        logger.error(f"[{bot.node_name} Play Error] 播放失敗: {e}")
        state.is_seeking = False
        if buffered_source:
            buffered_source.cleanup()
        invalidate_cached_stream(stream_cache_key(song.url, song.title))
        return await _handle_consecutive_failure(bot, guild, state, song, notify_single=False)

    set_playback_position(state, seek_offset)
    state.consecutive_failures = 0
    logger.info(f"[{bot.node_name}] 🎶 正在播放: {song.title} (伺服器: {guild.name})")
    await _announce_playback(bot, guild, state, song)
    return True


async def _ensure_native_vc(bot: Any, state: GuildMusicState, vc: Any) -> Any:
    if not hasattr(vc, 'filters'):
        return vc
    channel = getattr(vc, 'channel', None) or state.voice_channel
    await safe_disconnect(vc)
    if not channel:
        return None
    try:
        return await safe_voice_connect(bot, channel, timeout=30.0)
    except Exception as conn_err:
        logger.error(f"[{bot.node_name}] 切換原生語音客戶端失敗: {conn_err}")
        return None


async def _resolve_song_stream(song: Song) -> str:
    preloaded_url = getattr(song, 'stream_url', '')
    if preloaded_url and not is_stream_url_expired(preloaded_url):
        return preloaded_url
    s_url, s_title = song.url, song.title
    stream_url, thumbnail, duration = await run_media(lambda u=s_url, ti=s_title: extract_stream_url_sync(u, ti))
    if stream_url:
        if thumbnail and not song.thumbnail:
            song.thumbnail = thumbnail
        if duration and not song.duration:
            song.duration = duration
        song.stream_url = stream_url
    return stream_url or ''


async def _attempt_next_song(
    bot: Any,
    guild: discord.Guild,
    state: GuildMusicState,
    vc: Any,
    next_song: Song,
    seek_offset: int,
) -> tuple[Any, bool]:
    generation = state.playback_generation
    if state.current != next_song:
        state.current_lyrics = None
    state.current = next_song
    inc('songs_played_total')
    state.is_playing = True
    set_playback_position(state, seek_offset)

    if await _try_play_wavelink(bot, guild, state, vc, next_song, seek_offset):
        return vc, True

    vc = await _ensure_native_vc(bot, state, vc)
    if not vc:
        state.is_playing = False
        await clear_voice_status(state)
        return None, True

    state.active_engine = "🔥 Native Studio Engine (384k VBR)"
    try:
        stream_url = await _resolve_song_stream(next_song)
    except asyncio.TimeoutError:
        logger.warning("[%s] 提取串流逾時: %s", bot.node_name, next_song.title)
        stream_url = ''
    if state.playback_generation != generation or state.current is not next_song or not state.is_playing:
        return vc, True
    if not stream_url:
        logger.warning(
            f"[{bot.node_name}] 無法提取串流: {next_song.title} (連續失敗: {state.consecutive_failures + 1})，自動嘗試下一首..."
        )
        should_abort = await _handle_consecutive_failure(bot, guild, state, next_song, notify_single=True)
        return vc, should_abort or state.playback_generation != generation

    done = await _start_native_ffmpeg_playback(bot, guild, state, vc, next_song, seek_offset)
    return vc, done


async def _play_next_locked(bot: Any, guild: Optional[discord.Guild]) -> None:
    if not guild:
        return
    state = bot.get_state(guild.id)
    raw_vc = guild.voice_client or discord.utils.get(getattr(bot, 'voice_clients', []), guild__id=guild.id)

    state.last_active = time.time()
    state.cancel_progress_task()
    state.cancel_preload_task()

    seek_offset = _prepare_queue_for_next(state)
    vc = await _ensure_connected_vc(bot, guild, state, raw_vc)
    if not vc or not is_vc_connected(vc):
        state.is_playing = False
        await clear_voice_status(state)
        return

    if getattr(vc, 'channel', None):
        state.voice_channel = vc.channel

    while await _ensure_queue_or_finish(bot, guild, state):
        next_song = state.queue.popleft()
        vc, finished = await _attempt_next_song(bot, guild, state, vc, next_song, seek_offset)
        seek_offset = 0
        if finished:
            return


async def play_next(bot: Any, guild: Optional[discord.Guild]) -> None:
    if guild is None:
        return
    state = bot.get_state(guild.id)
    async with state.playback_lock:
        vc = guild.voice_client or discord.utils.get(getattr(bot, 'voice_clients', []), guild__id=guild.id)
        if state.reconnecting or (vc and (is_vc_playing(vc) or is_vc_paused(vc)) and state.current and not state.skip_requested):
            return
        await _play_next_locked(bot, guild)

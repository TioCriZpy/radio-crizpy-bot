import asyncio
import json
from datetime import datetime, timedelta, timezone
import logging
import re

import uvicorn
import aiohttp
import secrets
from fastapi import (
    FastAPI,
    Depends,
    HTTPException,
    Header,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import os
from pydantic import BaseModel
from redbot.core import commands, Config
import lavalink


log = logging.getLogger("red.web_controller")


# â”€â”€ Request Models â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class PlayRequest(BaseModel):
    query: str
    index: int | None = None
    play_next: bool = False

class VolumeRequest(BaseModel):
    volume: int
    silent: bool = False

class SeekRequest(BaseModel):
    position: int  # in seconds

class RemoveRequest(BaseModel):
    index: int

class ReorderRequest(BaseModel):
    from_index: int
    to_index: int

class CreatePlaylistRequest(BaseModel):
    name: str

class AddToPlaylistRequest(BaseModel):
    playlist_name: str
    track: dict

class RemoveFromPlaylistRequest(BaseModel):
    playlist_name: str
    track_uri: str

class ReorderPlaylistRequest(BaseModel):
    playlist_name: str
    from_index: int
    to_index: int

class LoadPlaylistRequest(BaseModel):
    playlist_name: str
    shuffle: bool = False

class RenamePlaylistRequest(BaseModel):
    old_name: str
    new_name: str

class SaveQueuePlaylistRequest(BaseModel):
    name: str
    include_current: bool = True

class ImportYoutubePlaylistRequest(BaseModel):
    url: str
    name: str | None = None

# â”€â”€ Helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

_YT_RE = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{11})")

def _yt_thumbnail(uri: str, identifier: str = "") -> str:
    """Extract a YouTube thumbnail URL if possible."""
    m = _YT_RE.search(uri or "")
    if m:
        return f"https://img.youtube.com/vi/{m.group(1)}/hqdefault.jpg"
    if identifier:
        return f"https://img.youtube.com/vi/{identifier}/hqdefault.jpg"
    return ""

def _track_dict(track) -> dict:
    """Serialize a lavalink Track into a plain dict."""
    return {
        "title": track.title,
        "author": track.author,
        "uri": track.uri,
        "duration_ms": track.length,
        "thumbnail": _yt_thumbnail(track.uri, getattr(track, "identifier", "")),
        "requester": str(track.requester) if track.requester else None,
        "requester_avatar": str(track.requester.display_avatar.url) if hasattr(track.requester, "display_avatar") else None,
    }

def _fmt_ms(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


import discord
from redbot.core import app_commands

class PlayerControlView(discord.ui.View):
    def __init__(self, cog, guild_id: int, paused: bool = False, shuffle: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.sync_buttons(paused=paused, shuffle=shuffle)

    def sync_buttons(self, paused: bool = False, shuffle: bool = False):
        for child in self.children:
            if getattr(child, "custom_id", None) == "wc_playpause":
                child.label = "▶️ Reanudar" if paused else "⏸️ Pausar"
                child.style = discord.ButtonStyle.danger if paused else discord.ButtonStyle.primary
            elif getattr(child, "custom_id", None) == "wc_shuffle":
                child.label = "🔀 Aleatorio: ON" if shuffle else "🔀 Aleatorio"
                child.style = discord.ButtonStyle.success if shuffle else discord.ButtonStyle.secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        bot_voice = interaction.guild.me.voice
        user_voice = interaction.user.voice
        if bot_voice and bot_voice.channel:
            if not user_voice or user_voice.channel != bot_voice.channel:
                await interaction.response.send_message("No estás en llamada conmigo, únete a mi para poder usar los botones.", ephemeral=True)
                return False
        return True

    @discord.ui.button(label="⏸️ Pausar", style=discord.ButtonStyle.primary, custom_id="wc_playpause", row=0)
    async def play_pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player or not player.current:
            await self.cog._clear_now_playing_buttons(self.guild_id)
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
            return await interaction.response.send_message("No hay nada sonando.", ephemeral=True)
        is_pausing = not player.paused
        await player.pause(is_pausing)
        
        action = "pausó" if is_pausing else "reanudó"
        user_disp = interaction.user.display_name
        asyncio.create_task(self.cog._send_discord_msg(
            f"💬 **{user_disp}** {action} la música desde Discord.",
            self.guild_id,
            delete_after=10.0,
            source="discord"
        ))
        asyncio.create_task(self.cog._send_toast(f"💬 {user_disp} {action} la música desde Discord", self.guild_id))
        asyncio.create_task(self.cog._broadcast_state(player))
        
        audio_cog = self.cog.bot.get_cog("Audio")
        shuffle = await audio_cog.config.guild(player.guild).shuffle() if audio_cog else False
        self.sync_buttons(paused=player.paused, shuffle=shuffle)
        embed = await self.cog._build_now_playing_embed(self.guild_id, player.current)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="⏮️ Reiniciar", style=discord.ButtonStyle.secondary, custom_id="wc_rewind", row=0)
    async def rewind(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player or not player.current:
            await self.cog._clear_now_playing_buttons(self.guild_id)
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
            return await interaction.response.send_message("No hay nada sonando.", ephemeral=True)
        await player.seek(0)
        user_disp = interaction.user.display_name
        asyncio.create_task(self.cog._send_discord_msg(
            f"💬 **{user_disp}** reinició la canción desde Discord.",
            self.guild_id,
            delete_after=10.0,
            source="discord"
        ))
        asyncio.create_task(self.cog._send_toast(f"💬 {user_disp} reinició la canción desde Discord", self.guild_id))
        await interaction.response.defer()

    @discord.ui.button(label="⏭️ Saltar", style=discord.ButtonStyle.secondary, custom_id="wc_skip", row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player or not player.current:
            await self.cog._clear_now_playing_buttons(self.guild_id)
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
            return await interaction.response.send_message("No hay nada sonando.", ephemeral=True)
        skipped_title = player.current.title
        await player.skip()
        user_disp = interaction.user.display_name
        asyncio.create_task(self.cog._send_discord_msg(
            f"💬 **{user_disp}** saltó **{skipped_title}** desde Discord.",
            self.guild_id,
            delete_after=10.0,
            source="discord"
        ))
        asyncio.create_task(self.cog._send_toast(f"💬 {user_disp} saltó la canción desde Discord", self.guild_id))
        await interaction.response.defer()

    @discord.ui.button(label="⏹️ Detener", style=discord.ButtonStyle.danger, custom_id="wc_stop", row=0)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player:
            await self.cog._clear_now_playing_buttons(self.guild_id)
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
            return await interaction.response.send_message("No hay reproductor.", ephemeral=True)
        player.queue.clear()
        await player.stop()
        self.cog.last_np_msgs.pop(self.guild_id, None)
        user_disp = interaction.user.display_name
        asyncio.create_task(self.cog._send_discord_msg(
            f"💬 **{user_disp}** detuvo la música y limpió la cola desde Discord.",
            self.guild_id,
            delete_after=10.0,
            source="discord"
        ))
        asyncio.create_task(self.cog._send_toast(f"💬 {user_disp} detuvo la música desde Discord", self.guild_id))
        asyncio.create_task(self.cog._broadcast_state(player))
        asyncio.create_task(self.cog._broadcast_queue(player))
        try:
            await interaction.response.edit_message(view=None)
        except Exception:
            await interaction.response.defer()

    @discord.ui.button(label="🔀 Aleatorio", style=discord.ButtonStyle.secondary, custom_id="wc_shuffle", row=1)
    async def toggle_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player or not player.current:
            return await interaction.response.send_message("No hay nada sonando.", ephemeral=True)
        audio_cog = self.cog.bot.get_cog("Audio")
        if not audio_cog:
            return await interaction.response.send_message("Módulo de audio no disponible.", ephemeral=True)
        current = await audio_cog.config.guild(player.guild).shuffle()
        new_val = not current
        await audio_cog.config.guild(player.guild).shuffle.set(new_val)
        status_word = "activó" if new_val else "desactivó"
        user_disp = interaction.user.display_name
        asyncio.create_task(self.cog._send_discord_msg(
            f"💬 **{user_disp}** {status_word} el modo aleatorio desde Discord.",
            self.guild_id,
            delete_after=10.0,
            source="discord"
        ))
        asyncio.create_task(self.cog._send_toast(f"💬 {user_disp} {status_word} el modo aleatorio", self.guild_id))
        asyncio.create_task(self.cog._broadcast_state(player))
        self.sync_buttons(paused=player.paused, shuffle=new_val)
        embed = await self.cog._build_now_playing_embed(self.guild_id, player.current)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="📋 Ver Cola", style=discord.ButtonStyle.secondary, custom_id="wc_viewqueue", row=1)
    async def view_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self.cog._player(self.guild_id)
        if not player or (not player.current and not player.queue):
            return await interaction.response.send_message("La cola está vacía.", ephemeral=True)
        lines = []
        if player.current:
            lines.append(f"▶️ **Sonando:** {player.current.title} (`{_fmt_ms(player.current.length)}`)")
        if player.queue:
            lines.append("\n**Próximas en cola:**")
            for idx, t in enumerate(list(player.queue)[:10], start=1):
                lines.append(f"`{idx}.` {t.title} (`{_fmt_ms(t.length)}`)")
            if len(player.queue) > 10:
                lines.append(f"*...y {len(player.queue) - 10} canciones más.*")
            total_ms = sum((t.length or 0) for t in player.queue)
            lines.append(f"\n📊 **Total en espera:** {len(player.queue)} canciones • `{_fmt_ms(total_ms)}`")
        else:
            lines.append("\n*No hay más canciones en espera.*")
        embed = discord.Embed(
            title="📋 Cola de Reproducción — Radio CriZpy",
            description="\n".join(lines),
            color=discord.Color.blurple()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

# â”€â”€ Cog â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class WebController(commands.Cog):
    """Control Radio CriZpy from a desktop app via a REST + WebSocket API."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=87102024, force_registration=True)
        self.config.register_global(
            api_key="change-this-api-key",
            groq_api_key="",
            port=8710,
            client_id="",
            client_secret="",
            redirect_uri="http://localhost:5173/callback",
            sessions={},
            cf_api_token="",
            cf_account_id="",
            cf_access_group_id="",
            whitelist_emails=[],
            whitelist_ids=[],
            blacklist_ids=[],
            whitelist_require_guild=True,
        )
        self.config.register_guild(
            text_channel_id=None,
            history=[],
            activity_log=[],
            dj_role_id=None,
            priority_role_id=None,
        )
        self.config.register_user(
            playlists={}
        )

        # FastAPI app
        self.app = FastAPI(
            title="Radio CriZpy API",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )

        public_api_paths = {
            "/api/auth/url",
            "/api/auth/callback",
            "/api/auth/session",
            "/api/auth/logout",
            "/api/cf-gate",
        }

        @self.app.middleware("http")
        async def require_whitelisted_session(request: Request, call_next):
            path = request.url.path
            if request.method != "OPTIONS" and path.startswith("/api/") and path not in public_api_paths:
                token = request.headers.get("x-session-token") or request.cookies.get("crizpy_session")
                if not await self._is_session_allowed(token):
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Sesión requerida o revocada. Inicia sesión con Discord."},
                    )
            return await call_next(request)

        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
            allow_origin_regex=os.environ.get("CORS_ORIGIN_REGEX", r"https://.*\.trycloudflare\.com"),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        # Internal state
        self.server: uvicorn.Server | None = None
        self.server_task: asyncio.Task | None = None
        self.progress_task: asyncio.Task | None = None
        self._running = False
        self.ws_clients = {}  # { websocket: session_token }
        self.sessions = {}  # { token: user_dict }
        self.disconnect_timers = {}  # { guild_id: asyncio.Task }
        self._last_track_title: str | None = None
        self.last_np_msgs = {}
        self._search_cache = {}  # { query_lower: (timestamp_float, response_dict) }
        self._debounce_tasks = {}  # { (guild_id, key): asyncio.Task }

        self._setup_routes()

    # â”€â”€ Auth helper â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _verify_key(self, x_api_key: str = Header(...)):
        expected = await self.config.api_key()
        if x_api_key != expected:
            raise HTTPException(status_code=403, detail="Invalid API Key")

    async def _get_groq_key(self) -> str:
        key = await self.config.groq_api_key()
        return (key or os.environ.get("GROQ_API_KEY", "")).strip()

    async def _is_user_authorized_for_whitelist(self, user_id: str, email: str | None) -> tuple[bool, str]:
        uid_str = str(user_id)
        uid_int = int(user_id)
        blacklist_ids = set(str(x) for x in (await self.config.blacklist_ids() or []))
        if uid_str in blacklist_ids:
            return False, "Acceso denegado: tu cuenta está bloqueada."

        if not email:
            return False, "Tu cuenta de Discord debe tener un correo válido."

        email_norm = email.strip().lower()
        try:
            owner_check = uid_int in getattr(self.bot, "owner_ids", set())
            if not owner_check:
                user_obj = self.bot.get_user(uid_int)
                if user_obj:
                    owner_check = await self.bot.is_owner(user_obj)
            if owner_check:
                return True, "owner"
        except Exception:
            pass

        whitelist_ids = set(str(x) for x in (await self.config.whitelist_ids() or []))
        whitelist_emails = set(str(x).strip().lower() for x in (await self.config.whitelist_emails() or []))
        if uid_str in whitelist_ids or email_norm in whitelist_emails:
            return True, "whitelist"

        if await self.config.whitelist_require_guild():
            for g in self.bot.guilds:
                if g.get_member(uid_int) is not None:
                    return True, f"guild:{g.id}"
            for g in self.bot.guilds:
                try:
                    member = await g.fetch_member(uid_int)
                    if member is not None:
                        return True, f"guild:{g.id}"
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue

        return False, "Acceso denegado: no estás en la whitelist ni compartes servidor con Radio CriZpy."

    def _is_https_request(self, request: Request) -> bool:
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        host = (request.headers.get("host") or "").lower()
        return proto == "https" or request.url.scheme == "https" or '"https"' in (request.headers.get("cf-visitor") or "")

    def _set_session_cookie(self, response: Response, request: Request, token: str):
        response.set_cookie(
            key="crizpy_session",
            value=token,
            httponly=True,
            secure=self._is_https_request(request),
            samesite="lax",
            path="/",
            max_age=60 * 60 * 24 * 30,
        )

    def _clear_session_cookie(self, response: Response, request: Request):
        response.delete_cookie(
            key="crizpy_session",
            path="/",
            httponly=True,
            secure=self._is_https_request(request),
            samesite="lax",
        )

    async def _close_ws_for_tokens(self, tokens: set[str]):
        if not tokens:
            return
        for ws, tok in list(self.ws_clients.items()):
            if tok in tokens:
                try:
                    await ws.close(code=1008, reason="Session revoked")
                except Exception:
                    pass
                self.ws_clients.pop(ws, None)

    async def _is_session_allowed(self, token: str | None) -> bool:
        if not token or token not in self.sessions:
            return False
        sdata = self.sessions.get(token) or {}
        uid_str = str(sdata.get("id") or "")
        email_norm = str(sdata.get("email") or "").strip().lower()
        if not uid_str or not email_norm:
            return False
        blacklist_ids = set(str(x) for x in (await self.config.blacklist_ids() or []))
        if uid_str in blacklist_ids:
            return False
        whitelist_emails = set(str(x).strip().lower() for x in (await self.config.whitelist_emails() or []))
        whitelist_ids = set(str(x) for x in (await self.config.whitelist_ids() or []))
        if email_norm in whitelist_emails or uid_str in whitelist_ids:
            return True
        try:
            if int(uid_str) in getattr(self.bot, "owner_ids", set()):
                return True
        except Exception:
            pass
        return False

    async def _sync_cf_access_group(self, add_emails: list[str] | None = None, remove_emails: list[str] | None = None) -> tuple[bool, str]:
        token = (await self.config.cf_api_token() or "").strip()
        acct = (await self.config.cf_account_id() or "").strip()
        gid = (await self.config.cf_access_group_id() or "").strip()
        if not token or not acct or not gid:
            return False, "Cloudflare Access API no configurado"

        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/access/groups/{gid}"
        add_set = {e.strip().lower() for e in (add_emails or []) if e and e.strip()}
        rem_set = {e.strip().lower() for e in (remove_emails or []) if e and e.strip()}

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    data = await resp.json()
                    if resp.status != 200 or not data.get("success"):
                        return False, f"CF GET {resp.status}"
                    group = data["result"]

                existing_include = list(group.get("include") or [])
                kept = []
                seen_emails = set()
                for item in existing_include:
                    em = ((item.get("email") or {}).get("email") or "").strip().lower() if isinstance(item, dict) else ""
                    if em:
                        if em in rem_set or em in seen_emails:
                            continue
                        seen_emails.add(em)
                        kept.append({"email": {"email": em}})
                    else:
                        kept.append(item)

                for em in sorted(add_set):
                    if em not in rem_set and em not in seen_emails:
                        seen_emails.add(em)
                        kept.append({"email": {"email": em}})

                payload = {
                    "name": group.get("name", "radio-crizpy-whitelist"),
                    "include": kept,
                }
                if group.get("exclude"):
                    payload["exclude"] = group["exclude"]
                if group.get("require"):
                    payload["require"] = group["require"]

                async with session.put(url, headers=headers, json=payload) as put_resp:
                    put_data = await put_resp.json()
                    if put_resp.status != 200 or not put_data.get("success"):
                        return False, f"CF PUT {put_resp.status}: {put_data.get('errors')}"
            return True, "ok"
        except Exception as e:
            log.warning("Error syncing Cloudflare Access group: %s", e)
            return False, str(e)

    # â”€â”€ Player helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _get_discord_user(self, token: str):
        if not token or token not in self.sessions:
            return None
        user_id = int(self.sessions[token]["id"])
        return self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)

    def _get_target_guild_and_channel(self, token: str | None):
        if not token or token not in self.sessions:
            return None, None
        user_id = int(self.sessions[token]["id"])
        
        for guild in self.bot.guilds:
            member = guild.get_member(user_id)
            if member and member.voice and member.voice.channel:
                if self.sessions[token].get("last_guild_id") != guild.id:
                    self.sessions[token]["last_guild_id"] = guild.id
                    asyncio.create_task(self.config.sessions.set(self.sessions))
                    asyncio.create_task(self._notify_channel_switch(token, guild.id))
                return guild.id, member.voice.channel
                
        last_guild_id = self.sessions[token].get("last_guild_id")
        return last_guild_id, None

    def _player(self, guild_id: int):
        if not guild_id: return None
        try:
            return lavalink.get_player(guild_id)
        except Exception:
            return None

    async def _ll_load_tracks(self, query: str):
        from urllib.parse import quote
        from lavalink.node import get_node
        from lavalink.rest_api import LoadResult, reformat_query
        node = get_node()
        protocol = "https" if node.secured else "http"
        raw_url = str(query).strip()
        parsed_url = reformat_query(raw_url)
        url = f"{protocol}://{node.host}:{node.port}/loadtracks?identifier={quote(parsed_url)}"
        headers = {"Authorization": node.password}
        async with node.session.get(url, headers=headers) as resp:
            data = await resp.json(content_type=None)
        if isinstance(data, dict):
            data["query"] = raw_url
            data["encodedquery"] = url
            return LoadResult(data)
        return None

    async def _member_privilege(self, guild, user) -> tuple[bool, bool]:
        """Return (is_super_admin, is_privileged) for a user/member in a guild."""
        is_super_admin = await self.bot.is_owner(user)
        member = guild.get_member(user.id) if guild else None
        is_owner = False
        has_priority = False
        if member:
            is_owner = (member.id == guild.owner_id)
            priority_role_id = await self.config.guild(guild).priority_role_id()
            if priority_role_id:
                has_priority = any(r.id == priority_role_id for r in member.roles)
        return is_super_admin, (is_super_admin or is_owner or has_priority)

    async def _verify_user_in_bot_channel(self, token: str, guild_id: int, voice_ch, player, require_same_channel: bool = True):
        if not guild_id:
            raise HTTPException(403, "No estás conectado al servidor.")
            
        if not await self._is_session_allowed(token):
            raise HTTPException(403, "Tu acceso fue revocado o no estás en la whitelist.")
        user = await self._get_discord_user(token)
        if not user:
            raise HTTPException(403, "Sesión inválida.")

        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user.id) if guild else None

        # Super Admin Bypass (RedBot Owner) + owner/priority role
        is_super_admin, is_privileged = await self._member_privilege(guild, user)
        
        # Enforce Mandatory Role
        if not is_privileged and guild:
            req_role_id = await self.config.guild(guild).dj_role_id()
            if req_role_id and member:
                has_req_role = any(r.id == req_role_id for r in member.roles)
                if not has_req_role:
                    role = guild.get_role(req_role_id)
                    role_name = role.name if role else "Requerido"
                    raise HTTPException(403, f"Necesitas el rol '{role_name}' para usar el reproductor.")
                            
        # Voice Channel restrictions
        # Super Admins can control the bot without being in the same channel (if it's already playing)
        if not require_same_channel:
            return
        if not is_super_admin:
            if player and player.channel:
                if not voice_ch:
                    raise HTTPException(403, "Debes estar en el canal de voz del bot.")
                if player.channel.id != voice_ch.id:
                    raise HTTPException(403, f"Debes estar en el canal '{player.channel.name}' con el bot.")
            else:
                if not voice_ch:
                    raise HTTPException(403, "Debes unirte a un canal de voz primero.")

    async def _ensure_voice(self, guild_id: int, user_voice_channel):
        player = self._player(guild_id)
        if player and (player.channel is not None):
            return player

        if not user_voice_channel:
            raise HTTPException(400, "Debes unirte a un canal de voz primero.")

        player = await lavalink.connect(user_voice_channel, self_deaf=True)
        await asyncio.sleep(0.5)
        
        vol = 30
        audio_cog = self.bot.get_cog("Audio")
        guild = self.bot.get_guild(guild_id)
        
        if audio_cog and guild:
            try:
                saved_vol = await audio_cog.config.guild(guild).volume()
                if saved_vol is not None:
                    vol = saved_vol
            except Exception:
                pass
                
        await player.set_volume(vol)
        
        if audio_cog and guild:
            try:
                await audio_cog.config.guild(guild).volume.set(vol)
            except Exception:
                pass
                    
        return player

    async def _auto_disconnect_task(self, guild_id: int):
        await asyncio.sleep(1800) # 30 minutos = 1800 segundos
        self.disconnect_timers.pop(guild_id, None)
        player = self._player(guild_id)
        if player:
            player.queue.clear()
            await player.stop()
            await player.disconnect()
            await self._clear_now_playing_buttons(guild_id)
            await self._send_discord_msg("🔌 Me salí del canal de voz porque pasé 30 minutos completamente solo.", guild_id, delete_after=10.0)
            asyncio.create_task(self._broadcast_state(player))
            asyncio.create_task(self._broadcast_queue(player))

    async def _log_activity(self, guild_id: int, text: str, source: str = "web"):
        if not guild_id:
            return
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        clean_text = (text or "").replace("**", "").strip()
        if self.bot.user:
            clean_text = clean_text.replace(self.bot.user.mention, f"@{self.bot.user.display_name}")
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=48)
        entry = {
            "id": secrets.token_hex(4),
            "text": clean_text,
            "source": source,
            "timestamp": now.isoformat(),
        }
        try:
            async with self.config.guild(guild).activity_log() as logs:
                logs.insert(0, entry)
                valid = []
                for item in logs:
                    ts_str = item.get("timestamp")
                    if ts_str:
                        try:
                            t = datetime.fromisoformat(ts_str)
                            if t.tzinfo is None:
                                t = t.replace(tzinfo=timezone.utc)
                            if t >= cutoff:
                                valid.append(item)
                        except ValueError:
                            valid.append(item)
                logs.clear()
                logs.extend(valid[:400])
            await self._broadcast({"type": "activity_update", "data": entry}, guild_id=guild_id)
        except Exception as e:
            log.error(f"Failed to log activity: {e}")

    def _schedule_debounced_notice(self, guild_id: int, key: str, delay: float, text: str, source: str = "web"):
        task_key = (guild_id, key)
        old_task = self._debounce_tasks.pop(task_key, None)
        if old_task:
            old_task.cancel()

        async def _runner():
            try:
                await asyncio.sleep(delay)
                await self._send_discord_msg(text, guild_id, delete_after=10.0, source=source)
            except asyncio.CancelledError:
                pass
            finally:
                self._debounce_tasks.pop(task_key, None)

        self._debounce_tasks[task_key] = asyncio.create_task(_runner())

    async def _send_discord_msg(self, text: str, guild_id: int, delete_after: float | None = 10.0, source: str | None = None, log_activity: bool = True):
        if not guild_id:
            return
        if source is None:
            if "desde Discord" in text or text.startswith("💬"):
                source = "discord"
            elif "desde CriZpy Media Player" in text or "desde Rochela Player" in text or text.startswith("🌐"):
                source = "web"
            else:
                source = "bot"
        if log_activity:
            asyncio.create_task(self._log_activity(guild_id, text, source=source))
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        channel_id = await self.config.guild(guild).text_channel_id()
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if channel:
            try:
                if delete_after:
                    await channel.send(text, delete_after=delete_after)
                else:
                    await channel.send(text)
            except Exception as e:
                log.error(f"Failed to send discord message: {e}")

    async def _clear_now_playing_buttons(self, guild_id: int):
        if not guild_id:
            return
        old_msg = self.last_np_msgs.pop(guild_id, None)
        if old_msg:
            try:
                await old_msg.edit(view=None)
            except Exception:
                pass

    async def _build_now_playing_embed(self, guild_id: int, track=None):
        player = self._player(guild_id)
        track = track or (player.current if player else None)
        if not track:
            return None
        guild = self.bot.get_guild(guild_id)
        is_paused = bool(player and player.paused)
        audio_cog = self.bot.get_cog("Audio")
        repeat = await audio_cog.config.guild(player.guild).repeat() if (audio_cog and player) else False
        shuffle = await audio_cog.config.guild(player.guild).shuffle() if (audio_cog and player) else False

        embed = discord.Embed(
            title="⏸️ En Pausa" if is_paused else "🎶 Sonando",
            description=f"**[{track.title}]({track.uri})**",
            color=discord.Color.orange() if is_paused else discord.Color.green()
        )
        embed.set_author(name=track.author)
        embed.add_field(name="⏱️ Duración", value=f"`{_fmt_ms(track.length)}`", inline=True)
        if player:
            flags = f"Vol: `{player.volume}%`"
            if shuffle:
                flags += " • 🔀 Aleatorio"
            if repeat:
                flags += " • 🔁 Repetir"
            embed.add_field(name="🎛️ Estado", value=flags, inline=True)
            if player.queue:
                next_t = player.queue[0]
                total_q = len(player.queue)
                total_ms = sum((t.length or 0) for t in player.queue)
                embed.add_field(
                    name="⏭️ Siguiente en cola",
                    value=f"**{next_t.title}** (`{_fmt_ms(next_t.length)}`)\n*{total_q} en espera • Total: `{_fmt_ms(total_ms)}`*",
                    inline=False
                )
            else:
                embed.add_field(name="⏭️ Siguiente en cola", value="*Fin de la cola*", inline=False)

        thumbnail = _yt_thumbnail(track.uri, getattr(track, "identifier", ""))
        if thumbnail:
            embed.set_thumbnail(url=thumbnail)

        req_name = None
        req_avatar = None
        if track.requester:
            if hasattr(track.requester, "display_name"):
                req_name = track.requester.display_name
                if hasattr(track.requester, "display_avatar") and track.requester.display_avatar:
                    req_avatar = str(track.requester.display_avatar.url)
            else:
                try:
                    uid = int(track.requester)
                    member = guild.get_member(uid) if guild else None
                    u = member or self.bot.get_user(uid)
                    if u:
                        req_name = u.display_name
                        if hasattr(u, "display_avatar") and u.display_avatar:
                            req_avatar = str(u.display_avatar.url)
                except (ValueError, TypeError):
                    req_name = str(track.requester)
        if req_name:
            if req_avatar:
                embed.set_footer(text=f"Pedido por: {req_name}", icon_url=req_avatar)
            else:
                embed.set_footer(text=f"Pedido por: {req_name}")
        return embed

    async def _refresh_now_playing_embed(self, guild_id: int):
        if not guild_id or guild_id not in self.last_np_msgs:
            return
        msg = self.last_np_msgs.get(guild_id)
        if not msg:
            return
        player = self._player(guild_id)
        if not player or not player.current:
            await self._clear_now_playing_buttons(guild_id)
            return
        try:
            audio_cog = self.bot.get_cog("Audio")
            shuffle = await audio_cog.config.guild(player.guild).shuffle() if audio_cog else False
            embed = await self._build_now_playing_embed(guild_id, player.current)
            view = PlayerControlView(self, guild_id, paused=player.paused, shuffle=shuffle)
            await msg.edit(embed=embed, view=view)
        except Exception as e:
            log.debug(f"Could not refresh now playing embed: {e}")

    async def _send_now_playing(self, track, guild_id: int):
        if not guild_id:
            return
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        channel_id = await self.config.guild(guild).text_channel_id()
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if channel:
            await self._clear_now_playing_buttons(guild_id)
            player = self._player(guild_id)
            audio_cog = self.bot.get_cog("Audio")
            shuffle = await audio_cog.config.guild(player.guild).shuffle() if (audio_cog and player) else False
            embed = await self._build_now_playing_embed(guild_id, track)
            view = PlayerControlView(self, guild_id, paused=bool(player and player.paused), shuffle=shuffle)
            try:
                msg = await channel.send(embed=embed, view=view)
                self.last_np_msgs[guild_id] = msg
            except Exception as e:
                log.error(f"Failed to send now playing message: {e}")

    # â”€â”€ WebSocket broadcasting â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _notify_channel_switch(self, token: str, guild_id: int):
        for ws, ws_token in self.ws_clients.items():
            if ws_token == token:
                try:
                    await ws.send_json({
                        "type": "channel_switched",
                        "data": {"guild_id": str(guild_id)}
                    })
                except Exception:
                    pass

    async def _broadcast(self, message: dict, guild_id: int = None):
        if not self.ws_clients:
            return
        to_remove = []
        for ws, token in self.ws_clients.items():
            if guild_id is not None:
                user_guild, _ = self._get_target_guild_and_channel(token)
                if user_guild != guild_id:
                    continue
            try:
                await ws.send_json(message)
            except Exception:
                to_remove.append(ws)
        for ws in to_remove:
            self.ws_clients.pop(ws, None)

    async def _send_toast(self, message: str, guild_id: int = None):
        await self._broadcast({
            "type": "toast",
            "data": {"message": message}
        }, guild_id=guild_id)

    def _get_user_name(self, token: str | None, guild_id: int | None = None) -> str:
        if token and token in self.sessions:
            user_info = self.sessions[token]
            if guild_id:
                guild = self.bot.get_guild(guild_id)
                if guild:
                    member = guild.get_member(int(user_info["id"]))
                    if member:
                        return member.display_name
            return user_info["name"]
        return "Alguien"

    async def _broadcast_state(self, player):
        audio_cog = self.bot.get_cog("Audio")
        repeat = await audio_cog.config.guild(player.guild).repeat() if audio_cog else False
        shuffle = await audio_cog.config.guild(player.guild).shuffle() if audio_cog else False
        await self._broadcast({
            "type": "state_change",
            "data": {
                "paused": player.paused,
                "volume": player.volume,
                "repeat": repeat,
                "shuffle": shuffle,
                "connected": (player.channel is not None),
            },
        }, guild_id=player.guild.id)

    async def _broadcast_track(self, track, guild_id: int):
        if not track:
            await self._broadcast({"type": "track_change", "data": None}, guild_id=guild_id)
            return
        await self._broadcast({
            "type": "track_change",
            "data": _track_dict(track),
        }, guild_id=guild_id)

    async def _broadcast_queue(self, player):
        if not hasattr(self, "_last_queue_uris"):
            self._last_queue_uris = {}
        self._last_queue_uris[player.guild.id] = [t.uri for t in player.queue]
        await self._broadcast({
            "type": "queue_update",
            "data": [_track_dict(t) for t in player.queue],
        }, guild_id=player.guild.id)

    # ── Progress loop ──────────────────────────────────────────────

    async def _progress_loop(self):
        self._last_queue_uris = {}
        while self._running:
            await asyncio.sleep(1)
            try:
                for g_id in list(self.last_np_msgs.keys()):
                    p = self._player(g_id)
                    if not p or not p.current:
                        await self._clear_now_playing_buttons(g_id)

                for player in lavalink.active_players():
                    guild_id = player.guild.id
                    current_uris = [t.uri for t in player.queue]
                    prev_uris = self._last_queue_uris.get(guild_id, [])

                    if current_uris != prev_uris:
                        if len(current_uris) > len(prev_uris):
                            prev_set = set(prev_uris)
                            added = next((t for t in player.queue if t.uri not in prev_set), player.queue[-1])
                            await self._broadcast({
                                "type": "track_added",
                                "data": {"title": added.title}
                            }, guild_id=guild_id)
                        await self._broadcast_queue(player)

                    if not player.current or player.paused or not self.ws_clients:
                        continue
                    
                    await self._broadcast({
                        "type": "progress",
                        "data": {
                            "position_ms": player.position,
                            "duration_ms": player.current.length,
                        },
                    }, guild_id=guild_id)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot:
            if self.bot.user and member.id == self.bot.user.id and before.channel and not after.channel:
                await self._clear_now_playing_buttons(member.guild.id)
            return
        guild = member.guild
        bot_voice = guild.me.voice
        if not bot_voice or not bot_voice.channel:
            return
        
        bot_channel = bot_voice.channel
        if (before.channel == bot_channel) or (after.channel == bot_channel):
            listeners = []
            for m in bot_channel.members:
                if m.bot:
                    continue
                avatar = m.display_avatar.url if m.display_avatar else None
                listeners.append({
                    "id": str(m.id),
                    "name": m.display_name,
                    "avatar": str(avatar),
                })
            await self._broadcast({
                "type": "listeners_update",
                "data": {"listeners": listeners, "channel_name": bot_channel.name}
            }, guild_id=guild.id)
            
            if len(listeners) == 0:
                if guild.id not in self.disconnect_timers:
                    self.disconnect_timers[guild.id] = asyncio.create_task(self._auto_disconnect_task(guild.id))
                    
                player = self._player(guild.id)
                if player and player.current and not player.paused:
                    await player.pause(True)
                    await self._send_discord_msg("⏸️ Pausé la música porque me dejaron hablando solo (no hay nadie en el canal de voz).", guild.id, delete_after=10.0)
                    asyncio.create_task(self._broadcast_state(player))
            else:
                if guild.id in self.disconnect_timers:
                    self.disconnect_timers[guild.id].cancel()
                    self.disconnect_timers.pop(guild.id, None)

    # â”€â”€ Lavalink event listener â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _ll_event(self, player, event_type, extra):
        try:
            guild_id = player.guild.id
            if event_type == lavalink.LavalinkEvents.TRACK_START:
                self._last_track_title = player.current.title if player.current else None
                await self._broadcast_track(player.current, guild_id)
                await self._broadcast_queue(player)
                
                if player.current:
                    await self._send_now_playing(player.current, guild_id)
                    asyncio.create_task(self._log_activity(
                        guild_id,
                        f"🎶 Empezó a sonar: {player.current.title} ({_fmt_ms(player.current.length)})",
                        source="bot"
                    ))
                    guild = self.bot.get_guild(guild_id)
                    if guild:
                        track = player.current
                        req_name = None
                        if track.requester:
                            if hasattr(track.requester, "display_name"):
                                req_name = track.requester.display_name
                            else:
                                try:
                                    u = self.bot.get_user(int(track.requester))
                                    req_name = u.display_name if u else str(track.requester)
                                except (ValueError, TypeError):
                                    req_name = str(track.requester)
                                    
                        entry = {
                            "title": track.title,
                            "author": track.author,
                            "uri": track.uri,
                            "duration_ms": track.length,
                            "thumbnail": _yt_thumbnail(track.uri, getattr(track, "identifier", "")),
                            "played_by": str(track.requester) if track.requester else None,
                            "played_by_name": req_name,
                            "played_at": datetime.now(timezone.utc).isoformat()
                        }
                        async with self.config.guild(guild).history() as hist:
                            hist.insert(0, entry)
                            
                            now = datetime.now(timezone.utc)
                            cutoff = now - timedelta(days=7)
                            new_hist = []
                            for h in hist:
                                if "played_at" in h:
                                    try:
                                        t = datetime.fromisoformat(h["played_at"])
                                        if t.tzinfo is None:
                                            t = t.replace(tzinfo=timezone.utc)
                                        if t >= cutoff:
                                            new_hist.append(h)
                                    except ValueError:
                                        new_hist.append(h)
                                else:
                                    new_hist.append(h)
                                    
                            hist.clear()
                            hist.extend(new_hist[:100])
                            
                        await self._broadcast({"type": "history_update", "data": entry}, guild_id=guild_id)
                    
            elif event_type in (
                lavalink.LavalinkEvents.QUEUE_END,
                lavalink.LavalinkEvents.TRACK_EXCEPTION,
                lavalink.LavalinkEvents.TRACK_STUCK,
                lavalink.LavalinkEvents.FORCED_DISCONNECT,
            ):
                await self._clear_now_playing_buttons(guild_id)
                if not player.current or event_type == lavalink.LavalinkEvents.QUEUE_END:
                    await self._broadcast_track(None, guild_id)
                await self._broadcast_state(player)
        except Exception as e:
            log.error(f"Error in lavalink event handler: {e}")

    # -- Voice & Shared Action Helpers --

    @staticmethod
    def _strip_accents(text: str) -> str:
        import unicodedata
        return "".join(
            c for c in unicodedata.normalize("NFKD", text or "")
            if not unicodedata.combining(c)
        )

    @staticmethod
    def _strip_wake_prefix(text: str) -> str:
        cleaned = (text or "").strip()
        cleaned = re.sub(
            r"^(?:(?:ok|okay|hey|oye|hola)\s+)?(?:crizpy|crispy|crispi|krizpy|crespy)\b[,.:;!\s-]*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        return cleaned

    @staticmethod
    def _strip_leading_vocatives(text: str) -> str:
        """Remove leading Venezuelan vocatives/interjections while keeping original casing."""
        cleaned = (text or "").strip()
        pattern = (
            r"^(?:co[nñ]o|verga|maric[oa]|mamag[uü]evo|mamahuevo|huev[oó]n|g[uü]ev[oó]n|"
            r"we[oó]n|cham[oa]|(?:mi\s+)?(?:pana|rey|loco|compa|compadre|compai|hermano|bro|mano)|"
            r"convive|pap[aá]|viejo|menor|causa|chic[oa]|vale|no\s+joda|nojoda|na['’]?guar[aá]|"
            r"oye|ey|epa|mira|a\s+ver|por\s+favor|porfa|de\s+pana|qu[eé]\s+bola)\b[,.:;!\s-]*"
        )
        while True:
            nxt = re.sub(pattern, "", cleaned, flags=re.IGNORECASE).strip()
            if nxt == cleaned:
                break
            cleaned = nxt
        return cleaned

    @staticmethod
    def _strip_venezuelan_filler(norm: str) -> str:
        """Strip non-semantic Venezuelan profanity/filler phrases from normalized text."""
        cleaned = norm
        filler_patterns = (
            r"\b(?:de|pa|para)\s+(?:esta|esa)\s+(?:mierda|vaina|verga|porqueria|basura)\b",
            r"\b(?:pal|pa\s+el|para\s+el)\s+(?:carajo|cono)\b",
            r"\b(?:pa\s+la|para\s+la)\s+(?:mierda|verga|chingada)\b",
            r"\b(?:la)\s+(?:vaina|mierda)\s+(?:esa|esta)\b",
            r"\b(?:esta|esa)\s+(?:vaina|mierda|verga|porqueria|basura)\b",
            r"\b(?:un\s+momentico|un\s+momento|un\s+ratico|un\s+rato|un\s+pelito|un\s+pelo|un\s+tin|un\s+chin|un\s+poquito|dos\s+rayitas)\b",
            r"\b(?:ahora\s+mismo|ahorita|de\s+una|de\s+pana|al\s+pelo|no\s+joda|nojoda|mi\s+(?:pana|rey|loco)|naguara)\b",
            r"\b(?:cono|verga|marico|marica|mamaguevo|mamahuevo|huevon|guevon|weon|"
            r"chamo|chama|pana|compa|compadre|compai|convive|papa|viejo|menor|causa|"
            r"bro|mano|hermano|vale|burda|pues|pajuo|fino|ahi)\b",
        )
        for pat in filler_patterns:
            cleaned = re.sub(pat, " ", cleaned)
        return re.sub(r"\s+", " ", cleaned).strip()

    @staticmethod
    def _volume_delta_amount(norm: str) -> int:
        if re.search(r"\b(?:un\s+pelito|un\s+pelo|un\s+tin|un\s+chin|un\s+poquito|poquito|poco)\b", norm):
            return 8
        if re.search(r"\b(?:burda|bastante|mucho|un\s+verguero|duro|fuerte|duro\s+ahi)\b", norm):
            return 25
        return 15

    def _parse_voice_intent_local(self, raw_text: str) -> dict | None:
        text = self._strip_wake_prefix(raw_text)
        text = self._strip_leading_vocatives(text)
        if not text:
            return None

        norm = self._strip_accents(text).lower().strip(" .,!?;:¡¿\"'")
        norm = re.sub(
            r"[,\s]+(?:por\s+favor|porfa|pues|vale|chamo|chama|pana|maric[oa]|verga|cono|no\s+joda|nojoda|hermano|bro|mano|mi\s+(?:pana|rey|loco)|compa|compadre|papa|menor)$",
            "",
            norm,
        ).strip()
        # Normalize Whisper variants of "pa'ca" / "pa'tras"
        norm = re.sub(r"\b(?:pa['’]?\s*a?ca|para\s+aca)\b", "paca", norm)
        norm = re.sub(r"\b(?:pa['’]?\s*a?tras|para\s+atras)\b", "patras", norm)
        clean = self._strip_venezuelan_filler(norm)

        # 1. Explicit queue/control intents before generic play matching
        if re.search(r"\b(limpia|limpiar|vacia|vaciar|borra|borrar|bota|botar|quita|quitar|tumba|tumbar|elimina|eliminar|saca|sacar)\b.*\b(cola|lista|espera|canciones)\b", norm) or re.search(
            r"\b(?:borron\s+y\s+cuenta\s+nueva|bota\s+todo\s+lo\s+que\s+viene)\b",
            norm,
        ):
            return {"action": "clear_queue"}

        # Check explicit play commands that might contain words like "vete", "fuera", "para", "dale"
        play_verb_re = (
            r"(?:reproduce|busca(?:me)?|toca(?:me)?|agrega(?:me)?|mete(?:le|me)?|suena(?:me)?|"
            r"lanzate|lanza(?:me)?|tirate|tira(?:me)?|zumbate|zumba(?:me)?|sueltate|suelta(?:me)?|"
            r"mandate|manda(?:me)?|echame|echate|montate|monta(?:me)?|clavate|coloca(?:me)?|"
            r"dale\s+con|vamos\s+con|pon\s+a\s+sonar|quiero\s+escuchar|queue)"
        )
        control_after_pon_re = (
            r"^pon(?:me|le|lo|la)?[,.:;\s]+(?:en\s+|a\s+|al\s+|el\s+|la\s+|un\s+|otra\s+)?"
            r"(?:pausa|play|sonar|freno|aleatorio|shuffle|random|repetir|repeticion|bucle|loop|"
            r"volumen|mudo|mute|cero|cien|maximo|todo\s+volumen|full\s+volumen|"
            r"proxima|siguiente|que\s+viene|desde\s+cero|mas\s+(?:duro|alto|fuerte|bajo|bajito|pasito|suave|recio)|"
            r"bajito|suave|duro|fuerte|\d{1,3})"
        )
        is_join_with_play_verb = bool(
            re.search(r"\b(?:paca|aqui|aca|conmigo|(?:a|en|pa|pal)\s+(?:la\s+llamada|mi\s+llamada|el\s+canal|mi\s+canal))\b", clean)
        )
        is_explicit_play = bool(
            (
                re.match(rf"^{play_verb_re}[,.:;\s]+\S+", norm)
                and not is_join_with_play_verb
                and not re.match(r"^(?:suelta|echate|echame|lanzate|tirate|zumbate|mandate|montate|mete(?:le|me)?)[,.:;\s]+(?:la\s+musica|el\s+tema|la\s+cancion|eso|la\s+proxima|patras|pa\s+atras)\b", clean)
            )
            or (
                re.match(r"^pon(?:me|le|l[oa](?:[,.:;\s]+de)?)?[,.:;\s]+\S+", norm)
                and not re.match(control_after_pon_re, norm)
            )
        )

        if not is_explicit_play:
            # Join / move to the requester's voice channel (normal + Venezuelan slang)
            join_loc = (
                r"(?:\s+(?:paca|aqui|aca|ahi|para\s+aqui|conmigo|"
                r"(?:a|en|pa)\s+(?:la|mi)\s+(?:llamada|canal)|(?:al|en\s+el|a\s+mi|pal)\s+canal)(?:\s+de\s+voz)?)"
            )
            if re.match(
                r"^(?:unete|entra|conectate|sumate|acompaname|ven|vente|veni|venite|caite|caete|arrimate|"
                r"aterriza|aparecete|llegate|metete|montate|conecta\s+el\s+bot|entra\s+el\s+bot)" + join_loc + r"?$",
                clean,
            ) or re.match(
                r"^(?:echate|ladeate|pasate|pegate|mandate|lanzate|zumbate|tirate|mosca|metete|conectate)" + join_loc + r"$",
                clean,
            ):
                return {"action": "join"}

            # Resume before disconnect so "arranca la musica" stays resume while bare "arranca" disconnects
            if re.match(
                r"^(?:arranca|echale|dale|suelta|prende|activa|pon\s+a\s+sonar)\s+(?:la\s+musica|el\s+tema|la\s+cancion|la\s+rumba|eso)$",
                norm,
            ) or re.match(
                r"^(?:(?:dale|pon)\s+)?(reanuda|reanudar|continua|continuar|resume|sigue|siguela|siguelo|sigue\s+rodando|que\s+siga|sigue\s+la\s+rumba|despausa|despausar|play|quita\s+la\s+pausa|quitar\s+pausa|sueltala|sueltalo|arrancala|arrancalo|prendelo|prendela|zumbale|dale\s+plomo|plomo|echale\s+bolas?|echale\s+pichon|dale\s+gas|dale\s+chola|ponla\s+a\s+sonar)(?:(?:\s+a)?(?:\s+la\s+musica|\s+la\s+cancion|\s+el\s+tema|\s+la\s+rumba|\s+esto))?$",
                clean,
            ) or clean in ("dale", "dale play", "echale", "plomo"):
                return {"action": "pause", "force": False}

            # Disconnect (including Venezuelan slang and "se fue la luz" anywhere in phrase)
            if re.search(r"\bse\s+fue\s+la\s+luz\b", norm) or re.search(
                r"\b(desconecta|desconectate|desconectarse|salte|bajate|sal\s+del\s+canal|sal\s+de\s+(?:aqui|aca|la\s+llamada)|bajate\s+de\s+la\s+llamada|"
                r"fuera(?:\s+de\s+(?:aqui|aca))?|vete(?:\s+a\s+dormir)?|duermete|pa\s+tu\s+casa|largate|abrete|abrite|pirate|pierdete|"
                r"rajate|borrate|sacate|desaparecete|chao\s+(?:bot|pescao)|hasta\s+luego\s+bot)\b",
                clean,
            ) or re.match(r"^arranca(?:\s+de\s+(?:aqui|aca))?$", clean):
                return {"action": "disconnect"}

            # Skip (check "quita/cambia/bota esa vaina/mierda" before generic stop)
            if re.match(
                r"^(?:quita|cambia|pasa|salta|saltate|saltala|saltalo|bota|brinca|brincala|brincalo|zafa|zafala)\s+(?:esta|esa)\s+(?:vaina|mierda|cancion|tema|ladilla|chimbo|boleta)$",
                norm,
            ) or re.match(
                r"^(?:quita\s+(?:esto|eso)|bota\s+(?:eso|esto)|esa\s+no|esta\s+no|otra\s+vaina|otro\s+tema|otra\s+cancion|la\s+que\s+sigue|pon\s+la\s+que\s+viene|cambia\s+el\s+(?:disco|cassette|casete)|pasa\s+a\s+la\s+otra|dale\s+a\s+la\s+(?:otra|siguiente)|echale\s+la\s+proxima|pon\s+la\s+proxima|que\s+(?:ladilla|chimbo|boleta))$",
                clean,
            ) or re.match(
                r"^(salta|saltar|saltate|saltala|saltalo|siguiente|next|dale\s+next|pasa|pasala|pasalo|otra|cambia|cambiala|cambialo|proxima|bota|botala|botalo|brinca|brincala|brincalo|zafala)(?:\s+esta|\s+cancion|\s+tema|\s+la\s+cancion)?$",
                clean,
            ):
                return {"action": "skip"}

            # Pause (check "para un momentico/ratico" & "aguanta la pela/el carro" before generic stop; include "pauza" Whisper typo)
            if re.match(
                r"^(?:para(?:te)?\s+(?:un\s+(?:moment(?:ico|o)|rat(?:ico|o)|pelo|pelito)|el\s+carro)|"
                r"aguanta(?:\s+(?:un\s+(?:moment(?:ico|o)|rat(?:ico|o)|pelo)|la\s+pela|el\s+carro))?|"
                r"(?:coge|agarra)\s+minimo(?:\s+un\s+(?:moment(?:ico|o)|rat(?:ico|o)|pelo|pelito))?|dame\s+un\s+(?:chance|break)|ponle\s+freno)$",
                norm,
            ) or re.match(
                r"^(?:(?:pon|ponlo|ponla|dale|haz|mete)\s+(?:en\s+)?)?(pausa|pauza|pausar|pause|pausalo|pausala|aguanta|aguantala|aguantalo|aguantate|espera|esperate|esperame|frena|frenala|frenalo|parala|paralo|parale|calmala|calmate|quieta|quieto)(?:\s+la\s+musica|\s+la\s+cancion|\s+el\s+tema|\s+esto|\s+el\s+bot)?$",
                clean,
            ):
                return {"action": "pause", "force": True}

            # Stop
            if re.match(
                r"^(?:apaga\s+(?:eso|la\s+musica|esa\s+vaina|el\s+rancho)|quita\s+la\s+musica|"
                r"(?:para|corta|mata|tumba)\s+(?:esa|esta)\s+(?:vaina|mierda)|"
                r"(?:corta|mata|tumba)\s+(?:eso|esto|la\s+musica)|"
                r"se\s+acabo\s+(?:la\s+rumba|el\s+bochinche)|cierra\s+el\s+chinchorro|no\s+mas\s+musica|"
                r"ya\s+basta|basta\s+ya|hasta\s+aqui|callate\s+la\s+jeta)$",
                norm,
            ) or re.match(r"^(para|parar|deten|detener|stop|callate|apaga|corta|cortala|cortalo|mata|matala|matalo|tumba|tumbala|tumbalo|frena)(?:\s+la\s+musica|\s+todo|\s+esto)?$", clean):
                return {"action": "stop"}

            # Previous / restart
            if re.match(
                r"^(?:anterior|la\s+anterior|reinicia|reiniciar|desde\s+el\s+principio|desde\s+(?:cero|el\s+inicio)|"
                r"ponla\s+desde\s+cero|otra\s+vez\s+esta|de\s+nuevo\s+esta|repitela|atras|patras|echala\s+patras|"
                r"devuelve|devolver|devuelvela|devuelvelo|rebobina|rebobinala|rebobinalo)$",
                clean,
            ):
                return {"action": "prev"}

        if re.search(r"\b(aleatorio|shuffle|random|revuelve|revuelvela|mezcla|mezclala|al\s+azar|desordena\s+la\s+cola)\b", norm):
            target = None
            if re.search(r"\b(activa|activar|pon|ponlo|ponla|poner|prende|prender|on|si)\b", norm):
                target = True
            elif re.search(r"\b(desactiva|desactivar|quita|quitar|apaga|apagar|off|no)\b", norm):
                target = False
            return {"action": "shuffle", "target_state": target}

        if re.search(r"\b(repeticion|repetir|repeat|bucle|loop|que\s+se\s+repita|una\s+y\s+otra\s+vez|repitelo)\b", norm):
            target = None
            if re.search(r"\b(activa|activar|pon|ponlo|ponla|poner|prende|prender|on|si)\b", norm):
                target = True
            elif re.search(r"\b(desactiva|desactivar|quita|quitar|apaga|apagar|off|no)\b", norm):
                target = False
            return {"action": "repeat", "target_state": target}

        if re.match(r"^(?:mute|mutea|mutealo|muteala|silencia|silencio|calla|callalo|callala|ponlo\s+en\s+(?:mute|mudo)|sin\s+(?:sonido|volumen)|quitale\s+el\s+sonido|bajalo\s+a\s+cero)(?:\s+el\s+bot)?$", clean):
            return {"action": "volume", "value": 0}

        if re.match(r"^(?:(?:ponlo|subelo|sube|pon)\s+)?(?:a\s+todo\s+volumen|al\s+maximo|al\s+cien|full\s+volumen|todo\s+volumen)$", norm):
            return {"action": "volume", "value": 100}

        vol_norm = norm
        word_nums = {
            "cero": "0", "cinco": "5", "diez": "10", "quince": "15", "veinte": "20",
            "veinticinco": "25", "treinta": "30", "cuarenta": "40", "cincuenta": "50",
            "sesenta": "60", "setenta": "70", "ochenta": "80", "noventa": "90", "cien": "100",
        }
        for w, d in word_nums.items():
            vol_norm = re.sub(rf"\b{w}\b", d, vol_norm)

        m_vol_num = re.search(
            r"(?:volumen|sonido|audio).*?\b(\d{1,3})\b|\b(?:ponlo|ponla|subelo|subela|bajalo|bajala|pon|sube|baja)\s+(?:a|al|en)\s+(\d{1,3})\b",
            vol_norm,
        )
        if m_vol_num:
            val = int(m_vol_num.group(1) or m_vol_num.group(2))
            return {"action": "volume", "value": max(0, min(150, val))}

        delta_amt = self._volume_delta_amount(norm)
        if (
            re.search(r"\b(sube|subele|subelo|subela|aumenta|mas\s+duro|mas\s+alto|mas\s+fuerte|mas\s+recio|arriba|dale\s+volumen|dale\s+mas|dale\s+cana|dale\s+duro|dale\s+chola\s+al\s+volumen|ponle\s+mas\s+duro|ponlo\s+(?:duro|fuerte)|revientalo)\b", clean)
            and ("volumen" in clean or "musica" in clean or "sonido" in clean or len(clean.split()) <= 4)
        ) or re.search(r"\b(?:no\s+(?:se\s+oye|escucho|oigo)\s+nada|esta\s+muy\s+(?:bajito|pasito))\b", norm):
            return {"action": "volume_delta", "value": delta_amt}

        if (
            re.search(r"\b(baja|bajale|bajalo|bajala|disminuye|mas\s+bajo|mas\s+bajito|mas\s+pasito|mas\s+suave|suavizalo|abajo|ponlo\s+(?:bajito|suave))\b", clean)
            and ("volumen" in clean or "musica" in clean or "sonido" in clean or "bulla" in clean or len(clean.split()) <= 4)
        ) or re.search(r"\b(?:bajale\s+(?:dos|a\s+la\s+bulla)|mucha\s+bulla|esta\s+muy\s+(?:duro|alto)|me\s+vas\s+a\s+dejar\s+sordo)\b", norm):
            return {"action": "volume_delta", "value": -delta_amt}

        m_play = re.match(
            r"^(?:pon\s+a\s+sonar|pon(?:me|le|l[oa](?:[,.:;\s]+de)?)?|reproduce|b[uú]sca(?:me)?|t[oó]ca(?:me)?|agr[eé]ga(?:me)?|m[eé]t(?:ele|eme|e)|su[eé]na(?:me)?|l[aá]nzate|lanza(?:me)?|t[ií]rate|tira(?:me)?|z[uú]mbate|zumba(?:me)?|su[eé]ltate|suelta(?:me)?|m[aá]ndate|manda(?:me)?|[eé]chame|[eé]chate|m[oó]ntate|monta(?:me)?|cl[aá]vate|col[oó]ca(?:me)?|dale\s+con|vamos\s+con|quiero\s+escuchar|play|queue)[,.:;\s]+(.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if m_play:
            q = m_play.group(1).strip()
            q = re.sub(
                r"^(?:la\s+canci[oó]n\s+(?:de\s+)?|el\s+tema\s+(?:de\s+)?|una\s+(?:canci[oó]n\s+)?de\s+|un\s+tema\s+de\s+|el\s+v[ií]deo\s+(?:de\s+)?|algo\s+de\s+)[,.:;\s]*",
                "",
                q,
                flags=re.IGNORECASE,
            ).strip()
            play_next = False
            if re.match(r"^(?:siguiente|de\s+siguiente|de\s+pr[oó]xima|pa['’]?\s*la\s+pr[oó]xima|de\s+seguida|en\s+seguida|de\s+primera)\s+", q, flags=re.IGNORECASE):
                play_next = True
                q = re.sub(
                    r"^(?:siguiente|de\s+siguiente|de\s+pr[oó]xima|pa['’]?\s*la\s+pr[oó]xima|de\s+seguida|en\s+seguida|de\s+primera)\s+",
                    "",
                    q,
                    flags=re.IGNORECASE,
                ).strip()
            elif re.search(r"\s+(?:siguiente|de\s+pr[oó]xima|pa['’]?\s*la\s+pr[oó]xima|de\s+seguida|despu[eé]s\s+de\s+esta)$", q, flags=re.IGNORECASE):
                play_next = True
                q = re.sub(
                    r"\s+(?:siguiente|de\s+pr[oó]xima|pa['’]?\s*la\s+pr[oó]xima|de\s+seguida|despu[eé]s\s+de\s+esta)$",
                    "",
                    q,
                    flags=re.IGNORECASE,
                ).strip()
            q = re.sub(r"[,\s]+(?:por\s+favor|porfa)[.!?]*$", "", q, flags=re.IGNORECASE).strip(" .,!?")
            if q:
                return {"action": "play", "query": q, "play_next": play_next}

        return None

    async def _transcribe_groq(self, groq_key: str, audio_bytes: bytes, content_type: str) -> str:
        ct = (content_type or "audio/webm").split(";")[0].strip().lower()
        ext_map = {
            "audio/ogg": "ogg",
            "audio/mp4": "mp4",
            "audio/m4a": "m4a",
            "audio/wav": "wav",
            "audio/x-wav": "wav",
            "audio/mpeg": "mp3",
            "audio/webm": "webm",
        }
        ext = ext_map.get(ct, "webm")

        form = aiohttp.FormData()
        form.add_field("file", audio_bytes, filename=f"command.{ext}", content_type=ct or "audio/webm")
        form.add_field("model", "whisper-large-v3-turbo")
        form.add_field("language", "es")
        form.add_field(
            "prompt",
            "Ok CriZpy, Radio CriZpy, pon, lánzate, tírate, zúmbate, échame, métele, reproduce, salta, bótala, bríncala, pásala, qué ladilla, pausa, aguanta la pela, coge mínimo, frena, reanuda, dale plomo, échale bolas, para, corta eso, túmbala, únete, vente pa'cá, cáete, métete en la llamada, se fue la luz, fuera de aquí, chao pescao, sube burda, súbelo un pelo, bájale dos, a todo volumen, mutea, aleatorio, bucle, limpia la cola.",
        )
        form.add_field("response_format", "json")
        form.add_field("temperature", "0")

        headers = {"Authorization": f"Bearer {groq_key}"}
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                data=form,
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    err_txt = await resp.text()
                    log.error("Groq Whisper error %s: %s", resp.status, err_txt[:300])
                    raise HTTPException(502, "Error transcribiendo voz en Groq")
                data = await resp.json()
                return (data.get("text") or "").strip()

    async def _parse_voice_intent_llm(self, groq_key: str, raw_text: str) -> dict:
        text = self._strip_wake_prefix(raw_text)
        if not text:
            return {"action": "unknown"}

        sys_prompt = (
            "Eres el parser de comandos de Radio CriZpy (bot de musica en Discord). "
            "El usuario habla espanol venezolano informal, modismos, jerga y groserias (ej. coño, verga, vaina, mierda, chamo, marico, mi rey, convive, naguara, burda); "
            "ignora los insultos/relleno y extrae la intencion real. "
            "Convierte la frase a JSON estricto con campos: "
            "action (uno de: play, pause, resume, skip, prev, stop, volume, volume_delta, shuffle, repeat, clear_queue, join, disconnect, unknown), "
            "query (string para play), value (entero para volume 0-150 o volume_delta: +-8 si dice un pelo/un tin/poquito, +-15 normal, +-25 si dice burda/bastante/duro), play_next (boolean), target_state (boolean o null para shuffle/repeat). "
            "Ejemplos: "
            "'lanzate/zumbate/metele un vallenato' -> {\"action\":\"play\",\"query\":\"un vallenato\",\"play_next\":false}, "
            "'vente pa aca / metete en la llamada / caite' -> {\"action\":\"join\"}, "
            "'salte de esta mierda / se fue la luz / chao pescao' -> {\"action\":\"disconnect\"}, "
            "'pasala / quita esa vaina / botala / que ladilla' -> {\"action\":\"skip\"}, "
            "'para esa vaina / apaga el rancho / corta eso / tumbala' -> {\"action\":\"stop\"}, "
            "'aguanta la pela / coge minimo / frena ahi' -> {\"action\":\"pause\"}, "
            "'dale plomo / echale bolas / arranca la musica' -> {\"action\":\"resume\"}, "
            "'echala pa atras / desde cero' -> {\"action\":\"prev\"}, "
            "'bajale dos rayitas / bajale a la bulla' -> {\"action\":\"volume_delta\",\"value\":-15}, "
            "'sube burda el volumen' -> {\"action\":\"volume_delta\",\"value\":25}, "
            "'ponle un pelito mas duro' -> {\"action\":\"volume_delta\",\"value\":8}. "
            "Responde SOLO JSON valido."
        )
        payload = {
            "model": "openai/gpt-oss-20b",
            "temperature": 0,
            "max_completion_tokens": 300,
            "reasoning_effort": "low",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": text},
            ],
        }
        headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    json=payload,
                    headers=headers,
                ) as resp:
                    if resp.status != 200:
                        log.warning("Groq intent LLM HTTP %s: %s", resp.status, (await resp.text())[:200])
                        return {"action": "unknown"}
                    data = await resp.json()
                    content = data["choices"][0]["message"]["content"]
                    parsed = json.loads(content)
                    if isinstance(parsed, dict) and parsed.get("action"):
                        return parsed
        except Exception as e:
            log.warning("Groq intent LLM fallback error: %s", e)
        return {"action": "unknown"}

    async def _exec_clear_queue(self, player, guild_id: int, username: str, via_voice: bool = False):
        count = len(player.queue)
        player.queue.clear()
        tag = "🌐 🎙️" if via_voice else "🌐 🧹"
        if count > 0:
            await self._send_discord_msg(
                f"{tag} **{username}** limpió la cola de espera ({count} canciones) desde CriZpy Media Player.",
                guild_id,
                delete_after=10.0,
                source="web",
            )
        asyncio.create_task(self._broadcast_queue(player))
        asyncio.create_task(self._refresh_now_playing_embed(guild_id))
        return {"cleared": count}

    async def _exec_play(
        self,
        guild_id: int,
        voice_ch,
        x_session_token: str | None,
        query: str,
        index: int | None = None,
        play_next: bool = False,
        via_voice: bool = False,
    ):
        player = await self._ensure_voice(guild_id, voice_ch)
        clean_q = (query or "").strip()
        if clean_q.startswith("http"):
            result = await player.load_tracks(clean_q)
        else:
            result = await player.search_yt(clean_q)

        tracks = result.tracks if hasattr(result, "tracks") else result
        if not tracks:
            raise HTTPException(404, "No se encontraron canciones")

        requester_id = (
            int(self.sessions[x_session_token]["id"])
            if x_session_token and x_session_token in self.sessions
            else self.bot.user.id
        )
        username = self._get_user_name(x_session_token, guild_id)
        is_pl = bool(clean_q.startswith("http") and getattr(result, "is_playlist", False) and len(tracks) > 1)
        voice_prefix = "🎙️ " if via_voice else ""

        if is_pl:
            pl_info = getattr(result, "playlist_info", None)
            pl_name = getattr(pl_info, "name", None) or "Playlist de YouTube"
            batch = list(tracks[:150])
            if play_next and player.current:
                for idx, t in enumerate(batch):
                    t.requester = requester_id
                    player.queue.insert(idx, t)
            else:
                for t in batch:
                    player.add(requester_id, t)
            if not player.current:
                await player.play()
            await self._send_discord_msg(
                f"🌐 {voice_prefix}▶️ **{username}** agregó la playlist de YouTube **{pl_name}** ({len(batch)} canciones) a la cola desde CriZpy Media Player.",
                guild_id,
                source="web",
            )
            asyncio.create_task(self._broadcast_queue(player))
            asyncio.create_task(self._refresh_now_playing_embed(guild_id))
            return {
                "queued": _track_dict(batch[0]),
                "queued_count": len(batch),
                "is_playlist": True,
                "playlist_name": pl_name,
                "position_in_queue": len(player.queue),
            }

        track = tracks[0]
        dur_str = _fmt_ms(track.length)
        was_playing = bool(player.current)
        if play_next and was_playing:
            track.requester = requester_id
            player.queue.insert(0, track)
            pos = 1
            msg_text = f"🌐 {voice_prefix}⏭️ **{username}** puso para sonar siguiente: **{track.title}** (`{dur_str}`)"
        elif index is not None and was_playing and 0 <= index < len(player.queue):
            track.requester = requester_id
            player.queue.insert(index, track)
            pos = index + 1
            msg_text = f"🌐 {voice_prefix}▶️ **{username}** agregó a la cola (#{pos}): **{track.title}** (`{dur_str}`)"
        else:
            player.add(requester_id, track)
            pos = len(player.queue)
            pos_tag = f" • Posición #{pos}" if was_playing and pos > 0 else ""
            msg_text = f"🌐 {voice_prefix}▶️ **{username}** agregó a la cola: **{track.title}** (`{dur_str}`){pos_tag}"

        if not player.current:
            await player.play()

        await self._send_discord_msg(
            msg_text,
            guild_id,
            delete_after=None if "agregó a la cola" in msg_text else 10.0,
            source="web",
        )
        asyncio.create_task(self._broadcast_queue(player))
        if was_playing:
            asyncio.create_task(self._refresh_now_playing_embed(guild_id))

        return {
            "queued": _track_dict(track),
            "position_in_queue": pos,
            "played_next": bool(play_next and was_playing),
        }

    async def _exec_pause(self, player, guild_id: int, username: str, force: bool | None = None, via_voice: bool = False):
        if not player or not player.current:
            raise HTTPException(400, "Nothing is playing")
        target = (not player.paused) if force is None else bool(force)
        if player.paused != target:
            await player.pause(target)
        status = "pausó" if player.paused else "reanudó"
        prefix = "🌐 🎙️" if via_voice else "🌐"
        await self._send_discord_msg(
            f"{prefix} **{username}** {status} la música desde CriZpy Media Player.",
            guild_id,
            delete_after=10.0,
            source="web",
        )
        asyncio.create_task(self._broadcast_state(player))
        asyncio.create_task(self._refresh_now_playing_embed(guild_id))
        return {"paused": player.paused}

    async def _exec_skip(self, player, guild_id: int, username: str, via_voice: bool = False):
        if not player or not player.current:
            raise HTTPException(400, "Nothing is playing")
        skipped_title = player.current.title
        await player.skip()
        prefix = "🌐 🎙️" if via_voice else "🌐"
        asyncio.create_task(self._send_discord_msg(
            f"{prefix} ⏭️ **{username}** saltó **{skipped_title}** desde CriZpy Media Player.",
            guild_id,
            delete_after=10.0,
            source="web",
        ))
        return {"skipped": True, "skipped_title": skipped_title}

    async def _exec_prev(self, player, guild_id: int, username: str, via_voice: bool = False):
        if not player or not player.current:
            raise HTTPException(400, "Nothing is playing")
        await player.seek(0)
        prefix = "🌐 🎙️" if via_voice else "🌐"
        await self._send_discord_msg(
            f"{prefix} ⏮️ **{username}** reinició la canción actual desde CriZpy Media Player.",
            guild_id,
            delete_after=10.0,
            source="web",
        )
        return {"rewound": True}

    async def _exec_stop(self, player, guild_id: int, username: str, via_voice: bool = False):
        if not player:
            raise HTTPException(400, "No player")
        player.queue.clear()
        await player.stop()
        await self._clear_now_playing_buttons(guild_id)
        prefix = "🌐 🎙️" if via_voice else "🌐"
        await self._send_discord_msg(
            f"{prefix} ⏹️ **{username}** detuvo la reproducción y limpió la cola desde CriZpy Media Player.",
            guild_id,
            delete_after=10.0,
            source="web",
        )
        asyncio.create_task(self._broadcast_state(player))
        asyncio.create_task(self._broadcast_queue(player))
        return {"stopped": True}

    async def _exec_volume(self, player, guild_id: int, username: str, target_vol: int, silent: bool = False, via_voice: bool = False):
        if not player:
            raise HTTPException(400, "No player")
        vol = max(0, min(150, int(target_vol)))
        await player.set_volume(vol)

        guild = self.bot.get_guild(guild_id)
        audio_cog = self.bot.get_cog("Audio")
        if audio_cog and guild:
            try:
                await audio_cog.config.guild(guild).volume.set(vol)
            except Exception as e:
                log.error(f"Failed to sync volume with Audio cog: {e}")

        if not silent:
            prefix = "🌐 🎙️" if via_voice else "🌐"
            self._schedule_debounced_notice(
                guild_id,
                "volume",
                0.5 if via_voice else 2.0,
                f"{prefix} 🔊 **{username}** ajustó el volumen a **{vol}%** desde CriZpy Media Player.",
                source="web",
            )
        asyncio.create_task(self._broadcast_state(player))
        asyncio.create_task(self._refresh_now_playing_embed(guild_id))
        return {"volume": vol}

    async def _exec_audio_flag(self, player, guild_id: int, username: str, flag: str, target_state: bool | None = None, via_voice: bool = False):
        if not player:
            raise HTTPException(400, "No player")
        audio_cog = self.bot.get_cog("Audio")
        if not audio_cog:
            raise HTTPException(503, "Módulo de audio no disponible")
        cfg_attr = getattr(audio_cog.config.guild(player.guild), flag)
        current = await cfg_attr()
        new_val = (not current) if target_state is None else bool(target_state)
        await cfg_attr.set(new_val)
        status = "activó" if new_val else "desactivó"
        prefix = "🌐 🎙️" if via_voice else "🌐"
        if flag == "repeat":
            msg = f"{prefix} 🔁 **{username}** {status} la repetición desde CriZpy Media Player."
        else:
            msg = f"{prefix} 🔀 **{username}** {status} el modo aleatorio desde CriZpy Media Player."
        await self._send_discord_msg(msg, guild_id, delete_after=10.0, source="web")
        asyncio.create_task(self._broadcast_state(player))
        asyncio.create_task(self._refresh_now_playing_embed(guild_id))
        return {flag: new_val}

    async def _exec_join(self, player, guild_id: int, voice_ch, token: str, username: str, via_voice: bool = False):
        """Join/move the bot to the requester's voice channel without starting playback."""
        if not voice_ch:
            return {"joined": False, "reason": "user_not_in_voice"}

        if player and player.channel is not None:
            if player.channel.id == voice_ch.id:
                return {"joined": False, "reason": "already_here"}

            guild = self.bot.get_guild(guild_id)
            requester = await self._get_discord_user(token)
            req_super, req_priv = await self._member_privilege(guild, requester) if requester else (False, False)
            humans = [m for m in player.channel.members if not m.bot]

            if humans and not req_super:
                # Anti-robo: no se lo quitas a alguien con owner/rol prioridad
                for m in humans:
                    _, m_priv = await self._member_privilege(guild, m)
                    if m_priv:
                        return {"joined": False, "reason": "protected", "channel": player.channel.name, "holder": m.display_name}
                if not req_priv:
                    return {"joined": False, "reason": "busy", "channel": player.channel.name}

            await player.move_to(voice_ch)
            await asyncio.sleep(0.3)
            moved = True
        else:
            player = await self._ensure_voice(guild_id, voice_ch)
            moved = False

        tag = "🌐 🎙️" if via_voice else "🌐"
        verb = "se trajo" if moved else "llamó"
        await self._send_discord_msg(
            f"{tag} **{username}** {verb} a {self.bot.user.mention} a su canal de voz desde CriZpy Media Player.",
            guild_id,
            delete_after=10.0,
            source="web",
        )
        asyncio.create_task(self._broadcast_state(player))
        return {"joined": True, "moved": moved}

    async def _exec_disconnect(self, player, guild_id: int, username: str, via_voice: bool = False):
        if not player or player.channel is None:
            return {"disconnected": False, "not_in_voice": True}
        player.queue.clear()
        await player.stop()
        await player.disconnect()
        await self._clear_now_playing_buttons(guild_id)
        if via_voice:
            msg = f"🌐 🎙️ Fino, me abro. **{username}** desconectó a {self.bot.user.mention} desde CriZpy Media Player."
        else:
            msg = f"**{username}** desconectó a {self.bot.user.mention} del canal de voz desde CriZpy Media Player."
        await self._send_discord_msg(msg, guild_id, delete_after=10.0)
        asyncio.create_task(self._broadcast_state(player))
        return {"disconnected": True}

    # â”€â”€ Route setup â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def _setup_routes(self):
        app = self.app

        class AuthCallbackRequest(BaseModel):
            code: str

        @app.get("/api/auth/url")
        async def auth_url():
            client_id = await self.config.client_id()
            redirect_uri = await self.config.redirect_uri()
            if not client_id:
                raise HTTPException(500, "Client ID not configured")
            url = f"https://discord.com/api/oauth2/authorize?client_id={client_id}&redirect_uri={redirect_uri}&response_type=code&scope=identify%20email"
            return {"url": url}

        @app.get("/api/auth/session")
        async def auth_session(request: Request, response: Response, x_session_token: str = Header(None)):
            token = x_session_token or request.cookies.get("crizpy_session")
            if not await self._is_session_allowed(token):
                err = JSONResponse(
                    status_code=403,
                    content={"detail": "Sesión no autorizada o fuera de la whitelist."},
                )
                self._clear_session_cookie(err, request)
                return err
            self._set_session_cookie(response, request, token)
            return {"valid": True, "user": self.sessions[token], "session_token": token}

        @app.post("/api/auth/logout")
        async def auth_logout(request: Request, response: Response, x_session_token: str = Header(None)):
            token = x_session_token or request.cookies.get("crizpy_session")
            if token and token in self.sessions:
                self.sessions.pop(token, None)
                asyncio.create_task(self.config.sessions.set(self.sessions))
                await self._close_ws_for_tokens({token})
            self._clear_session_cookie(response, request)
            return {"ok": True}

        @app.get("/api/cf-check")
        async def cf_check():
            return {"ok": True}

        @app.get("/api/cf-gate")
        async def cf_gate():
            return RedirectResponse(url="/")

        @app.post("/api/auth/callback")
        async def auth_callback(req: AuthCallbackRequest, request: Request, response: Response):
            client_id = await self.config.client_id()
            client_secret = await self.config.client_secret()
            redirect_uri = await self.config.redirect_uri()
            
            if not client_id or not client_secret:
                raise HTTPException(500, "OAuth2 not configured")
                
            data = {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": req.code,
                "redirect_uri": redirect_uri
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.post("https://discord.com/api/oauth2/token", data=data) as resp:
                    if resp.status != 200:
                        raise HTTPException(400, "Discord OAuth error")
                    token_data = await resp.json()
                    access_token = token_data["access_token"]
                    
                async with session.get("https://discord.com/api/users/@me", headers={"Authorization": f"Bearer {access_token}"}) as resp:
                    if resp.status != 200:
                        raise HTTPException(400, "Failed to get user info")
                    user_data = await resp.json()
                    
            user_id = user_data["id"]
            email = (user_data.get("email") or "").strip().lower()
            verified = bool(user_data.get("verified", False))
            if not email or not verified:
                raise HTTPException(403, "Tu cuenta de Discord debe tener un correo verificado.")

            allowed, reason = await self._is_user_authorized_for_whitelist(user_id, email)
            if not allowed:
                log.warning("Whitelist denied user %s (%s): %s", user_id, email, reason)
                raise HTTPException(403, reason)

            wl_emails = list(await self.config.whitelist_emails() or [])
            if email not in [str(e).strip().lower() for e in wl_emails]:
                wl_emails.append(email)
                await self.config.whitelist_emails.set(wl_emails)

            wl_ids = [str(x) for x in (await self.config.whitelist_ids() or [])]
            if str(user_id) not in wl_ids:
                wl_ids.append(str(user_id))
                await self.config.whitelist_ids.set(wl_ids)

            asyncio.create_task(self._sync_cf_access_group(add_emails=[email]))

            username = user_data.get("global_name") or user_data.get("username")
            avatar = f"https://cdn.discordapp.com/avatars/{user_id}/{user_data['avatar']}.png" if user_data.get("avatar") else None

            session_token = secrets.token_urlsafe(32)
            user_info = {"id": user_id, "name": username, "email": email, "avatar": avatar, "last_guild_id": None}
            self.sessions[session_token] = user_info
            asyncio.create_task(self.config.sessions.set(self.sessions))

            self._set_session_cookie(response, request, session_token)
            return {"session_token": session_token, "user": user_info}

        # â”€â”€ State â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/status")
        async def status(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            guild = self.bot.get_guild(guild_id) if guild_id else None
            player = self._player(guild_id) if guild_id else None
            return {
                "status": "ok",
                "bot_name": str(self.bot.user),
                "guild_name": guild.name if guild else None,
                "connected": (player.channel is not None) if player else False,
            }

        # â”€â”€ Now Playing â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/now")
        async def now_playing(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                return {"playing": False}
            player = self._player(guild_id)
            if not player or not player.current:
                return {"playing": False}
            t = player.current
            audio_cog = self.bot.get_cog("Audio")
            repeat = await audio_cog.config.guild(player.guild).repeat() if audio_cog else False
            shuffle = await audio_cog.config.guild(player.guild).shuffle() if audio_cog else False
            return {
                "playing": True,
                **_track_dict(t),
                "position_ms": player.position,
                "paused": player.paused,
                "volume": player.volume,
                "repeat": repeat,
                "shuffle": shuffle,
            }

        # â”€â”€ Queue â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/queue")
        async def queue(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            if not player:
                return {"queue": [], "total": 0}
            return {
                "queue": [_track_dict(t) for t in player.queue],
                "total": len(player.queue),
            }

        # â”€â”€ History â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/history")
        async def history(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                return {"history": []}
            guild = self.bot.get_guild(guild_id)
            if not guild:
                return {"history": []}
            hist = await self.config.guild(guild).history()
            
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(days=7)
            
            valid_hist = []
            for h in hist:
                if "played_by" in h and h["played_by"] and "played_by_name" not in h:
                    try:
                        u = self.bot.get_user(int(h["played_by"]))
                        if u:
                            h["played_by_name"] = u.display_name
                        else:
                            h["played_by_name"] = h["played_by"]
                    except (ValueError, TypeError):
                        h["played_by_name"] = str(h["played_by"])
                        
                if "played_at" in h:
                    try:
                        t = datetime.fromisoformat(h["played_at"])
                        if t.tzinfo is None:
                            t = t.replace(tzinfo=timezone.utc)
                        if t >= cutoff:
                            valid_hist.append(h)
                    except ValueError:
                        valid_hist.append(h)
                else:
                    valid_hist.append(h)
                    
            if len(valid_hist) != len(hist):
                await self.config.guild(guild).history.set(valid_hist)
                
            return {"history": valid_hist}

        @app.post("/api/history/clear")
        async def clear_history(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                raise HTTPException(400, "No guild")
            guild = self.bot.get_guild(guild_id)
            await self.config.guild(guild).history.set([])
            return {"cleared": True}

        @app.get("/api/activity")
        async def get_activity_log(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                return {"activity": []}
            guild = self.bot.get_guild(guild_id)
            if not guild:
                return {"activity": []}
            logs = await self.config.guild(guild).activity_log()
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(hours=48)
            valid = []
            for item in logs:
                ts_str = item.get("timestamp")
                if ts_str:
                    try:
                        t = datetime.fromisoformat(ts_str)
                        if t.tzinfo is None:
                            t = t.replace(tzinfo=timezone.utc)
                        if t >= cutoff:
                            valid.append(item)
                    except ValueError:
                        valid.append(item)
            if len(valid) != len(logs):
                await self.config.guild(guild).activity_log.set(valid)
            return {"activity": valid}

        # â”€â”€ Playlists â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/playlists")
        async def list_playlists(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            playlists = await self.config.user(user).playlists()
            summary = {name: len(tracks) for name, tracks in playlists.items()}
            durations = {
                name: sum((t.get("duration_ms") or 0) for t in tracks)
                for name, tracks in playlists.items()
            }
            return {"playlists": summary, "durations": durations}

        @app.post("/api/playlists/save_queue")
        async def save_queue_as_playlist(req: SaveQueuePlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            name = (req.name or "").strip()
            if not name:
                raise HTTPException(400, "Nombre inválido")
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            if not player or (not player.current and not player.queue):
                raise HTTPException(400, "La cola está vacía")

            collected = []
            seen_uris = set()
            if req.include_current and player.current:
                d = _track_dict(player.current)
                if d.get("uri"):
                    seen_uris.add(d["uri"])
                collected.append(d)
            for t in player.queue:
                d = _track_dict(t)
                uri = d.get("uri")
                if uri and uri not in seen_uris:
                    seen_uris.add(uri)
                    collected.append(d)

            async with self.config.user(user).playlists() as pls:
                if name in pls:
                    existing_uris = {t.get("uri") for t in pls[name]}
                    for item in collected:
                        if item.get("uri") not in existing_uris:
                            pls[name].append(item)
                            existing_uris.add(item.get("uri"))
                else:
                    pls[name] = collected
            return {"saved": name, "count": len(collected)}

        @app.post("/api/playlists/import_yt")
        async def import_yt_playlist(req: ImportYoutubePlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            url = (req.url or "").strip()
            if not url.startswith("http"):
                raise HTTPException(400, "Pega un enlace válido de YouTube")
            result = await self._ll_load_tracks(url)
            tracks = result.tracks if result and hasattr(result, "tracks") else []
            if not tracks:
                raise HTTPException(404, "No se encontraron canciones en ese enlace")
            pl_info = getattr(result, "playlist_info", None)
            default_name = getattr(pl_info, "name", None) or tracks[0].title or "Playlist YouTube"
            name = (req.name or "").strip() or default_name

            serialized = []
            seen = set()
            for t in tracks[:200]:
                d = _track_dict(t)
                if d.get("uri") and d["uri"] not in seen:
                    seen.add(d["uri"])
                    serialized.append(d)

            async with self.config.user(user).playlists() as pls:
                if name in pls:
                    existing_uris = {t.get("uri") for t in pls[name]}
                    for item in serialized:
                        if item.get("uri") not in existing_uris:
                            pls[name].append(item)
                            existing_uris.add(item.get("uri"))
                else:
                    pls[name] = serialized
            return {"imported": name, "count": len(serialized)}

        @app.get("/api/playlists/{name}")
        async def get_playlist(name: str, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            playlists = await self.config.user(user).playlists()
            if name not in playlists:
                raise HTTPException(404, "Playlist no encontrada")
            return {"name": name, "tracks": playlists[name]}

        @app.post("/api/playlists/create")
        async def create_playlist(req: CreatePlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            async with self.config.user(user).playlists() as pls:
                if req.name in pls:
                    raise HTTPException(400, "Ya existe esa playlist")
                pls[req.name] = []
            return {"created": req.name}

        @app.post("/api/playlists/add")
        async def add_to_playlist(req: AddToPlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            async with self.config.user(user).playlists() as pls:
                if req.playlist_name not in pls:
                    raise HTTPException(404, "Playlist no encontrada")
                if not any(t["uri"] == req.track["uri"] for t in pls[req.playlist_name]):
                    pls[req.playlist_name].append(req.track)
            return {"added": True}

        
        @app.post("/api/playlists/reorder")
        async def reorder_playlist(req: ReorderPlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            async with self.config.user(user).playlists() as pls:
                if req.playlist_name not in pls:
                    raise HTTPException(404, "Playlist no encontrada")
                tracks = pls[req.playlist_name]
                if req.from_index < 0 or req.from_index >= len(tracks):
                    raise HTTPException(400, "Índice inválido")
                track = tracks.pop(req.from_index)
                tracks.insert(req.to_index, track)
            return {"reordered": True}

        @app.post("/api/playlists/remove")
        async def remove_from_playlist(req: RemoveFromPlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            async with self.config.user(user).playlists() as pls:
                if req.playlist_name not in pls:
                    raise HTTPException(404, "Playlist no encontrada")
                pls[req.playlist_name] = [t for t in pls[req.playlist_name] if t["uri"] != req.track_uri]
            return {"removed": True}

        @app.post("/api/playlists/rename")
        async def rename_playlist(req: RenamePlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            old_name = (req.old_name or "").strip()
            new_name = (req.new_name or "").strip()
            if not old_name or not new_name:
                raise HTTPException(400, "Nombre inválido")
            if old_name == new_name:
                return {"renamed": new_name}
            async with self.config.user(user).playlists() as pls:
                if old_name not in pls:
                    raise HTTPException(404, "Playlist no encontrada")
                if new_name in pls:
                    raise HTTPException(400, "Ya existe una playlist con ese nombre")
                pls[new_name] = pls.pop(old_name)
            return {"renamed": new_name}

        @app.post("/api/playlists/load")
        async def load_playlist(req: LoadPlaylistRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            import random
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                raise HTTPException(400, "No estás en un canal de voz")
            
            playlists = await self.config.user(user).playlists()
            if req.playlist_name not in playlists:
                raise HTTPException(404, "Playlist no encontrada")
                
            player = await self._ensure_voice(guild_id, voice_ch)
            tracks_to_load = list(playlists[req.playlist_name])
            if not tracks_to_load:
                return {"loaded": 0, "playlist": req.playlist_name}

            if req.shuffle:
                random.shuffle(tracks_to_load)

            # 1. Load first valid track immediately so playback starts in <1s
            first_loaded = False
            start_idx = 0
            for idx, t in enumerate(tracks_to_load):
                start_idx = idx + 1
                try:
                    result = await self._ll_load_tracks(t["uri"])
                    if result and hasattr(result, "tracks") and result.tracks:
                        player.add(user.id, result.tracks[0])
                        first_loaded = True
                        break
                except Exception:
                    continue

            if first_loaded and not player.current:
                await player.play()
            asyncio.create_task(self._broadcast_queue(player))

            remaining = tracks_to_load[start_idx:]

            async def _load_remaining_batch():
                sem = asyncio.Semaphore(6)
                async def _fetch_one(item):
                    async with sem:
                        try:
                            res = await self._ll_load_tracks(item["uri"])
                            if res and hasattr(res, "tracks") and res.tracks:
                                return res.tracks[0]
                        except Exception:
                            pass
                        return None

                loaded_tracks = await asyncio.gather(*(_fetch_one(item) for item in remaining))
                for tr in loaded_tracks:
                    if tr is not None:
                        player.add(user.id, tr)
                if not player.current and player.queue:
                    await player.play()
                await self._broadcast_queue(player)
                await self._refresh_now_playing_embed(guild_id)

            if remaining:
                asyncio.create_task(_load_remaining_batch())
            else:
                asyncio.create_task(self._refresh_now_playing_embed(guild_id))

            total_expected = len(tracks_to_load)
            username = self._get_user_name(x_session_token, guild_id)
            shuffle_tag = " (en aleatorio 🔀)" if req.shuffle else ""
            await self._send_discord_msg(
                f"🌐 ▶️ **{username}** cargó la playlist **{req.playlist_name}**{shuffle_tag} ({total_expected} canciones) desde CriZpy Media Player.",
                guild_id,
                source="web",
            )
            
            return {"loaded": total_expected, "playlist": req.playlist_name, "shuffle": req.shuffle}

        @app.delete("/api/playlists/{name}")
        async def delete_playlist(name: str, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            user = await self._get_discord_user(x_session_token)
            if not user:
                raise HTTPException(401, "Login requerido")
            async with self.config.user(user).playlists() as pls:
                if name not in pls:
                    raise HTTPException(404, "Playlist no encontrada")
                del pls[name]
            return {"deleted": name}

        # â”€â”€ Listeners â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/listeners")
        async def listeners(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, _ = self._get_target_guild_and_channel(x_session_token)
            if not guild_id:
                return {"listeners": []}
            guild = self.bot.get_guild(guild_id)
            if not guild or not guild.me.voice or not guild.me.voice.channel:
                return {"listeners": []}
            
            members = []
            for member in guild.me.voice.channel.members:
                if member.bot:
                    continue
                avatar = member.display_avatar.url if member.display_avatar else None
                members.append({
                    "id": str(member.id),
                    "name": member.display_name,
                    "avatar": str(avatar),
                })
            return {"listeners": members, "channel_name": guild.me.voice.channel.name}


        # â”€â”€ Search â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.get("/api/search")
        async def search(q: str, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            import time
            await self._verify_key(x_api_key)
            q_clean = (q or "").strip()
            if not q_clean:
                return {"results": [], "is_playlist": False, "playlist_name": None}

            cache_key = q_clean.lower()
            now_ts = time.time()
            cached = self._search_cache.get(cache_key)
            if cached and (now_ts - cached[0]) < 600:
                return cached[1]

            lookup = q_clean if q_clean.startswith("http") else f"ytsearch:{q_clean}"
            result = await self._ll_load_tracks(lookup)
            tracks = result.tracks if result and hasattr(result, "tracks") else []
            is_pl = bool(getattr(result, "is_playlist", False))
            pl_info = getattr(result, "playlist_info", None)
            pl_name = getattr(pl_info, "name", None) if is_pl else None
            limit = 100 if is_pl else 10
            payload = {
                "results": [_track_dict(t) for t in tracks[:limit]],
                "is_playlist": is_pl,
                "playlist_name": pl_name,
            }
            if payload["results"]:
                if len(self._search_cache) >= 120:
                    oldest_key = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                    self._search_cache.pop(oldest_key, None)
                self._search_cache[cache_key] = (now_ts, payload)
            return payload

        @app.post("/api/queue/clear")
        async def clear_queue_only(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            if not player:
                raise HTTPException(400, "No player")
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_clear_queue(player, guild_id, username)

        # -- Play --
        @app.post("/api/play")
        async def play(req: PlayRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id)
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            return await self._exec_play(
                guild_id,
                voice_ch,
                x_session_token,
                req.query,
                index=req.index,
                play_next=req.play_next,
            )

        # â”€â”€ Summon â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.post("/api/summon")
        async def summon(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id)
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            if player and player.channel is not None:
                return {"summoned": False, "already_connected": True}
                
            await self._ensure_voice(guild_id, voice_ch)
            username = self._get_user_name(x_session_token, guild_id)
            await self._send_discord_msg(f"🌐 **{username}** conectó a {self.bot.user.mention} al canal de voz desde CriZpy Media Player.", guild_id, delete_after=10.0, source="web")
            return {"summoned": True}

        # -- Pause / Resume --
        @app.post("/api/pause")
        async def pause(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            if player and player.channel and voice_ch and player.channel.id != voice_ch.id:
                humans_in_bot_ch = [m for m in player.channel.members if not m.bot]
                if not player.current and not humans_in_bot_ch:
                    await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, None)
                    await player.move_to(voice_ch)
                    username = self._get_user_name(x_session_token, guild_id)
                    await self._send_discord_msg(
                        f"🌐 **{username}** conectó a {self.bot.user.mention} al canal de voz desde CriZpy Media Player.",
                        guild_id,
                        delete_after=10.0,
                        source="web",
                    )
                    asyncio.create_task(self._broadcast_state(player))
                    if len(player.queue) > 0:
                        await player.play()
                    return {"paused": False, "summoned": True}

            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            if not player or player.channel is None:
                player = await self._ensure_voice(guild_id, voice_ch)
                await self._send_discord_msg(
                    f"🌐 **{username}** conectó a {self.bot.user.mention} al canal de voz desde CriZpy Media Player.",
                    guild_id,
                    delete_after=10.0,
                    source="web",
                )
                asyncio.create_task(self._broadcast_state(player))
                if len(player.queue) > 0 and not player.current:
                    await player.play()
                return {"paused": False, "summoned": True}
            if not player.current and len(player.queue) > 0:
                await player.play()
                asyncio.create_task(self._broadcast_state(player))
                return {"paused": False}
            return await self._exec_pause(player, guild_id, username)

        # -- Skip --
        @app.post("/api/skip")
        async def skip(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_skip(player, guild_id, username)

        # -- Previous --
        @app.post("/api/prev")
        async def prev(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_prev(player, guild_id, username)

        # -- Stop --
        @app.post("/api/stop")
        async def stop(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_stop(player, guild_id, username)

        # -- Volume --
        @app.post("/api/volume")
        async def volume(req: VolumeRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_volume(player, guild_id, username, req.volume, silent=req.silent)

        # â”€â”€ Seek â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.post("/api/seek")
        async def seek(req: SeekRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            if not player or not player.current:
                raise HTTPException(400, "Nothing is playing")
            ms = req.position * 1000
            await player.seek(ms)
            username = self._get_user_name(x_session_token, guild_id)
            self._schedule_debounced_notice(
                guild_id,
                "seek",
                2.0,
                f"🌐 ⏩ **{username}** movió la canción a **`{_fmt_ms(ms)}`** desde CriZpy Media Player.",
                source="web"
            )
            return {"position_ms": ms}

        # â”€â”€ Remove from queue â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.post("/api/remove")
        async def remove(req: RemoveRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            if not player:
                raise HTTPException(400, "No player")
            idx = req.index
            if idx < 0 or idx >= len(player.queue):
                raise HTTPException(400, "Invalid queue index")
            removed = player.queue.pop(idx)
            username = self._get_user_name(x_session_token, guild_id)
            await self._send_discord_msg(f"🌐 ❌ **{username}** quitó de la cola: **{removed.title}** desde CriZpy Media Player.", guild_id, delete_after=10.0, source="web")
            asyncio.create_task(self._broadcast_queue(player))
            asyncio.create_task(self._refresh_now_playing_embed(guild_id))
            return {"removed": _track_dict(removed)}

        # â”€â”€ Reorder queue â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.post("/api/reorder")
        async def reorder(req: ReorderRequest, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            if not player or not player.queue:
                raise HTTPException(400, "Queue empty")
            
            if req.from_index < 0 or req.from_index >= len(player.queue):
                raise HTTPException(400, "Invalid from_index")
            if req.to_index < 0 or req.to_index >= len(player.queue):
                raise HTTPException(400, "Invalid to_index")
                
            track = player.queue.pop(req.from_index)
            player.queue.insert(req.to_index, track)
            username = self._get_user_name(x_session_token, guild_id)
            asyncio.create_task(self._log_activity(
                guild_id,
                f"🌐 ↕️ {username} movió '{track.title}' a la posición #{req.to_index + 1} de la cola.",
                source="web"
            ))
            await self._broadcast_queue(player)
            asyncio.create_task(self._refresh_now_playing_embed(guild_id))
            return {"queue": [_track_dict(t) for t in player.queue]}

        # -- Repeat --
        @app.post("/api/repeat")
        async def repeat(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_audio_flag(player, guild_id, username, "repeat")

        # -- Shuffle --
        @app.post("/api/shuffle")
        async def shuffle(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_audio_flag(player, guild_id, username, "shuffle")

        # -- Disconnect --
        @app.post("/api/disconnect")
        async def disconnect(x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)
            username = self._get_user_name(x_session_token, guild_id)
            return await self._exec_disconnect(player, guild_id, username)

        # -- Voice Command (Groq Whisper + Intent) --
        @app.post("/api/voice_command")
        async def voice_command(request: Request, x_api_key: str = Header(...), x_session_token: str = Header(None)):
            await self._verify_key(x_api_key)
            guild_id, voice_ch = self._get_target_guild_and_channel(x_session_token)
            player = self._player(guild_id) if guild_id else None
            # Same-channel check is deferred until after intent parsing so "vente pa'ca" works from another channel
            await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player, require_same_channel=False)

            groq_key = await self._get_groq_key()
            if not groq_key:
                raise HTTPException(503, "Groq API Key no configurada (!wc setgroqkey)")

            audio_bytes = await request.body()
            if len(audio_bytes) < 400:
                raise HTTPException(400, "Audio muy corto")
            if len(audio_bytes) > 5 * 1024 * 1024:
                raise HTTPException(413, "Audio demasiado grande")

            transcript = await self._transcribe_groq(
                groq_key,
                audio_bytes,
                request.headers.get("content-type", "audio/webm"),
            )
            if not transcript:
                return {"ok": False, "transcript": "", "action": "none", "message": "No se escuchó ningún comando"}

            intent = self._parse_voice_intent_local(transcript)
            if not intent:
                intent = await self._parse_voice_intent_llm(groq_key, transcript)
            log.info("Voice command transcript=%r intent=%s", transcript, intent)

            action = (intent.get("action") or "unknown").lower()
            username = self._get_user_name(x_session_token, guild_id)

            if action == "join":
                res = await self._exec_join(player, guild_id, voice_ch, x_session_token, username, via_voice=True)
                reason = res.get("reason")
                if res.get("joined"):
                    msg = "🚚 Me mudé pa' tu canal" if res.get("moved") else "🔊 Llegué, mi pana"
                elif reason == "already_here":
                    msg = "👍 Ya estoy aquí contigo"
                elif reason == "user_not_in_voice":
                    msg = "❌ Métete en un canal de voz primero, chamo"
                elif reason == "protected":
                    msg = f"⛔ Estoy con {res.get('holder')} en \"{res.get('channel')}\" (prioridad), no me puedo ir"
                else:
                    msg = f"⛔ Estoy en \"{res.get('channel')}\" con gente, no me puedo ir"
                return {"ok": bool(res.get("joined") or reason == "already_here"), "transcript": transcript, "action": "join", "message": msg, "result": res}

            # Every other action keeps the original same-channel restriction
            if action != "unknown":
                await self._verify_user_in_bot_channel(x_session_token, guild_id, voice_ch, player)

            if action == "play" and intent.get("query"):
                res = await self._exec_play(
                    guild_id,
                    voice_ch,
                    x_session_token,
                    intent["query"],
                    play_next=bool(intent.get("play_next")),
                    via_voice=True,
                )
                title = res.get("playlist_name") or (res.get("queued") or {}).get("title") or intent["query"]
                return {"ok": True, "transcript": transcript, "action": "play", "message": f"▶ {title}", "result": res}
            if action in ("pause", "resume"):
                if action == "resume":
                    force = False
                else:
                    force = intent.get("force", True)
                    if force is None:
                        force = True
                res = await self._exec_pause(player, guild_id, username, force=force, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": action, "message": "⏸️ Pausado" if res["paused"] else "▶️ Reanudado"}
            if action == "skip":
                res = await self._exec_skip(player, guild_id, username, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": "skip", "message": f"⏭️ Saltada: {res.get('skipped_title', '')}"}
            if action == "prev":
                await self._exec_prev(player, guild_id, username, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": "prev", "message": "⏮️ Canción reiniciada"}
            if action == "stop":
                await self._exec_stop(player, guild_id, username, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": "stop", "message": "⏹️ Reproducción detenida"}
            if action == "clear_queue":
                if not player:
                    raise HTTPException(400, "No player")
                res = await self._exec_clear_queue(player, guild_id, username, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": "clear_queue", "message": f"🧹 Cola limpiada ({res['cleared']})"}
            if action in ("volume", "volume_delta"):
                try:
                    value = int(intent.get("value", 0))
                except (TypeError, ValueError):
                    value = 0
                if action == "volume_delta":
                    base = intent.get("base_volume")
                    if base is None:
                        base = player.volume if player else 30
                    value = int(base) + value
                res = await self._exec_volume(player, guild_id, username, value, via_voice=True)
                return {"ok": True, "transcript": transcript, "action": "volume", "message": f"🔊 Volumen al {res['volume']}%", "volume": res["volume"]}
            if action in ("shuffle", "repeat"):
                res = await self._exec_audio_flag(player, guild_id, username, action, target_state=intent.get("target_state"), via_voice=True)
                icon = "🔀" if action == "shuffle" else "🔁"
                label = "Aleatorio" if action == "shuffle" else "Repetir"
                return {"ok": True, "transcript": transcript, "action": action, "message": f"{icon} {label}: {'ON' if res[action] else 'OFF'}"}
            if action == "disconnect":
                res = await self._exec_disconnect(player, guild_id, username, via_voice=True)
                if res.get("not_in_voice"):
                    return {"ok": True, "transcript": transcript, "action": "disconnect", "message": "🔌 Ya estaba desconectado"}
                return {"ok": True, "transcript": transcript, "action": "disconnect", "message": "🔌 Fino, me abro"}

            return {"ok": False, "transcript": transcript, "action": "unknown", "message": f"No entendí: \"{transcript}\""}

        # â”€â”€ WebSocket â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        @app.websocket("/ws")
        async def ws_endpoint(websocket: WebSocket, api_key: str = "", session_token: str = None):
            expected = await self.config.api_key()
            if api_key != expected:
                await websocket.close(code=1008, reason="Invalid API Key")
                return
            token = session_token or websocket.cookies.get("crizpy_session")
            if not token or not await self._is_session_allowed(token):
                await websocket.close(code=1008, reason="Unauthorized")
                return
            await websocket.accept()
            self.ws_clients[websocket] = token
            log.info("WebSocket client connected (%d total)", len(self.ws_clients))
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                pass
            finally:
                self.ws_clients.pop(websocket, None)
                log.info("WebSocket client disconnected (%d remaining)", len(self.ws_clients))



    # â”€â”€ Lifecycle â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def cog_load(self):
        self.sessions = await self.config.sessions()
        port = await self.config.port()
        config = uvicorn.Config(
            self.app, host="0.0.0.0", port=port, log_level="warning",
        )
        self.server = uvicorn.Server(config)
        self._running = True
        self.server_task = asyncio.create_task(self.server.serve())
        self.progress_task = asyncio.create_task(self._progress_loop())
        lavalink.register_event_listener(self._ll_event)
        log.info("WebController API started on port %d", port)

    async def cog_unload(self):
        self._running = False
        for g_id in list(self.last_np_msgs.keys()):
            await self._clear_now_playing_buttons(g_id)
        lavalink.unregister_event_listener(self._ll_event)
        if self.server:
            self.server.should_exit = True
        if self.server_task:
            try:
                await asyncio.wait_for(self.server_task, timeout=5)
            except asyncio.TimeoutError:
                self.server_task.cancel()
        
        for task in self.disconnect_timers.values():
            task.cancel()
        self.disconnect_timers.clear()
        
        if self.progress_task:
            self.progress_task.cancel()
        for ws in list(self.ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self.ws_clients.clear()
        log.info("WebController API stopped")

    # â”€â”€ Red commands for configuration â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    @commands.group(name="wc", aliases=["webcontroller"])
    @commands.is_owner()
    async def wc_group(self, ctx):
        """⚙️ Configuración del Web Controller para Radio CriZpy."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @commands.Cog.listener()
    async def on_command(self, ctx):
        """Auto-configura el canal de texto si no hay uno fijado y registra comandos de audio en el historial de 48h"""
        if not ctx.guild or not ctx.command:
            return
        cmd_name = ctx.command.qualified_name.lower()
        if cmd_name in ["play", "p", "search", "join", "connect"]:
            current_id = await self.config.guild(ctx.guild).text_channel_id()
            if not current_id or not ctx.guild.get_channel(current_id):
                target_channel = ctx.channel.parent if isinstance(ctx.channel, discord.Thread) else ctx.channel
                await self.config.guild(ctx.guild).text_channel_id.set(target_channel.id)
        audio_cmds = {"play", "p", "skip", "stop", "pause", "resume", "prev", "shuffle", "repeat", "volume", "disconnect", "dc", "summon", "join", "bump", "remove"}
        if cmd_name in audio_cmds and ctx.author and not ctx.author.bot:
            raw_content = (ctx.message.content or "").strip()
            asyncio.create_task(self._log_activity(
                ctx.guild.id,
                f"💬 {ctx.author.display_name} ejecutó comando en Discord: {raw_content[:120]}",
                source="discord"
            ))

    @commands.command(name="setchannel")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def setchannel_cmd(self, ctx, canal: discord.TextChannel = None):
        """Fija el canal donde el bot enviará todos sus avisos (Web y Discord)."""
        if canal is None:
            canal = ctx.channel
        await self.config.guild(ctx.guild).text_channel_id.set(canal.id)
        await ctx.send(f"✅ ¡Plomo! A partir de ahora mandaré todos los avisos del reproductor por {canal.mention}.")

    @wc_group.command(name="setkey")
    async def wc_setkey(self, ctx, key: str):
        """Cambia la API key. ¡Borra el mensaje después!"""
        await self.config.api_key.set(key)
        await ctx.send("✅ API Key actualizada. ¡Borra este mensaje por seguridad!")

    @commands.command(name="setrol")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_roles=True)
    async def setrol_cmd(self, ctx, rol: discord.Role = None):
        """Fija el rol obligatorio para usar la web. Usa !setrol sin nada para quitarlo."""
        if rol is None:
            await self.config.guild(ctx.guild).dj_role_id.set(None)
            await ctx.send("ðŸ”“ Rol obligatorio quitado en este servidor. Ahora cualquiera en el canal de voz puede usar la web.")
        else:
            await self.config.guild(ctx.guild).dj_role_id.set(rol.id)
            await ctx.send(f"ðŸ”’ Listo, compadre. En este servidor ahora es **obligatorio** tener el rol {rol.mention} para controlar la música desde la web.")

    @commands.command(name="setrolprioridad")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_roles=True)
    async def setrolprioridad_cmd(self, ctx, rol: discord.Role = None):
        """Fija el rol con PRIORIDAD para usar la web saltándose los requisitos."""
        if rol is None:
            await self.config.guild(ctx.guild).priority_role_id.set(None)
            await ctx.send("ðŸ”“ Rol de prioridad quitado en este servidor.")
        else:
            await self.config.guild(ctx.guild).priority_role_id.set(rol.id)
            await ctx.send(f"ðŸ‘‘ El rol {rol.mention} ahora es VIP en este servidor. Los que lo tengan pueden controlar la música saltándose el rol obligatorio.")

    @wc_group.command(name="setport")
    async def wc_setport(self, ctx, port: int):
        """Cambia el puerto de la API (requiere reiniciar el cog)."""
        await self.config.port.set(port)
        await ctx.send(f"✅ Puerto cambiado a `{port}`. Reinicia el cog: `!reload web_controller`")

    @wc_group.command(name="setclient")
    async def wc_setclient(self, ctx, client_id: str):
        """ðŸ”‘ Configura el Client ID de Discord OAuth2"""
        await self.config.client_id.set(client_id)
        await ctx.send("✅ Client ID configurado.")

    @wc_group.command(name="setredirect")
    async def wc_setredirect(self, ctx, url: str):
        """🌐 Configura la URL de Redirect para Discord OAuth2"""
        await self.config.redirect_uri.set(url)
        await ctx.send(f"✅ Redirect URI configurado a: `{url}`")

    @wc_group.command(name="setsecret")
    async def wc_setsecret(self, ctx, client_secret: str):
        """ðŸ”‘ Configura el Client Secret de Discord OAuth2 (Hazlo por MD)"""
        await self.config.client_secret.set(client_secret)
        if ctx.guild:
            await ctx.message.delete()
        await ctx.send("✅ Client Secret configurado (mensaje borrado por seguridad).")

    @wc_group.command(name="setgroqkey")
    async def wc_setgroqkey(self, ctx, groq_key: str):
        """🎙️ Configura la API Key de Groq para comandos de voz (Hazlo por MD)."""
        await self.config.groq_api_key.set(groq_key.strip())
        if ctx.guild:
            try:
                await ctx.message.delete()
            except Exception:
                pass
        await ctx.send("✅ Groq API Key configurada para comandos de voz.")

    @wc_group.command(name="setcftoken")
    async def wc_setcftoken(self, ctx, cf_token: str):
        """🛡️ Configura el API Token de Cloudflare para sincronizar la whitelist (Hazlo por MD)."""
        await self.config.cf_api_token.set(cf_token.strip())
        if ctx.guild:
            try:
                await ctx.message.delete()
            except Exception:
                pass
        await ctx.send("✅ Cloudflare API Token guardado para sincronizar Access.")

    @wc_group.group(name="whitelist", invoke_without_command=True)
    async def wc_whitelist(self, ctx):
        """🛡️ Gestiona la whitelist de Radio CriZpy."""
        await ctx.send("Usa: `!wc whitelist list`, `!wc whitelist add <correo_o_id>`, `!wc whitelist remove <correo_o_id>`")

    @wc_whitelist.command(name="list")
    async def wc_whitelist_list(self, ctx):
        emails = await self.config.whitelist_emails() or []
        ids = await self.config.whitelist_ids() or []
        bl = await self.config.blacklist_ids() or []
        req_g = await self.config.whitelist_require_guild()
        await ctx.send(
            f"**🛡️ Whitelist Radio CriZpy**\n"
            f"• Requiere servidor compartido: `{req_g}`\n"
            f"• Correos ({len(emails)}): `{', '.join(emails) if emails else 'Ninguno'}`\n"
            f"• IDs manuales ({len(ids)}): `{', '.join(str(i) for i in ids) if ids else 'Ninguno'}`\n"
            f"• Blacklist IDs ({len(bl)}): `{', '.join(str(i) for i in bl) if bl else 'Ninguno'}`"
        )

    @wc_whitelist.command(name="add")
    async def wc_whitelist_add(self, ctx, target: str):
        target = target.strip()
        if "@" in target:
            em = target.lower()
            emails = [str(e).strip().lower() for e in (await self.config.whitelist_emails() or [])]
            if em not in emails:
                emails.append(em)
                await self.config.whitelist_emails.set(emails)
            ok, msg = await self._sync_cf_access_group(add_emails=[em])
            await ctx.send(f"✅ Correo `{em}` agregado a whitelist (CF Access: `{msg}`).")
        else:
            uid = target.strip("<@!>")
            ids = [str(x) for x in (await self.config.whitelist_ids() or [])]
            if uid not in ids:
                ids.append(uid)
                await self.config.whitelist_ids.set(ids)
            await ctx.send(f"✅ ID `{uid}` agregado a whitelist.")

    @wc_whitelist.command(name="remove")
    async def wc_whitelist_remove(self, ctx, target: str):
        target = target.strip()
        if "@" in target:
            em = target.lower()
            emails = [str(e).strip().lower() for e in (await self.config.whitelist_emails() or []) if str(e).strip().lower() != em]
            await self.config.whitelist_emails.set(emails)
            revoked_tokens = set()
            for tok, sdata in list(self.sessions.items()):
                if str((sdata or {}).get("email") or "").strip().lower() == em:
                    self.sessions.pop(tok, None)
                    revoked_tokens.add(tok)
            await self.config.sessions.set(self.sessions)
            await self._close_ws_for_tokens(revoked_tokens)
            ok, msg = await self._sync_cf_access_group(remove_emails=[em])
            await ctx.send(f"🗑️ Correo `{em}` removido de whitelist y sesiones revocadas (CF Access: `{msg}`).")
        else:
            uid = target.strip("<@!>")
            ids = [str(x) for x in (await self.config.whitelist_ids() or []) if str(x) != uid]
            await self.config.whitelist_ids.set(ids)
            removed_emails = []
            revoked_tokens = set()
            for tok, sdata in list(self.sessions.items()):
                if str((sdata or {}).get("id") or "") == uid:
                    if (sdata or {}).get("email"):
                        removed_emails.append(str(sdata["email"]).strip().lower())
                    self.sessions.pop(tok, None)
                    revoked_tokens.add(tok)
            await self.config.sessions.set(self.sessions)
            await self._close_ws_for_tokens(revoked_tokens)
            if removed_emails:
                emails = [str(e).strip().lower() for e in (await self.config.whitelist_emails() or []) if str(e).strip().lower() not in removed_emails]
                await self.config.whitelist_emails.set(emails)
                await self._sync_cf_access_group(remove_emails=removed_emails)
            await ctx.send(f"🗑️ ID `{uid}` removido de whitelist y sesiones revocadas.")

    @wc_group.group(name="blacklist", invoke_without_command=True)
    async def wc_blacklist(self, ctx):
        await ctx.send("Usa: `!wc blacklist add <id>` o `!wc blacklist remove <id>`")

    @wc_blacklist.command(name="add")
    async def wc_blacklist_add(self, ctx, user_id: str):
        uid = user_id.strip("<@!>")
        bl = [str(x) for x in (await self.config.blacklist_ids() or [])]
        if uid not in bl:
            bl.append(uid)
            await self.config.blacklist_ids.set(bl)
        ids = [str(x) for x in (await self.config.whitelist_ids() or []) if str(x) != uid]
        await self.config.whitelist_ids.set(ids)
        removed_emails = []
        revoked_tokens = set()
        for tok, sdata in list(self.sessions.items()):
            if str((sdata or {}).get("id") or "") == uid:
                if (sdata or {}).get("email"):
                    removed_emails.append(str(sdata["email"]).strip().lower())
                self.sessions.pop(tok, None)
                revoked_tokens.add(tok)
        await self.config.sessions.set(self.sessions)
        await self._close_ws_for_tokens(revoked_tokens)
        if removed_emails:
            emails = [str(e).strip().lower() for e in (await self.config.whitelist_emails() or []) if str(e).strip().lower() not in removed_emails]
            await self.config.whitelist_emails.set(emails)
            await self._sync_cf_access_group(remove_emails=removed_emails)
        await ctx.send(f"⛔ Usuario `{uid}` bloqueado y expulsado de whitelist/CF Access.")

    @wc_blacklist.command(name="remove")
    async def wc_blacklist_remove(self, ctx, user_id: str):
        uid = user_id.strip("<@!>")
        bl = [str(x) for x in (await self.config.blacklist_ids() or []) if str(x) != uid]
        await self.config.blacklist_ids.set(bl)
        await ctx.send(f"✅ Usuario `{uid}` removido de la lista negra.")

    @wc_group.command(name="info")
    async def wc_info(self, ctx):
        """ℹ️ Muestra la configuración actual del Web Controller."""
        port = await self.config.port()
        key = await self.config.api_key()
        cid = await self.config.client_id()
        text_id = await self.config.guild(ctx.guild).text_channel_id() if ctx.guild else None
        txt_ch = ctx.guild.get_channel(text_id) if ctx.guild and text_id else None

        msg = (
            "**🎛️ Web Controller — Radio CriZpy**\n"
            f"🌐 API: `http://localhost:{port}`\n"
            f"ðŸ”‘ Key: ||`{key}`||\n"
            f"ðŸ’¬ Canal de texto actual: {txt_ch.mention if txt_ch else 'No configurado'}\n"
            f"ðŸ“¡ Clientes WS: `{len(self.ws_clients)}`\n"
            f"ðŸ†” Client ID OAuth2: `{cid if cid else 'No configurado'}`\n"
            f"🎙️ Groq Voice: `{'Configurada' if await self._get_groq_key() else 'No configurada'}`"
        )
        await ctx.send(msg)

    @app_commands.command(name="rol", description="Configura el rol necesario para controlar el reproductor web.")
    @app_commands.default_permissions(manage_roles=True)
    async def set_dj_role_slash(self, interaction: discord.Interaction, rol: discord.Role):
        await self.config.guild(interaction.guild).dj_role_id.set(rol.id)
        await interaction.response.send_message(f"✅ El rol {rol.mention} ha sido configurado como DJ para el reproductor web en este servidor.", ephemeral=True)

    @app_commands.command(name="prioridad", description="Configura el rol que tiene prioridad en el reproductor web.")
    @app_commands.default_permissions(manage_roles=True)
    async def set_priority_role_slash(self, interaction: discord.Interaction, rol: discord.Role):
        await self.config.guild(interaction.guild).priority_role_id.set(rol.id)
        await interaction.response.send_message(f"✅ El rol {rol.mention} ha sido configurado con Prioridad para el reproductor web en este servidor.", ephemeral=True)

    @app_commands.command(name="prefix", description="Configura el prefijo del bot para comandos de texto.")
    @app_commands.default_permissions(manage_guild=True)
    async def set_prefix_slash(self, interaction: discord.Interaction, prefijo: str):
        try:
            if interaction.guild:
                await self.bot.set_prefixes(guild=interaction.guild, prefixes=[prefijo])
            else:
                await self.bot.set_prefixes(prefixes=[prefijo])
            await interaction.response.send_message(f"✅ Prefijo del bot actualizado a: `{prefijo}`", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Error al intentar cambiar el prefijo vía slash command. Por favor usa el comando nativo de RedBot: `@Radio CriZpy set prefix {prefijo}`", ephemeral=True)


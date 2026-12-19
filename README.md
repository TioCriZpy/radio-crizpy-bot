# 📻 Radio CriZpy Bot — `web_controller`

Cog personalizado para **Red-DiscordBot** que expone una API REST y WebSocket en tiempo real (FastAPI + Uvicorn embebidos en el event loop de `asyncio`) para controlar el motor de audio **Lavalink** desde el reproductor web **[CriZpy Media Player](https://github.com/TioCriZpy/crizpy-media-player)** con sincronización bidireccional en Discord.

---

## ✨ Características Principales

- **API REST + WebSocket en Vivo:**
  - Progreso de canción cada segundo (`progress`), cambios de pista (`track_change`), actualizaciones de cola (`queue_update`), historial (`history_update`), oyentes en voz (`listeners_update`), registro de actividad (`activity_update`) y notificaciones tipo Toast (`toast`).
- **Sincronización Bidireccional Discord ↔ Web:**
  - Embed enriquecido `🎶 Sonando` con botones interactivos (`⏸️ Pausar`/`▶️ Reanudar`, `⏮️ Reiniciar`, `⏭️ Saltar`, `⏹️ Detener`, `🔀 Aleatorio`, `📋 Ver Cola` efímero).
  - Limpieza automática de botones (`view=None`) al detener la música, terminar la cola o desconectar al bot.
  - Avisos temporales (`delete_after=15.0`) con indicador de origen (`🌐` Web / `💬` Discord) y debounce de 2s en volumen/seek.
- **Playlists Rápidas e Importación de YouTube:**
  - Carga instantánea del primer track (`<1s`) y encolado paralelo en segundo plano (`asyncio.Semaphore(6)`).
  - Importación directa de playlists/mixes de YouTube y guardado de la cola actual como playlist personal.
  - Caché de búsqueda en memoria (TTL 10 min) consultando Lavalink directamente sin forzar conexión al canal de voz.
- **Comandos de Voz (Groq Whisper + LLM Fallback):**
  - Endpoint `POST /api/voice_command` que transcribe audio del navegador con `whisper-large-v3-turbo`, resuelve intenciones al vuelo con parser local y fallback LLM, y ejecuta acciones sobre el reproductor.
- **Registro de Actividad (48 horas):**
  - Auditoría de movimientos por servidor (`web`, `discord`, `bot`) consultable vía `GET /api/activity`.
- **Autenticación, Whitelist y Permisos:**
  - Login vía **Discord OAuth2** con validación de servidor compartido con el bot, whitelist/blacklist (`!wc whitelist` / `!wc blacklist`), cookie de sesión `HttpOnly` (`crizpy_session`) validada en todo `/api/*` y `/ws` (`require_whitelisted_session`), soporte multi-servidor y roles configurables de DJ / Prioridad.

---

## 🧱 Arquitectura

```text
Discord Voice / Embeds  <──▶  Red-DiscordBot (Audio + Lavalink)
                                      │
                               web_controller Cog
                            (FastAPI + WebSocket :8710)
                                      │
                                      ▼
                     CriZpy Media Player (React + Vite)
```

---

## 🔌 Endpoints Principales

| Método | Ruta | Descripción |
| :--- | :--- | :--- |
| `GET` / `POST` | `/api/auth/url`, `/api/auth/callback`, `/api/auth/session`, `/api/auth/logout` | Flujo OAuth2 de Discord, whitelist y cookie `HttpOnly` |
| `GET` | `/api/status`, `/api/now`, `/api/queue` | Estado del bot, canción actual y cola completa |
| `GET` | `/api/search?q=` | Búsqueda en YouTube / detección de playlists |
| `GET` | `/api/history`, `/api/activity`, `/api/listeners` | Historial (7 días), registro (48h) y oyentes en voz |
| `GET` | `/api/playlists`, `/api/playlists/{name}` | Playlists del usuario autenticado |
| `POST` | `/api/play`, `/api/pause`, `/api/skip`, `/api/prev`, `/api/stop` | Controles de reproducción y cola |
| `POST` | `/api/voice_command` | Transcripción y ejecución de comandos por voz |
| `POST` | `/api/volume`, `/api/seek`, `/api/repeat`, `/api/shuffle` | Volumen (0–150), seek y modos de cola |
| `POST` | `/api/playlists/*`, `DELETE /api/playlists/{name}` | CRUD de playlists, `load`, `save_queue` e `import_yt` |
| `WS` | `/ws?api_key=...&session_token=...` | Eventos en tiempo real |

---

## 📄 Licencia

Distribuido bajo licencia **MIT**. Consulta [LICENSE](LICENSE) para más información.

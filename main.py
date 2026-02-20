"""
Matrix Widgets Plugin - 提供 Matrix 小组件管理命令

此插件依赖于 astrbot_plugin_matrix_adapter 提供的 Matrix 客户端。
"""

import asyncio
import json
import re
import secrets
import urllib.parse
from collections import OrderedDict

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.permission import PermissionType


class Main(Star):
    _MUSIC_RESULT_LIMIT = 10
    _MUSIC_HTTP_TIMEOUT_SECONDS = 10
    _MUSIC_HTTP_MAX_RETRIES = 2
    _MUSIC_HTTP_MAX_CONCURRENCY = 3
    _MUSIC_CACHE_MAX_KEYS = 200
    _MUSIC_MODE_MAX_KEYS = 200
    _MUSIC_KEYWORD_MAX_CHARS = 120
    _YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
    _INVIDIOUS_SEARCH_ENDPOINTS = (
        "https://inv.nadeko.net/api/v1/search",
        "https://yewtu.be/api/v1/search",
        "https://invidious.fdn.fr/api/v1/search",
    )

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.context = context
        self.config = config or {}
        self._music_cache: OrderedDict[str, list[dict]] = OrderedDict()
        self._music_mode: OrderedDict[str, str] = OrderedDict()
        self._music_http_timeout = aiohttp.ClientTimeout(
            total=self._MUSIC_HTTP_TIMEOUT_SECONDS
        )
        self._music_http_semaphore = asyncio.Semaphore(self._MUSIC_HTTP_MAX_CONCURRENCY)
        self._music_http_session: aiohttp.ClientSession | None = None
        self._matrix_utils_cls = None

    @staticmethod
    def _set_lru_value(
        cache: OrderedDict[str, str] | OrderedDict[str, list[dict]],
        key: str,
        value: str | list[dict],
        max_size: int,
    ) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

    @staticmethod
    def _touch_lru_key(
        cache: OrderedDict[str, str] | OrderedDict[str, list[dict]], key: str
    ) -> None:
        if key in cache:
            cache.move_to_end(key)

    def _build_music_context_key(self, event: AstrMessageEvent) -> str:
        platform_id = str(event.get_platform_id() or "")
        session_id = str(event.get_session_id() or "")
        sender_id = str(event.get_sender_id() or "")
        return f"{platform_id}:{session_id}:{sender_id}"

    @classmethod
    def _normalize_music_keyword(cls, keyword: str) -> str:
        normalized = str(keyword or "").strip()
        if len(normalized) > cls._MUSIC_KEYWORD_MAX_CHARS:
            normalized = normalized[: cls._MUSIC_KEYWORD_MAX_CHARS]
        return normalized

    @staticmethod
    def _normalize_song_list(songs: object) -> list[dict]:
        if not isinstance(songs, list):
            return []
        return [song for song in songs if isinstance(song, dict)]

    @classmethod
    def _extract_youtube_video_id(cls, value: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        if cls._YOUTUBE_ID_RE.fullmatch(raw):
            return raw

        candidate_url = raw if "://" in raw else f"https://{raw}"
        try:
            parsed = urllib.parse.urlparse(candidate_url)
        except Exception:
            return ""

        host = parsed.netloc.lower()
        path = parsed.path.strip("/")
        if not host:
            return ""

        is_short_host = host == "youtu.be" or host.endswith(".youtu.be")
        if is_short_host:
            candidate = path.split("/", 1)[0] if path else ""
            return candidate if cls._YOUTUBE_ID_RE.fullmatch(candidate) else ""

        is_youtube_host = host == "youtube.com" or host.endswith(".youtube.com")
        if is_youtube_host:
            if path == "watch":
                query_ids = urllib.parse.parse_qs(parsed.query).get("v", [])
                candidate = str(query_ids[0]).strip() if query_ids else ""
                return candidate if cls._YOUTUBE_ID_RE.fullmatch(candidate) else ""

            for prefix in ("embed/", "shorts/", "live/"):
                if path.startswith(prefix):
                    candidate = path[len(prefix) :].split("/", 1)[0]
                    return candidate if cls._YOUTUBE_ID_RE.fullmatch(candidate) else ""

        return ""

    @staticmethod
    def _extract_spotify_track_id(value: str) -> str:
        raw = str(value or "").strip()
        if len(raw) == 22 and raw.isalnum():
            return raw
        if raw.lower().startswith("spotify:track:"):
            track_id = raw.split(":")[-1].strip()
            if len(track_id) == 22 and track_id.isalnum():
                return track_id

        candidate_url = raw if "://" in raw else f"https://{raw}"
        try:
            parsed = urllib.parse.urlparse(candidate_url)
        except Exception:
            return ""

        host = parsed.netloc.lower()
        is_spotify_host = host == "spotify.com" or host.endswith(".spotify.com")
        if not is_spotify_host:
            return ""

        path = parsed.path.strip("/")
        segments = [segment for segment in path.split("/") if segment]
        if segments and segments[0].lower().startswith("intl-"):
            segments = segments[1:]

        track_part = ""
        if len(segments) >= 2 and segments[0].lower() == "track":
            track_part = segments[1]
        elif (
            len(segments) >= 3
            and segments[0].lower() == "embed"
            and segments[1].lower() == "track"
        ):
            track_part = segments[2]
        if not track_part:
            return ""

        track_id = urllib.parse.unquote(track_part.split("/", 1)[0]).strip()
        if len(track_id) == 22 and track_id.isalnum():
            return track_id
        return ""

    def _set_music_cache(self, key: str, songs: list[dict]) -> None:
        normalized_songs = self._normalize_song_list(songs)
        self._set_lru_value(
            self._music_cache,
            key,
            normalized_songs,
            max_size=self._MUSIC_CACHE_MAX_KEYS,
        )

    def _get_music_cache(self, key: str) -> list[dict]:
        songs_raw = self._music_cache.get(key, [])
        songs = self._normalize_song_list(songs_raw)
        if songs != songs_raw:
            self._music_cache[key] = songs
        self._touch_lru_key(self._music_cache, key)
        return songs

    def _set_music_mode(self, key: str, mode: str) -> None:
        self._set_lru_value(
            self._music_mode, key, mode, max_size=self._MUSIC_MODE_MAX_KEYS
        )

    def _get_music_mode(self, key: str, default: str = "widget") -> str:
        mode = self._music_mode.get(key, default)
        self._touch_lru_key(self._music_mode, key)
        return mode

    async def _ensure_music_http_session(self) -> aiohttp.ClientSession:
        if self._music_http_session is None or self._music_http_session.closed:
            self._music_http_session = aiohttp.ClientSession(
                timeout=self._music_http_timeout
            )
        return self._music_http_session

    async def _close_music_http_session(self) -> None:
        if self._music_http_session and not self._music_http_session.closed:
            await self._music_http_session.close()
        self._music_http_session = None

    def _get_matrix_utils_cls(self):
        if self._matrix_utils_cls is not None:
            return self._matrix_utils_cls

        try:
            from astrbot_plugin_matrix_adapter.utils import MatrixUtils
        except ImportError as e:
            logger.debug(f"导入 MatrixUtils 失败：{e}")
            return None

        self._matrix_utils_cls = MatrixUtils
        return MatrixUtils

    def _get_matrix_client(self, event: AstrMessageEvent):
        """获取 Matrix 客户端实例"""
        platform_name = str(event.get_platform_name() or "").strip().lower()
        if platform_name != "matrix":
            return None

        matrix_utils_cls = self._get_matrix_utils_cls()
        if matrix_utils_cls is None:
            return None

        try:
            target_platform_id = str(event.get_platform_id() or "")
            return matrix_utils_cls.get_matrix_client(self.context, target_platform_id)
        except Exception as e:
            logger.debug(f"获取 Matrix 客户端失败：{e}")

        return None

    def _resolve_sender_display_name(self, event: AstrMessageEvent) -> str:
        message_obj = getattr(event, "message_obj", None)
        sender = getattr(message_obj, "sender", None) if message_obj else None
        nickname = getattr(sender, "nickname", "") if sender else ""
        if nickname:
            return str(nickname)
        return str(event.get_sender_id() or "")

    @staticmethod
    def _resolve_room_id(event: AstrMessageEvent) -> str | None:
        room_id = str(event.get_session_id() or "").strip()
        return room_id or None

    @staticmethod
    def _is_http_url(url: str) -> bool:
        normalized = str(url or "").strip().lower()
        return normalized.startswith("http://") or normalized.startswith("https://")

    def _apply_widget_url_template(self, event: AstrMessageEvent, url: str) -> str:
        rendered_url = str(url)
        replacements = {
            "$matrix_room_id": str(event.get_session_id() or ""),
            "$matrix_user_id": str(event.get_sender_id() or ""),
            "$matrix_display_name": self._resolve_sender_display_name(event),
        }
        for placeholder, value in replacements.items():
            rendered_url = rendered_url.replace(
                placeholder, urllib.parse.quote(value, safe="")
            )
        return rendered_url

    def _builtin_widget_presets(self) -> dict[str, dict]:
        """内置的小组件预设。"""
        return {
            "excalidraw": {
                "type": "customwidget",
                "name": "Excalidraw 白板",
                "url": "https://excalidraw.com/",
            },
            "etherpad": {
                "type": "customwidget",
                "name": "Etherpad 协作文档",
                "url": "https://etherpad.wikimedia.org/p/$matrix_room_id",
            },
            "drawio": {
                "type": "customwidget",
                "name": "Draw.io 白板",
                "url": "https://embed.diagrams.net/?embed=1&spin=1&proto=json",
            },
            "jitsi": {
                "type": "jitsi",
                "name": "Jitsi Meeting",
                "url": "https://meet.jit.si/$matrix_room_id",
            },
            "grafana": {
                "type": "customwidget",
                "name": "Grafana Dashboard",
                "url": "https://grafana.example.com/d/$matrix_room_id",
            },
        }

    def _get_widget_presets(self) -> dict[str, dict]:
        presets = dict(self._builtin_widget_presets())
        custom_presets = self.config.get("widget_presets", {})
        if isinstance(custom_presets, dict):
            for key, value in custom_presets.items():
                preset_key = str(key or "").strip().lower()
                if not preset_key or not isinstance(value, dict):
                    continue
                presets[preset_key] = value
        return presets

    def _build_preset_widget(
        self,
        event: AstrMessageEvent,
        preset_key: str,
        custom_name: str = "",
    ) -> tuple[str, str, str] | None:
        presets = self._get_widget_presets()
        preset = presets.get(str(preset_key or "").strip().lower())
        if not isinstance(preset, dict):
            return None

        widget_type = (
            str(preset.get("type", "") or "customwidget").strip() or "customwidget"
        )
        if widget_type == "m.jitsi":
            widget_type = "jitsi"
        name_template = str(preset.get("name", "") or "").strip() or "Widget"
        url_template = str(preset.get("url", "") or "").strip()
        if not url_template:
            return None

        widget_name = str(custom_name or "").strip() or name_template
        widget_url = self._apply_widget_url_template(event, url_template)
        return widget_type, widget_name, widget_url

    async def _music_request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        headers: dict | None = None,
    ) -> dict | list | None:
        last_error: Exception | None = None
        for attempt in range(1, self._MUSIC_HTTP_MAX_RETRIES + 2):
            try:
                async with self._music_http_semaphore:
                    session = await self._ensure_music_http_session()
                    request = session.get if method.upper() == "GET" else session.post
                    async with request(
                        url,
                        params=params,
                        data=data,
                        headers=headers,
                    ) as resp:
                        if resp.status == 200:
                            content_type = str(
                                resp.headers.get("content-type", "")
                            ).lower()
                            if "json" not in content_type:
                                raw_body = (await resp.text()).strip()
                                parsed_payload: dict | list | None = None
                                if raw_body.startswith("{") or raw_body.startswith("["):
                                    try:
                                        parsed_payload = json.loads(raw_body)
                                    except json.JSONDecodeError as e:
                                        last_error = e
                                else:
                                    # Compatibility for endpoints that may return JSONP.
                                    jsonp_match = re.match(
                                        r"^[A-Za-z0-9_$.]+\((.*)\)\s*;?\s*$",
                                        raw_body,
                                        re.S,
                                    )
                                    if jsonp_match:
                                        jsonp_payload = jsonp_match.group(1).strip()
                                        if jsonp_payload.startswith(
                                            "{"
                                        ) or jsonp_payload.startswith("["):
                                            try:
                                                parsed_payload = json.loads(
                                                    jsonp_payload
                                                )
                                            except json.JSONDecodeError as e:
                                                last_error = e
                                if parsed_payload is not None:
                                    return parsed_payload
                                if attempt <= self._MUSIC_HTTP_MAX_RETRIES:
                                    await asyncio.sleep(0.35 * attempt)
                                    continue
                                logger.debug(
                                    "音乐搜索请求返回非 JSON 响应："
                                    f"status={resp.status}, content-type={content_type}, url={url}"
                                )
                                return None
                            try:
                                return await resp.json(content_type=None)
                            except (
                                aiohttp.ContentTypeError,
                                ValueError,
                                TypeError,
                            ) as e:
                                last_error = e
                                logger.debug(
                                    f"音乐搜索 JSON 解析失败：url={url}, error={e}"
                                )
                                if attempt <= self._MUSIC_HTTP_MAX_RETRIES:
                                    await asyncio.sleep(0.35 * attempt)
                                    continue
                                return None
                        if (
                            resp.status in {429, 500, 502, 503, 504}
                            and attempt <= self._MUSIC_HTTP_MAX_RETRIES
                        ):
                            await asyncio.sleep(0.35 * attempt)
                            continue
                        logger.debug(
                            f"音乐搜索请求失败：status={resp.status}, url={url}"
                        )
                        return None
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                ValueError,
                RuntimeError,
            ) as e:
                last_error = e
                if isinstance(
                    e, (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError)
                ):
                    await self._close_music_http_session()
                if attempt <= self._MUSIC_HTTP_MAX_RETRIES:
                    await asyncio.sleep(0.35 * attempt)
                    continue

        if last_error:
            logger.error(f"音乐搜索请求失败：{url} | {last_error}")
        return None

    @filter.command_group("widget")
    def widget_group(self):
        """Matrix 小组件管理命令"""

    @widget_group.command("list")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_list(self, event: AstrMessageEvent):
        """列出当前房间的所有小组件

        用法：/widget list
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        try:
            widgets = await client.get_widgets(room_id)

            if not widgets:
                yield event.plain_result("当前房间没有小组件")
                return

            lines = ["**当前房间的小组件:**\n"]
            for w in widgets:
                if not isinstance(w, dict):
                    continue
                content = w.get("content", {})
                if not isinstance(content, dict):
                    content = {}
                widget_id = content.get("id") or w.get("state_key", "unknown")
                name = content.get("name", "未命名")
                widget_type = content.get("type", "unknown")
                url = content.get("url", "")
                creator = content.get("creatorUserId", "unknown")

                lines.append(f"- **{name}** (`{widget_id}`)")
                lines.append(f"  类型：{widget_type}")
                lines.append(
                    f"  URL: {url[:50]}..." if len(url) > 50 else f"  URL: {url}"
                )
                lines.append(f"  创建者：{creator}")
                lines.append("")

            yield event.plain_result("\n".join(lines))

        except Exception as e:
            logger.error(f"获取小组件列表失败：{e}")
            yield event.plain_result(f"获取小组件列表失败：{e}")

    @widget_group.command("presets")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_presets(self, event: AstrMessageEvent):
        """列出可用的小组件预设

        用法：/widget presets
        """
        if str(event.get_platform_name() or "").strip().lower() != "matrix":
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        presets = self._get_widget_presets()
        if not presets:
            yield event.plain_result("当前没有可用预设")
            return

        lines = ["可用 Widget 预设："]
        for key in sorted(presets.keys()):
            preset = presets.get(key) or {}
            name = str(preset.get("name", "") or key)
            widget_type = str(preset.get("type", "customwidget") or "customwidget")
            lines.append(f"- `{key}`: {name} ({widget_type})")
        lines.append("\n用法：/widget addpreset <preset_key> [name]")
        yield event.plain_result("\n".join(lines))

    @widget_group.command("addpreset")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_addpreset(
        self,
        event: AstrMessageEvent,
        preset_key: str,
        name: str = "",
    ):
        """按预设添加小组件

        用法：/widget addpreset <preset_key> [name]
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        built = self._build_preset_widget(event, preset_key, name)
        if not built:
            yield event.plain_result(
                f"未找到预设 `{preset_key}`，可使用 `/widget presets` 查看列表"
            )
            return

        widget_type, widget_name, widget_url = built
        if not self._is_http_url(widget_url):
            yield event.plain_result("预设 URL 必须是 http:// 或 https:// 开头")
            return

        widget_id = f"astrbot_{secrets.token_hex(8)}"
        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type=widget_type,
                url=widget_url,
                name=widget_name,
            )
            yield event.plain_result(
                f"已添加预设小组件 **{widget_name}**\n"
                f"预设：`{preset_key}`\n"
                f"ID: `{widget_id}`\n"
                f"类型：{widget_type}\n"
                f"URL: {widget_url}"
            )
        except Exception as e:
            logger.error(f"添加预设小组件失败：{e}")
            yield event.plain_result(f"添加预设小组件失败：{e}")

    @widget_group.command("add")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_add(
        self,
        event: AstrMessageEvent,
        name: str,
        url: str,
        widget_type: str = "customwidget",
    ):
        """添加小组件到当前房间

        用法：/widget add <名称> <URL> [类型]

        参数：
            name: 小组件显示名称
            url: 小组件 URL
            widget_type: 小组件类型 (默认：customwidget)

        URL 模板变量：
            $matrix_room_id - 当前房间 ID
            $matrix_user_id - 当前用户 ID
            $matrix_display_name - 用户显示名称

        示例：
            /widget add "我的网页" https://example.com
            /widget add "Jitsi 会议" https://meet.jit.si/myroom jitsi
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        name = str(name or "").strip()
        url = str(url or "").strip()
        if not name or not url:
            yield event.plain_result("名称和 URL 不能为空")
            return

        templated_url = self._apply_widget_url_template(event, url)
        if not self._is_http_url(templated_url):
            yield event.plain_result("URL 必须是 http:// 或 https:// 开头")
            return

        # 生成唯一的 widget ID
        widget_id = f"astrbot_{secrets.token_hex(8)}"

        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type=widget_type,
                url=templated_url,
                name=name,
            )

            yield event.plain_result(
                f"已添加小组件 **{name}**\n"
                f"ID: `{widget_id}`\n"
                f"类型：{widget_type}\n"
                f"URL: {templated_url}"
            )

        except Exception as e:
            logger.error(f"添加小组件失败：{e}")
            yield event.plain_result(f"添加小组件失败：{e}")

    @widget_group.command("remove")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_remove(self, event: AstrMessageEvent, widget_id: str):
        """从当前房间移除小组件

        用法：/widget remove <widget_id>

        参数：
            widget_id: 小组件 ID (可通过 /widget list 查看)

        示例：
            /widget remove astrbot_abc123
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return
        widget_id = str(widget_id or "").strip()
        if not widget_id:
            yield event.plain_result("请提供要移除的 widget_id")
            return

        try:
            await client.remove_widget(room_id, widget_id)
            yield event.plain_result(f"已移除小组件 `{widget_id}`")

        except Exception as e:
            logger.error(f"移除小组件失败：{e}")
            yield event.plain_result(f"移除小组件失败：{e}")

    @widget_group.command("jitsi")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_jitsi(self, event: AstrMessageEvent, room_name: str = ""):
        """快速添加 Jitsi 视频会议小组件

        用法：/widget jitsi [房间名]

        参数：
            room_name: Jitsi 房间名 (可选，默认自动生成)

        示例：
            /widget jitsi
            /widget jitsi mymeeting
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        # 生成房间名
        if not room_name:
            room_name = f"astrbot_{secrets.token_hex(6)}"

        widget_id = f"jitsi_{secrets.token_hex(8)}"
        jitsi_url = f"https://meet.jit.si/{room_name}"

        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type="jitsi",
                url=jitsi_url,
                name=f"Jitsi: {room_name}",
                data={
                    "domain": "meet.jit.si",
                    "conferenceId": room_name,
                },
            )

            yield event.plain_result(
                f"已添加 Jitsi 会议小组件\n"
                f"会议链接：{jitsi_url}\n"
                f"Widget ID: `{widget_id}`"
            )

        except Exception as e:
            logger.error(f"添加 Jitsi 小组件失败：{e}")
            yield event.plain_result(f"添加 Jitsi 小组件失败：{e}")

    @widget_group.command("etherpad")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_etherpad(self, event: AstrMessageEvent, pad_name: str = ""):
        """快速添加 Etherpad 协作文档小组件

        用法：/widget etherpad [文档名]

        参数：
            pad_name: Etherpad 文档名 (可选，默认自动生成)

        示例：
            /widget etherpad
            /widget etherpad meeting-notes
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        # 生成文档名
        if not pad_name:
            pad_name = f"astrbot_{secrets.token_hex(6)}"

        widget_id = f"etherpad_{secrets.token_hex(8)}"
        # 使用公共 Etherpad 服务
        etherpad_url = f"https://etherpad.wikimedia.org/p/{pad_name}"

        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type="etherpad",
                url=etherpad_url,
                name=f"Etherpad: {pad_name}",
            )

            yield event.plain_result(
                f"已添加 Etherpad 协作文档小组件\n"
                f"文档链接：{etherpad_url}\n"
                f"Widget ID: `{widget_id}`"
            )

        except Exception as e:
            logger.error(f"添加 Etherpad 小组件失败：{e}")
            yield event.plain_result(f"添加 Etherpad 小组件失败：{e}")

    @widget_group.command("youtube")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_youtube(self, event: AstrMessageEvent, video_id: str):
        """添加 YouTube 视频小组件

        用法：/widget youtube <视频 ID 或 URL>

        参数：
            video_id: YouTube 视频 ID 或完整 URL

        示例：
            /widget youtube dQw4w9WgXcQ
            /widget youtube https://www.youtube.com/watch?v=dQw4w9WgXcQ
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return

        video_id = self._extract_youtube_video_id(video_id)
        if not video_id:
            yield event.plain_result("无效的 YouTube 视频 ID 或 URL")
            return

        widget_id = f"youtube_{secrets.token_hex(8)}"
        youtube_url = f"https://www.youtube.com/embed/{video_id}"

        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type="video",
                url=youtube_url,
                name=f"YouTube: {video_id}",
            )

            yield event.plain_result(
                f"已添加 YouTube 视频小组件\n"
                f"视频 ID: {video_id}\n"
                f"Widget ID: `{widget_id}`"
            )

        except Exception as e:
            logger.error(f"添加 YouTube 小组件失败：{e}")
            yield event.plain_result(f"添加 YouTube 小组件失败：{e}")

    @widget_group.command("custom")
    @filter.permission_type(PermissionType.ADMIN)
    async def widget_custom(
        self,
        event: AstrMessageEvent,
        widget_id: str,
        name: str,
        url: str,
        widget_type: str = "customwidget",
    ):
        """添加自定义小组件（可指定 ID）

        用法：/widget custom <widget_id> <名称> <URL> [类型]

        参数：
            widget_id: 自定义小组件 ID
            name: 小组件显示名称
            url: 小组件 URL
            widget_type: 小组件类型 (默认：customwidget)

        URL 模板变量：
            $matrix_room_id - 当前房间 ID
            $matrix_user_id - 当前用户 ID
            $matrix_display_name - 用户显示名称

        示例：
            /widget custom mywidget "我的工具" "https://example.com?room=$matrix_room_id"
        """
        client = self._get_matrix_client(event)
        if not client:
            yield event.plain_result("此命令仅在 Matrix 平台可用")
            return

        room_id = self._resolve_room_id(event)
        if not room_id:
            yield event.plain_result("无法获取当前房间 ID")
            return
        widget_id = str(widget_id or "").strip()
        name = str(name or "").strip()
        url = str(url or "").strip()
        if not widget_id or not name or not url:
            yield event.plain_result("widget_id、名称和 URL 不能为空")
            return
        templated_url = self._apply_widget_url_template(event, url)
        if not self._is_http_url(templated_url):
            yield event.plain_result("URL 必须是 http:// 或 https:// 开头")
            return

        try:
            await client.add_widget(
                room_id=room_id,
                widget_id=widget_id,
                widget_type=widget_type,
                url=templated_url,
                name=name,
            )

            yield event.plain_result(
                f"已添加自定义小组件 **{name}**\n"
                f"ID: `{widget_id}`\n"
                f"类型：{widget_type}\n"
                f"URL: {templated_url}"
            )

        except Exception as e:
            logger.error(f"添加自定义小组件失败：{e}")
            yield event.plain_result(f"添加自定义小组件失败：{e}")

    # ==================== 音乐点歌功能 ====================

    @filter.command_group("music")
    def music_group(self):
        """音乐点歌命令组"""

    async def _search_netease(self, keyword: str) -> list[dict]:
        """网易云音乐搜索"""
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            return []
        url = "https://music.163.com/api/search/get/web"
        params = {
            "s": keyword,
            "type": 1,
            "offset": 0,
            "limit": self._MUSIC_RESULT_LIMIT,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://music.163.com/",
        }
        data = await self._music_request_json("POST", url, data=params, headers=headers)
        if not isinstance(data, dict):
            return []
        result_data = data.get("result", {})
        if not isinstance(result_data, dict):
            return []
        songs = result_data.get("songs", [])
        if not isinstance(songs, list):
            return []
        results: list[dict] = []
        for song in songs[: self._MUSIC_RESULT_LIMIT]:
            if not isinstance(song, dict):
                continue
            song_id = song.get("id")
            if song_id is None:
                continue
            artists = song.get("artists", [])
            artist_text = ""
            if isinstance(artists, list):
                artist_text = "/".join(
                    str(artist.get("name", "") or "")
                    for artist in artists
                    if isinstance(artist, dict)
                )
            album_data = song.get("album", {})
            album_name = (
                str(album_data.get("name", "") or "")
                if isinstance(album_data, dict)
                else ""
            )
            results.append(
                {
                    "id": str(song_id),
                    "name": song.get("name", ""),
                    "artist": artist_text,
                    "album": album_name,
                    "platform": "netease",
                    "url": f"https://music.163.com/#/song?id={song_id}",
                    "embed_url": (
                        "https://music.163.com/outchain/player?"
                        f"type=2&id={song_id}&auto=1&height=66"
                    ),
                }
            )
        return results

    async def _search_qq(self, keyword: str) -> list[dict]:
        """QQ 音乐搜索"""
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            return []
        url = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
        params = {
            "w": keyword,
            "format": "json",
            "p": 1,
            "n": self._MUSIC_RESULT_LIMIT,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://y.qq.com/",
        }
        data = await self._music_request_json(
            "GET", url, params=params, headers=headers
        )
        if not isinstance(data, dict):
            return []
        data_block = data.get("data", {})
        if not isinstance(data_block, dict):
            return []
        song_block = data_block.get("song", {})
        if not isinstance(song_block, dict):
            return []
        songs = song_block.get("list", [])
        if not isinstance(songs, list):
            return []
        results: list[dict] = []
        for song in songs[: self._MUSIC_RESULT_LIMIT]:
            if not isinstance(song, dict):
                continue
            song_mid = song.get("songmid")
            if not song_mid:
                continue
            singers = song.get("singer", [])
            singer_text = ""
            if isinstance(singers, list):
                singer_text = "/".join(
                    str(singer.get("name", "") or "")
                    for singer in singers
                    if isinstance(singer, dict)
                )
            results.append(
                {
                    "id": song_mid,
                    "name": song.get("songname", ""),
                    "artist": singer_text,
                    "album": song.get("albumname", ""),
                    "platform": "qq",
                    "url": f"https://y.qq.com/n/ryqq/songDetail/{song_mid}",
                    "embed_url": (
                        f"https://i.y.qq.com/v8/playsong.html?songmid={song_mid}&type=0"
                    ),
                }
            )
        return results

    async def _search_youtube(self, keyword: str) -> list[dict]:
        """YouTube 音乐搜索 (使用 Invidious API)"""
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            return []
        params = {
            "q": keyword,
            "type": "video",
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        data: list | dict | None = None
        for endpoint in self._INVIDIOUS_SEARCH_ENDPOINTS:
            data = await self._music_request_json(
                "GET", endpoint, params=params, headers=headers
            )
            if isinstance(data, list):
                break
            logger.debug(f"Invidious endpoint unavailable: {endpoint}")
        if not isinstance(data, list):
            return []
        results: list[dict] = []
        for video in data[: self._MUSIC_RESULT_LIMIT]:
            if not isinstance(video, dict):
                continue
            if video.get("type") != "video":
                continue
            video_id = video.get("videoId")
            if not video_id:
                continue
            results.append(
                {
                    "id": video_id,
                    "name": video.get("title", ""),
                    "artist": video.get("author", ""),
                    "album": "",
                    "platform": "youtube",
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "embed_url": f"https://www.youtube.com/embed/{video_id}",
                }
            )
        return results

    async def _search_spotify(self, keyword: str) -> list[dict]:
        """Spotify 搜索 (使用公开 embed 链接)"""
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            return []
        # Spotify 不提供公开 API，使用搜索结果页面
        # 这里只提供直接输入 track ID 的方式
        # 如果输入看起来像 Spotify URL 或 track ID，直接返回
        track_id = self._extract_spotify_track_id(keyword)

        if track_id:
            return [
                {
                    "id": track_id,
                    "name": f"Spotify Track: {track_id}",
                    "artist": "",
                    "album": "",
                    "platform": "spotify",
                    "url": f"https://open.spotify.com/track/{track_id}",
                    "embed_url": f"https://open.spotify.com/embed/track/{track_id}",
                }
            ]
        return []

    def _format_search_results(self, songs: list[dict], platform: str) -> str:
        """格式化搜索结果"""
        normalized_songs = self._normalize_song_list(songs)
        if not normalized_songs:
            return f"未找到相关歌曲 ({platform})"

        lines = [f"**{platform} 搜索结果:**\n"]
        for i, song in enumerate(normalized_songs, 1):
            name = str(song.get("name", "") or "")
            artist_name = str(song.get("artist", "") or "")
            album_name = str(song.get("album", "") or "")
            artist = f" - {artist_name}" if artist_name else ""
            album = f" [{album_name}]" if album_name else ""
            lines.append(f"{i}. **{name or 'Unknown'}**{artist}{album}")

        lines.append("\n使用 `/music play <序号>` 播放歌曲")
        lines.append("使用 `/music mode widget|link` 切换输出模式")
        return "\n".join(lines)

    @music_group.command("netease")
    async def music_netease(self, event: AstrMessageEvent, keyword: str):
        """网易云音乐搜索

        用法：/music netease <关键词>

        示例：
            /music netease 周杰伦 稻香
        """
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            yield event.plain_result("关键词不能为空")
            return
        music_key = self._build_music_context_key(event)
        songs = await self._search_netease(keyword)
        self._set_music_cache(music_key, songs)
        yield event.plain_result(self._format_search_results(songs, "网易云音乐"))

    @music_group.command("qq")
    async def music_qq(self, event: AstrMessageEvent, keyword: str):
        """QQ 音乐搜索

        用法：/music qq <关键词>

        示例：
            /music qq 林俊杰 江南
        """
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            yield event.plain_result("关键词不能为空")
            return
        music_key = self._build_music_context_key(event)
        songs = await self._search_qq(keyword)
        self._set_music_cache(music_key, songs)
        yield event.plain_result(self._format_search_results(songs, "QQ 音乐"))

    @music_group.command("youtube")
    async def music_youtube(self, event: AstrMessageEvent, keyword: str):
        """YouTube 音乐搜索

        用法：/music youtube <关键词>

        示例：
            /music youtube lofi hip hop
        """
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            yield event.plain_result("关键词不能为空")
            return
        music_key = self._build_music_context_key(event)
        songs = await self._search_youtube(keyword)
        self._set_music_cache(music_key, songs)
        yield event.plain_result(self._format_search_results(songs, "YouTube"))

    @music_group.command("spotify")
    async def music_spotify(self, event: AstrMessageEvent, track_id_or_url: str):
        """Spotify 播放

        用法：/music spotify <track ID 或 URL>

        示例：
            /music spotify 4uLU6hMCjMI75M1A2tKUQC
            /music spotify https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC
        """
        music_key = self._build_music_context_key(event)
        songs = await self._search_spotify(track_id_or_url)
        if songs:
            self._set_music_cache(music_key, songs)
            first_song = songs[0] if isinstance(songs[0], dict) else {}
            first_song_url = str(first_song.get("url", "") or "")
            yield event.plain_result(
                f"已识别 Spotify 曲目\n"
                f"使用 `/music play 1` 播放\n"
                f"链接：{first_song_url or '-'}"
            )
        else:
            yield event.plain_result(
                "请提供 Spotify Track ID 或完整 URL\n"
                "示例：/music spotify 4uLU6hMCjMI75M1A2tKUQC"
            )

    @music_group.command("mode")
    async def music_mode(self, event: AstrMessageEvent, mode: str):
        """切换点歌输出模式

        用法：/music mode <widget|link>

        参数：
            mode: 输出模式
                - widget: 添加为房间小组件 (默认)
                - link: 直接发送播放链接

        示例：
            /music mode widget
            /music mode link
        """
        music_key = self._build_music_context_key(event)
        mode = str(mode or "").strip().lower()
        if mode not in ("widget", "link"):
            yield event.plain_result("模式必须是 `widget` 或 `link`")
            return

        self._set_music_mode(music_key, mode)
        mode_name = "小组件模式" if mode == "widget" else "链接模式"
        yield event.plain_result(f"已切换到 **{mode_name}**")

    @music_group.command("play")
    async def music_play(self, event: AstrMessageEvent, index: int):
        """播放搜索结果中的歌曲

        用法：/music play <序号>

        示例：
            /music play 1
        """
        music_key = self._build_music_context_key(event)
        songs = self._get_music_cache(music_key)

        if not songs:
            yield event.plain_result("请先搜索歌曲，例如：`/music netease 周杰伦`")
            return

        if index < 1 or index > len(songs):
            yield event.plain_result(f"请输入 1-{len(songs)} 之间的序号")
            return

        song = songs[index - 1]
        if not isinstance(song, dict):
            yield event.plain_result("缓存歌曲数据格式异常，请重新搜索")
            return
        mode = self._get_music_mode(music_key, "widget")
        song_name = str(song.get("name", "未知歌曲") or "未知歌曲")
        song_artist = str(song.get("artist", "") or "")
        song_platform = str(song.get("platform", "unknown") or "unknown")
        song_url = str(song.get("url", "") or "").strip()
        song_embed_url = str(song.get("embed_url", "") or "").strip()

        if mode == "link":
            # 链接模式：直接发送播放链接
            platform_names = {
                "netease": "网易云音乐",
                "qq": "QQ 音乐",
                "youtube": "YouTube",
                "spotify": "Spotify",
            }
            platform_name = platform_names.get(song_platform, song_platform)
            yield event.plain_result(
                f"**{song_name}**\n"
                f"歌手：{song_artist}\n"
                f"平台：{platform_name}\n"
                f"链接：{song_url or '-'}"
            )
        else:
            # 小组件模式：添加播放器小组件
            if not song_embed_url:
                yield event.plain_result(
                    f"该歌曲缺少可嵌入播放地址，已回退为链接模式\n"
                    f"**{song_name}** - {song_artist}\n"
                    f"链接：{song_url or '-'}"
                )
                return
            client = self._get_matrix_client(event)
            if not client:
                # 非 Matrix 平台时回退到链接模式
                yield event.plain_result(
                    f"**{song_name}** - {song_artist}\n链接：{song_url or '-'}"
                )
                return

            room_id = self._resolve_room_id(event)
            if not room_id:
                yield event.plain_result(
                    f"**{song_name}** - {song_artist}\n链接：{song_url or '-'}"
                )
                return
            platform_slug = re.sub(r"[^a-z0-9_-]+", "_", song_platform.lower()).strip(
                "_"
            )
            if not platform_slug:
                platform_slug = "unknown"
            widget_id = f"music_{platform_slug}_{secrets.token_hex(8)}"

            try:
                await client.add_widget(
                    room_id=room_id,
                    widget_id=widget_id,
                    widget_type="customwidget",
                    url=song_embed_url,
                    name=f"♪ {song_name} - {song_artist}",
                )

                yield event.plain_result(
                    f"已添加音乐小组件\n"
                    f"**{song_name}** - {song_artist}\n"
                    f"Widget ID: `{widget_id}`"
                )
            except Exception as e:
                logger.error(f"添加音乐小组件失败：{e}")
                # 失败时回退到链接模式
                yield event.plain_result(
                    f"添加小组件失败，发送链接:\n"
                    f"**{song_name}** - {song_artist}\n"
                    f"链接：{song_url or '-'}"
                )

    @music_group.command("search")
    async def music_search(
        self, event: AstrMessageEvent, keyword: str, platform: str = "netease"
    ):
        """统一音乐搜索

        用法：/music search <关键词> [平台]

        参数：
            keyword: 搜索关键词
            platform: 平台 (netease/qq/youtube，默认 netease)

        示例：
            /music search 周杰伦
            /music search Taylor Swift youtube
        """
        keyword = self._normalize_music_keyword(keyword)
        if not keyword:
            yield event.plain_result("关键词不能为空")
            return
        music_key = self._build_music_context_key(event)

        platform = str(platform or "").strip().lower()
        if platform in ("netease", "163", "网易"):
            songs = await self._search_netease(keyword)
            platform_name = "网易云音乐"
        elif platform in ("qq", "qqmusic", "腾讯"):
            songs = await self._search_qq(keyword)
            platform_name = "QQ 音乐"
        elif platform in ("youtube", "yt", "ytb"):
            songs = await self._search_youtube(keyword)
            platform_name = "YouTube"
        else:
            yield event.plain_result(
                f"不支持的平台：{platform}\n支持的平台：netease, qq, youtube"
            )
            return

        self._set_music_cache(music_key, songs)
        yield event.plain_result(self._format_search_results(songs, platform_name))

    async def terminate(self):
        await self._close_music_http_session()
        self._music_cache.clear()
        self._music_mode.clear()

"""Music provider implementations for Matrix widgets plugin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from astrbot.api import logger

MusicRequestFunc = Callable[..., Awaitable[dict | list | None]]
NormalizeKeywordFunc = Callable[[str], str]
ExtractSpotifyTrackIdFunc = Callable[[str], str]


class MusicProvider:
    """音乐 provider 基类。"""

    key: str = ""
    display_name: str = ""

    def __init__(self, result_limit: int) -> None:
        self.result_limit = result_limit

    async def search(self, keyword: str) -> list[dict]:
        raise NotImplementedError


class NeteaseProvider(MusicProvider):
    key = "netease"
    display_name = "网易云音乐"

    def __init__(
        self,
        *,
        result_limit: int,
        request_json: MusicRequestFunc,
        normalize_keyword: NormalizeKeywordFunc,
    ) -> None:
        super().__init__(result_limit)
        self._request_json = request_json
        self._normalize_keyword = normalize_keyword

    async def search(self, keyword: str) -> list[dict]:
        keyword = self._normalize_keyword(keyword)
        if not keyword:
            return []

        url = "https://music.163.com/api/search/get/web"
        params = {
            "s": keyword,
            "type": 1,
            "offset": 0,
            "limit": self.result_limit,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://music.163.com/",
        }
        data = await self._request_json("POST", url, data=params, headers=headers)
        if not isinstance(data, dict):
            return []

        result_data = data.get("result", {})
        if not isinstance(result_data, dict):
            return []

        songs = result_data.get("songs", [])
        if not isinstance(songs, list):
            return []

        results: list[dict] = []
        for song in songs[: self.result_limit]:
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


class QQProvider(MusicProvider):
    key = "qq"
    display_name = "QQ 音乐"

    def __init__(
        self,
        *,
        result_limit: int,
        request_json: MusicRequestFunc,
        normalize_keyword: NormalizeKeywordFunc,
    ) -> None:
        super().__init__(result_limit)
        self._request_json = request_json
        self._normalize_keyword = normalize_keyword

    async def search(self, keyword: str) -> list[dict]:
        keyword = self._normalize_keyword(keyword)
        if not keyword:
            return []

        url = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
        params = {
            "w": keyword,
            "format": "json",
            "p": 1,
            "n": self.result_limit,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://y.qq.com/",
        }
        data = await self._request_json("GET", url, params=params, headers=headers)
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
        for song in songs[: self.result_limit]:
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
                    "embed_url": f"https://i.y.qq.com/v8/playsong.html?songmid={song_mid}&type=0",
                }
            )
        return results


class YouTubeProvider(MusicProvider):
    key = "youtube"
    display_name = "YouTube"

    def __init__(
        self,
        *,
        result_limit: int,
        request_json: MusicRequestFunc,
        normalize_keyword: NormalizeKeywordFunc,
        endpoints: tuple[str, ...],
    ) -> None:
        super().__init__(result_limit)
        self._request_json = request_json
        self._normalize_keyword = normalize_keyword
        self._endpoints = endpoints

    async def search(self, keyword: str) -> list[dict]:
        keyword = self._normalize_keyword(keyword)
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
        for endpoint in self._endpoints:
            data = await self._request_json("GET", endpoint, params=params, headers=headers)
            if isinstance(data, list):
                break
            logger.debug(f"Invidious endpoint unavailable: {endpoint}")

        if not isinstance(data, list):
            return []

        results: list[dict] = []
        for video in data[: self.result_limit]:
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


class SpotifyProvider(MusicProvider):
    key = "spotify"
    display_name = "Spotify"

    def __init__(
        self,
        *,
        result_limit: int,
        normalize_keyword: NormalizeKeywordFunc,
        extract_track_id: ExtractSpotifyTrackIdFunc,
    ) -> None:
        super().__init__(result_limit)
        self._normalize_keyword = normalize_keyword
        self._extract_track_id = extract_track_id

    async def search(self, keyword: str) -> list[dict]:
        keyword = self._normalize_keyword(keyword)
        if not keyword:
            return []

        track_id = self._extract_track_id(keyword)
        if not track_id:
            return []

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


def build_music_providers(
    *,
    result_limit: int,
    request_json: MusicRequestFunc,
    normalize_keyword: NormalizeKeywordFunc,
    extract_spotify_track_id: ExtractSpotifyTrackIdFunc,
    invidious_endpoints: tuple[str, ...],
) -> dict[str, MusicProvider]:
    """构建所有音乐 provider 实例。"""
    providers: dict[str, MusicProvider] = {
        "netease": NeteaseProvider(
            result_limit=result_limit,
            request_json=request_json,
            normalize_keyword=normalize_keyword,
        ),
        "qq": QQProvider(
            result_limit=result_limit,
            request_json=request_json,
            normalize_keyword=normalize_keyword,
        ),
        "youtube": YouTubeProvider(
            result_limit=result_limit,
            request_json=request_json,
            normalize_keyword=normalize_keyword,
            endpoints=invidious_endpoints,
        ),
        "spotify": SpotifyProvider(
            result_limit=result_limit,
            normalize_keyword=normalize_keyword,
            extract_track_id=extract_spotify_track_id,
        ),
    }
    return providers


def get_music_provider_aliases() -> dict[str, str]:
    """平台别名映射。"""
    return {
        "netease": "netease",
        "163": "netease",
        "网易": "netease",
        "qq": "qq",
        "qqmusic": "qq",
        "腾讯": "qq",
        "youtube": "youtube",
        "yt": "youtube",
        "ytb": "youtube",
        "spotify": "spotify",
    }

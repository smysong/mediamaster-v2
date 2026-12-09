"""音乐搜索与歌词获取（多平台）。

各平台的公开搜索/歌词接口差异很大，这里按平台封装，统一返回结构：

    {
      "id":        平台内歌曲标识（传给洛雪脚本 musicUrl 用）,
      "title":     曲名,
      "artist":    歌手,
      "album":     专辑,
      "duration":  时长（毫秒）,
      "cover":     封面地址,
      "source":    平台键,
      "extra":     平台附加字段（songmid / media_mid 等）,
    }

平台支持情况（实测 2026-12）：
    wy 网易云 —— 搜索/歌词 均免登录可用
    tx QQ音乐  —— 搜索/歌词 均免登录可用
    kg 酷狗    —— 搜索/歌词 均免登录可用
    kw 酷我    —— 搜索/歌词 均免登录可用
    mg 咪咕    —— 搜索/歌词 均免登录可用（必须禁 HTTP/2，否则只回 301）
    qs 汽水    —— 搜索需登录 cookie（匿名被风控回空体）
"""

import json
import logging
import re
from datetime import datetime
from urllib.parse import quote, unquote

import requests


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 各平台搜索/歌词接口
WY_SEARCH = "https://music.163.com/api/search/get/web"
WY_LYRIC = "https://music.163.com/api/song/lyric"
TX_SEARCH = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
TX_LYRIC = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
KG_SEARCH = "http://mobilecdn.kugou.com/api/v3/search/song"
KG_LYRIC_SEARCH = "http://lyrics.kugou.com/search"
KG_LYRIC_DOWNLOAD = "http://lyrics.kugou.com/download"
KW_SEARCH = "https://search.kuwo.cn/r.s"
KW_LYRIC = "https://www.kuwo.cn/openapi/v1/www/lyric/getlyric"
MG_SEARCH = "https://app.u.nf.migu.cn/pc/resource/song/item/search/v1.0"
MG_LYRIC = "https://app.c.nf.migu.cn/MIGUM3.0/resource/song/by-songids/v2.0"
QS_SEARCH_ANDROID = "https://api.qishui.com/luna/search/track"
QS_TRACK = "https://api.qishui.com/luna/pc/track_v2"
QS_SEO_TRACK = "https://beta-luna.douyin.com/luna/h5/seo_track"

PLATFORM_LABELS = {
    "wy": "网易云",
    "tx": "QQ音乐",
    "kg": "酷狗",
    "kw": "酷我",
    "mg": "咪咕",
    "qs": "汽水",
}

# 平台键顺序（前端展示）
PLATFORM_ORDER = ["wy", "tx", "kg", "kw", "mg", "qs"]

# 搜索类型与网易云 type 参数（网易云原生支持四类搜索）
SEARCH_TYPES = ("song", "artist", "album", "playlist")
SEARCH_TYPE_LABELS = {
    "song": "歌曲",
    "artist": "歌手",
    "album": "专辑",
    "playlist": "歌单",
}
WY_TYPE_CODES = {"song": 1, "album": 10, "artist": 100, "playlist": 1000}

# 各平台搜索接口的返回条数上限（超过会直接返回空结果）
PLATFORM_MAX_LIMIT = {
    "wy": 100,
    "tx": 50,
    "kg": 30,
    "kw": 100,
    "mg": 20,
    "qs": 30,
}

# 平台返回里的字面量 Unicode 转义（如 \u0026）
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


class MusicSearchError(RuntimeError):
    """音乐搜索/歌词错误。"""


def _clean(text):
    """清理平台返回的 HTML 实体、字面量转义与空白。

    部分平台会返回字面量转义（如 ``\\u0026``、``\\n``），需要还原，
    否则前端会看到 ``白慕寒\\u0026李伯然`` 这样的乱码。
    """
    if not text:
        return ""
    text = str(text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    text = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\r\\n", " ").replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    return text.strip()


def _lax_json(text):
    """酷我旧接口返回单引号 JSON，转成标准 JSON。

    参考 CarMusic 的 laxJson 实现：逐字符扫描，字符串内的单引号原样保留。
    """
    out = []
    in_str = False
    quote_char = ""
    i = 0
    while i < len(text):
        char = text[i]
        if in_str:
            if char == "\\":
                out.append(char)
                if i + 1 < len(text):
                    out.append(text[i + 1])
                    i += 1
            elif char == quote_char:
                out.append('"')
                in_str = False
            elif char == '"':
                out.append('\\"')
            else:
                out.append(char)
        else:
            if char in ("'", '"'):
                in_str = True
                quote_char = char
                out.append('"')
            else:
                out.append(char)
        i += 1
    return "".join(out)


class MusicSearcher:
    """多平台音乐搜索与歌词。"""

    def __init__(self, config=None, timeout=20):
        self.config = config or {}
        self.timeout = timeout
        # 咪咕必须禁用 HTTP/2：ALPN 协商到 h2 后只回 57 字节 SETTINGS 帧就停发响应体
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
        })

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _get(self, url, referer="", headers=None, params=None):
        """GET 请求，统一错误处理。"""
        req_headers = {"User-Agent": UA}
        if referer:
            req_headers["Referer"] = referer
        if headers:
            req_headers.update(headers)
        try:
            resp = self._session.get(
                url, headers=req_headers, params=params, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise MusicSearchError(f"请求失败: {exc}") from exc
        if resp.status_code != 200:
            raise MusicSearchError(f"HTTP {resp.status_code}")
        return resp

    def _get_json(self, url, referer="", headers=None, params=None, lax=False):
        resp = self._get(url, referer, headers, params)
        text = resp.text
        if lax:
            text = _lax_json(text)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise MusicSearchError(f"响应不是有效 JSON: {exc}") from exc

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def search(self, source, keyword, limit=30, cookie=None, search_type="song"):
        """按平台搜索歌曲/歌手/专辑/歌单。

        Args:
            source: 平台键
            keyword: 关键词
            limit: 返回条数上限
            cookie: 汽水等需要登录态的平台使用
            search_type: song / artist / album / playlist

        Returns:
            统一结构列表，每项带 type 字段（见模块头部结构说明）
        """
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        search_type = (search_type or "song").strip().lower()
        if search_type not in SEARCH_TYPES:
            search_type = "song"
        # 平台接口有单次返回上限，超限会直接返回空列表，这里按平台裁剪
        limit = max(1, min(int(limit or 30), PLATFORM_MAX_LIMIT.get(source, 30)))

        handler = {
            "wy": self._search_wy,
            "tx": self._search_tx,
            "kg": self._search_kg,
            "kw": self._search_kw,
            "mg": self._search_mg,
            "qs": self._search_qs,
        }.get(source)
        if not handler:
            raise MusicSearchError(f"不支持的平台: {source}")

        typed_handler = {
            "wy": self._search_wy_typed,
            "tx": self._search_tx_typed,
            "kg": self._search_kg_typed,
        }.get(source)

        try:
            if search_type != "song" and typed_handler:
                items = typed_handler(keyword, limit, search_type)
            else:
                items = handler(keyword, limit, cookie)
                # 不支持原生类型搜索的平台，从歌曲结果聚合歌手/专辑；
                # 歌单无公开统一接口，返回空列表由前端提示。
                if search_type != "song":
                    items = self._derive_typed_items(items, search_type, keyword)
        except MusicSearchError:
            raise
        except Exception as exc:  # 平台结构差异大，兜底成统一错误
            logging.warning(f"平台 {source} 搜索失败: {exc}")
            raise MusicSearchError(f"平台 {source} 搜索失败: {exc}") from exc

        for item in items:
            item.setdefault("type", search_type)
        return items[:limit]

    def search_all(self, source, keyword, limit=50, cookie=None):
        """综合搜索：歌曲 + 歌手 + 专辑 + 歌单。

        网易云/QQ/酷狗原生支持四类；酷我/咪咕无原生类型接口，
        歌手与专辑由歌曲结果聚合，歌单不可用。
        """
        songs = self.search(source, keyword, limit=limit, cookie=cookie, search_type="song")
        items = list(songs)
        if source in ("wy", "tx", "kg"):
            for kind in ("artist", "album", "playlist"):
                items += self.search(
                    source, keyword, limit=min(limit, 30), cookie=cookie, search_type=kind
                )
        else:
            items += self._derive_typed_items(songs, "artist", keyword)
            items += self._derive_typed_items(songs, "album", keyword)
        return items

    # ------------------------------------------------------------------
    # 详情（专辑 / 歌单 / 歌手）
    # ------------------------------------------------------------------
    @staticmethod
    def _wy_song_item(item, source="wy"):
        """网易云歌曲结构 → 统一结构。"""
        album = item.get("album") or item.get("al") or {}
        artists = item.get("artists") or item.get("ar") or []
        return {
            "id": str(item.get("id") or ""),
            "title": _clean(item.get("name")),
            "artist": _clean("/".join(a.get("name", "") for a in artists)),
            "album": _clean(album.get("name")),
            "duration": int(item.get("duration") or 0),
            "cover": album.get("picUrl") or "",
            "source": source,
            "type": "song",
            "extra": {
                "songmid": str(item.get("id") or ""),
                "albumid": str(album.get("id") or ""),
                "publishTime": str(album.get("publishTime") or ""),
                "no": str(item.get("no") or ""),
                "disc": str(item.get("disc") or ""),
            },
        }

    def album_tracks(self, source, album_id="", album_name="", limit=100):
        """取专辑内歌曲。

        平台支持：
            wy —— 专辑接口需登录（-462），退化为「按专辑名搜索 + 专辑名过滤」
            tx —— fcg_v8_album_info_cp 返回 list 即专辑曲目
            kg —— mobilecdn /api/v3/album/song
            kw / mg / qs —— 退化为「按专辑名搜索 + 专辑名过滤」
        """
        if source == "tx" and album_id:
            tracks = self._tx_album_tracks(album_id, limit)
            if tracks:
                return tracks
        if source == "kg" and album_id:
            tracks = self._kg_album_tracks(album_id, limit)
            if tracks:
                return tracks
        if source == "wy" and album_id:
            try:
                payload = self._get_json(
                    f"https://music.163.com/api/v1/album/{album_id}",
                    referer="https://music.163.com/",
                )
                songs = payload.get("songs") or []
                if songs:
                    return [self._wy_song_item(song) for song in songs][:limit]
            except Exception as exc:
                logging.warning(f"获取网易云专辑歌曲失败，改用搜索兜底: {exc}")
        if album_name:
            try:
                songs = self.search(source, album_name, limit=limit, search_type="song")
            except Exception:
                return []
            exact = [
                song for song in songs
                if (song.get("album") or "") == album_name
            ]
            return exact or songs
        return []

    def playlist_tracks(self, source, playlist_id="", playlist_name="", limit=500):
        """取歌单内歌曲。

        平台支持：
            wy —— v3/playlist/detail 取全部曲目 ID + api/song/detail 批量补全
            tx —— fcg_ucc_getcdinfo_byids_cp（JSONP，disstid）
            kg —— /api/v3/special/song（specialid）
            kw / mg / qs —— 无公开歌单详情接口，返回空列表由前端提示。
        """
        if source == "tx" and playlist_id:
            return self._tx_playlist_tracks(playlist_id, limit)
        if source == "kg" and playlist_id:
            return self._kg_playlist_tracks(playlist_id, limit)
        if source != "wy" or not playlist_id:
            return []
        # v3 接口能拿到全部 trackIds，但 tracks 只有前 10 首，
        # 需要再用 api/song/detail 按 ID 批量补全曲目详情。
        track_ids = []
        inline_tracks = []
        try:
            payload = self._get_json(
                f"https://music.163.com/api/v3/playlist/detail?id={playlist_id}&n=1000&s=0",
                referer="https://music.163.com/",
            )
            playlist = payload.get("playlist") or {}
            track_ids = [str(t.get("id")) for t in playlist.get("trackIds") or [] if t.get("id")]
            inline_tracks = playlist.get("tracks") or []
        except Exception as exc:
            logging.warning(f"获取网易云歌单曲目 ID 失败: {exc}")

        if not track_ids:
            # 兜底：旧接口只返回前 10 首
            try:
                payload = self._get_json(
                    f"https://music.163.com/api/playlist/detail?id={playlist_id}",
                    referer="https://music.163.com/",
                )
            except Exception as exc:
                logging.warning(f"获取网易云歌单歌曲失败: {exc}")
                return []
            result = payload.get("result") or payload.get("playlist") or {}
            return [self._wy_song_item(song) for song in (result.get("tracks") or [])][:limit]

        out = []
        for i in range(0, len(track_ids), 50):
            batch = track_ids[i:i + 50]
            try:
                resp = self._session.post(
                    "https://music.163.com/api/song/detail",
                    data={"ids": json.dumps(batch)},
                    headers={"User-Agent": UA, "Referer": "https://music.163.com/"},
                    timeout=self.timeout,
                )
                songs = resp.json().get("songs") or []
            except Exception as exc:
                logging.warning(f"批量获取网易云歌单曲目失败: {exc}")
                break
            for song in songs:
                out.append(self._wy_song_item(song))
            if len(out) >= limit:
                break
        if not out:
            out = [self._wy_song_item(song) for song in inline_tracks]
        return out[:limit]

    def artist_detail(self, source, artist_id="", artist_name="", limit=200):
        """取歌手详情：专辑列表 + 歌曲列表。

        网易云原生接口只返回热门 50 首，这里会继续拉取该歌手的全部专辑，
        把专辑曲目聚合去重后补全，保证能看到歌手的完整曲库（默认上限 200）。
        """
        albums = []
        songs = []
        seen = set()

        def add_song(item):
            if len(songs) >= limit:
                return False
            key = str(item.get("id") or "") or (
                (item.get("title") or "") + "|" + (item.get("album") or "")
            )
            if key in seen:
                return False
            seen.add(key)
            songs.append(item)
            return True

        if source == "wy":
            if not artist_id and artist_name:
                try:
                    found = self.search(source, artist_name, limit=5, search_type="artist")
                except Exception:
                    found = []
                if found:
                    artist_id = found[0].get("id") or ""
            if artist_id:
                album_ids = []
                try:
                    payload = self._get_json(
                        f"https://music.163.com/api/artist/albums/{artist_id}?limit=100&offset=0",
                        referer="https://music.163.com/",
                    )
                    for item in payload.get("hotAlbums") or []:
                        album_id = str(item.get("id") or "")
                        if album_id:
                            album_ids.append(album_id)
                        albums.append({
                            "id": album_id,
                            "title": _clean(item.get("name")),
                            "artist": artist_name or "",
                            "album": _clean(item.get("name")),
                            "cover": item.get("picUrl") or "",
                            "duration": 0,
                            "source": source,
                            "type": "album",
                            "extra": {"albumId": album_id},
                        })
                except Exception as exc:
                    logging.warning(f"获取网易云歌手专辑失败: {exc}")

                # 全量歌曲：v1 接口支持分页（热门 50 首的旧接口不够用）
                offset = 0
                page_size = min(100, max(1, limit))
                while len(songs) < limit:
                    try:
                        payload = self._get_json(
                            "https://music.163.com/api/v1/artist/songs"
                            f"?id={artist_id}&offset={offset}&limit={page_size}",
                            referer="https://music.163.com/",
                        )
                    except Exception as exc:
                        logging.warning(f"获取网易云歌手歌曲失败: {exc}")
                        break
                    batch = payload.get("songs") or []
                    if not batch:
                        break
                    for song in batch:
                        add_song(self._wy_song_item(song))
                    offset += len(batch)
                    if len(batch) < page_size:
                        break

                # v1 接口不可用时，退回热门歌曲 + 专辑曲目聚合
                if not songs:
                    try:
                        payload = self._get_json(
                            f"https://music.163.com/api/artist/{artist_id}",
                            referer="https://music.163.com/",
                        )
                        for song in payload.get("hotSongs") or []:
                            add_song(self._wy_song_item(song))
                    except Exception as exc:
                        logging.warning(f"获取网易云歌手热门歌曲失败: {exc}")

                    if album_ids and len(songs) < limit:
                        try:
                            from concurrent.futures import ThreadPoolExecutor, as_completed
                            with ThreadPoolExecutor(max_workers=6) as pool:
                                futures = [pool.submit(self._wy_album_songs, aid) for aid in album_ids]
                                for future in as_completed(futures):
                                    for raw in future.result() or []:
                                        add_song(self._wy_song_item(raw))
                                        if len(songs) >= limit:
                                            break
                                    if len(songs) >= limit:
                                        break
                        except Exception as exc:
                            logging.warning(f"聚合网易云歌手专辑曲目失败: {exc}")

        if source == "kg" and artist_id:
            # 歌手歌曲：分页拉取
            page = 1
            page_size = min(50, max(1, limit))
            while len(songs) < limit:
                try:
                    payload = self._get_json(
                        "http://mobilecdn.kugou.com/api/v3/singer/song",
                        referer="https://www.kugou.com/",
                        params={"singerid": artist_id, "page": page,
                                "pagesize": page_size, "version": "",
                                "ordering": "desc", "format": "json"},
                    )
                except Exception as exc:
                    logging.warning(f"获取酷狗歌手歌曲失败: {exc}")
                    break
                rows = (payload.get("data") or {}).get("info") or []
                if not rows:
                    break
                for item in rows:
                    song = self._kg_song_item(item)
                    if song:
                        add_song(song)
                if len(rows) < page_size:
                    break
                page += 1
            # 歌手专辑
            try:
                payload = self._get_json(
                    "http://mobilecdn.kugou.com/api/v3/singer/album",
                    referer="https://www.kugou.com/",
                    params={"singerid": artist_id, "page": 1,
                            "pagesize": min(limit, 50), "version": "",
                            "ordering": "desc", "format": "json"},
                )
                for item in (payload.get("data") or {}).get("info") or []:
                    album_id = str(item.get("albumid") or "")
                    if not album_id:
                        continue
                    albums.append({
                        "id": album_id,
                        "title": _clean(item.get("albumname")),
                        "artist": _clean(item.get("singername")) or artist_name,
                        "album": _clean(item.get("albumname")),
                        "cover": (item.get("imgurl") or "").replace("{size}", "500"),
                        "duration": 0,
                        "source": source,
                        "type": "album",
                        "extra": {"albumId": album_id},
                    })
            except Exception as exc:
                logging.warning(f"获取酷狗歌手专辑失败: {exc}")

        if not songs and artist_name:
            try:
                songs = self.search(source, artist_name, limit=limit, search_type="song")
            except Exception:
                songs = []
        if not albums and artist_name:
            try:
                albums = self.search(source, artist_name, limit=limit, search_type="album")
            except Exception:
                albums = []
        return {"artist": artist_name, "albums": albums, "songs": songs}

    def _wy_album_songs(self, album_id):
        """并发拉取网易云专辑曲目（使用独立连接，避免共享 Session 的线程问题）。"""
        try:
            resp = requests.get(
                f"https://music.163.com/api/v1/album/{album_id}",
                headers={"User-Agent": UA, "Referer": "https://music.163.com/"},
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                return resp.json().get("songs") or []
        except Exception:
            pass
        return []

    # ------------------------------------------------------------------
    # 平台详情实现
    # ------------------------------------------------------------------
    def _tx_album_tracks(self, album_mid, limit=100):
        """QQ 音乐专辑曲目（fcg_v8_album_info_cp 的 list 字段）。"""
        try:
            payload = self._get_json(
                "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg",
                referer="https://y.qq.com/",
                params={"albummid": album_mid, "format": "json"},
            )
        except Exception as exc:
            logging.warning(f"获取QQ音乐专辑歌曲失败: {exc}")
            return []
        rows = (payload.get("data") or {}).get("list") or []
        out = []
        for item in rows:
            songmid = item.get("songmid") or ""
            if not songmid:
                continue
            media_mid = item.get("strMediaMid") or item.get("media_mid") or songmid
            singers = item.get("singer") or []
            if isinstance(singers, dict):
                singers = [singers]
            out.append({
                "id": media_mid,
                "title": _clean(item.get("songname")),
                "artist": _clean("/".join(s.get("name", "") for s in singers)),
                "album": _clean(item.get("albumname")),
                "duration": int(item.get("interval") or 0) * 1000,
                "cover": f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg",
                "source": "tx",
                "type": "song",
                "extra": {
                    "songmid": songmid,
                    "strMediaMid": media_mid,
                    "albummid": album_mid,
                    "albumid": str(item.get("albumid") or ""),
                    "cdIdx": str(item.get("cdIdx") or ""),
                    "pubtime": str(item.get("pubtime") or ""),
                },
            })
        return out[:limit]

    def _kg_album_tracks(self, album_id, limit=100):
        """酷狗专辑曲目。"""
        try:
            payload = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/album/song",
                referer="https://www.kugou.com/",
                params={
                    "albumid": album_id, "page": 1, "pagesize": limit,
                    "format": "json", "showtype": 1,
                },
            )
        except Exception as exc:
            logging.warning(f"获取酷狗专辑歌曲失败: {exc}")
            return []
        rows = (payload.get("data") or {}).get("info") or []
        return [row for row in (self._kg_song_item(item) for item in rows) if row][:limit]


    def _tx_playlist_tracks(self, disstid, limit=100):
        """QQ 音乐歌单曲目（fcg_ucc_getcdinfo_byids_cp，JSONP 返回）。"""
        try:
            resp = self._get(
                "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
                referer="https://y.qq.com/",
                params={"type": 1, "json": 1, "utf8": 1, "onlysong": 0,
                        "disstid": disstid, "loginUin": 0},
            )
        except Exception as exc:
            logging.warning(f"获取QQ音乐歌单歌曲失败: {exc}")
            return []
        match = re.search(r"jsonCallback\((.*)\)\s*$", resp.text, re.S)
        if not match:
            return []
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            return []
        cdlist = payload.get("cdlist") or []
        rows = (cdlist[0].get("songlist") or []) if cdlist else []
        out = []
        for item in rows:
            songmid = item.get("songmid") or ""
            if not songmid:
                continue
            media_mid = item.get("strMediaMid") or songmid
            singers = item.get("singer") or []
            if isinstance(singers, dict):
                singers = [singers]
            album_mid = item.get("albummid") or ""
            out.append({
                "id": media_mid,
                "title": _clean(item.get("songname")),
                "artist": _clean("/".join(s.get("name", "") for s in singers)),
                "album": _clean(item.get("albumname")),
                "duration": int(item.get("interval") or 0) * 1000,
                "cover": (f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
                          if album_mid else ""),
                "source": "tx",
                "type": "song",
                "extra": {
                    "songmid": songmid,
                    "strMediaMid": media_mid,
                    "albummid": album_mid,
                    "albumid": str(item.get("albumid") or ""),
                    "cdIdx": str(item.get("cdIdx") or ""),
                    "pubtime": str(item.get("pubtime") or ""),
                },
            })
        return out[:limit]

    def _kg_playlist_tracks(self, special_id, limit=100):
        """酷狗歌单（special）曲目，字段与专辑曲目接口一致。"""
        try:
            payload = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/special/song",
                referer="https://www.kugou.com/",
                params={"specialid": special_id, "page": 1, "pagesize": min(limit, 200),
                        "version": "", "format": "json"},
            )
        except Exception as exc:
            logging.warning(f"获取酷狗歌单歌曲失败: {exc}")
            return []
        rows = (payload.get("data") or {}).get("info") or []
        return [row for row in (self._kg_song_item(item) for item in rows) if row][:limit]

    def _kg_song_item(self, item):
        """酷狗歌曲行（专辑/歌单/歌手曲目接口共用结构）转统一结构。"""
        file_hash = item.get("hash") or item.get("sqhash") or ""
        if not file_hash:
            return None
        trans = item.get("trans_param") or {}
        cover = (trans.get("union_cover") or "").replace("{size}", "500")
        if not cover:
            cover = (item.get("imgurl") or "").replace("{size}", "500")
        title = _clean(item.get("songname") or item.get("name"))
        artist = _clean(item.get("singername") or item.get("singer"))
        if not title:
            # 部分接口的曲名/歌手合并在 filename（"歌手 - 曲名"）里
            filename = _clean(item.get("filename"))
            if " - " in filename:
                artist_part, title_part = filename.split(" - ", 1)
                title = title_part
                if not artist:
                    artist = artist_part
            else:
                title = filename
        return {
            "id": file_hash,
            "title": title,
            "artist": artist,
            "album": _clean(item.get("album_name") or item.get("albumname")),
            "duration": int(item.get("duration") or 0) * 1000,
            "cover": cover,
            "source": "kg",
            "type": "song",
            "extra": {
                "hash": file_hash,
                "albumid": str(item.get("album_id") or ""),
                "album_audio_id": str(item.get("album_audio_id") or ""),
            },
        }

    def _search_wy_typed(self, keyword, limit, search_type):
        """网易云原生歌手/专辑/歌单搜索。"""
        params = {
            "csrf_token": "",
            "s": keyword,
            "type": WY_TYPE_CODES[search_type],
            "offset": 0,
            "limit": limit,
            "total": "true",
        }
        payload = self._get_json(WY_SEARCH, referer="https://music.163.com/", params=params)
        result = payload.get("result") or {}
        out = []
        if search_type == "artist":
            for item in result.get("artists") or []:
                out.append({
                    "id": str(item.get("id") or ""),
                    "title": _clean(item.get("name")),
                    "artist": _clean(item.get("name")),
                    "album": "歌手",
                    "duration": 0,
                    "cover": item.get("picUrl") or "",
                    "source": "wy",
                    "extra": {"artistId": str(item.get("id") or "")},
                })
        elif search_type == "album":
            for item in result.get("albums") or []:
                artists = item.get("artists") or []
                out.append({
                    "id": str(item.get("id") or ""),
                    "title": _clean(item.get("name")),
                    "artist": _clean("/".join(a.get("name", "") for a in artists)),
                    "album": _clean(item.get("name")),
                    "duration": 0,
                    "cover": item.get("picUrl") or "",
                    "source": "wy",
                    "extra": {"albumId": str(item.get("id") or "")},
                })
        elif search_type == "playlist":
            for item in result.get("playlists") or []:
                creator = item.get("creator") or {}
                out.append({
                    "id": str(item.get("id") or ""),
                    "title": _clean(item.get("name")),
                    "artist": _clean(creator.get("nickname")),
                    "album": f"歌单 · {item.get('trackCount') or 0} 首",
                    "duration": 0,
                    "cover": item.get("coverImgUrl") or "",
                    "source": "wy",
                    "extra": {"playlistId": str(item.get("id") or "")},
                })
        return out

    def _tx_musicu_search(self, keyword, limit, musicu_type):
        """QQ 音乐 musicu 搜索接口，返回 body 节点。

        musicu_type：1 歌手、2 专辑、3 歌单。
        """
        body = {
            "req_1": {
                "module": "music.search.SearchCgiService",
                "method": "DoSearchForQQMusicDesktop",
                "param": {
                    "remoteplace": "txt.mqq.all",
                    "search_type": musicu_type,
                    "query": keyword,
                    "page_num": 1,
                    "num_per_page": max(1, min(limit, 30)),
                },
            }
        }
        try:
            resp = self._session.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                params={"format": "json"},
                data=json.dumps(body),
                headers={
                    "User-Agent": UA,
                    "Referer": "https://y.qq.com/",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise MusicSearchError(f"请求失败: {exc}") from exc
        if resp.status_code != 200:
            raise MusicSearchError(f"HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise MusicSearchError(f"响应不是有效 JSON: {exc}") from exc
        return ((payload.get("req_1") or {}).get("data") or {}).get("body") or {}

    def _search_tx_typed(self, keyword, limit, search_type):
        """QQ 音乐原生歌手/专辑/歌单搜索。"""
        if search_type == "artist":
            body = self._tx_musicu_search(keyword, limit, 1)
            out = []
            for item in (body.get("singer") or {}).get("list") or []:
                singer_mid = item.get("singerMID") or ""
                if not singer_mid:
                    continue
                name = _clean(item.get("singerName"))
                out.append({
                    "id": singer_mid,
                    "title": name,
                    "artist": name,
                    "album": "歌手",
                    "duration": 0,
                    "cover": item.get("singerPic") or "",
                    "source": "tx",
                    "type": "artist",
                    "extra": {"artistId": singer_mid},
                })
            return out
        if search_type == "playlist":
            body = self._tx_musicu_search(keyword, limit, 3)
            out = []
            for item in (body.get("songlist") or {}).get("list") or []:
                diss_id = str(item.get("dissid") or "")
                if not diss_id:
                    continue
                creator = item.get("creator") or {}
                out.append({
                    "id": diss_id,
                    "title": _clean(item.get("dissname")),
                    "artist": _clean(creator.get("name")),
                    "album": f"歌单 · {item.get('song_count') or 0} 首",
                    "duration": 0,
                    "cover": item.get("imgurl") or "",
                    "source": "tx",
                    "type": "playlist",
                    "extra": {"playlistId": diss_id},
                })
            return out
        if search_type == "album":
            params = {
                "format": "json",
                "p": 1,
                "perpage": limit,
                "n": limit,
                "search_status": 1,
                "new_download": 0,
                "aggr_require": 0,
                "w": keyword,
                "t": 8,
            }
            payload = self._get_json(TX_SEARCH, referer="https://y.qq.com/", params=params)
            data = payload.get("data") or {}
            rows = (data.get("album") or {}).get("list") or []
            out = []
            for item in rows:
                album_mid = item.get("albumMID") or ""
                if not album_mid:
                    continue
                out.append({
                    "id": str(item.get("albumID") or album_mid),
                    "title": _clean(item.get("albumName")),
                    "artist": _clean(item.get("singerName")),
                    "album": _clean(item.get("albumName")),
                    "duration": 0,
                    "cover": item.get("albumPic") or "",
                    "source": "tx",
                    "type": "album",
                    "extra": {"albumId": album_mid},
                })
            return out
        songs = self._search_tx(keyword, limit)
        return self._derive_typed_items(songs, search_type, keyword)

    def _search_kg_typed(self, keyword, limit, search_type):
        """酷狗原生歌手/专辑/歌单搜索。"""
        if search_type == "artist":
            payload = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/search/singer",
                referer="https://www.kugou.com/",
                params={"keyword": keyword, "page": 1, "pagesize": limit,
                        "version": "", "filter": 0, "format": "json"},
            )
            rows = payload.get("data") or []
            out = []
            if isinstance(rows, dict):
                rows = rows.get("info") or []
            for item in rows:
                singer_id = item.get("singerid") or ""
                if not singer_id:
                    continue
                name = _clean(item.get("singername"))
                out.append({
                    "id": str(singer_id),
                    "title": name,
                    "artist": name,
                    "album": "歌手",
                    "duration": 0,
                    "cover": (item.get("imgurl") or item.get("avatar") or "").replace("{size}", "500"),
                    "source": "kg",
                    "type": "artist",
                    "extra": {"artistId": str(singer_id)},
                })
            return out
        if search_type == "playlist":
            payload = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/search/special",
                referer="https://www.kugou.com/",
                params={"keyword": keyword, "page": 1, "pagesize": limit,
                        "version": "", "format": "json"},
            )
            rows = (payload.get("data") or {}).get("info") or []
            out = []
            for item in rows:
                special_id = item.get("specialid") or ""
                if not special_id:
                    continue
                out.append({
                    "id": str(special_id),
                    "title": _clean(item.get("specialname")),
                    "artist": _clean(item.get("singername") or item.get("nickname")),
                    "album": f"歌单 · {item.get('songcount') or 0} 首",
                    "duration": 0,
                    "cover": (item.get("imgurl") or "").replace("{size}", "500"),
                    "source": "kg",
                    "type": "playlist",
                    "extra": {"playlistId": str(special_id)},
                })
            return out
        if search_type == "album":
            params = {
                "format": "json",
                "keyword": keyword,
                "page": 1,
                "pagesize": limit,
                "showtype": 1,
            }
            payload = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/search/album",
                referer="https://www.kugou.com/",
                params=params,
            )
            rows = (payload.get("data") or {}).get("info") or []
            out = []
            for item in rows:
                album_id = item.get("albumid") or ""
                if not album_id:
                    continue
                cover = (item.get("imgurl") or "").replace("{size}", "500")
                out.append({
                    "id": str(album_id),
                    "title": _clean(item.get("albumname")),
                    "artist": _clean(item.get("singername")),
                    "album": _clean(item.get("albumname")),
                    "duration": 0,
                    "cover": cover,
                    "source": "kg",
                    "type": "album",
                    "extra": {"albumId": str(album_id)},
                })
            return out
        songs = self._search_kg(keyword, limit)
        return self._derive_typed_items(songs, search_type, keyword)

    @staticmethod
    def _derive_typed_items(items, search_type, keyword):
        """从歌曲结果聚合歌手/专辑，供不支持原生类型搜索的平台使用。"""
        if search_type == "playlist":
            return []
        seen = set()
        out = []
        for song in items or []:
            raw = song.get("artist") if search_type == "artist" else song.get("album")
            for name in str(raw or "").split("/"):
                name = _clean(name)
                if not name or name in seen:
                    continue
                seen.add(name)
                out.append({
                    "id": name,
                    "title": name,
                    "artist": name if search_type == "artist" else (song.get("artist") or ""),
                    "album": "歌手" if search_type == "artist" else "专辑",
                    "duration": 0,
                    "cover": song.get("cover") or "",
                    "source": song.get("source") or "",
                    "extra": {"derived_from": song.get("id") or ""},
                })
        return out

    def _search_wy(self, keyword, limit, cookie=None):
        params = {
            "csrf_token": "",
            "s": keyword,
            "type": 1,
            "offset": 0,
            "limit": limit,
            "total": "true",
        }
        payload = self._get_json(WY_SEARCH, referer="https://music.163.com/", params=params)
        songs = (payload.get("result") or {}).get("songs") or []
        out = []
        for item in songs:
            album = item.get("album") or {}
            artists = item.get("artists") or []
            out.append({
                "id": str(item.get("id") or ""),
                "title": _clean(item.get("name")),
                "artist": _clean("/".join(a.get("name", "") for a in artists)),
                "album": _clean(album.get("name")),
                "duration": int(item.get("duration") or 0),
                "cover": album.get("picUrl") or "",
                "source": "wy",
                "extra": {
                    "songmid": str(item.get("id") or ""),
                    "albumid": str(album.get("id") or ""),
                    "publishTime": str(album.get("publishTime") or ""),
                },
            })
        # 搜索接口的 album 只有 picId、没有 picUrl（实测整页无封面），批量详情补齐
        missing = [s["id"] for s in out if not s["cover"]]
        if missing:
            covers = self._wy_covers(missing)
            for song in out:
                if not song["cover"]:
                    song["cover"] = covers.get(song["id"], "")
        return out

    def _wy_covers(self, song_ids):
        """网易云批量歌曲详情取封面（一次请求补齐整页）。"""
        try:
            payload = self._get_json(
                "https://music.163.com/api/song/detail",
                referer="https://music.163.com/",
                params={"ids": "[" + ",".join(song_ids) + "]"},
            )
        except MusicSearchError:
            return {}
        covers = {}
        for item in payload.get("songs") or []:
            album = item.get("album") or {}
            cover = album.get("picUrl") or ""
            if cover and album.get("picId"):
                covers[str(item.get("id") or "")] = cover
        return covers

    def _search_tx(self, keyword, limit, cookie=None):
        params = {
            "format": "json",
            "p": 1,
            "perpage": limit,
            "n": limit,
            "search_status": 1,
            "new_download": 0,
            "aggr_require": 0,
            "w": keyword,
        }
        payload = self._get_json(TX_SEARCH, referer="https://y.qq.com/", params=params)
        songs = ((payload.get("data") or {}).get("song") or {}).get("list") or []
        out = []
        for item in songs:
            songmid = item.get("songmid") or ""
            if not songmid:
                continue
            singers = item.get("singer") or []
            album_mid = item.get("albummid") or ""
            cover = ""
            if album_mid:
                cover = f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
            # 洛雪脚本取 hash → songmid → id，QQ 需传 media_mid 才能拿到真实地址
            media_mid = item.get("media_mid") or item.get("strMediaMid") or songmid
            out.append({
                "id": media_mid,
                "title": _clean(item.get("songname")),
                "artist": _clean("/".join(s.get("name", "") for s in singers)),
                "album": _clean(item.get("albumname")),
                "duration": int(item.get("interval") or 0) * 1000,
                "cover": cover,
                "source": "tx",
                "extra": {
                    "songmid": songmid,
                    "strMediaMid": media_mid,
                    "albummid": album_mid,
                    "albumid": str(item.get("albumid") or ""),
                    "cdIdx": str(item.get("cdIdx") or ""),
                    "pubtime": str(item.get("pubtime") or ""),
                },
            })
        return out

    def _search_kg(self, keyword, limit, cookie=None):
        params = {
            "format": "json",
            "keyword": keyword,
            "page": 1,
            "pagesize": limit,
            "showtype": 1,
        }
        payload = self._get_json(KG_SEARCH, referer="https://www.kugou.com/", params=params)
        rows = (payload.get("data") or {}).get("info") or []
        out = []
        for item in rows:
            file_hash = item.get("hash") or ""
            if not file_hash:
                continue
            trans = item.get("trans_param") or {}
            cover = (trans.get("union_cover") or "").replace("{size}", "500")
            out.append({
                "id": file_hash,
                "title": _clean(item.get("songname")),
                # 酷狗用 、 分隔多位歌手，统一成 "/" 便于按分隔符拆分
                "artist": _clean(item.get("singername")).replace("、", "/"),
                "album": _clean(item.get("album_name") or item.get("albumname")),
                "duration": int(item.get("duration") or 0) * 1000,
                "cover": cover,
                "source": "kg",
                "extra": {
                    "hash": file_hash,
                    "albumid": str(item.get("album_id") or ""),
                    "album_audio_id": str(item.get("album_audio_id") or ""),
                },
            })
        return out

    def _search_kw(self, keyword, limit, cookie=None):
        # vipver=1 必须带上：不带时带括号副标题的曲名会被当严格短语匹配，结果极少
        params = {
            "all": keyword,
            "ft": "music",
            "itemset": "web_2013",
            "client": "kt",
            "pn": 0,
            "rn": limit,
            "rformat": "json",
            "encoding": "utf8",
            "vipver": 1,
        }
        payload = self._get_json(KW_SEARCH, referer="https://www.kuwo.cn/", params=params, lax=True)
        rows = payload.get("abslist") or []
        out = []
        for item in rows:
            music_rid = item.get("MUSICRID") or ""
            rid = music_rid.replace("MUSIC_", "")
            if not rid:
                continue
            cover = item.get("web_albumpic_short") or item.get("web_artistpic_short") or ""
            if cover and not cover.startswith("http"):
                cover = f"https://img4.kuwo.cn/star/albumcover/{cover.replace('120/', '500/').lstrip('/')}"
            elif cover.startswith("http://"):
                cover = "https://" + cover[len("http://"):]
            out.append({
                "id": rid,
                "title": _clean(item.get("SONGNAME")),
                # 酷我用 & 分隔多位歌手（如 "卢冠廷\&莫文蔚"），统一成 "/" 便于按分隔符拆分
                "artist": _clean(item.get("ARTIST")).replace("&", "/"),
                "album": _clean(item.get("ALBUM")),
                "duration": int(item.get("DURATION") or 0) * 1000,
                "cover": cover,
                "source": "kw",
                "extra": {
                    "musicrid": music_rid,
                    "albumid": str(item.get("ALBUMID") or ""),
                    "albumartist": _clean(
                        (item.get("AARTIST") or item.get("ARTIST") or "").replace("###", "/")
                    ),
                },
            })
        return out

    def _search_mg(self, keyword, limit, cookie=None):
        params = {
            "text": keyword,
            "pageNo": 1,
            "pageSize": min(limit, 20),  # 咪咕接口 pageSize 上限 20
        }
        resp = self._get(MG_SEARCH, referer="https://music.migu.cn/", params=params)
        try:
            rows = json.loads(resp.text)
        except ValueError as exc:
            raise MusicSearchError(f"咪咕响应不是有效 JSON: {exc}") from exc
        if not isinstance(rows, list):
            return []
        out = []
        for item in rows:
            song_id = str(item.get("songId") or "")
            if not song_id:
                continue
            singers = item.get("singerList") or []
            cover = item.get("img3") or item.get("img2") or item.get("img1") or ""
            if cover and not cover.startswith("http"):
                cover = "https://d.musicapp.migu.cn" + (cover if cover.startswith("/") else "/" + cover)
            out.append({
                "id": song_id,
                "title": _clean(item.get("songName")),
                "artist": _clean("/".join(s.get("name", "") for s in singers)),
                "album": _clean(item.get("album")),
                "duration": int(item.get("duration") or 0) * 1000,
                "cover": cover,
                "source": "mg",
                "extra": {
                    "songId": song_id,
                    "copyrightId": item.get("copyrightId") or "",
                    "albumId": str(item.get("albumId") or ""),
                },
            })
        return out

    def _search_qs(self, keyword, limit, cookie=None):
        """汽水搜索：匿名会被风控回空体，必须带登录 cookie。"""
        if not cookie:
            raise MusicSearchError("汽水音乐搜索需要登录 cookie（匿名访问被风控拦截）")

        params = {
            "device_platform": "android",
            "os": "android",
            "ssmix": "a",
            "channel": "xiaomi_8478_64",
            "aid": "8478",
            "app_name": "luna",
            "version_code": "100198030",
            "version_name": "19.8.0",
            "resolution": "1080*1920",
            "dpi": "480",
            "device_type": "ABR-AL80",
            "device_brand": "HUAWEI",
            "language": "zh",
            "os_api": "35",
            "os_version": "15",
            "ac": "wifi",
            "device_model": "ABR-AL80",
            "package": "com.luna.music",
            "charge": "0",
            "q": keyword,
            "cursor": "0",
            "count": str(min(limit, 30)),
        }
        payload = self._get_json(
            QS_SEARCH_ANDROID,
            referer="https://www.qishui.com/",
            headers={"Cookie": cookie},
            params=params,
        )
        data = payload.get("data") or {}
        rows = data.get("songs") or data.get("list") or []
        if isinstance(rows, dict):
            rows = rows.get("list") or []
        out = []
        for item in rows:
            track_id = str(
                item.get("track_id") or item.get("id") or item.get("trackId") or ""
            )
            if not track_id:
                continue
            artist = item.get("artist") or item.get("singer") or ""
            if isinstance(artist, list):
                artist = "/".join(a.get("name", "") for a in artist if isinstance(a, dict))
            out.append({
                "id": track_id,
                "title": _clean(item.get("title") or item.get("name")),
                "artist": _clean(artist),
                "album": _clean(item.get("album") if isinstance(item.get("album"), str) else ""),
                "duration": int(item.get("duration") or 0),
                "cover": item.get("cover_url") or item.get("cover") or "",
                "source": "qs",
                "extra": {"track_id": track_id},
            })
        return out

    # ------------------------------------------------------------------
    # 歌词
    # ------------------------------------------------------------------
    def lyric(self, source, song):
        """取歌词（LRC 文本）。取不到返回空串。"""
        song = song or {}
        handlers = {
            "wy": self._lyric_wy,
            "tx": self._lyric_tx,
            "kg": self._lyric_kg,
            "kw": self._lyric_kw,
            "mg": self._lyric_mg,
            "qs": self._lyric_qs,
        }
        handler = handlers.get(source)
        if not handler:
            return ""
        try:
            return handler(song) or ""
        except Exception as exc:
            logging.warning(f"平台 {source} 歌词获取失败: {exc}")
            return ""

    @staticmethod
    def _has_timed_line(lrc):
        """判断是否含时间戳歌词行。"""
        if not lrc:
            return False
        pattern = re.compile(r"^\[\d{1,2}:\d{2}(?:[.:,]\d{1,3})?]")
        return any(pattern.match(line.strip()) for line in lrc.splitlines())

    def _lyric_wy(self, song):
        song_id = song.get("id") or (song.get("extra") or {}).get("songmid")
        if not song_id:
            return ""
        payload = self._get_json(
            WY_LYRIC,
            referer="https://music.163.com/",
            params={"id": song_id, "lv": 1, "kv": 1, "tv": -1},
        )
        main = ((payload.get("lrc") or {}).get("lyric") or "").strip()
        trans = ((payload.get("tlyric") or {}).get("lyric") or "").strip()
        if trans and self._has_timed_line(trans):
            main = f"{main}\n{trans}" if main else trans
        return main

    def _lyric_tx(self, song):
        extra = song.get("extra") or {}
        songmid = extra.get("songmid") or song.get("id")
        if not songmid:
            return ""
        params = {
            "songmid": songmid,
            "format": "json",
            "nobase64": 1,
            "g_tk": 56076991,
            "loginUin": 0,
            "hostUin": 0,
            "inCharset": "utf8",
            "outCharset": "utf-8",
            "notice": 0,
            "platform": "yqq.json",
            "needNewCode": 0,
        }
        payload = self._get_json(TX_LYRIC, referer="https://y.qq.com/", params=params)
        main = payload.get("lyric") or ""
        trans = payload.get("trans") or ""
        parts = [p for p in (main, trans) if p and self._has_timed_line(p)]
        return "\n".join(parts)

    def _lyric_kg(self, song):
        """酷狗歌词：先检索候选，再下载 LRC 明文（缺 fmt=lrc 会返回加密 krc）。"""
        extra = song.get("extra") or {}
        raw_hash = extra.get("hash") or song.get("id") or ""
        file_hash = raw_hash if re.fullmatch(r"[0-9a-fA-F]{32}", raw_hash or "") else ""
        keyword = " - ".join(
            p for p in (song.get("artist"), song.get("title")) if p
        )
        if not keyword:
            return ""
        params = {
            "ver": 1,
            "man": "yes",
            "client": "pc",
            "keyword": keyword,
            "hash": file_hash,
            "timelen": int((song.get("duration") or 0)),
        }
        payload = self._get_json(
            KG_LYRIC_SEARCH, referer="https://www.kugou.com/", params=params
        )
        candidates = payload.get("candidates") or []
        if not candidates:
            return ""
        first = candidates[0]
        download_params = {
            "ver": 1,
            "client": "pc",
            "id": first.get("id") or "",
            "accesskey": first.get("accesskey") or "",
            "fmt": "lrc",
            "charset": "utf8",
        }
        detail = self._get_json(
            KG_LYRIC_DOWNLOAD, referer="https://www.kugou.com/", params=download_params
        )
        content = detail.get("content") or ""
        if not content and isinstance(detail.get("result"), dict):
            content = detail["result"].get("content") or ""
        if not content:
            return ""
        import base64

        try:
            return base64.b64decode(content).decode("utf-8", errors="ignore")
        except Exception:
            return content

    def _lyric_kw(self, song):
        extra = song.get("extra") or {}
        rid = extra.get("musicrid") or ""
        mid = rid.replace("MUSIC_", "") if rid else song.get("id")
        if not mid:
            return ""
        payload = self._get_json(
            KW_LYRIC,
            referer="https://www.kuwo.cn/",
            params={"musicId": mid, "httpsurl": 1},
        )
        data = payload.get("data") or {}
        lines = data.get("lrclist") or []
        out = []
        for line in lines:
            text = (line.get("lineLyric") or "").strip()
            if not text:
                continue
            seconds = float(line.get("time") or 0)
            minutes = int(seconds // 60)
            rest = seconds - minutes * 60
            out.append(f"[{minutes:02d}:{rest:05.2f}] {text}")
        return "\n".join(out)

    def _lyric_mg(self, song):
        """咪咕歌词：详情接口返回 lrcUrl，直接下载。"""
        song_id = (song.get("extra") or {}).get("songId") or song.get("id")
        if not song_id:
            return ""
        payload = self._get_json(
            MG_LYRIC,
            referer="https://music.migu.cn/",
            params={"songId": quote(str(song_id))},
        )
        # 详情接口返回 {"code":"000000","data":[{...,"lrcUrl":...}]}
        rows = payload.get("data") or payload.get("resource") or []
        if isinstance(rows, dict):
            rows = rows.get("list") or []
        lrc_url = ""
        for item in rows:
            if not isinstance(item, dict):
                continue
            lrc_url = item.get("lrcUrl") or item.get("lyricUrl") or ""
            if lrc_url:
                break
        if not lrc_url:
            return ""
        resp = self._get(lrc_url, referer="https://music.migu.cn/")
        text = resp.text.lstrip("\ufeff")
        if not self._has_timed_line(text):
            return ""
        return text

    def _lyric_qs(self, song):
        """汽水歌词：web track_v2 免签但需登录 cookie，失败回落 SEO 分享页。"""
        extra = song.get("extra") or {}
        track_id = extra.get("track_id") or song.get("id")
        if not track_id:
            return ""
        cookie = (self.config.get("music_qs_cookie") or "").strip()
        urls = [
            (
                f"{QS_TRACK}?track_id={quote(str(track_id))}&media_type=track"
                "&aid=386088&device_platform=web&channel=pc_web",
                cookie,
            ),
            (
                f"{QS_SEO_TRACK}?track_id={quote(str(track_id))}&device_platform=web",
                cookie,
            ),
        ]
        for url, ck in urls:
            try:
                resp = self._get(url, referer="https://www.qishui.com/",
                                 headers={"Cookie": ck} if ck else None)
                payload = resp.json()
            except Exception:
                continue
            if payload.get("status_code") not in (0, None):
                continue
            lyric = (
                payload.get("lyric")
                or (payload.get("seo_track") or {}).get("lyric")
                or (payload.get("data") or {}).get("lyric")
                or {}
            )
            content = lyric.get("content") or ""
            if not content:
                continue
            converted = self._soda_lrc_to_lrc(content)
            if converted:
                return converted
        return ""

    @staticmethod
    def _soda_lrc_to_lrc(raw):
        """汽水逐字歌词 `[起始毫秒,持续毫秒]文本<字级标记>` → 标准 LRC。"""
        if not raw:
            return ""
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            if re.match(r"^\[\d{1,2}:\d{2}(?:[.:,]\d{1,3})?]", line):
                out.append(line)
                continue
            if not line.startswith("["):
                continue
            close = line.find("]")
            if close <= 1:
                continue
            start_ms = line[1:close].split(",")[0].strip()
            if not start_ms.isdigit():
                continue
            text = re.sub(r"<[^>]*>", "", line[close + 1:]).strip()
            if not text:
                continue
            start_ms = int(start_ms)
            out.append(
                f"[{start_ms // 60000:02d}:{(start_ms % 60000) // 1000:02d}."
                f"{(start_ms % 1000) // 10:02d}]{text}"
            )
        return "\n".join(out)

    # ------------------------------------------------------------------
    # 标签元数据（年份 / 音轨 / 专辑艺术家 / 流派 …）
    # ------------------------------------------------------------------
    def song_meta(self, source, song):
        """补齐歌曲的标签元数据，用于写入音频内嵌标签。

        各平台可获取的字段不同，取不到的一律留空：

            wy —— 年份(专辑发行时间)、音轨号、碟片号、专辑艺术家、流派
            tx —— 年份(专辑发行日期)、音轨号、碟片号、专辑艺术家、流派
            kg —— 年份(专辑发行时间)、专辑艺术家、专辑曲目序号
            kw —— 年份、音轨号、专辑艺术家（需 csrf，失败留空）
            mg —— 年份(专辑发行日期)、专辑艺术家
            qs —— 年份、音轨号、专辑艺术家

        Returns:
            {"year": str, "track": str, "disc": str, "albumartist": str, "genre": str}
        """
        song = song or {}
        meta = {"year": "", "track": "", "disc": "", "albumartist": "", "genre": ""}
        handler = {
            "wy": self._meta_wy,
            "tx": self._meta_tx,
            "kg": self._meta_kg,
            "kw": self._meta_kw,
            "mg": self._meta_mg,
            "qs": self._meta_qs,
        }.get(source)
        if not handler:
            return meta
        try:
            found = handler(song) or {}
        except Exception as exc:
            logging.warning(f"平台 {source} 标签元数据获取失败: {exc}")
            return meta
        for key in meta:
            value = found.get(key)
            if value:
                meta[key] = str(value).strip()
        return meta

    @staticmethod
    def _year_from_timestamp(value):
        """毫秒/秒时间戳 → 年份字符串。"""
        try:
            stamp = int(value)
        except (TypeError, ValueError):
            return ""
        if stamp <= 0:
            return ""
        if stamp > 10_000_000_000:  # 毫秒
            stamp //= 1000
        try:
            return str(datetime.fromtimestamp(stamp).year)
        except (OverflowError, OSError, ValueError):
            return ""

    @staticmethod
    def _year_from_date(value):
        """'1995-05-01' / '1995/05/01' / '1995' → 年份字符串。"""
        text = str(value or "").strip()
        if not text:
            return ""
        match = re.search(r"(\d{4})", text)
        return match.group(1) if match else ""

    def _meta_wy(self, song):
        """网易云：song/detail 返回 no(音轨)、disc(碟片)、album.publishTime(年份)、artists(专辑艺术家)。"""
        extra = song.get("extra") or {}
        song_id = song.get("id") or extra.get("songmid")
        meta = {}
        # 详情接口已返回音轨/碟片时可直接用，无需再请求
        if extra.get("no"):
            meta["track"] = str(extra["no"])
        if extra.get("disc"):
            meta["disc"] = str(extra["disc"])
        if extra.get("publishTime"):
            year = self._year_from_timestamp(extra["publishTime"])
            if year:
                meta["year"] = year
        if not song_id:
            return meta
        try:
            payload = self._get_json(
                "https://music.163.com/api/song/detail",
                referer="https://music.163.com/",
                params={"ids": "[" + str(song_id) + "]"},
            )
        except MusicSearchError:
            return meta
        songs = payload.get("songs") or []
        if not songs:
            return meta
        item = songs[0]
        album = item.get("album") or {}
        if not meta.get("track") and item.get("no"):
            meta["track"] = str(item["no"])
        if not meta.get("disc") and item.get("disc"):
            meta["disc"] = str(item["disc"])
        year = self._year_from_timestamp(album.get("publishTime") or item.get("publishTime"))
        if year:
            meta["year"] = year
        album_artists = album.get("artists") or []
        if album_artists:
            names = [_clean(a.get("name")) for a in album_artists if isinstance(a, dict)]
            names = [n for n in names if n]
            if names:
                meta["albumartist"] = "/".join(names)
        return meta

    def _meta_tx(self, song):
        """QQ 音乐：专辑详情返回 aDate(发行日期)、genre(流派)、singername(专辑艺术家)，曲目按 cdIdx 取音轨号。"""
        extra = song.get("extra") or {}
        album_mid = extra.get("albummid") or ""
        if not album_mid:
            return {}
        payload = self._get_json(
            "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg",
            referer="https://y.qq.com/",
            params={"albummid": album_mid, "format": "json"},
        )
        data = payload.get("data") or {}
        meta = {}
        year = self._year_from_date(data.get("aDate"))
        if year:
            meta["year"] = year
        if data.get("genre"):
            meta["genre"] = _clean(data["genre"])
        if data.get("singername"):
            meta["albumartist"] = _clean(data["singername"])
        songmid = extra.get("songmid") or song.get("id")
        for item in data.get("list") or []:
            if not isinstance(item, dict):
                continue
            if songmid and item.get("songmid") != songmid:
                continue
            # 搜索接口的 cdIdx 为音轨号，专辑详情里对应的是 belongCD
            if not meta.get("track"):
                if item.get("belongCD") not in (None, 0):
                    meta["track"] = str(item["belongCD"])
                elif item.get("cdIdx") not in (None, 0):
                    meta["track"] = str(item["cdIdx"])
            if item.get("cdIdx") not in (None, 0):
                meta["disc"] = str(item["cdIdx"])
            break
        # 搜索接口本身带 cdIdx（音轨号），优先采用
        if not meta.get("track") and extra.get("cdIdx") not in (None, "", "0"):
            meta["track"] = str(extra["cdIdx"])
        return meta

    def _meta_kg(self, song):
        """酷狗：专辑信息返回 publishtime(发行时间)、singername(专辑艺术家)，曲目按 album_audio_id 匹配序号。"""
        extra = song.get("extra") or {}
        file_hash = extra.get("hash") or song.get("id") or ""
        if not file_hash:
            return {}
        payload = self._get_json(
            "http://mobilecdn.kugou.com/api/v3/song/info",
            referer="https://www.kugou.com/",
            params={"hash": file_hash, "format": "json"},
        )
        data = payload.get("data") or {}
        meta = {}
        if data.get("choricsinger"):
            meta["albumartist"] = _clean(data["choricsinger"]).replace("、", "/")
        albums = data.get("album") or []
        album_id = extra.get("albumid") or ""
        for entry in albums:
            if isinstance(entry, dict) and entry.get("album_id"):
                album_id = str(entry["album_id"])
                break
        if not album_id:
            return meta
        try:
            album = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/album/info",
                referer="https://www.kugou.com/",
                params={"albumid": album_id, "format": "json"},
            ).get("data") or {}
        except MusicSearchError:
            album = {}
        year = self._year_from_date(album.get("publishtime"))
        if year:
            meta["year"] = year
        if album.get("singername") and not meta.get("albumartist"):
            meta["albumartist"] = _clean(album["singername"]).replace("、", "/")
        # 曲目序号：接口不返回 index，按 album_audio_id 在专辑曲目列表中的位置推断
        try:
            tracks = self._get_json(
                "http://mobilecdn.kugou.com/api/v3/album/song",
                referer="https://www.kugou.com/",
                params={"albumid": album_id, "page": 1, "pagesize": 300,
                        "format": "json", "showtype": 1},
            )
        except MusicSearchError:
            tracks = {}
        rows = (tracks.get("data") or {}).get("info") or []
        target_audio_id = extra.get("album_audio_id") or ""
        if not target_audio_id:
            for entry in albums:
                if isinstance(entry, dict) and entry.get("album_audio_id"):
                    target_audio_id = str(entry["album_audio_id"])
                    break
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                continue
            if row.get("hash") == file_hash or (
                target_audio_id and str(row.get("album_audio_id")) == target_audio_id
            ):
                meta["track"] = str(index)
                break
        return meta

    def _meta_kw(self, song):
        """酷我：搜索接口不返回年份/音轨，专辑详情接口需 csrf 且当前被风控拦截，故只取歌手信息。"""
        extra = song.get("extra") or {}
        meta = {}
        album_artist = extra.get("albumartist") or ""
        if album_artist:
            meta["albumartist"] = album_artist
        return meta

    def _meta_mg(self, song):
        """咪咕：专辑详情返回 publishDate(发行日期)、singer(专辑艺术家)。"""
        extra = song.get("extra") or {}
        album_id = extra.get("albumId") or ""
        if not album_id:
            return {}
        try:
            payload = self._get_json(
                "https://app.u.nf.migu.cn/pc/resource/album/albumInfo",
                referer="https://music.migu.cn/",
                params={"albumId": album_id},
            )
        except MusicSearchError:
            return {}
        data = payload.get("data") or {}
        meta = {}
        year = self._year_from_date(data.get("publishDate") or data.get("publishTime"))
        if year:
            meta["year"] = year
        if data.get("singer"):
            meta["albumartist"] = _clean(data["singer"])
        if data.get("albumClass"):
            meta["genre"] = _clean(data["albumClass"])
        return meta

    def _meta_qs(self, song):
        """汽水：track_v2 返回专辑信息（发行时间、专辑艺术家、曲目序号）。"""
        extra = song.get("extra") or {}
        track_id = extra.get("track_id") or song.get("id")
        if not track_id:
            return {}
        cookie = (self.config.get("music_qs_cookie") or "").strip()
        try:
            resp = self._get(
                f"{QS_TRACK}?track_id={quote(str(track_id))}&media_type=track"
                "&aid=386088&device_platform=web&channel=pc_web",
                referer="https://www.qishui.com/",
                headers={"Cookie": cookie} if cookie else None,
            )
            payload = resp.json()
        except Exception as exc:
            logging.warning(f"汽水标签元数据获取失败: {exc}")
            return {}
        data = payload.get("data") or {}
        album = data.get("album") or {}
        meta = {}
        year = self._year_from_timestamp(album.get("publish_time") or album.get("publishTime"))
        if year:
            meta["year"] = year
        album_artist = album.get("artist") or album.get("singers") or ""
        if isinstance(album_artist, list):
            album_artist = "/".join(
                a.get("name", "") for a in album_artist if isinstance(a, dict)
            )
        if album_artist:
            meta["albumartist"] = _clean(album_artist)
        if data.get("track_no") or data.get("trackNo"):
            meta["track"] = str(data.get("track_no") or data.get("trackNo"))
        return meta

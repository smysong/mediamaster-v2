"""音乐下载与重命名。

流程：洛雪音源取直链 → 流式下载音频 → 拉取歌词 → 按命名规则重命名落盘 → 写入内嵌标签。

内嵌标签使用 mutagen（未安装时自动跳过，不影响下载）：
    mp3/wav —— ID3v2（TIT2/TPE1/TALB/APIC 封面/USLT 歌词）
    flac    —— Vorbis Comment + PICTURE 块
    m4a/aac —— MP4 原子（©nam/©ART/©alb/covr/©lyr）
    ogg     —— Vorbis Comment + metadata_block_picture

命名规则使用独立的简单模板（music_naming_format），支持变量：
    {title}   曲名
    {artist}  歌手
    {album}   专辑
    {quality} 音质（如 320k / flac）
    {source}  来源平台（如 网易云）
    {year}    年份（无则留空）
    {ext}     扩展名（不含点）

歌词文件名与音频同 basename，扩展名为 .lrc。
"""

import logging
import os
import re

import requests


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 音乐文件扩展名
AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav", ".wma", ".ape", ".alac"}

# 音频扩展名 → Content-Type 推断
EXT_CONTENT_TYPE = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".wma": "audio/x-ms-wma",
    ".ape": "audio/x-ape",
    ".alac": "audio/mp4",
}

# 文件名中的非法字符
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

# 封面图片最大体积（超出则不内嵌，避免撑爆文件）
MAX_COVER_BYTES = 5 * 1024 * 1024

# 多位歌手分隔符在文件名中的占位符：
# 分隔符若为 "/" 会被当成目录层级，这里先用私有区字符占位，落盘时再拆成子目录
ARTIST_PATH_MARK = "\ue000"


def guess_image_mime(data):
    """按文件头判断封面图片格式。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"BM":
        return "image/bmp"
    return "image/jpeg"


class MusicDownloadError(RuntimeError):
    """音乐下载错误。"""


def sanitize_filename(name, max_length=180):
    """清理文件名中的非法字符并限制长度。"""
    if not name:
        return "Unknown"
    name = INVALID_CHARS.sub("_", str(name))
    name = name.replace("\x00", "")
    name = re.sub(r"\s+", " ", name).strip()
    name = name.rstrip(". ")
    if len(name) > max_length:
        name = name[:max_length].rstrip(". ")
    return name or "Unknown"


# MusicTag 风格占位符映射（@N），与 MusicTag 的 FilenameRelCondition 一致：
#   @1 Title / @2 Artist / @3 Album / @4 Disc / @5 Track / @6 Year /
#   @7 Comment / @8 Albumartist
MUSICTAG_FIELDS = {
    "1": "title",
    "2": "artist",
    "3": "album",
    "4": "disc",
    "5": "track",
    "6": "year",
    "7": "comment",
    "8": "albumartist",
}

# 数字字段：支持 {track:02d} 这类补零格式
NUMBER_FIELDS = {"track", "disc", "year"}


def _normalize_number(value, width=0):
    """把数字字段规整成整数字符串，可选补零。"""
    if value in (None, ""):
        return ""
    text = str(value).strip()
    # 处理 "1/12" 形态
    if "/" in text:
        text = text.split("/", 1)[0].strip()
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        return text
    if width > 0:
        return f"{number:0{width}d}"
    return str(number)


def _build_naming_values(info):
    """构造命名模板可用的变量字典。"""
    info = info or {}
    values = {
        # 基础标签（与 MusicTag 字段对齐）
        "title": (info.get("title") or "").strip(),
        "artist": (info.get("artist") or "").strip(),
        "album": (info.get("album") or "").strip(),
        "albumartist": (info.get("albumartist") or info.get("artist") or "").strip(),
        "composer": (info.get("composer") or "").strip(),
        "lyricist": (info.get("lyricist") or "").strip(),
        "genre": (info.get("genre") or "").strip(),
        "comment": (info.get("comment") or "").strip(),
        "disc": _normalize_number(info.get("disc")),
        "track": _normalize_number(info.get("track")),
        "year": _normalize_number(info.get("year")),
        # 下载相关
        "quality": (info.get("quality") or "").strip(),
        "source": (info.get("source_name") or info.get("source") or "").strip(),
        "ext": (info.get("ext") or "").strip(),
        "duration": (info.get("duration") or "").strip(),
        "codec": (info.get("codec") or "").strip(),
        "bitrate": (info.get("bitrate") or "").strip(),
        # 原始文件名兜底
        "original_filename": (info.get("original_filename") or "").strip(),
    }
    return values


def _apply_conditional_syntax(result, values):
    """处理条件语法：{var?内容}、{var?前缀{var}后缀}。"""
    # 简单条件：{var?文本}（文本中可含 {var}）
    pattern = re.compile(r"\{(\w+)\?([^{}]*(?:\{[^{}]+\}[^{}]*)*)\}")
    for match in list(pattern.finditer(result)):
        var, body = match.group(1), match.group(2)
        if var in values and values[var]:
            replacement = body
            for key, value in values.items():
                replacement = replacement.replace("{" + key + "}", str(value))
        else:
            replacement = ""
        result = result.replace(match.group(0), replacement, 1)
    return result


def apply_music_naming_format(template, info):
    """按命名模板生成文件名（不含扩展名）。

    支持三类写法，可任意组合：

    1. 花括号变量：``{artist} - {title}``、``{disc}-{track} {title}``
    2. MusicTag 原生占位符：``@2 - @1``、``@4@5. @1``、``@5. @2 - @1``
    3. 补零格式：``{track:02d}``、``@5`` 自动按 track 原值补零

    另有条件语法 ``{year?({year})}``，变量为空时整段移除。
    未提供的变量占位符会被移除（含其两侧空格）。
    """
    if not template:
        template = "{artist} - {title}"

    values = _build_naming_values(info)
    result = str(template)

    # ---- 1. 处理 {var:0Nd} 补零格式 ----
    def format_spec(match):
        key, width = match.group(1), int(match.group(2))
        raw = values.get(key, "")
        return _normalize_number(raw, width) if raw else ""

    result = re.sub(r"\{(\w+):0(\d+)d\}", format_spec, result)

    # ---- 2. 条件语法 ----
    result = _apply_conditional_syntax(result, values)

    # ---- 3. 花括号变量替换 ----
    for key, value in values.items():
        placeholder = "{" + key + "}"
        if value:
            result = result.replace(placeholder, str(value))
        else:
            # 空值时连同相邻的分隔符一并移除，避免留下 "- " / "/ " 残迹：
            #   "{artist} - {title}" 且 artist 空 → "Title"
            #   "{a} / {b} / {c}"  且 a 空     → "b / c"
            pattern = (
                r"\s*" + re.escape(placeholder) + r"\s*(?:[-_/|·]\s*)?"
                r"|[-_/|·]\s*" + re.escape(placeholder) + r"\s*"
            )
            result = re.sub(pattern, " ", result)

    # ---- 4. MusicTag @N 占位符（先长后短，避免 @4 抢先匹配 @4@5）----
    # @4@5 这种组合要整体替换；单独的 @4 / @5 用字段值。
    def replace_at(match):
        token = match.group(0)
        digits = re.findall(r"\d", token)
        parts = []
        for digit in digits:
            field = MUSICTAG_FIELDS.get(digit)
            if not field:
                continue
            value = values.get(field, "")
            if not value:
                # 组合占位符中某字段为空时跳过该字段（如 @4 为空，@4@5 → @5 的值）
                continue
            # MusicTag 中 track/disc 单独出现时按两位补零
            if field in ("track", "disc") and len(digits) == 1:
                parts.append(_normalize_number(value, 2))
            else:
                parts.append(str(value))
        return "".join(parts) if parts else ""

    # @4@5 优先，然后 @1..@8
    result = re.sub(r"@\d@\d", replace_at, result)
    result = re.sub(r"@\d", replace_at, result)

    # ---- 5. 清理 ----
    result = re.sub(r"\s+", " ", result).strip()
    result = re.sub(r"\(\s*\)", "", result)
    result = re.sub(r"\[\s*\]", "", result)
    result = re.sub(r"\.{2,}", ".", result)
    result = result.strip(" -_")
    # 组合占位符里某字段为空时会留下孤立分隔符，如 ". 曲名" / " - 曲名"
    result = re.sub(r"^\s*[.\-_/]+\s*", "", result)
    result = re.sub(r"\s*[.\-_/]+\s*$", "", result)
    return sanitize_filename(result)


def guess_extension(url, content_type=""):
    """从直链与 Content-Type 推断音频扩展名。"""
    # 先看 URL 路径
    path = url.split("?")[0].split("#")[0]
    ext = os.path.splitext(path)[1].lower()
    if ext in AUDIO_EXTENSIONS:
        return ext

    # 再看 Content-Type
    ct = (content_type or "").lower()
    if "flac" in ct:
        return ".flac"
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    if "mp4" in ct or "m4a" in ct:
        return ".m4a"
    if "aac" in ct:
        return ".aac"
    if "ogg" in ct:
        return ".ogg"
    if "wav" in ct or "x-wav" in ct:
        return ".wav"
    if "wma" in ct:
        return ".wma"
    if "ape" in ct:
        return ".ape"

    return ".mp3"


class MusicDownloader:
    """音乐下载与落盘。"""

    def __init__(self, config, searcher=None, source_manager=None):
        self.config = config or {}
        self.searcher = searcher
        self.source_manager = source_manager
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA})

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------
    @property
    def music_dir(self):
        """音乐保存目录。"""
        return (self.config.get("music_download_dir") or "/Music/Music").strip()

    @property
    def naming_template(self):
        """音乐文件命名模板。"""
        return (self.config.get("music_naming_format") or "{artist} - {title}").strip()

    @property
    def download_lyric(self):
        """是否下载歌词文件。"""
        return (self.config.get("music_download_lyric") or "True").strip().lower() == "true"

    @property
    def overwrite_option(self):
        """同名文件处理：skip / overwrite / rename。"""
        return (self.config.get("music_file_overwrite_option") or "skip").strip().lower()

    @property
    def artist_separator(self):
        """多位歌手在文件名中的分隔符，默认 ";"。

        用户可在设置中改为 "/"（拆成子目录）、空格或其他自定义符号。
        """
        value = self.config.get("music_artist_separator")
        if value is None or value == "":
            return ";"
        return value

    @staticmethod
    def split_artists(artist):
        """把平台返回的歌手串拆成列表。

        各平台搜索结果用 "/" 拼接多位歌手（如 "卢冠廷/莫文蔚"）。
        """
        parts = []
        for name in str(artist or "").split("/"):
            name = name.strip()
            if name and name not in parts:
                parts.append(name)
        return parts

    def _artist_display(self, artist):
        """按配置的分隔符拼接歌手，供内嵌标签使用。"""
        names = self.split_artists(artist)
        if not names:
            return ""
        return self.artist_separator.join(names)

    def _artist_path_display(self, artist):
        """文件名用的歌手串；分隔符为 "/" 时用占位符保留，落盘时拆成子目录。"""
        names = self.split_artists(artist)
        if not names:
            return ""
        if self.artist_separator == "/":
            return ARTIST_PATH_MARK.join(names)
        return self.artist_separator.join(names)

    # ------------------------------------------------------------------
    # 下载
    # ------------------------------------------------------------------
    def _unique_path(self, directory, base_name, extension):
        """按覆盖策略生成目标路径。"""
        path = os.path.join(directory, base_name + extension)
        if not os.path.exists(path):
            return path
        if self.overwrite_option == "overwrite":
            return path
        # skip 与 rename 都落到带序号的文件名，避免覆盖已有音乐
        index = 1
        while True:
            path = os.path.join(directory, f"{base_name} ({index}){extension}")
            if not os.path.exists(path):
                return path
            index += 1

    # ------------------------------------------------------------------
    # 内嵌标签（歌曲信息 / 封面 / 歌词）
    # ------------------------------------------------------------------
    def _fetch_cover(self, cover_url):
        """下载封面图片字节，失败返回空。"""
        if not cover_url:
            return b""
        try:
            resp = self.session.get(cover_url, timeout=(10, 20))
            if resp.status_code == 200 and 0 < len(resp.content) <= MAX_COVER_BYTES:
                return resp.content
        except (requests.RequestException, OSError) as exc:
            logging.warning(f"获取封面失败: {exc}")
        return b""

    def embed_metadata(self, audio_path, info, cover_bytes=b"", lyric_text=""):
        """把曲名/歌手/专辑/封面/歌词写入音频内嵌标签。

        任何失败都只记日志，不影响已下载完成的文件。
        """
        ext = os.path.splitext(audio_path)[1].lower()
        try:
            if ext == ".mp3":
                self._embed_id3(audio_path, info, cover_bytes, lyric_text, kind="mp3")
            elif ext == ".wav":
                self._embed_id3(audio_path, info, cover_bytes, lyric_text, kind="wav")
            elif ext == ".flac":
                self._embed_flac(audio_path, info, cover_bytes, lyric_text)
            elif ext in (".m4a", ".aac", ".alac"):
                self._embed_mp4(audio_path, info, cover_bytes, lyric_text)
            elif ext == ".ogg":
                self._embed_ogg(audio_path, info, cover_bytes, lyric_text)
            else:
                logging.info(f"格式 {ext} 暂不支持写入内嵌标签: {audio_path}")
                return False
            logging.info(f"已写入内嵌标签: {audio_path}")
            return True
        except ImportError as exc:
            # 只有 mutagen 整体缺失才算环境问题，格式内模块缺失要能看到具体原因
            logging.warning(f"内嵌标签依赖缺失，跳过写入: {exc}")
        except Exception as exc:
            logging.warning(f"写入内嵌标签失败（不影响已下载文件）: {exc}")
        return False

    @staticmethod
    def _tag_values(info):
        """整理要写入的文本标签。"""
        info = info or {}
        return {
            "title": (info.get("title") or "").strip(),
            "artist": (info.get("artist") or "").strip(),
            "album": (info.get("album") or "").strip(),
            "albumartist": (info.get("albumartist") or info.get("artist") or "").strip(),
            "genre": (info.get("genre") or "").strip(),
            "year": (info.get("year") or "").strip(),
            "track": (info.get("track") or "").strip(),
            "disc": (info.get("disc") or "").strip(),
        }

    def _embed_id3(self, audio_path, info, cover_bytes, lyric_text, kind="mp3"):
        """MP3 / WAV 写 ID3v2 标签。"""
        from mutagen.id3 import (
            ID3, ID3NoHeaderError, TIT2, TPE1, TALB, TPE2, TCON, TYER, TRCK, TPOS,
            APIC, USLT,
        )
        try:
            tags = ID3(audio_path)
        except ID3NoHeaderError:
            tags = ID3()
        values = self._tag_values(info)
        if values["title"]:
            tags.add(TIT2(encoding=3, text=values["title"]))
        if values["artist"]:
            tags.add(TPE1(encoding=3, text=values["artist"]))
        if values["album"]:
            tags.add(TALB(encoding=3, text=values["album"]))
        if values["albumartist"]:
            tags.add(TPE2(encoding=3, text=values["albumartist"]))
        if values["genre"]:
            tags.add(TCON(encoding=3, text=values["genre"]))
        if values["year"]:
            tags.add(TYER(encoding=3, text=values["year"]))
        if values["track"]:
            tags.add(TRCK(encoding=3, text=values["track"]))
        if values["disc"]:
            tags.add(TPOS(encoding=3, text=values["disc"]))
        if cover_bytes:
            tags.add(APIC(encoding=3, mime=guess_image_mime(cover_bytes),
                          type=3, desc="封面", data=cover_bytes))
        if lyric_text:
            tags.add(USLT(encoding=3, lang="und", desc="", text=lyric_text))
        if kind == "wav":
            from mutagen.wave import WAVE
            audio = WAVE(audio_path)
            audio.tags = tags
            audio.save()
        else:
            tags.save(audio_path)

    def _embed_flac(self, audio_path, info, cover_bytes, lyric_text):
        """FLAC 写 Vorbis Comment + PICTURE 块。"""
        from mutagen.flac import FLAC, Picture
        audio = FLAC(audio_path)
        if audio.tags is None:
            audio.add_tags()
        values = self._tag_values(info)
        mapping = {"title": values["title"], "artist": values["artist"],
                   "album": values["album"], "albumartist": values["albumartist"],
                   "genre": values["genre"], "date": values["year"],
                   "tracknumber": values["track"], "discnumber": values["disc"]}
        for key, value in mapping.items():
            if value:
                audio[key] = value
        if cover_bytes:
            picture = Picture()
            picture.data = cover_bytes
            picture.mime = guess_image_mime(cover_bytes)
            picture.type = 3
            picture.desc = "封面"
            audio.clear_pictures()
            audio.add_picture(picture)
        if lyric_text:
            audio["lyrics"] = lyric_text
        audio.save()

    def _embed_mp4(self, audio_path, info, cover_bytes, lyric_text):
        """M4A / AAC 写 MP4 原子标签。"""
        from mutagen.mp4 import MP4, MP4Cover
        audio = MP4(audio_path)
        if audio.tags is None:
            audio.add_tags()
        values = self._tag_values(info)
        mapping = {
            "\xa9nam": values["title"],
            "\xa9ART": values["artist"],
            "\xa9alb": values["album"],
            "aART": values["albumartist"],
            "\xa9gen": values["genre"],
            "\xa9day": values["year"],
            "\xa9lyr": lyric_text,
        }
        for key, value in mapping.items():
            if value:
                audio[key] = [value]
        if values["track"]:
            audio["trkn"] = [(int(values["track"]), 0)]
        if values["disc"]:
            audio["disk"] = [(int(values["disc"]), 0)]
        if cover_bytes:
            mime = guess_image_mime(cover_bytes)
            image_format = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover_bytes, imageformat=image_format)]
        audio.save()

    def _embed_ogg(self, audio_path, info, cover_bytes, lyric_text):
        """OGG 写 Vorbis Comment（封面走 metadata_block_picture）。"""
        import base64
        from mutagen.oggvorbis import OggVorbis
        audio = OggVorbis(audio_path)
        if audio.tags is None:
            audio.add_tags()
        values = self._tag_values(info)
        mapping = {"title": values["title"], "artist": values["artist"],
                   "album": values["album"], "albumartist": values["albumartist"],
                   "genre": values["genre"], "date": values["year"],
                   "tracknumber": values["track"], "discnumber": values["disc"]}
        for key, value in mapping.items():
            if value:
                audio[key] = value
        if cover_bytes:
            from mutagen.flac import Picture
            picture = Picture()
            picture.data = cover_bytes
            picture.mime = guess_image_mime(cover_bytes)
            picture.type = 3
            audio["metadata_block_picture"] = [
                base64.b64encode(picture.write()).decode("ascii")
            ]
        if lyric_text:
            audio["lyrics"] = lyric_text
        audio.save()

    def download(self, song, music_url, lyric_text="", quality="", progress_callback=None,
                 sub_dir=""):
        """下载音频（可选歌词）并按规则重命名落盘。

        Args:
            song: 歌曲信息字典（searcher 返回的结构）
            music_url: 音频直链
            lyric_text: LRC 歌词文本
            quality: 音质档位，写入文件名
            progress_callback: 可选回调 (written_bytes, total_bytes)，total 为 0 表示未知
            sub_dir: 可选子目录名（专辑/歌单批量下载时按名建文件夹）

        Returns:
            {"audio": 音频路径, "lyric": 歌词路径或 None, "filename": 文件名}
        """
        if not music_url:
            raise MusicDownloadError("未提供音频地址")

        directory = self.music_dir
        if sub_dir:
            directory = os.path.join(directory, sanitize_filename(sub_dir))
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            raise MusicDownloadError(f"创建音乐目录失败: {exc}") from exc

        try:
            resp = self.session.get(
                music_url, stream=True, timeout=(15, 120), allow_redirects=True
            )
        except requests.RequestException as exc:
            raise MusicDownloadError(f"下载音频失败: {exc}") from exc

        if resp.status_code != 200:
            raise MusicDownloadError(f"下载音频失败: HTTP {resp.status_code}")

        extension = guess_extension(music_url, resp.headers.get("Content-Type", ""))

        artist_names = self.split_artists(song.get("artist"))
        separator = self.artist_separator
        info = {
            "title": song.get("title"),
            "artist": separator.join(artist_names) if artist_names else "",
            "album": song.get("album"),
            "year": song.get("year") or "",
            "track": song.get("track") or "",
            "disc": song.get("disc") or "",
            "albumartist": song.get("albumartist") or "",
            "genre": song.get("genre") or "",
            "quality": quality,
            "source": song.get("source"),
            "source_name": song.get("source_name") or song.get("source"),
            "ext": extension.lstrip("."),
        }

        # 分隔符为 "/" 时，多位歌手作为目录层级，文件名不再重复歌手
        naming_info = dict(info)
        if separator == "/" and artist_names:
            directory = os.path.join(
                directory, *[sanitize_filename(name) for name in artist_names]
            )
            naming_info["artist"] = ""
            naming_info["albumartist"] = ""
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError as exc:
                raise MusicDownloadError(f"创建音乐目录失败: {exc}") from exc

        base_name = apply_music_naming_format(self.naming_template, naming_info)
        target = self._unique_path(directory, base_name, extension)

        # 先写临时文件，成功后再改名，避免半截文件占用最终名字
        temp_path = target + ".part"
        written = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        try:
            with open(temp_path, "wb") as handle:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    written += len(chunk)
                    if progress_callback:
                        progress_callback(written, total)
        except (OSError, requests.RequestException) as exc:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise MusicDownloadError(f"写入音频文件失败: {exc}") from exc
        finally:
            resp.close()

        if written <= 0:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise MusicDownloadError("下载的音频内容为空")

        try:
            os.replace(temp_path, target)
        except OSError as exc:
            raise MusicDownloadError(f"重命名音频文件失败: {exc}") from exc

        logging.info(f"音乐已保存: {target} ({written} 字节)")

        # 写入内嵌标签（歌曲信息/封面/歌词），失败不影响已下载文件
        self.embed_metadata(target, info, self._fetch_cover(song.get("cover") or ""), lyric_text)

        lyric_path = None
        if self.download_lyric and lyric_text:
            lyric_path = self._write_lyric(directory, base_name, lyric_text)

        return {
            "audio": target,
            "lyric": lyric_path,
            "filename": os.path.basename(target),
            "size": written,
        }

    def _write_lyric(self, directory, base_name, lyric_text):
        """写歌词文件（与音频同 basename，.lrc 扩展名）。"""
        lyric_path = os.path.join(directory, base_name + ".lrc")
        if os.path.exists(lyric_path):
            index = 1
            while os.path.exists(lyric_path):
                lyric_path = os.path.join(directory, f"{base_name} ({index}).lrc")
                index += 1
        try:
            with open(lyric_path, "w", encoding="utf-8") as handle:
                handle.write(lyric_text)
        except OSError as exc:
            logging.warning(f"写入歌词文件失败: {exc}")
            return None
        logging.info(f"歌词已保存: {lyric_path}")
        return lyric_path

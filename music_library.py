"""本地音乐库管理。

负责扫描用户添加的歌曲目录、读取/写入音频标签、管理外置与内嵌歌词、
批量重命名、封面管理，以及「搜索到更优版本后手动替换本地文件」。

设计要点：
    - 目录列表持久化在 CONFIG 表的 music_lib_dirs（多行路径，JSON 数组）。
    - 标签读写统一使用 mutagen，失败只记录日志，不破坏原文件。
    - 所有写操作（重命名/替换/标签/歌词）都走临时文件 + os.replace，
      避免中途失败留下半截文件。
    - 替换是「用户手动确认」动作：本模块只提供 preview 信息，真正替换
      由前端在用户点击后调用 replace 接口执行。
"""

import base64
import json
import logging
import os
import re
import shutil
import tempfile

from music_downloader import AUDIO_EXTENSIONS, sanitize_filename


AUDIO_EXTS = set(AUDIO_EXTENSIONS) | {".m4b", ".aiff"}
LYRIC_EXT = ".lrc"
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

# 歌词文件名配对：同名 .lrc，或 歌曲名.lrc / 同名任意大小写
LRC_TIMESTAMP_RE = re.compile(r"^\[(\d{1,2}):(\d{2}(?:[.:,]\d{1,3})?)\]", re.MULTILINE)


class MusicLibraryError(RuntimeError):
    """音乐库操作错误。"""


# ----------------------------------------------------------------------
# 目录配置
# ----------------------------------------------------------------------

def _normalize_dir(path):
    """规范化目录路径。"""
    path = (path or "").strip()
    if not path:
        return ""
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


def load_library_dirs(config):
    """从配置读取歌曲目录列表。

    兼容两种格式：
      1. 设置页填写的分号/换行分隔路径（如 ``/Media/Music;/Music2``）
      2. 旧版 API 写入的 JSON 数组（如 ``["/Media/Music", "/Music2"]``）
    """
    raw = (config or {}).get("music_lib_dirs") or ""
    if not raw:
        return []
    raw = str(raw).strip()
    values = None
    if raw.startswith("["):
        try:
            values = json.loads(raw)
        except (ValueError, TypeError):
            values = None
    if values is None:
        values = [
            part for part in re.split(r"[;\r\n]", raw)
            if part.strip()
        ]
    result = []
    for value in values if isinstance(values, list) else []:
        path = _normalize_dir(value)
        if path and path not in result:
            result.append(path)
    return result


def save_library_dirs(dirs):
    """把目录列表序列化为配置值（分号分隔，便于设置页编辑）。"""
    unique = []
    for value in dirs or []:
        path = _normalize_dir(value)
        if path and path not in unique:
            unique.append(path)
    return ";".join(unique)


# ----------------------------------------------------------------------
# 标签读取
# ----------------------------------------------------------------------

def _read_tags(path):
    """读取音频标签，返回统一字典。"""
    ext = os.path.splitext(path)[1].lower()
    info = {
        "title": "", "artist": "", "album": "", "albumartist": "",
        "genre": "", "year": "", "track": "", "disc": "", "comment": "",
        "duration": 0, "bitrate": 0, "sample_rate": 0,
        "has_cover": False, "embedded_lyric": "", "format": ext.lstrip("."),
    }
    try:
        if ext in (".mp3", ".wav"):
            from mutagen.id3 import ID3, ID3NoHeaderError
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = None
            if tags:
                def first(key):
                    frame = tags.get(key)
                    return str(frame.text[0]) if frame and getattr(frame, "text", None) else ""
                info["title"] = first("TIT2")
                info["artist"] = first("TPE1")
                info["album"] = first("TALB")
                info["albumartist"] = first("TPE2")
                info["genre"] = first("TCON")
                info["year"] = first("TYER") or first("TDRC")
                info["track"] = first("TRCK")
                info["disc"] = first("TPOS")
                info["comment"] = first("COMM")
                info["has_cover"] = any(k.startswith("APIC") for k in tags.keys())
                uslt = tags.get("USLT")
                if uslt and getattr(uslt, "text", ""):
                    info["embedded_lyric"] = str(uslt.text)
        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(path)
            for key, field in (
                ("title", "title"), ("artist", "artist"), ("album", "album"),
                ("albumartist", "albumartist"), ("genre", "genre"), ("date", "year"),
                ("tracknumber", "track"), ("discnumber", "disc"), ("comment", "comment"),
                ("lyrics", "embedded_lyric"),
            ):
                values = audio.get(key)
                if values:
                    info[field] = str(values[0])
            info["has_cover"] = bool(audio.pictures)
        elif ext in (".m4a", ".mp4", ".aac", ".alac", ".m4b"):
            from mutagen.mp4 import MP4
            audio = MP4(path)
            mapping = {
                "title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
                "albumartist": "aART", "genre": "\xa9gen", "year": "\xa9day",
                "comment": "\xa9cmt", "embedded_lyric": "\xa9lyr",
            }
            for field, key in mapping.items():
                values = audio.get(key)
                if values:
                    info[field] = str(values[0])
            trkn = audio.get("trkn")
            if trkn:
                info["track"] = str(trkn[0][0])
            disk = audio.get("disk")
            if disk:
                info["disc"] = str(disk[0][0])
            info["has_cover"] = bool(audio.get("covr"))
        elif ext == ".ogg":
            from mutagen.oggvorbis import OggVorbis
            audio = OggVorbis(path)
            for key, field in (
                ("title", "title"), ("artist", "artist"), ("album", "album"),
                ("albumartist", "albumartist"), ("genre", "genre"), ("date", "year"),
                ("tracknumber", "track"), ("discnumber", "disc"), ("lyrics", "embedded_lyric"),
            ):
                values = audio.get(key)
                if values:
                    info[field] = str(values[0])
            info["has_cover"] = bool(audio.get("metadata_block_picture"))
    except Exception as exc:
        logging.warning(f"读取标签失败 {path}: {exc}")

    # 时长与码率（各格式通用）
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path)
        if audio is not None and audio.info is not None:
            info["duration"] = int(getattr(audio.info, "length", 0) * 1000)
            info["bitrate"] = int(getattr(audio.info, "bitrate", 0))
            info["sample_rate"] = int(getattr(audio.info, "sample_rate", 0))
    except Exception:
        pass
    return info


# ----------------------------------------------------------------------
# 歌词文件
# ----------------------------------------------------------------------

def _lyric_path_for(audio_path):
    """外置歌词路径（与音频同 basename，.lrc）。"""
    return os.path.splitext(audio_path)[0] + LYRIC_EXT


def _lyric_variants(base_name):
    """列出某主文件名对应的全部歌词文件（含 (1)/(2) 等副本）。"""
    result = [base_name + LYRIC_EXT]
    directory = os.path.dirname(base_name)
    stem = os.path.basename(base_name)
    if not os.path.isdir(directory):
        return result
    try:
        for name in os.listdir(directory):
            if not name.lower().endswith(LYRIC_EXT):
                continue
            # 匹配 "主名.lrc" 或 "主名 (n).lrc"
            if name == stem + LYRIC_EXT:
                continue
            if re.match(re.escape(stem) + r" \(\d+\)" + re.escape(LYRIC_EXT) + r"$", name):
                result.append(os.path.join(directory, name))
    except OSError:
        pass
    return result


def _read_external_lyric(audio_path):
    path = _lyric_path_for(audio_path)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="ignore") as handle:
            return handle.read()
    except OSError as exc:
        logging.warning(f"读取歌词失败 {path}: {exc}")
        return ""


def _write_external_lyric(audio_path, lyric_text):
    path = _lyric_path_for(audio_path)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(lyric_text or "")
        return path
    except OSError as exc:
        raise MusicLibraryError(f"写入歌词文件失败: {exc}") from exc


def shift_lrc(lrc_text, offset_ms):
    """整体平移 LRC 时间轴。offset_ms > 0 表示歌词延后。"""
    if not lrc_text or not offset_ms:
        return lrc_text or ""

    def convert(match):
        minutes = int(match.group(1))
        seconds = float(match.group(2).replace(",", "."))
        total_ms = int((minutes * 60 + seconds) * 1000 + offset_ms)
        if total_ms < 0:
            total_ms = 0
        minutes = total_ms // 60000
        seconds = (total_ms % 60000) / 1000.0
        return f"[{minutes:02d}:{seconds:05.2f}]"

    return LRC_TIMESTAMP_RE.sub(convert, lrc_text)


# ----------------------------------------------------------------------
# 扫描
# ----------------------------------------------------------------------

class MusicLibrary:
    """本地歌曲库。"""

    def __init__(self, config=None):
        self.config = config or {}
        self.dirs = load_library_dirs(self.config)

    def scan(self, keyword="", limit=2000):
        """扫描全部歌曲目录，返回歌曲列表。"""
        keyword = (keyword or "").strip().lower()
        songs = []
        seen = set()
        for root in self.dirs:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for name in filenames:
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in AUDIO_EXTS:
                        continue
                    path = os.path.join(dirpath, name)
                    key = os.path.normcase(os.path.abspath(path))
                    if key in seen:
                        continue
                    seen.add(key)
                    info = _read_tags(path)
                    title = info["title"] or os.path.splitext(name)[0]
                    artist = info["artist"] or "未知歌手"
                    if keyword and keyword not in " ".join(
                        [title, artist, info["album"], name]
                    ).lower():
                        continue
                    external_lyric = _read_external_lyric(path)
                    info.update({
                        "path": path,
                        "filename": name,
                        "dirname": os.path.basename(dirpath),
                        "title": title,
                        "artist": artist,
                        "size": os.path.getsize(path) if os.path.exists(path) else 0,
                        "mtime": os.path.getmtime(path) if os.path.exists(path) else 0,
                        "lyric_path": _lyric_path_for(path) if os.path.exists(
                            _lyric_path_for(path)) else "",
                        "external_lyric": external_lyric,
                        "lyric_source": (
                            "both" if external_lyric and info["embedded_lyric"]
                            else "external" if external_lyric
                            else "embedded" if info["embedded_lyric"]
                            else ""
                        ),
                    })
                    songs.append(info)
                    if len(songs) >= limit:
                        return songs
        return songs

    def get_song(self, path):
        """取单首歌曲详情。"""
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        info = _read_tags(full)
        external = _read_external_lyric(full)
        info.update({
            "path": full,
            "filename": os.path.basename(full),
            "external_lyric": external,
            "lyric_path": _lyric_path_for(full) if os.path.exists(
                _lyric_path_for(full)) else "",
            "lyric_source": (
                "both" if external and info["embedded_lyric"]
                else "external" if external
                else "embedded" if info["embedded_lyric"]
                else ""
            ),
            "size": os.path.getsize(full),
        })
        return info

    # ------------------------------------------------------------------
    # 标签写入
    # ------------------------------------------------------------------
    def save_tags(self, path, tags):
        """保存标签到音频文件（同时可写内嵌歌词与封面）。"""
        from music_downloader import MusicDownloader
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        downloader = MusicDownloader(self.config)
        cover_bytes = b""
        cover_path = (tags or {}).get("cover_path") or ""
        if cover_path:
            cover_bytes = _read_cover_bytes(cover_path)
        lyric_text = (tags or {}).get("embedded_lyric")
        result = downloader.embed_metadata(
            full,
            {
                "title": tags.get("title", ""),
                "artist": tags.get("artist", ""),
                "album": tags.get("album", ""),
                "albumartist": tags.get("albumartist", ""),
                "genre": tags.get("genre", ""),
                "year": tags.get("year", ""),
                "track": tags.get("track", ""),
                "disc": tags.get("disc", ""),
                "comment": tags.get("comment", ""),
            },
            cover_bytes=cover_bytes,
            lyric_text=lyric_text or "",
        )
        if not result:
            raise MusicLibraryError("写入标签失败（不支持的格式或标签库缺失）")
        return self.get_song(full)

    # ------------------------------------------------------------------
    # 歌词
    # ------------------------------------------------------------------
    def save_lyric(self, path, target, lyric_text):
        """保存歌词到内嵌标签或外置 .lrc。"""
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        if target == "embedded":
            self.save_tags(full, {"embedded_lyric": lyric_text})
        else:
            _write_external_lyric(full, lyric_text)
        return self.get_song(full)

    def shift_lyric(self, path, target, offset_ms):
        """平移歌词时间轴并写回。"""
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        if target == "embedded":
            info = _read_tags(full)
            current = info.get("embedded_lyric") or ""
            if not current:
                raise MusicLibraryError("该歌曲没有内嵌歌词")
            lyric = shift_lrc(current, offset_ms)
            self.save_tags(full, {"embedded_lyric": lyric})
        else:
            lyric_path = _lyric_path_for(full)
            if not os.path.isfile(lyric_path):
                raise MusicLibraryError("该歌曲没有外置歌词文件")
            with open(lyric_path, "r", encoding="utf-8-sig", errors="ignore") as handle:
                current = handle.read()
            _write_external_lyric(full, shift_lrc(current, offset_ms))
        return self.get_song(full)

    # ------------------------------------------------------------------
    # 封面
    # ------------------------------------------------------------------
    def save_cover(self, path, cover_path=""):
        """把本地图片写入音频内嵌封面。"""
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        if not cover_path or not os.path.isfile(cover_path):
            raise MusicLibraryError("封面图片不存在")
        self.save_tags(full, {"cover_path": cover_path})
        return self.get_song(full)

    # ------------------------------------------------------------------
    # 重命名
    # ------------------------------------------------------------------
    def rename(self, path, new_filename):
        """重命名单个音频文件，并同步外置歌词文件名。"""
        full = _resolve_audio_path(path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("歌曲文件不存在")
        new_name = sanitize_filename(new_filename, 180)
        if not new_name:
            raise MusicLibraryError("文件名不能为空")
        ext = os.path.splitext(full)[1].lower()
        if not new_name.lower().endswith(ext):
            new_name += ext
        target = os.path.join(os.path.dirname(full), new_name)
        if os.path.normcase(target) == os.path.normcase(full):
            return target
        if os.path.exists(target):
            raise MusicLibraryError(f"目标文件已存在: {new_name}")
        os.rename(full, target)
        old_lrc = _lyric_path_for(full)
        if os.path.isfile(old_lrc):
            new_lrc = _lyric_path_for(target)
            if not os.path.exists(new_lrc):
                os.rename(old_lrc, new_lrc)
        return target

    def batch_rename(self, items, template):
        """批量重命名。items: [{path, title, artist, album, track}]。"""
        from music_downloader import apply_music_naming_format
        results = []
        errors = []
        for item in items or []:
            path = item.get("path") or ""
            try:
                full = _resolve_audio_path(path, self.dirs)
                if not full or not os.path.isfile(full):
                    raise MusicLibraryError("歌曲文件不存在")
                info = _read_tags(full)
                info.update({
                    "track": item.get("track") or info.get("track", ""),
                    "quality": "",
                    "ext": os.path.splitext(full)[1].lstrip("."),
                })
                base_name = apply_music_naming_format(template, info)
                new_path = self.rename(full, base_name)
                results.append({"from": full, "to": new_path})
            except Exception as exc:
                errors.append(f"{os.path.basename(path)}: {exc}")
        return {"renamed": len(results), "failed": len(errors),
                "items": results, "errors": errors}

    # ------------------------------------------------------------------
    # 替换
    # ------------------------------------------------------------------
    def replace_from_download(self, local_path, downloaded_audio, downloaded_lyric=""):
        """用已下载的音频替换本地旧版本（用户手动确认后调用）。

        与「搜索 → 下载 → 替换」分离：前端先调用标准下载接口
        ``/api/music/download`` 完成下载，成功后把下载结果传给本方法。

        - 保留源文件的**主文件名**，仅扩展名允许随新版本变化；
        - 删除旧音频与旧外置歌词；
        - 新歌词按新主文件名写入（扩展名固定 .lrc）。
        """
        full = _resolve_audio_path(local_path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("本地歌曲不存在")
        if not downloaded_audio or not os.path.isfile(downloaded_audio):
            raise MusicLibraryError("下载的音频文件不存在")

        old_ext = os.path.splitext(full)[1].lower()
        new_ext = os.path.splitext(downloaded_audio)[1].lower() or old_ext
        base_name = os.path.splitext(full)[0]  # 保留原主文件名
        target_audio = base_name + new_ext
        target_lrc = base_name + LYRIC_EXT

        # 目标若与源文件同名（扩展名也相同），用临时文件中转
        staging = target_audio + ".mm_replacing"
        staging_lrc = target_lrc + ".mm_replacing"
        try:
            # 先解析新歌词内容，绝不能把「歌词路径字符串」当作歌词文本写入。
            # downloaded_lyric 来自下载接口，可能是：
            #   a) 服务器上的 .lrc 文件路径（正常情况）
            #   b) 客户端看到的路径但服务器上不存在（容器/挂载差异）
            #   c) 直接的 LRC 文本
            new_lyric = None
            if isinstance(downloaded_lyric, str) and downloaded_lyric:
                if os.path.isfile(downloaded_lyric):
                    with open(downloaded_lyric, "r", encoding="utf-8", errors="replace") as handle:
                        new_lyric = handle.read()
                elif os.path.splitext(downloaded_lyric)[1].lower() == LYRIC_EXT.lower():
                    # 看起来是歌词路径但服务器上不存在：尝试下载音频同目录的同名 .lrc
                    sibling_lrc = os.path.splitext(downloaded_audio)[0] + LYRIC_EXT
                    if os.path.isfile(sibling_lrc):
                        with open(sibling_lrc, "r", encoding="utf-8", errors="replace") as handle:
                            new_lyric = handle.read()
                    # 否则视为无歌词，绝不把路径字符串写入文件
                else:
                    # 纯文本内容
                    new_lyric = downloaded_lyric

            # 把新歌词先写到临时文件（成功后再替换），避免中途失败留下半截歌词
            if new_lyric is not None:
                with open(staging_lrc, "w", encoding="utf-8") as handle:
                    handle.write(new_lyric)

            shutil.copy2(downloaded_audio, staging)
            # 原子替换音频
            os.replace(staging, target_audio)
            if os.path.normcase(full) != os.path.normcase(target_audio) and os.path.exists(full):
                os.remove(full)

            # 删除所有旧外置歌词（含 (1)/(2) 等副本），避免重复文件
            for old_lrc in _lyric_variants(base_name):
                if os.path.normcase(old_lrc) == os.path.normcase(target_lrc):
                    continue
                if os.path.isfile(old_lrc):
                    try:
                        os.remove(old_lrc)
                    except OSError:
                        pass

            # 新歌词可用则替换，否则删除无歌词文件，避免出现残留
            if os.path.isfile(staging_lrc):
                os.replace(staging_lrc, target_lrc)
            elif os.path.isfile(target_lrc):
                try:
                    os.remove(target_lrc)
                except OSError:
                    pass
        finally:
            for leftover in (staging, staging_lrc):
                if os.path.exists(leftover):
                    try:
                        os.remove(leftover)
                    except OSError:
                        pass
            if os.path.exists(staging):
                try:
                    os.remove(staging)
                except OSError:
                    pass

        return self.get_song(target_audio)

    def replace(self, local_path, source, song, quality, downloader, source_manager, searcher):
        """用搜索到的新版本替换本地歌曲（旧接口，保留兼容）。

        新流程请使用标准下载接口 + ``replace_from_download``。
        """
        full = _resolve_audio_path(local_path, self.dirs)
        if not full or not os.path.isfile(full):
            raise MusicLibraryError("本地歌曲不存在")

        url = source_manager.get_music_url(source, song, quality)
        if not url:
            raise MusicLibraryError("解析新版本下载地址失败")

        lyric_text = ""
        try:
            lyric_text = searcher.lyric(source, song)
        except Exception as exc:
            logging.warning(f"替换时获取歌词失败: {exc}")

        temp_dir = tempfile.mkdtemp(prefix="mm_replace_", dir=os.path.dirname(full))
        try:
            temp_audio = os.path.join(temp_dir, "new" + os.path.splitext(full)[1])
            resp = downloader.session.get(url, stream=True, timeout=(15, 120))
            if resp.status_code != 200:
                raise MusicLibraryError(f"下载新版本失败: HTTP {resp.status_code}")
            with open(temp_audio, "wb") as handle:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        handle.write(chunk)
            resp.close()
            if not os.path.getsize(temp_audio):
                raise MusicLibraryError("下载的新版本为空文件")

            old_info = _read_tags(full)
            meta = {k: (song.get(k) or old_info.get(k, "")) for k in
                    ("title", "artist", "album", "albumartist", "genre", "year", "track", "disc")}
            try:
                extra_meta = searcher.song_meta(source, song) or {}
                for key in ("year", "track", "disc", "albumartist", "genre"):
                    if not meta.get(key) and extra_meta.get(key):
                        meta[key] = extra_meta[key]
            except Exception:
                pass

            shutil.copystat(full, temp_audio)
            os.replace(temp_audio, full)

            cover_bytes = b""
            if song.get("cover"):
                try:
                    cover_bytes = downloader._fetch_cover(song["cover"])
                except Exception:
                    cover_bytes = b""
            downloader.embed_metadata(full, meta, cover_bytes=cover_bytes, lyric_text=lyric_text)
            if lyric_text:
                _write_external_lyric(full, lyric_text)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        return self.get_song(full)


# ----------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------

def _resolve_audio_path(path, dirs=None):
    """把相对/绝对路径解析为受控的歌曲路径（必须在已添加目录内）。"""
    if not path:
        return ""
    full = os.path.abspath(os.path.expanduser(path))
    allowed = [_normalize_dir(d) for d in (dirs or []) if d]
    if allowed and not any(full.startswith(root + os.sep) for root in allowed):
        raise MusicLibraryError("歌曲不在已添加的目录内")
    return full


def _read_cover_bytes(cover_path):
    """读取封面图片字节。"""
    try:
        with open(cover_path, "rb") as handle:
            data = handle.read()
        if len(data) > 5 * 1024 * 1024:
            raise MusicLibraryError("封面图片不能超过 5MB")
        return data
    except OSError as exc:
        raise MusicLibraryError(f"读取封面失败: {exc}") from exc


def lyric_preview(lrc_text, limit=4000):
    """截断歌词文本供前端展示。"""
    text = lrc_text or ""
    return text[:limit]

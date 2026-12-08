"""洛雪音源（LX Music 自定义源）管理。

洛雪自定义源是运行在 LX Music 宿主中的 JS 脚本，通过全局 `globalThis.lx`
与宿主通信。本模块负责：

1. 从配置读取洛雪音源脚本地址（支持 URL 下载与本地文件）；
2. 维护常驻的 Node 宿主进程（lx_source_host.js），把脚本挂成 HTTP 服务；
3. 对外提供 `get_music_url()`，取音乐直链。

宿主进程只在需要时启动，脚本更新后原地重载，不重启进程。
"""

import hashlib
import logging
import os
import shutil
import signal
import subprocess
import time

import requests


# Node 宿主监听端口（仅 127.0.0.1，与应用同容器内通信）
LX_HOST_PORT = int(os.environ.get("LX_HOST_PORT", "23331"))

# 洛雪音源脚本在容器内的落地路径
LX_SCRIPT_DIR = os.environ.get("LX_SCRIPT_DIR", "/tmp/lx_source")
LX_SCRIPT_PATH = os.path.join(LX_SCRIPT_DIR, "source.js")

# 宿主脚本路径（与本文件同目录）
LX_HOST_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lx_source_host.js")

# 宿主健康检查
LX_HOST_HEALTH_URL = f"http://127.0.0.1:{LX_HOST_PORT}/health"
LX_HOST_LOAD_URL = f"http://127.0.0.1:{LX_HOST_PORT}/load"
LX_HOST_DISPATCH_URL = f"http://127.0.0.1:{LX_HOST_PORT}/dispatch"

# 平台键 -> 展示名（与洛雪音源脚本的 source key 对齐）
PLATFORM_NAMES = {
    "wy": "网易云",
    "tx": "QQ音乐",
    "kg": "酷狗",
    "kw": "酷我",
    "mg": "咪咕",
    "qs": "汽水",
}

# 音质档位显示名（与洛雪脚本 qualitys 中的取值对应）
QUALITY_LABELS = {
    "32k": "32K",
    "64k": "64K",
    "128k": "128K",
    "256k": "256K",
    "320k": "320K",
    "flac": "FLAC",
    "flac24bit": "FLAC24",
    "hires": "HiRes",
    "atmos": "Atmos",
    "atmos_plus": "Atmos+",
    "master": "Master",
}

# 洛雪脚本未加载时的兜底音质列表（按常见能力从低到高）
DEFAULT_QUALITY_OPTIONS = {
    "wy": ["128k", "320k", "flac", "hires", "atmos", "master", "flac24bit"],
    "tx": ["128k", "320k", "flac", "hires", "atmos", "atmos_plus", "flac24bit"],
    "kg": ["128k", "320k", "flac", "hires", "atmos", "master", "flac24bit"],
    "kw": ["128k", "320k", "flac", "hires", "flac24bit"],
    "mg": ["128k", "320k", "flac", "hires", "flac24bit"],
    "qs": ["32k", "64k", "128k", "256k", "320k", "flac"],
}

# 各平台默认音质（脚本未声明或未指定时使用）
DEFAULT_QUALITY = {
    "wy": "320k",
    "tx": "320k",
    "kg": "320k",
    "kw": "320k",
    "mg": "320k",
    "qs": "320k",
}

# 播放默认音质：128K 标准音质，不可用时就近升降级
PLAYBACK_QUALITY = "128k"

# 音质档位近似码率（kbps），用于「就近选择可用音质」
QUALITY_BITRATES = {
    "32k": 32,
    "64k": 64,
    "128k": 128,
    "256k": 256,
    "320k": 320,
    "flac": 1411,
    "flac24bit": 2822,
    "hires": 2822,
    "atmos": 768,
    "atmos_plus": 768,
    "master": 2822,
}

# 搜索结果里常见的「歌曲级音质标记」字段名 → 标准音质值
SONG_QUALITY_HINTS = {
    "hasflac": "flac",
    "hashires": "hires",
    "has_hires": "hires",
    "superquality": "hires",
    "hasatmos": "atmos",
    "has_master": "master",
}


def _truthy(value):
    """判断平台返回的能力标记是否为真。"""
    return value not in (False, 0, "0", "", None, "false", "False")


def _collect_quality_hint(hints, key, value):
    """把一个字段尝试解析成音质标记。"""
    if not _truthy(value):
        return
    key = str(key).lower()
    if key in QUALITY_LABELS:
        hints.add(key)
    elif key.startswith("size_"):
        quality = key[len("size_"):]
        if quality in QUALITY_LABELS:
            hints.add(quality)
    elif key in SONG_QUALITY_HINTS:
        hints.add(SONG_QUALITY_HINTS[key])


def _quality_hints_from_song(song):
    """从搜索结果中尽力提取歌曲实际支持的音质。

    洛雪脚本声明的是平台级能力；这里再读搜索结果里常见的
    size_xxx / hasFlac / privilege 等字段做收窄。字段不存在时返回空集合，
    由调用方回退到平台级列表。
    """
    hints = set()
    if not isinstance(song, dict):
        return hints
    containers = [song]
    extra = song.get("extra")
    if isinstance(extra, dict):
        containers.append(extra)
    for container in containers:
        for key, value in container.items():
            if isinstance(value, dict):
                for sub_key, sub_value in value.items():
                    _collect_quality_hint(hints, sub_key, sub_value)
            else:
                _collect_quality_hint(hints, key, value)
    return hints


class MusicSourceError(RuntimeError):
    """洛雪音源相关错误。"""


class LxSourceHost:
    """洛雪音源 Node 宿主进程管理器（单例）。"""

    _instance = None

    def __init__(self):
        self.process = None
        self.script_hash = ""
        self.sources = {}
        self._last_check = 0.0

    @classmethod
    def instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ------------------------------------------------------------------
    # 宿主进程
    # ------------------------------------------------------------------
    def _node_binary(self):
        """定位 node 可执行文件。"""
        return shutil.which("node") or shutil.which("nodejs")

    def is_running(self):
        return self.process is not None and self.process.poll() is None

    def _kill_orphan_host(self):
        """清理残留的宿主进程。

        宿主可能在应用重启后仍然存活（端口被占用），但它没有加载脚本，
        此时新的宿主进程起不来（端口冲突），表现为「未注册 request handler」。

        这里逐个匹配「命令行包含宿主脚本路径且是 node 进程」的 PID 后结束它。
        不使用 pkill -f：那会连带匹配到自身命令行（容器主进程的命令行里
        也可能出现脚本名），有误杀风险。
        """
        try:
            result = subprocess.run(
                ["ps", "-eo", "pid,args"],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return

        script_name = os.path.basename(LX_HOST_SCRIPT)
        killed = False
        for line in result.stdout.decode("utf-8", errors="ignore").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            pid_text, cmdline = parts
            if not pid_text.isdigit():
                continue
            if script_name not in cmdline:
                continue
            # 只结束 node 进程，且排除自己
            if "node" not in os.path.basename(cmdline.split()[0]):
                continue
            if int(pid_text) in (os.getpid(), os.getppid()):
                continue
            try:
                os.kill(int(pid_text), signal.SIGTERM)
                killed = True
            except (OSError, ValueError):
                continue
        if killed:
            logging.info("已清理残留的洛雪音源宿主进程")
            time.sleep(1.0)

    def start(self):
        """启动宿主进程（幂等）。"""
        if self.is_running():
            return True

        node = self._node_binary()
        if not node:
            raise MusicSourceError(
                "未找到 node 运行时，无法加载洛雪音源脚本。"
                "请确认镜像已安装 nodejs，或在设置中指定 node 路径。"
            )
        if not os.path.exists(LX_HOST_SCRIPT):
            raise MusicSourceError(f"宿主脚本不存在: {LX_HOST_SCRIPT}")

        env = os.environ.copy()
        env["LX_HOST_PORT"] = str(LX_HOST_PORT)

        # 端口可能已被上一次的孤儿宿主占用：先清一次，避免新进程起不来
        self._kill_orphan_host()

        try:
            self.process = subprocess.Popen(
                [node, LX_HOST_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
        except OSError as exc:
            self.process = None
            raise MusicSourceError(f"启动洛雪音源宿主失败: {exc}") from exc

        # 等待端口就绪
        deadline = time.time() + 15
        while time.time() < deadline:
            if not self.is_running():
                raise MusicSourceError("洛雪音源宿主启动后立即退出")
            try:
                resp = requests.get(LX_HOST_HEALTH_URL, timeout=2)
                if resp.status_code == 200:
                    logging.info("洛雪音源宿主已就绪")
                    return True
            except requests.RequestException:
                time.sleep(0.3)
        raise MusicSourceError("洛雪音源宿主启动超时")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            try:
                os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
            except (OSError, AttributeError):
                try:
                    self.process.terminate()
                except OSError:
                    pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    self.process.kill()
                except OSError:
                    pass
        self.process = None

    def health(self):
        """读取宿主健康状态。"""
        try:
            resp = requests.get(LX_HOST_HEALTH_URL, timeout=3)
            if resp.status_code == 200:
                return resp.json()
        except requests.RequestException:
            pass
        return None

    # ------------------------------------------------------------------
    # 脚本加载
    # ------------------------------------------------------------------
    def load_script(self, script_path):
        """让宿主加载指定脚本。"""
        self.start()
        try:
            resp = requests.post(
                LX_HOST_LOAD_URL,
                json={"scriptPath": script_path},
                timeout=30,
            )
        except requests.RequestException as exc:
            raise MusicSourceError(f"加载洛雪音源脚本失败: {exc}") from exc

        try:
            payload = resp.json()
        except ValueError:
            raise MusicSourceError("洛雪音源宿主返回了非 JSON 响应")

        if not payload.get("ok"):
            raise MusicSourceError(payload.get("error") or "加载洛雪音源脚本失败")

        self.script_hash = payload.get("scriptHash", "")
        self.sources = payload.get("sources", {}) or {}
        logging.info(f"洛雪音源脚本已加载, 支持平台: {', '.join(sorted(self.sources))}")
        return self.sources

    def dispatch(self, action, source, info, quality=""):
        """调用脚本注册的 handler。"""
        try:
            resp = requests.post(
                LX_HOST_DISPATCH_URL,
                json={
                    "action": action,
                    "source": source,
                    "info": info,
                    "quality": quality,
                },
                timeout=45,
            )
        except requests.RequestException as exc:
            raise MusicSourceError(f"调用洛雪音源脚本失败: {exc}") from exc

        try:
            payload = resp.json()
        except ValueError:
            raise MusicSourceError("洛雪音源宿主返回了非 JSON 响应")

        if not payload.get("ok"):
            raise MusicSourceError(payload.get("error") or "洛雪音源脚本执行失败")
        return payload.get("result")


def _download_script(url, dest_path):
    """下载洛雪音源脚本到本地。"""
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        raise MusicSourceError(f"下载洛雪音源脚本失败: {exc}") from exc

    if resp.status_code != 200:
        raise MusicSourceError(f"下载洛雪音源脚本失败: HTTP {resp.status_code}")

    text = resp.text
    if not text.strip():
        raise MusicSourceError("下载到的洛雪音源脚本为空")

    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return text


def sync_source_script(config):
    """按配置同步洛雪音源脚本。

    配置项：
      music_lx_source_url   —— 音源脚本地址（http/https URL），可留空
      music_lx_source_file  —— 本地脚本文件路径（可留空，与 URL 二选一）

    返回 (script_path, script_hash)
    """
    url = (config.get("music_lx_source_url") or "").strip()
    local_file = (config.get("music_lx_source_file") or "").strip()

    os.makedirs(LX_SCRIPT_DIR, exist_ok=True)

    if url:
        text = _download_script(url, LX_SCRIPT_PATH)
        script_path = LX_SCRIPT_PATH
    elif local_file:
        if not os.path.exists(local_file):
            raise MusicSourceError(f"洛雪音源脚本文件不存在: {local_file}")
        text = ""
        with open(local_file, "r", encoding="utf-8") as handle:
            text = handle.read()
        script_path = local_file
    else:
        raise MusicSourceError("未配置洛雪音源脚本地址（music_lx_source_url）")

    return script_path, hashlib.md5(text.encode("utf-8")).hexdigest()


class MusicSource:
    """洛雪音源门面：搜索结果 → 音乐直链。"""

    def __init__(self, config):
        self.config = config or {}
        self.host = LxSourceHost.instance()

    def ensure_ready(self, force_reload=False):
        """确保宿主已加载当前配置的音源脚本。

        自愈场景：
          - 宿主进程已退出 —— 重新启动；
          - 宿主进程在跑但没加载脚本（应用重启后残留的孤儿进程）——
            结束残留进程再重启，否则新进程抢不到端口；
          - 脚本内容变了（配置指向新地址）—— 原地重载。
        """
        script_path, script_hash = sync_source_script(self.config)

        need_reload = force_reload or script_hash != self.host.script_hash
        if not need_reload:
            health = self.host.health()
            if health is None:
                # 宿主没响应：可能进程已死或端口被占
                if self.host.is_running():
                    self.host.stop()
                else:
                    self.host._kill_orphan_host()
                need_reload = True
            elif not health.get("loaded"):
                # 宿主活着但没有可用 handler，重启它
                logging.warning("洛雪音源宿主未加载脚本，重启宿主进程")
                self.host.stop()
                self.host._kill_orphan_host()
                need_reload = True

        if need_reload:
            self.host.load_script(script_path)
        return self.host.sources

    def available_sources(self):
        """返回当前脚本支持的平台列表。"""
        health = self.host.health()
        if health and health.get("sources"):
            return sorted(health["sources"].keys())
        return []

    def quality_options(self, source, song=None, sources=None):
        """返回某首歌在该平台可选的音质列表。

        Args:
            source: 平台键
            song: 单条搜索结果，可选；用于按歌曲级标记收窄平台能力
            sources: 已加载的脚本 sources 元数据，可选；避免逐条结果重复访问宿主

        Returns:
            [{"value": "320k", "label": "320K"}, ...]
        """
        if sources is None:
            try:
                sources = self.ensure_ready()
            except Exception as exc:
                logging.warning(f"读取洛雪音质声明失败，使用兜底列表: {exc}")
                sources = {}

        entry = sources.get(source) or {}
        declared = entry.get("qualitys") or []
        if isinstance(declared, str):
            declared = [declared]
        declared = [str(q) for q in declared if str(q)]
        if not declared:
            declared = list(DEFAULT_QUALITY_OPTIONS.get(source, ["128k", "320k", "flac"]))

        hints = _quality_hints_from_song(song)
        if hints:
            narrowed = [q for q in declared if q in hints]
            # 脚本未声明但搜索结果明确支持的档位也保留，避免漏掉能力
            for quality in hints:
                if quality not in narrowed:
                    narrowed.append(quality)
            if narrowed:
                declared = narrowed

        return [
            {"value": quality, "label": QUALITY_LABELS.get(quality, quality.upper())}
            for quality in declared
        ]

    def get_music_url(self, source, music_info, quality=""):
        """取音乐直链。

        Args:
            source: 平台键（wy/tx/kg/kw/mg/qs）
            music_info: 传给洛雪脚本的歌曲信息字典
            quality: 音质档位，空则用平台默认值
        """
        self.ensure_ready()

        if not quality:
            quality = DEFAULT_QUALITY.get(source, "320k")

        info = dict(music_info or {})
        extra = info.pop("extra", None) or {}
        if isinstance(extra, str):
            extra = {}
        # 搜索结果里的平台标识字段平铺进 musicInfo
        for key, value in extra.items():
            if value:
                info.setdefault(key, value)

        # 洛雪脚本按 hash → songmid → id 顺序取歌 ID，
        # 因此把平台标识同时写进这三个键，兼容不同脚本的取值顺序。
        song_id = self._resolve_song_id(source, info)
        if not song_id:
            raise MusicSourceError(f"无法确定歌曲 ID（平台 {source}）")
        info["hash"] = song_id
        info["songmid"] = song_id
        info["id"] = song_id
        result = self.host.dispatch(
            "musicUrl",
            source,
            {"type": quality, "musicInfo": info},
            quality,
        )
        if not isinstance(result, str) or not result.strip():
            raise MusicSourceError(f"洛雪音源未返回播放地址（平台 {source}）")
        return result.strip()

    @staticmethod
    def _resolve_song_id(source, info):
        """按平台挑出洛雪脚本认的歌曲标识。

        各平台标识形态不同：
          kg —— 32 位十六进制 hash
          kw —— MUSIC_ 前缀的 rid（去掉前缀）
          tx —— media_mid（不是 songmid，用 songmid 取不到真实地址）
          wy —— 数字歌曲 ID
          mg —— songId
          qs —— track_id
        """
        candidates = []
        if source == "kg":
            candidates = [info.get("hash"), info.get("songmid"), info.get("id")]
        elif source == "kw":
            rid = info.get("musicrid") or ""
            candidates = [
                rid.replace("MUSIC_", "") if rid else "",
                info.get("songmid"),
                info.get("id"),
            ]
        elif source == "tx":
            candidates = [
                info.get("strMediaMid"),
                info.get("media_mid"),
                info.get("songmid"),
                info.get("id"),
            ]
        elif source == "mg":
            candidates = [info.get("songId"), info.get("songmid"), info.get("id")]
        elif source == "qs":
            candidates = [info.get("track_id"), info.get("songmid"), info.get("id")]
        else:
            candidates = [info.get("songmid"), info.get("id"), info.get("hash")]

        for value in candidates:
            if value:
                return str(value)
        return ""

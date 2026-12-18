/**
 * 全局悬浮播放器
 *
 * 挂载在 base.html，任何页面都能播放音乐并调出控制：
 *   - 播放列表支持多曲队列，上一首/下一曲/播放暂停
 *   - 自定义进度条（可拖动 seek），显示当前时间与总时长
 *   - 歌词逐行高亮滚动
 *   - 当前曲目、队列与播放进度写入 sessionStorage，切换页面后自动续播
 *
 * 对外 API（供各页面调用）：
 *   window.MusicPlayer.play(song, source, options)  播放单曲
 *   window.MusicPlayer.playList(songs, source, index) 播放整个列表
 *   window.MusicPlayer.setLyric(lrcText)             设置歌词
 *   window.MusicPlayer.isReady                       是否已初始化
 */
(function (window, document) {
    'use strict';

    var STORAGE_KEY = 'mediamaster_music_player';
    var LYRIC_KEY = 'mediamaster_music_lyric';

    var state = {
        songs: [],
        index: -1,
        source: '',
        playing: false,
        lyricLines: [],
        volume: 0.9,
        muted: false,
        showPlaylist: false,
        restoring: false
    };

    var el = {};
    var audio = null;
    var lyricTimer = null;
    var dockTimer = null;
    var DOCK_DELAY = 6000;
    var notify = function () {};

    function fmtTime(seconds) {
        if (!seconds || isNaN(seconds) || seconds < 0) return '00:00';
        var total = Math.floor(seconds);
        var m = Math.floor(total / 60);
        var s = total % 60;
        return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
    }

    function saveState() {
        try {
            window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify({
                songs: state.songs,
                index: state.index,
                source: state.source,
                time: audio ? audio.currentTime : 0,
                volume: state.volume,
                muted: state.muted
            }));
        } catch (e) { /* 忽略存储异常 */ }
    }

    function loadState() {
        try {
            var raw = window.sessionStorage.getItem(STORAGE_KEY);
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    function saveLyric() {
        try {
            window.sessionStorage.setItem(LYRIC_KEY, JSON.stringify(state.lyricLines));
        } catch (e) { /* 忽略 */ }
    }

    function loadLyric() {
        try {
            var raw = window.sessionStorage.getItem(LYRIC_KEY);
            return raw ? JSON.parse(raw) : [];
        } catch (e) {
            return [];
        }
    }

    /** 解析 LRC 文本为带时间戳的行 */
    function parseLrc(text) {
        var lines = [];
        String(text || '').split(/\r?\n/).forEach(function (line) {
            var match = line.match(/^\[(\d{1,2}):(\d{2}(?:\.\d+)?)\](.*)$/);
            if (match) {
                lines.push({
                    time: parseInt(match[1], 10) * 60 + parseFloat(match[2]),
                    text: match[3]
                });
            } else if (line.trim()) {
                lines.push({ time: -1, text: line.trim() });
            }
        });
        return lines;
    }

    function renderLyrics() {
        if (!el.lyrics) return;
        el.lyrics.innerHTML = '';
        if (!state.lyricLines.length) {
            el.lyrics.innerHTML = '<div class="text-muted">暂无歌词</div>';
            return;
        }
        state.lyricLines.forEach(function (line, index) {
            var div = document.createElement('div');
            div.className = 'lyric-line';
            div.setAttribute('data-index', index);
            div.textContent = line.text || '♪';
            el.lyrics.appendChild(div);
        });
        highlightLyric();
    }

    function highlightLyric() {
        if (!state.lyricLines.length || !audio) return;
        var activeIndex = -1;
        for (var i = 0; i < state.lyricLines.length; i++) {
            if (state.lyricLines[i].time >= 0 && state.lyricLines[i].time <= audio.currentTime) {
                activeIndex = i;
            } else if (state.lyricLines[i].time > audio.currentTime) {
                break;
            }
        }
        // 还没有唱到第一句时也显示首行，避免歌词区域空白
        if (activeIndex < 0) activeIndex = 0;
        var nodes = el.lyrics.querySelectorAll('.lyric-line');
        for (var j = 0; j < nodes.length; j++) {
            nodes[j].classList.remove('active');
        }
        var active = nodes[activeIndex];
        if (active) {
            active.classList.add('active');
        }
    }

    function updateProgress() {
        var total = audio && isFinite(audio.duration) ? audio.duration : 0;
        var current = audio ? audio.currentTime : 0;
        var percent = total ? Math.min(100, (current / total) * 100) : 0;
        if (el.bar) el.bar.style.width = percent + '%';
        if (el.dot) el.dot.style.left = percent + '%';
        if (el.current) el.current.textContent = fmtTime(current);
        if (el.total) el.total.textContent = fmtTime(total);
        highlightLyric();
    }

    function updatePlayIcon() {
        if (!el.play) return;
        el.play.innerHTML = state.playing
            ? '<i class="bi bi-pause-fill"></i>'
            : '<i class="bi bi-play-fill"></i>';
        el.play.setAttribute('title', state.playing ? '暂停' : '播放');
    }

    function updateMeta() {
        var song = state.songs[state.index];
        if (!song) {
            el.title.textContent = '未播放';
            el.artist.textContent = '—';
            el.cover.src = '';
            el.cover.style.visibility = 'hidden';
            return;
        }
        el.title.textContent = song.title || '未知曲名';
        el.artist.textContent = song.artist || '未知歌手';
        if (song.cover) {
            el.cover.src = song.cover;
            el.cover.style.visibility = 'visible';
        } else {
            el.cover.removeAttribute('src');
            el.cover.style.visibility = 'hidden';
        }
        document.title = state.playing
            ? '▶ ' + (song.title || '音乐播放') + ' - 影视订阅管理系统'
            : (song.title ? song.title + ' - 影视订阅管理系统' : '影视订阅管理系统');
    }

    function renderPlaylist() {
        if (!el.playlist) return;
        el.playlist.innerHTML = '';
        if (!state.songs.length) {
            var empty = document.createElement('div');
            empty.className = 'music-player-empty';
            empty.textContent = '播放列表为空';
            el.playlist.appendChild(empty);
            return;
        }
        state.songs.forEach(function (song, index) {
            var item = document.createElement('div');
            item.className = 'music-player-playlist-item' + (index === state.index ? ' current' : '');
            var idx = document.createElement('span');
            idx.className = 'idx';
            idx.textContent = index + 1;
            var info = document.createElement('div');
            info.className = 'info';
            var name = document.createElement('div');
            name.className = 'name';
            name.textContent = song.title || '未知曲名';
            var singer = document.createElement('div');
            singer.className = 'singer';
            singer.textContent = song.artist || '';
            info.appendChild(name);
            info.appendChild(singer);
            item.appendChild(idx);
            item.appendChild(info);
            item.addEventListener('click', function () {
                playIndex(index, true);
            });
            el.playlist.appendChild(item);
        });
    }

    function showPlayer(expand) {
        if (!el.root) return;
        el.root.style.display = 'block';
        el.root.classList.remove('docked');
        el.root.classList.toggle('expanded', !!expand);
        scheduleDock(8000);
    }

    /** 自动贴边隐藏 */
    function scheduleDock(delay) {
        if (dockTimer) clearTimeout(dockTimer);
        dockTimer = setTimeout(function () {
            if (el.root && el.root.style.display !== 'none' && state.songs.length) {
                el.root.classList.add('docked');
            }
        }, typeof delay === 'number' ? delay : DOCK_DELAY);
    }

    function undockPlayer() {
        if (!el.root) return;
        el.root.classList.remove('docked');
        scheduleDock(DOCK_DELAY);
    }

    /** 拉取播放地址 */
    function resolveUrl(song, source, callback) {
        // 本地歌曲等场景已提供直链，直接使用，不再走洛雪音源
        if (song && song.url) {
            callback(null, song.url);
            return;
        }
        var xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/music/url', true);
        xhr.setRequestHeader('Content-Type', 'application/json');
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== 4) return;
            if (xhr.status >= 200 && xhr.status < 300) {
                var res = {};
                try {
                    res = JSON.parse(xhr.responseText);
                } catch (e) { /* 忽略 */ }
                if (res && res.success && res.url) {
                    callback(null, res.url);
                } else {
                    callback((res && res.message) || '获取播放地址失败');
                }
            } else {
                var msg = '获取播放地址失败';
                try {
                    var err = JSON.parse(xhr.responseText);
                    if (err && err.message) msg = err.message;
                } catch (e) { /* 忽略 */ }
                callback(msg);
            }
        };
        // 播放音质由后端统一决定（128K 标准，缺失时就近升降级）
        xhr.send(JSON.stringify({
            source: source || song.source,
            song: song
        }));
    }

    /** 拉取歌词 */
    function fetchLyric(song, source) {
        // 本地歌曲已带歌词文本，直接注入
        if (song && typeof song.lyric_text === 'string') {
            setLyric(song.lyric_text);
            return;
        }
        var xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/music/lyric', true);
        xhr.setRequestHeader('Content-Type', 'application/json');
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== 4) return;
            if (xhr.status >= 200 && xhr.status < 300) {
                var res = {};
                try {
                    res = JSON.parse(xhr.responseText);
                } catch (e) { /* 忽略 */ }
                setLyric(res && res.success ? res.lyric : '');
            } else {
                setLyric('');
            }
        };
        xhr.send(JSON.stringify({ source: source || song.source, song: song }));
    }

    function setLyric(lrcText) {
        state.lyricLines = parseLrc(lrcText);
        saveLyric();
        renderLyrics();
    }

    function playIndex(index, autoplay) {
        if (index < 0 || index >= state.songs.length) return;
        var song = state.songs[index];
        state.index = index;
        if (song.source) state.source = song.source;
        updateMeta();
        renderPlaylist();
        showPlayer(true);

        if (!autoplay) {
            saveState();
            return;
        }

        notify('正在获取播放地址：' + (song.title || ''), 'info');
        resolveUrl(song, state.source, function (err, url) {
            if (err) {
                notify(err, 'error');
                state.playing = false;
                updatePlayIcon();
                return;
            }
            audio.src = url;
            audio.play().then(function () {
                state.playing = true;
                updatePlayIcon();
                saveState();
            })['catch'](function () {
                state.playing = false;
                updatePlayIcon();
                notify('浏览器阻止了自动播放，请点击播放按钮', 'warning');
            });
            fetchLyric(song, state.source);
        });
    }

    function togglePlay() {
        if (state.index < 0) {
            notify('请先在音乐页搜索并选择歌曲', 'info');
            return;
        }
        if (!audio.getAttribute('src')) {
            playIndex(state.index, true);
            return;
        }
        if (audio.paused) {
            audio.play().then(function () {
                state.playing = true;
                updatePlayIcon();
            })['catch'](function () {
                notify('浏览器阻止了自动播放，请稍后重试', 'warning');
            });
        } else {
            audio.pause();
            state.playing = false;
            updatePlayIcon();
        }
    }

    function next(auto) {
        if (!state.songs.length) return;
        var nextIndex = state.index + 1;
        if (nextIndex >= state.songs.length) {
            if (auto) {
                // 列表播完自动循环到第一首
                nextIndex = 0;
            } else {
                notify('已经是最后一首了', 'info');
                return;
            }
        }
        playIndex(nextIndex, true);
    }

    function prev() {
        if (!state.songs.length) return;
        // 播放超过 3 秒时，上一首先回到本曲开头
        if (audio && audio.currentTime > 3) {
            audio.currentTime = 0;
            return;
        }
        var prevIndex = state.index - 1;
        if (prevIndex < 0) prevIndex = state.songs.length - 1;
        playIndex(prevIndex, true);
    }

    function seekByRatio(ratio) {
        if (!audio || !isFinite(audio.duration) || !audio.duration) return;
        audio.currentTime = Math.max(0, Math.min(audio.duration, audio.duration * ratio));
        updateProgress();
        saveState();
    }

    function setVolume(value) {
        state.volume = value;
        audio.volume = value;
        audio.muted = state.muted;
        if (el.volume) el.volume.value = String(value);
        saveState();
    }

    /** 对外 API：播放单曲 */
    function play(song, source) {
        if (!song) return;
        var list = [song];
        state.songs = list;
        state.source = source || song.source || '';
        playIndex(0, true);
    }

    /** 对外 API：播放整个列表（可选从指定下标开始） */
    function playList(songs, source, startIndex) {
        if (!songs || !songs.length) return;
        state.songs = songs.slice();
        state.source = source || (songs[0] && songs[0].source) || '';
        var index = typeof startIndex === 'number' ? startIndex : 0;
        if (index < 0 || index >= state.songs.length) index = 0;
        playIndex(index, true);
    }

    /** 对外 API：追加到播放列表 */
    function addToPlaylist(songs, source) {
        if (!songs || !songs.length) return;
        var list = Array.isArray(songs) ? songs : [songs];
        state.songs = state.songs.concat(list);
        if (source && !state.source) state.source = source;
        renderPlaylist();
        saveState();
        notify('已加入播放列表（' + list.length + ' 首）', 'success');
    }

    /** 对外 API：设置歌词（不经过接口） */
    function setLyricText(text) {
        setLyric(text);
    }

    function bindEvents() {
        el.handle.addEventListener('click', function () {
            el.root.classList.toggle('expanded');
            scheduleDock(8000);
        });

        // 点击迷你栏的空白区域也能展开播放器
        el.root.addEventListener('click', function (event) {
            undockPlayer();
            if (event.target.closest('button, input, .music-player-progress, .music-player-playlist')) return;
            el.root.classList.add('expanded');
        });

        // 鼠标移入即贴边恢复，移出后自动隐藏
        el.root.addEventListener('mouseenter', function () { undockPlayer(); });
        el.root.addEventListener('mousemove', function () { undockPlayer(); });
        el.root.addEventListener('mouseleave', function () { scheduleDock(1200); });

        el.dockTab.addEventListener('click', function (event) {
            event.stopPropagation();
            undockPlayer();
        });

        el.play.addEventListener('click', togglePlay);
        el.prev.addEventListener('click', prev);
        el.next.addEventListener('click', function () { next(false); });
        el.listBtn.addEventListener('click', function () {
            state.showPlaylist = !state.showPlaylist;
            if (state.showPlaylist) {
                el.root.classList.add('expanded');
            }
            el.playlist.style.display = state.showPlaylist ? 'block' : 'none';
            el.listBtn.classList.toggle('active', state.showPlaylist);
            if (state.showPlaylist) renderPlaylist();
        });
        el.close.addEventListener('click', function () {
            audio.pause();
            state.playing = false;
            updatePlayIcon();
            el.root.style.display = 'none';
            el.root.classList.remove('expanded');
            el.root.classList.remove('docked');
            if (dockTimer) {
                clearTimeout(dockTimer);
                dockTimer = null;
            }
            state.songs = [];
            state.index = -1;
            try {
                window.sessionStorage.removeItem(STORAGE_KEY);
                window.sessionStorage.removeItem(LYRIC_KEY);
            } catch (e) { /* 忽略 */ }
            updateMeta();
        });

        // 进度条：点击与拖动 seek
        var dragging = false;
        function ratioFromEvent(event) {
            var rect = el.progress.getBoundingClientRect();
            var clientX = event.touches ? event.touches[0].clientX : event.clientX;
            var ratio = (clientX - rect.left) / (rect.width || 1);
            return Math.max(0, Math.min(1, ratio));
        }
        el.progress.addEventListener('mousedown', function (event) {
            dragging = true;
            seekByRatio(ratioFromEvent(event));
        });
        el.progress.addEventListener('mousemove', function (event) {
            if (dragging) seekByRatio(ratioFromEvent(event));
        });
        document.addEventListener('mouseup', function () {
            dragging = false;
        });
        el.progress.addEventListener('touchstart', function (event) {
            seekByRatio(ratioFromEvent(event));
        }, { passive: true });
        el.progress.addEventListener('touchmove', function (event) {
            seekByRatio(ratioFromEvent(event));
        }, { passive: true });

        el.volume.addEventListener('input', function () {
            state.muted = false;
            setVolume(parseFloat(el.volume.value));
        });

        audio.addEventListener('timeupdate', function () {
            updateProgress();
        });
        audio.addEventListener('durationchange', updateProgress);
        audio.addEventListener('loadedmetadata', updateProgress);
        audio.addEventListener('play', function () {
            state.playing = true;
            updatePlayIcon();
            scheduleDock(8000);
        });
        audio.addEventListener('pause', function () {
            state.playing = false;
            updatePlayIcon();
            scheduleDock(4000);
        });
        audio.addEventListener('ended', function () {
            state.playing = false;
            updatePlayIcon();
            saveState();
            next(true);
        });
        audio.addEventListener('error', function () {
            state.playing = false;
            updatePlayIcon();
        });

        window.addEventListener('beforeunload', saveState);
    }

    /** 恢复上次的播放状态（跨页面续播） */
    function restore() {
        var saved = loadState();
        if (!saved || !saved.songs || !saved.songs.length) return;
        state.songs = saved.songs;
        state.index = typeof saved.index === 'number' ? saved.index : -1;
        state.source = saved.source || '';
        state.volume = typeof saved.volume === 'number' ? saved.volume : 0.9;
        state.muted = !!saved.muted;
        state.lyricLines = loadLyric();

        updateMeta();
        renderLyrics();
        renderPlaylist();
        showPlayer(false);
        el.root.classList.remove('expanded');
        audio.volume = state.volume;
        audio.muted = state.muted;
        el.volume.value = String(state.volume);

        if (state.index < 0 || state.index >= state.songs.length) return;
        var song = state.songs[state.index];
        state.restoring = true;
        resolveUrl(song, state.source, function (err, url) {
            state.restoring = false;
            if (err) return;
            audio.src = url;
            var seekTo = (saved.time && isFinite(saved.time)) ? saved.time : 0;
            var applySeek = function () {
                if (seekTo > 0 && isFinite(audio.duration)) {
                    try {
                        audio.currentTime = Math.min(seekTo, audio.duration);
                    } catch (e) { /* 忽略 */ }
                }
                updateProgress();
            };
            if (audio.readyState >= 1) {
                applySeek();
            } else {
                audio.addEventListener('loadedmetadata', applySeek, { once: true });
            }
            // 浏览器策略通常要求用户交互后才允许出声，这里尽力自动续播
            audio.play().then(function () {
                state.playing = true;
                updatePlayIcon();
            })['catch'](function () {
                state.playing = false;
                updatePlayIcon();
            });
        });
    }

    function init() {
        if (!document.getElementById('music-player-root')) return;

        el.root = document.getElementById('music-player-root');
        el.handle = document.getElementById('music-player-handle');
        el.cover = document.getElementById('music-player-cover');
        el.title = document.getElementById('music-player-title');
        el.artist = document.getElementById('music-player-artist');
        el.progress = document.getElementById('music-player-progress');
        el.bar = document.getElementById('music-player-progress-bar');
        el.dot = document.getElementById('music-player-progress-dot');
        el.current = document.getElementById('music-player-current');
        el.total = document.getElementById('music-player-total');
        el.play = document.getElementById('music-player-play');
        el.prev = document.getElementById('music-player-prev');
        el.next = document.getElementById('music-player-next');
        el.listBtn = document.getElementById('music-player-list-btn');
        el.playlist = document.getElementById('music-player-playlist');
        el.lyrics = document.getElementById('music-player-lyrics');
        el.volume = document.getElementById('music-player-volume');
        el.close = document.getElementById('music-player-close');
        el.dockTab = document.getElementById('music-player-dock-tab');

        audio = document.getElementById('music-audio');
        if (!audio) return;

        if (typeof window.showToast === 'function') {
            notify = function (message, type) {
                window.showToast(message, type || 'info');
            };
        }

        el.playlist.style.display = 'none';
        bindEvents();
        updateMeta();
        updatePlayIcon();
        renderPlaylist();
        restore();

        window.MusicPlayer = {
            play: play,
            playList: playList,
            addToPlaylist: addToPlaylist,
            setLyric: setLyricText,
            next: function () { next(false); },
            prev: prev,
            toggle: togglePlay,
            isReady: true
        };
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})(window, document);

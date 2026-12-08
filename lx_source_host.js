/**
 * lx_source_host.js —— 洛雪自定义源脚本宿主
 *
 * 洛雪（LX Music）自定义源是运行在 Electron 宿主中的 JS 脚本，通过全局
 * `globalThis.lx` 与宿主通信：
 *   lx.on(EVENT_NAMES.request, handler)  注册动作处理器
 *   lx.send(EVENT_NAMES.inited, data)     上报脚本能力
 *   lx.request(url, options, callback)    发起 HTTP 请求（回调式）
 *   lx.env / lx.version                   运行环境标识
 *
 * 本模块在 Node 中模拟上述宿主 API，把脚本挂载成一个本地 HTTP 服务，
 * 供 Python 侧（music_source.py）调用，从而拿到音乐直链。
 *
 * 设计要点：
 *  - 脚本上下文常驻：洛雪脚本在初始化时注册 handler，若每次请求都重新
 *    执行脚本，会丢失脚本内部状态（如登录态、缓存），也浪费时间。
 *  - 换脚本不重启进程：收到新的脚本内容时原地重新加载，保留服务可用性。
 *  - 动作白名单：只放行 musicUrl / lyric 等洛雪标准动作。
 */

const fs = require('fs');
const http = require('http');
const https = require('https');
const { URL } = require('url');
const { spawn } = require('child_process');

const HOST_PORT = parseInt(process.env.LX_HOST_PORT || '23331', 10);
const HOST_TOKEN = process.env.LX_HOST_TOKEN || '';

/** 洛雪事件名常量（与 LX Music 桌面版一致） */
const EVENT_NAMES = {
  request: 'request',
  inited: 'inited',
  updateAlert: 'updateAlert',
};

/** 允许脚本注册的动作 */
const ALLOWED_ACTIONS = new Set(['musicUrl', 'lyric', 'musicInfo']);

/** 当前已加载的脚本状态 */
const state = {
  scriptPath: '',
  scriptHash: '',
  /** @type {Function|null} 脚本注册的 request handler */
  handler: null,
  /** 脚本通过 send(inited) 上报的能力 */
  sources: {},
  loadedAt: null,
  lastError: '',
  /** 脚本内部 console 输出（最近若干条），便于排查 */
  logs: [],
};

/**
 * 脚本 console 转发。
 *
 * 注意：这里必须直接写 process.stdout/stderr，不能用 console.log/error。
 * 加载脚本期间 console 会被替换成 pushLog，若 pushLog 再回调 console 就形成
 * 无限递归（表现为 "Maximum call stack size exceeded"）。
 */
function pushLog(level, args) {
  const text = args
    .map((a) => {
      if (typeof a === 'string') return a;
      try {
        return JSON.stringify(a);
      } catch (_) {
        return String(a);
      }
    })
    .join(' ');
  state.logs.push({ level, text, at: new Date().toISOString() });
  if (state.logs.length > 200) state.logs.shift();
  const tag = '[lx-source]';
  if (level === 'error') process.stderr.write(`${tag} ${text}\n`);
  else process.stdout.write(`${tag} ${text}\n`);
}

/**
 * 模拟 lx.request(url, options, callback)
 * 洛雪脚本使用回调风格，这里用 Node http/https 实现并回调 (error, response)。
 * response 结构对齐 Electron 的 net 模块：{ statusCode, headers, body }。
 */
function lxRequest(url, options, callback) {
  if (typeof options === 'function') {
    callback = options;
    options = {};
  }
  options = options || {};
  const cb = typeof callback === 'function' ? callback : () => {};

  let target;
  try {
    target = new URL(url);
  } catch (err) {
    cb(new Error(`invalid url: ${url}`), null);
    return;
  }

  const method = String(options.method || 'GET').toUpperCase();
  const headers = Object.assign({}, options.headers);
  const timeout = options.timeout || 15000;
  const lib = target.protocol === 'https:' ? https : http;

  const req = lib.request(
    {
      method,
      hostname: target.hostname,
      port: target.port || undefined,
      path: target.pathname + target.search,
      headers,
      timeout,
    },
    (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        cb(null, {
          statusCode: res.statusCode,
          headers: res.headers,
          body: Buffer.concat(chunks).toString('utf8'),
        });
      });
    },
  );

  req.on('timeout', () => {
    req.destroy(new Error('request timeout'));
  });
  req.on('error', (err) => cb(err, null));

  if (options.body) {
    req.write(typeof options.body === 'string' ? options.body : String(options.body));
  }
  req.end();
}

/** 构造 globalThis.lx 宿主对象 */
function buildLxGlobal() {
  return {
    EVENT_NAMES,
    request: lxRequest,
    on: (event, handler) => {
      if (event === EVENT_NAMES.request) {
        state.handler = handler;
        pushLog('info', [`registered request handler: ${typeof handler}`]);
      }
    },
    send: (event, data) => {
      if (event === EVENT_NAMES.inited) {
        state.sources = (data && data.sources) || {};
        pushLog('info', [`script inited, sources: ${Object.keys(state.sources).join(',') || 'none'}`]);
      } else if (event === EVENT_NAMES.updateAlert) {
        pushLog('info', ['script update alert']);
      }
    },
    env: process.env.LX_HOST_ENV || 'mediamaster',
    version: process.env.LX_HOST_VERSION || '2.11.0',
    utils: {
      // 部分脚本会用到这些工具方法；未实现时给出安全的空实现
      formatFileSize: (bytes) => `${bytes}`,
      crypto: {
        md5: (data) => {
          const crypto = require('crypto');
          return crypto.createHash('md5').update(data).digest('hex');
        },
      },
    },
  };
}

/**
 * 加载洛雪脚本。
 * 脚本是 CommonJS 模块形式（module.exports = { ... }），但顶层直接使用
 * globalThis.lx，因此需要在注入 lx 全局之后以函数体方式执行。
 */
function loadScript(scriptPath) {
  const code = fs.readFileSync(scriptPath, 'utf8');
  const lx = buildLxGlobal();

  // 保存并在执行期间替换 globalThis.lx，执行后恢复
  const hadGlobal = Object.prototype.hasOwnProperty.call(globalThis, 'lx');
  const prevGlobal = hadGlobal ? globalThis.lx : undefined;
  globalThis.lx = lx;

  // 脚本执行期间把 console 转发到日志缓冲
  const origLog = console.log;
  const origError = console.error;
  console.log = (...args) => pushLog('info', args);
  console.error = (...args) => pushLog('error', args);

  try {
    const fn = new Function('module', 'exports', 'require', '__filename', '__dirname', code);
    const module = { exports: {} };
    fn(module, module.exports, require, scriptPath, require('path').dirname(scriptPath));
    state.scriptPath = scriptPath;
    state.scriptHash = require('crypto').createHash('md5').update(code).digest('hex');
    state.loadedAt = new Date().toISOString();
    state.lastError = '';
    pushLog('info', [`script loaded: ${scriptPath}`]);
    return { ok: true };
  } catch (err) {
    state.lastError = String((err && err.stack) || err);
    pushLog('error', [`script load failed: ${state.lastError}`]);
    return { ok: false, error: state.lastError };
  } finally {
    console.log = origLog;
    console.error = origError;
    if (hadGlobal) globalThis.lx = prevGlobal;
    else delete globalThis.lx;
  }
}

/** 调用脚本注册的 handler */
async function dispatch(payload) {
  if (!state.handler) {
    throw new Error('音源脚本未注册 request handler');
  }
  const action = payload.action;
  if (!ALLOWED_ACTIONS.has(action)) {
    throw new Error(`不支持的动作: ${action}`);
  }
  // 洛雪脚本的 request handler 期望 info = { type, musicInfo: {...} }
  // Python 侧已经包装好；这里再兼容一次直接 HTTP 调用的平铺结构。
  let info = payload.info || {};
  if (!info.musicInfo) {
    info = {
      type: payload.quality || info.type || '',
      musicInfo: info,
    };
  }
  const result = await state.handler({
    action,
    source: payload.source,
    info,
    quality: payload.quality,
  });
  return result;
}

/** 读取 JSON 请求体 */
function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (c) => {
      size += c.length;
      if (size > 4 * 1024 * 1024) {
        reject(new Error('request body too large'));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw));
      } catch (err) {
        reject(new Error(`invalid json body: ${err.message}`));
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res, code, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
  });
  res.end(body);
}

/**
 * 启动一个子进程用于独立加载脚本？
 * 不需要 —— 脚本在主进程加载即可。保留此函数仅为预留。
 */

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://127.0.0.1:${HOST_PORT}`);

  if (HOST_TOKEN && req.headers['x-lx-token'] !== HOST_TOKEN) {
    sendJson(res, 401, { ok: false, error: 'unauthorized' });
    return;
  }

  try {
    if (url.pathname === '/health') {
      sendJson(res, 200, {
        ok: true,
        loaded: !!state.handler,
        scriptPath: state.scriptPath,
        scriptHash: state.scriptHash,
        loadedAt: state.loadedAt,
        sources: state.sources,
        lastError: state.lastError,
      });
      return;
    }

    if (url.pathname === '/load' && req.method === 'POST') {
      const body = await readBody(req);
      const scriptPath = body.scriptPath || '';
      if (!scriptPath || !fs.existsSync(scriptPath)) {
        sendJson(res, 400, { ok: false, error: `脚本不存在: ${scriptPath}` });
        return;
      }
      const result = loadScript(scriptPath);
      sendJson(res, result.ok ? 200 : 500, {
        ok: result.ok,
        error: result.error || '',
        scriptHash: state.scriptHash,
        sources: state.sources,
      });
      return;
    }

    if (url.pathname === '/dispatch' && req.method === 'POST') {
      const body = await readBody(req);
      const started = Date.now();
      try {
        const result = await dispatch(body);
        sendJson(res, 200, { ok: true, result, elapsedMs: Date.now() - started });
      } catch (err) {
        sendJson(res, 200, {
          ok: false,
          error: String((err && err.message) || err),
          elapsedMs: Date.now() - started,
        });
      }
      return;
    }

    if (url.pathname === '/logs') {
      sendJson(res, 200, { ok: true, logs: state.logs });
      return;
    }

    sendJson(res, 404, { ok: false, error: 'not found' });
  } catch (err) {
    sendJson(res, 500, { ok: false, error: String((err && err.message) || err) });
  }
});

server.listen(HOST_PORT, '127.0.0.1', () => {
  console.log(`[lx-source-host] listening on 127.0.0.1:${HOST_PORT}`);
});

// 优雅退出
process.on('SIGTERM', () => server.close(() => process.exit(0)));
process.on('SIGINT', () => server.close(() => process.exit(0)));

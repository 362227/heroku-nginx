#!/usr/bin/env node
/**
 * fast-down Node.js 版。多线程(多连接)下载，参数贴近 aria2c。
 * 需要 Node.js >= 18，无第三方依赖。
 *
 * 示例:
 *   node fd.js -x16 -d "保存目录" --user-agent="Mozilla/5.0 ..." --referer="https://example.com/" URL
 *   node fd.js -c -x16 -d "VIDEO_TS" URL
 *   node fd.js -c URL1 URL2
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');
const tls = require('tls');
const http = require('http');
const crypto = require('crypto');
const readline = require('readline');
const { setMaxListeners } = require('events');
const { promisify } = require('util');

const writeAsync = promisify(fs.write);

const VERSION = '2.9.0';
const CTRL_SUFFIX = '.fdctrl';
const BROWSER_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
  '(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 Edg/144.0.0.0';
const BLOCK_CHARS = ' ▏▎▍▌▋▊▉█';
// 这些状态码只代表"这条连接暂时不行", 不应该让整个下载失败
const RETRY_STATUS = [403, 429, 500, 502, 503, 504];

const ZH = {
  'url-info': '文件名称: {name}\n文件大小: {size} ({size_in_bytes} 字节)\n文件路径: {path}\n并行数量: {concurrent}',
  etag: 'ETag: {etag}',
  'last-modified': '最后修改时间: {last_modified}',
  resume: '未完成的下载, 继续下载...',
  'progress-line': '已下载 {completed} / {total} ({percentage}%)',
  already: '文件已下载完成, 跳过',
  output: '输出路径: {path}',
  overwrite: '文件已经存在, 是否覆盖?',
  'size-mismatch': '记录的文件大小: {saved}\n远端的文件大小: {new}\n大小不匹配, 是否继续?',
  'etag-mismatch': '记录的 ETag: {saved}\n远端的 ETag: {new}\nETag 不匹配, 无法保证文件完整性, 是否继续?',
  'weak-etag': '弱 ETag: {etag}, 无法保证文件完整性, 是否继续?',
  'no-etag': '服务端未提供 ETag, 无法保证文件完整性, 是否继续?',
  'lm-mismatch': '记录的最后修改时间: {saved}\n远端的最后修改时间: {new}\n最后修改时间不匹配, 是否继续?',
  'no-space': '剩余空间不足, 下载此文件还需要 {size}',
  cancel: '下载取消',
  fail: '下载失败: {url}',
  reason: '原因: {err}',
  keep: '未完成的文件已保留, 加 -c 可续传: {path}',
  missing: '还有 {missing} ({missing_bytes} 字节, {segments} 段) 未下载, 已完成 {percentage}%\n可重新运行并加 -c 续传; 若持续被拒绝, 请降低 -x 或换新链接',
  'meta-fail': '获取元数据失败: {err}',
  'header-bad': '请求头格式错误: {raw}',
  'bad-out': '-o/--out 只能在单个 URL 时使用',
  bigger: '本地文件比远端更大, 拒绝续传 (可用 -f 覆盖)',
  'bar-desc': '已用时间: {spent} | 速度: {speed}/s | 剩余时间: {left}',
  'noninteractive-no': '非交互环境, 已取消',
  'list-empty': '(没有未完成的下载)',
  'available-ips': '绑定的 IP 地址: {ips}',
  throttled: '服务器限制并发: {n} 个连接被拒绝(403/限流)后退出, 实际并发约 {m}',
  'persist-denied': '持续被服务器拒绝 (HTTP {status})',
  'unknown-opt': '不支持的参数, 已忽略: {opt}',
  'tail-reconnect': '最后 {pct}% 速度过慢 (当前 {cur}/s, 峰值 {peak}/s), 已持续 {secs}s, 断开并重连 {n} 条连接',
};

const EN = {
  'url-info': 'File Name: {name}\nFile Size: {size} ({size_in_bytes} bytes)\nFile Path: {path}\nConcurrent: {concurrent}',
  etag: 'ETag: {etag}',
  'last-modified': 'Last-Modified: {last_modified}',
  resume: 'Incomplete download. Resuming...',
  'progress-line': 'Downloaded {completed} / {total} ({percentage}%)',
  already: 'Download already complete, skipping',
  output: 'Output path: {path}',
  overwrite: 'File already exists, overwrite?',
  'size-mismatch': 'Original File Size: {saved}\nReceived File Size: {new}\nSize mismatch, continue?',
  'etag-mismatch': 'Original ETag: {saved}\nReceived ETag: {new}\nETag mismatch, file integrity cannot be guaranteed. Continue?',
  'weak-etag': 'Weak ETag: {etag}, file integrity cannot be guaranteed. Continue?',
  'no-etag': "Server doesn't provide an ETag, file integrity cannot be guaranteed. Continue?",
  'lm-mismatch': 'Original Last-Modified: {saved}\nReceived Last-Modified: {new}\nLast-Modified mismatch, continue?',
  'no-space': 'Not enough disk space, need another {size}',
  cancel: 'Cancelling...',
  fail: 'Download failed: {url}',
  reason: 'Reason: {err}',
  keep: 'Partial file kept. Resume with -c: {path}',
  missing: '{missing} ({missing_bytes} bytes, {segments} segment(s)) not downloaded, {percentage}% done\nRe-run with -c to resume; if refused repeatedly, lower -x or use a fresh link',
  'meta-fail': 'Failed to fetch metadata: {err}',
  'header-bad': 'Bad header: {raw}',
  'bad-out': '-o/--out requires exactly one URL',
  bigger: 'Local file is larger than the remote file (use -f to overwrite)',
  'bar-desc': 'Time Elapsed: {spent} | Speed: {speed}/s | Time Left: {left}',
  'noninteractive-no': 'Non-interactive, cancelled',
  'list-empty': '(no incomplete downloads)',
  'available-ips': 'Bound IP addresses: {ips}',
  throttled: 'Server limits concurrency: {n} connection(s) were refused (403/throttle) and retired, effective concurrency ~{m}',
  'persist-denied': 'Persistently refused by server (HTTP {status})',
  'unknown-opt': 'Unsupported option, ignored: {opt}',
  'tail-reconnect': 'Last {pct}% is too slow (now {cur}/s, peak {peak}/s) for {secs}s, reconnecting {n} connection(s)',
};

function useZh() {
  const forced = (process.env.FD_LANG || '').toLowerCase();
  if (forced.startsWith('zh')) return true;
  if (forced.startsWith('en')) return false;
  const loc = (process.env.LC_ALL || process.env.LC_MESSAGES || process.env.LANG || '').toLowerCase();
  if (loc.startsWith('zh')) return true;
  if (loc.startsWith('en')) return false;
  return true;
}

const show = (v) => (v === null || v === undefined ? 'None' : String(v));

function t(key, kwargs = {}) {
  const table = useZh() ? ZH : EN;
  return table[key].replace(/\{(\w+)\}/g, (_, name) => show(kwargs[name]));
}

function eprint(...parts) {
  process.stderr.write(parts.map((p) => (p instanceof Error ? errMsg(p) : String(p))).join(' ') + '\n');
}

function print(line = '') {
  process.stdout.write(line + '\n');
}

function errMsg(err) {
  if (!err) return '';
  if (err.message) return err.message;
  if (Array.isArray(err.errors) && err.errors.length) return err.errors.map(errMsg).join('; ');
  return err.code || String(err);
}

class HttpFailure extends Error {
  constructor(status, reason, url) {
    super(`HTTP ${status} ${reason}`.trim());
    this.status = status;
    this.reason = reason;
    this.url = url;
  }
}

class FatalError extends Error {}

class Interrupted extends Error {
  constructor() {
    super('interrupted');
  }
}

/** 某个分片这次没拿下来 (403/限流/网络错误), 需要放回队列让别的连接接手。 */
class PieceRetry extends Error {
  constructor(pos, status, msg) {
    super(msg);
    this.pos = pos;
    this.status = status;
  }
}

// Ctrl+C: 第一次优雅退出并保存进度, 第二次强制退出
const interrupt = new AbortController();
setMaxListeners(0, interrupt.signal);

function onSigint() {
  if (interrupt.signal.aborted) {
    if (process.stderr.isTTY) process.stderr.write('\x1b[?25h');
    process.exit(130);
  }
  interrupt.abort();
}

/** 可被中断的等待。返回 true 表示等待期间 signal 被触发。 */
function wait(ms, signal) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) return resolve(true);
    const done = () => {
      clearTimeout(timer);
      if (signal) signal.removeEventListener('abort', done);
      resolve(Boolean(signal && signal.aborted));
    };
    const timer = setTimeout(done, Math.max(0, ms));
    if (signal) signal.addEventListener('abort', done);
  });
}

// ---------------------------------------------------------------- 格式化

function scaleUnits(value, units) {
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return [value, unit];
}

function formatSize(size) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB', 'ZiB', 'YiB'];
  const [value, unit] = scaleUnits(size, units);
  return `${value.toFixed(2)} ${units[unit]}`;
}

function formatSpeedCell(speed) {
  let text = 'n/a';
  if (speed !== null) {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    const [value, unit] = scaleUnits(speed, units);
    const number = value >= 100 || unit === 0 ? value.toFixed(0) : value.toFixed(1);
    text = `${number}${units[unit]}/s`;
  }
  return text.padStart(11);
}

const unknownText = () => (useZh() ? '未知' : 'Unknown');
const pad2 = (n) => String(n).padStart(2, '0');

function formatTime(seconds) {
  if (seconds === null || seconds < 0 || !Number.isFinite(seconds)) return unknownText();
  const sec = Math.trunc(seconds);
  const hms = (s) => `${pad2(Math.floor(s / 3600))}:${pad2(Math.floor((s % 3600) / 60))}:${pad2(s % 60)}`;
  if (sec < 86400) return hms(sec);
  return `${Math.floor(sec / 86400)}d ${hms(sec % 86400)}`;
}

// ---------------------------------------------------------------- 文件名

/** 等价于 Python 的 urllib.parse.unquote(errors=replace/strict) */
function pyUnquote(text, encoding = 'utf-8', fatal = false) {
  const enc = String(encoding).toLowerCase();
  const isLatin1 = ['latin-1', 'latin1', 'iso-8859-1', 'iso8859-1'].includes(enc);
  let decoder = null;
  if (!isLatin1) {
    try {
      decoder = new TextDecoder(enc, { fatal, ignoreBOM: true });
    } catch {
      decoder = new TextDecoder('utf-8', { fatal, ignoreBOM: true });
    }
  }
  return text.replace(/[\x00-\x7f]+/g, (run) => {
    if (!run.includes('%')) return run;
    const bytes = [];
    for (let i = 0; i < run.length; i += 1) {
      const hex = run.substr(i + 1, 2);
      if (run[i] === '%' && /^[0-9a-fA-F]{2}$/.test(hex)) {
        bytes.push(parseInt(hex, 16));
        i += 2;
      } else {
        bytes.push(run.charCodeAt(i));
      }
    }
    const buf = Buffer.from(bytes);
    return isLatin1 ? buf.toString('latin1') : decoder.decode(buf);
  });
}

/** 清理文件名。decode=false 表示调用方已经解过百分号编码, 避免二次解码。 */
function sanitize(filename, decode = true) {
  const parts = filename.replace(/\\/g, '/').split('/');
  let name = parts[parts.length - 1];
  if (decode) name = pyUnquote(name);
  name = name.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').replace(/^[ .]+|[ .]+$/g, '');
  if (name === '' || name === '.' || name === '..') name = 'download';
  if (Buffer.byteLength(name, 'utf8') <= 255) return name;
  let ext = '';
  let base = name;
  const dot = name.lastIndexOf('.');
  if (dot >= 0 && Buffer.byteLength(name.slice(dot + 1)) <= 16) {
    base = name.slice(0, dot);
    ext = name.slice(dot);
  }
  const budget = 255 - Buffer.byteLength(ext);
  const cut = Buffer.from(base, 'utf8').subarray(0, Math.max(budget, 1));
  let n = cut.length;
  while (n > 0 && (cut[n - 1] & 0xc0) === 0x80) n -= 1;
  if (n > 0 && cut[n - 1] >= 0xc0) n -= 1; // 丢掉残缺的首字节
  return cut.subarray(0, n).toString('utf8') + ext;
}

function safeFilename(directory, filename) {
  const parts = filename
    .replace(/\\/g, '/')
    .split('/')
    .filter((p) => !['', '.', '..'].includes(p))
    .map((p) => sanitize(p));
  return path.join(directory, ...(parts.length ? parts : ['download']));
}

/** http 模块用 latin-1 解码响应头; 如果原始字节其实是 UTF-8/GBK, 还原回来。 */
function fixHeaderMojibake(text) {
  if (/^[\x00-\x7f]*$/.test(text)) return text;
  if (/[^\x00-\xff]/.test(text)) return text;
  const raw = Buffer.from(text, 'latin1');
  for (const enc of ['utf-8', 'gb18030']) {
    try {
      return new TextDecoder(enc, { fatal: true, ignoreBOM: true }).decode(raw);
    } catch {
      /* 尝试下一种编码 */
    }
  }
  return text;
}

const stripQuotes = (s) => s.replace(/^"+|"+$/g, '');

function filenameFromCd(cd) {
  if (!cd) return null;
  // RFC 5987: filename*=charset'lang'percent-encoded, 优先级最高
  let match = /filename\*\s*=\s*([^']*)'[^']*'([^;]+)/i.exec(cd);
  if (match) {
    const charset = (match[1] || 'utf-8').trim() || 'utf-8';
    return sanitize(pyUnquote(stripQuotes(match[2].trim()), charset), false);
  }
  const fixed = fixHeaderMojibake(cd);
  match = /filename\s*=\s*"([^"]+)"/i.exec(fixed);
  if (match) return sanitize(match[1]);
  match = /filename\s*=\s*([^;]+)/i.exec(fixed);
  if (match) return sanitize(stripQuotes(match[1].trim()));
  return null;
}

// ---------------------------------------------------------------- URL (保持原始编码, 不做归一化)

function urlsplit(url) {
  const m = /^(?:([a-zA-Z][a-zA-Z0-9+.-]*):)?(?:\/\/([^/?#]*))?([^?#]*)(?:\?([^#]*))?(?:#.*)?$/s.exec(url.trim());
  const scheme = (m[1] || '').toLowerCase();
  const netloc = m[2] || '';
  const at = netloc.lastIndexOf('@');
  const userinfo = at >= 0 ? netloc.slice(0, at) : '';
  const hostport = netloc.slice(at + 1);
  let host = hostport;
  let portText = '';
  const v6 = /^\[([^\]]*)\](?::(.*))?$/.exec(hostport);
  if (v6) {
    host = v6[1];
    portText = v6[2] || '';
  } else if (hostport.includes(':')) {
    const i = hostport.indexOf(':');
    host = hostport.slice(0, i);
    portText = hostport.slice(i + 1);
  }
  let port = null;
  if (portText) {
    if (!/^\d+$/.test(portText) || Number(portText) > 65535) throw new FatalError(`invalid port: ${portText}`);
    port = Number(portText);
  }
  const colon = userinfo.indexOf(':');
  return {
    scheme,
    netloc,
    hostport,
    host: host.toLowerCase(),
    port,
    path: m[3] || '',
    query: m[4] || '',
    username: colon >= 0 ? userinfo.slice(0, colon) : userinfo,
    password: colon >= 0 ? userinfo.slice(colon + 1) : '',
  };
}

function removeDotSegments(p) {
  const segments = p.split('/');
  const out = [];
  for (const seg of segments) {
    if (seg === '..') {
      if (out.length > 1) out.pop();
    } else if (seg !== '.') {
      out.push(seg);
    }
  }
  const last = segments[segments.length - 1];
  if (last === '.' || last === '..') out.push('');
  return out.join('/');
}

function urljoin(base, ref) {
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(ref)) return ref;
  const b = urlsplit(base);
  if (ref.startsWith('//')) return `${b.scheme}:${ref}`;
  const origin = `${b.scheme}://${b.netloc}`;
  if (ref.startsWith('?')) return origin + (b.path || '/') + ref;
  if (ref.startsWith('#')) return base;
  const cut = ref.search(/[?#]/);
  const refPath = cut >= 0 ? ref.slice(0, cut) : ref;
  const tail = cut >= 0 ? ref.slice(cut) : '';
  const dir = (b.path || '/').slice(0, (b.path || '/').lastIndexOf('/') + 1);
  return origin + removeDotSegments(refPath.startsWith('/') ? refPath : dir + refPath) + tail;
}

/** 只对请求行里不允许出现的字符做百分号编码 */
function escapeRequestPath(p) {
  return p.replace(/[^\x21-\x7e]+/g, (s) =>
    [...Buffer.from(s, 'utf8')].map((b) => '%' + b.toString(16).toUpperCase().padStart(2, '0')).join('')
  );
}

function filenameFromUrl(url) {
  const rawPath = urlsplit(url).path;
  let decoded;
  try {
    decoded = pyUnquote(rawPath, 'utf-8', true);
  } catch {
    decoded = pyUnquote(rawPath, 'gb18030');
  }
  const trimmed = decoded.replace(/\/+$/, '');
  const base = trimmed.slice(trimmed.lastIndexOf('/') + 1);
  return base ? sanitize(base, false) : 'index.html';
}

// ---------------------------------------------------------------- 区间

function mergeRanges(ranges) {
  const items = ranges.filter(([s, e]) => e > s).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  if (!items.length) return [];
  const out = [[items[0][0], items[0][1]]];
  for (let i = 1; i < items.length; i += 1) {
    const [start, end] = items[i];
    const last = out[out.length - 1];
    if (start <= last[1]) last[1] = Math.max(last[1], end);
    else out.push([start, end]);
  }
  return out;
}

function addRange(ranges, start, end) {
  if (end <= start) return ranges;
  return mergeRanges([...ranges, [start, end]]);
}

const covered = (ranges) => mergeRanges(ranges).reduce((sum, [s, e]) => sum + (e - s), 0);

function missingRanges(done, total) {
  let cur = 0;
  const out = [];
  for (const [start, end] of mergeRanges(done)) {
    if (start > cur) out.push([cur, start]);
    cur = Math.max(cur, end);
  }
  if (cur < total) out.push([cur, total]);
  return out;
}

/** 把待下载区间切成分片。分片有上限, 方便空闲连接接手被退回的分片。 */
function splitRanges(ranges, connections, minChunk, maxChunk = 0) {
  const total = ranges.reduce((sum, [s, e]) => sum + (e - s), 0);
  if (total <= 0) return [];
  let conns = Math.max(1, connections);
  if (minChunk > 0) conns = Math.max(1, Math.min(conns, Math.max(1, Math.floor(total / minChunk))));
  let piece = Math.max(1, Math.ceil(total / conns));
  if (maxChunk > 0) piece = Math.min(piece, Math.max(maxChunk, minChunk, 1));
  const out = [];
  for (const [start, end] of ranges) {
    let cursor = start;
    while (cursor < end) {
      const take = Math.min(piece, end - cursor);
      out.push([cursor, cursor + take]);
      cursor += take;
    }
  }
  return out;
}

class Progress {
  constructor(ranges) {
    this.ranges = ranges;
  }

  add(start, end) {
    this.ranges = addRange(this.ranges, start, end);
  }

  snapshot() {
    return mergeRanges(this.ranges);
  }

  total() {
    return covered(this.ranges);
  }
}

// ---------------------------------------------------------------- 交互确认

function confirm(yes, message, def = false) {
  if (yes) return Promise.resolve(true);
  if (!process.stdin.isTTY) {
    eprint(message);
    eprint(!def ? t('noninteractive-no') : message);
    return Promise.resolve(def);
  }
  const suffix = def ? ' [Y/n] ' : ' [y/N] ';
  return new Promise((resolve, reject) => {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
    let settled = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      rl.close();
      fn(value);
    };
    rl.on('SIGINT', () => {
      interrupt.abort();
      finish(reject, new Interrupted());
    });
    rl.on('close', () => finish(resolve, def));
    rl.question(message + suffix, (raw) => {
      const answer = raw.trim().toLowerCase();
      finish(resolve, answer ? ['y', 'yes', '是'].includes(answer) : def);
    });
  });
}

// ---------------------------------------------------------------- 下载记录

function registryPath() {
  const base = process.env.FD_STATE_DIR || path.join(os.homedir(), '.local', 'share', 'fast-down');
  fs.mkdirSync(base, { recursive: true });
  return path.join(base, 'downloads.json');
}

function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

/** Node 没有 flock, 用独占创建的锁文件做进程间互斥 */
function withLock(target, fn) {
  const lock = target + '.lock';
  let held = false;
  for (let i = 0; i < 200 && !held; i += 1) {
    try {
      fs.closeSync(fs.openSync(lock, 'wx'));
      held = true;
    } catch (err) {
      if (err.code !== 'EEXIST') break;
      try {
        if (Date.now() - fs.statSync(lock).mtimeMs > 5000) fs.unlinkSync(lock); // 残留的旧锁
      } catch {
        /* 锁刚被别人释放 */
      }
      sleepSync(10);
    }
  }
  try {
    return fn();
  } finally {
    if (held) {
      try {
        fs.unlinkSync(lock);
      } catch {
        /* ignore */
      }
    }
  }
}

function registryEdit(mutate) {
  const file = registryPath();
  withLock(file, () => {
    let data = {};
    try {
      data = JSON.parse(fs.readFileSync(file, 'utf8') || '{}');
    } catch (err) {
      if (err.code !== 'ENOENT' && !(err instanceof SyntaxError)) throw err;
    }
    if (data.version === undefined) data.version = 1;
    if (data.items === undefined) data.items = {};
    mutate(data);
    fs.writeFileSync(file, JSON.stringify(data, null, 2), { mode: 0o644 });
  });
}

function registryUpsert(record) {
  try {
    registryEdit((data) => {
      data.items[record.path] = record;
    });
  } catch (err) {
    eprint(err);
  }
}

function registryRemove(target) {
  try {
    registryEdit((data) => {
      delete data.items[target];
    });
  } catch (err) {
    eprint(err);
  }
}

function isFile(p) {
  try {
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

function toInt(v) {
  const n = Math.trunc(Number(v));
  if (v === null || !Number.isFinite(n)) throw new Error(`invalid integer: ${v}`);
  return n;
}

function loadControl(file) {
  if (!isFile(file)) return null;
  let data;
  try {
    data = JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    return null;
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  const prog = [];
  for (const item of data.progress || []) {
    if (Array.isArray(item) && item.length === 2) prog.push([toInt(item[0]), toInt(item[1])]);
  }
  data.progress = mergeRanges(prog);
  return data;
}

async function saveControl(file, data) {
  const tmp = file + '.tmp';
  const handle = await fs.promises.open(tmp, 'w');
  try {
    await handle.writeFile(JSON.stringify({ ...data, progress: data.progress || [] }), 'utf8');
    await handle.sync();
  } finally {
    await handle.close();
  }
  await fs.promises.rename(tmp, file);
}

// ---------------------------------------------------------------- HTTP

function buildHeaders(args, url) {
  const headers = {};
  // 请求头名称不区分大小写, 后写的覆盖先写的
  const findKey = (name) => Object.keys(headers).find((k) => k.toLowerCase() === name.toLowerCase());
  const set = (name, value) => {
    const old = findKey(name);
    if (old !== undefined) delete headers[old];
    headers[name] = value;
  };
  const setDefault = (name, value) => {
    if (findKey(name) === undefined) headers[name] = value;
  };
  for (const raw of args.headers) {
    const i = raw.indexOf(':');
    if (i < 0) throw new FatalError(t('header-bad', { raw }));
    const name = raw.slice(0, i).trim();
    if (!name) throw new FatalError(t('header-bad', { raw }));
    set(name, raw.slice(i + 1).trim());
  }
  if (args.browser) {
    const parsed = urlsplit(url);
    const defaultPort = parsed.scheme === 'https' ? 443 : 80;
    let origin = `${parsed.scheme}://${parsed.host}`;
    if (parsed.port && parsed.port !== defaultPort) origin += `:${parsed.port}`;
    setDefault('Origin', origin);
    setDefault('Referer', url);
    setDefault('User-Agent', BROWSER_UA);
  }
  if (args.userAgent) set('User-Agent', args.userAgent);
  if (args.referer) set('Referer', args.referer === '*' ? url : args.referer);
  return headers;
}

/** 建立 TCP/TLS 连接, 带超时和中断 */
function dial(emitter, readyEvent, timeout, signal) {
  return new Promise((resolve, reject) => {
    let timer = null;
    const cleanup = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
      emitter.removeListener(readyEvent, onReady);
    };
    const fail = (err) => {
      cleanup();
      emitter.destroy();
      reject(err);
    };
    const onReady = () => {
      cleanup();
      resolve(emitter);
    };
    const onAbort = () => fail(new Interrupted());
    emitter.on('error', fail); // 常驻, 避免之后出现未捕获的 error
    emitter.once(readyEvent, onReady);
    timer = setTimeout(() => fail(new Error('timed out')), timeout);
    signal.addEventListener('abort', onAbort);
    if (signal.aborted) onAbort();
  });
}

function tcpConnect(host, port, sourceIp, timeout, signal) {
  const opts = { host, port };
  if (sourceIp) {
    opts.localAddress = sourceIp;
    opts.family = net.isIP(sourceIp) || 0;
  } else {
    opts.autoSelectFamily = true;
  }
  return dial(net.connect(opts), 'connect', timeout, signal);
}

function tlsConnect(socket, host, ssl, timeout, signal) {
  const opts = { socket, host, rejectUnauthorized: !ssl.acceptCerts };
  if (!net.isIP(host)) opts.servername = host;
  if (ssl.acceptCerts || ssl.acceptHosts) opts.checkServerIdentity = () => undefined;
  return dial(tls.connect(opts), 'secureConnect', timeout, signal);
}

/** 发送 CONNECT 并读取代理应答 */
function proxyConnect(socket, target, token, timeout, signal) {
  return new Promise((resolve, reject) => {
    let buff = Buffer.alloc(0);
    let timer = null;
    const finish = (err, value) => {
      clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
      socket.removeListener('data', onData);
      socket.removeListener('end', onEnd);
      socket.removeListener('error', onError);
      if (err) {
        socket.destroy();
        reject(err);
      } else resolve(value);
    };
    const parse = () => {
      const i = buff.indexOf('\r\n\r\n');
      const head = i >= 0 ? buff.subarray(0, i) : buff;
      const first = head.toString('latin1').split('\r\n')[0];
      if (!first.startsWith('HTTP/')) return finish(new Error(`bad proxy response: ${JSON.stringify(first)}`));
      const code = Number(first.split(/\s+/)[1] || 0);
      return finish(null, { code, rest: i >= 0 ? buff.subarray(i + 4) : Buffer.alloc(0) });
    };
    const onData = (chunk) => {
      clearTimeout(timer);
      timer = setTimeout(onTimeout, timeout);
      buff = Buffer.concat([buff, chunk]);
      if (buff.includes('\r\n\r\n') || buff.length >= 65536) parse();
    };
    const onEnd = () => parse();
    const onError = (err) => finish(err);
    const onTimeout = () => finish(new Error('timed out'));
    const onAbort = () => finish(new Interrupted());
    timer = setTimeout(onTimeout, timeout);
    socket.on('data', onData);
    socket.on('end', onEnd);
    socket.on('error', onError);
    signal.addEventListener('abort', onAbort);
    socket.write(`CONNECT ${target} HTTP/1.1\r\nHost: ${target}\r\n${token}\r\n`);
  });
}

/** 返回 { socket, absolute }; absolute 表示要向代理发送完整 URL */
async function openConnection(url, timeout, ssl, proxy, sourceIp, signal) {
  const parsed = urlsplit(url);
  if (parsed.scheme !== 'http' && parsed.scheme !== 'https') {
    throw new FatalError(`unsupported URL scheme: ${parsed.scheme || url}`);
  }
  const { host } = parsed;
  if (!host) throw new FatalError(`invalid URL: ${url}`);
  const isHttps = parsed.scheme === 'https';
  const port = parsed.port || (isHttps ? 443 : 80);
  if (proxy) {
    const pu = urlsplit(proxy.includes('://') ? proxy : 'http://' + proxy);
    if (['socks5', 'socks5h', 'socks4', 'socks4a'].includes(pu.scheme)) {
      throw new FatalError('SOCKS proxy is not supported; HTTP proxy is supported directly');
    }
    const proxyPort = pu.port || 8080;
    if (!pu.host) throw new FatalError(`invalid proxy: ${proxy}`);
    const sock = await tcpConnect(pu.host, proxyPort, sourceIp, timeout, signal);
    if (!isHttps) return { socket: sock, absolute: true };
    let token = '';
    if (pu.username) {
      const basic = Buffer.from(`${pyUnquote(pu.username)}:${pyUnquote(pu.password)}`).toString('base64');
      token = `Proxy-Authorization: Basic ${basic}\r\n`;
    }
    const target = `${host.includes(':') ? `[${host}]` : host}:${port}`;
    const { code, rest } = await proxyConnect(sock, target, token, timeout, signal);
    if (code !== 200) {
      sock.destroy();
      throw new FatalError(`proxy CONNECT failed: HTTP ${code}`);
    }
    if (rest.length) {
      sock.destroy();
      throw new FatalError('proxy CONNECT returned unexpected body');
    }
    return { socket: await tlsConnect(sock, host, ssl, timeout, signal), absolute: false };
  }
  let socket = await tcpConnect(host, port, sourceIp, timeout, signal);
  if (isHttps) socket = await tlsConnect(socket, host, ssl, timeout, signal);
  return { socket, absolute: false };
}

function resolveProxy(explicit, scheme, host) {
  const env = process.env;
  if (explicit === '') return null;
  if (explicit) return explicit;
  const names = (env.NO_PROXY || env.no_proxy || '').split(',').map((h) => h.trim()).filter(Boolean);
  if (names.includes(host) || ['localhost', '127.0.0.1', '::1'].includes(host)) return null;
  if (scheme === 'https') {
    return env.https_proxy || env.HTTPS_PROXY || env.all_proxy || env.ALL_PROXY || env.http_proxy || env.HTTP_PROXY || null;
  }
  return env.http_proxy || env.HTTP_PROXY || env.all_proxy || env.ALL_PROXY || null;
}

class CookieJar {
  constructor() {
    this.jars = new Map();
  }

  headerFor(host) {
    const jar = this.jars.get(host);
    if (!jar || !jar.size) return null;
    return [...jar].map(([k, v]) => `${k}=${v}`).join('; ');
  }

  absorb(host, values) {
    if (!values.length) return;
    if (!this.jars.has(host)) this.jars.set(host, new Map());
    const jar = this.jars.get(host);
    for (const raw of values) {
      const pair = raw.split(';')[0];
      const i = pair.indexOf('=');
      if (i < 0) continue;
      const name = pair.slice(0, i).trim();
      if (name) jar.set(name, pair.slice(i + 1).trim());
    }
  }
}

class Response {
  constructor(req, res, finalUrl, timeout, cleanup) {
    this.req = req;
    this.res = res;
    this.status = res.statusCode;
    this.reason = res.statusMessage || '';
    this.finalUrl = finalUrl;
    this.timeout = timeout;
    this.cleanup = cleanup;
    this.iterator = null;
    this.headerList = [];
    this.headers = {};
    for (let i = 0; i < res.rawHeaders.length; i += 2) {
      const key = res.rawHeaders[i].toLowerCase();
      this.headerList.push([key, res.rawHeaders[i + 1]]);
      this.headers[key] = res.rawHeaders[i + 1];
    }
  }

  /** 读取下一块数据, 读完返回 null。超时只计算等待网络的时间。 */
  async read() {
    if (!this.iterator) this.iterator = this.res[Symbol.asyncIterator]();
    const timer = setTimeout(() => this.res.destroy(new Error('timed out')), this.timeout);
    try {
      const { done, value } = await this.iterator.next();
      if (done && !this.res.complete) throw new Error('short read');
      return done ? null : value;
    } finally {
      clearTimeout(timer);
    }
  }

  close() {
    this.cleanup();
    this.res.destroy();
    this.req.destroy();
  }

  get(name) {
    const value = this.headers[name.toLowerCase()];
    return value === undefined ? null : value;
  }
}

function sendRequest(verb, url, headers, timeout, socket, absolute, signal) {
  const parsed = urlsplit(url);
  let reqPath;
  if (absolute) reqPath = url.split('#')[0];
  else reqPath = (parsed.path || '/') + (parsed.query ? '?' + parsed.query : '');

  const send = { ...headers };
  const has = (name) => Object.keys(send).some((k) => k.toLowerCase() === name);
  if (!has('host')) send.Host = escapeRequestPath(parsed.hostport);
  if (!has('accept-encoding')) send['Accept-Encoding'] = 'identity';
  for (const [key, value] of Object.entries(send)) {
    // 超出 latin-1 的字符按 UTF-8 字节发送
    if (/[^\x00-\xff]/.test(value)) send[key] = Buffer.from(value, 'utf8').toString('latin1');
  }

  return new Promise((resolve, reject) => {
    let timer = null;
    let req = null;
    const cleanup = () => signal.removeEventListener('abort', onAbort);
    const onAbort = () => {
      if (req) req.destroy(new Interrupted());
      else socket.destroy();
    };
    const fail = (err) => {
      clearTimeout(timer);
      cleanup();
      if (req) req.destroy();
      socket.destroy();
      reject(signal.aborted ? new Interrupted() : err);
    };
    try {
      req = http.request({
        method: verb,
        path: escapeRequestPath(reqPath),
        headers: send,
        setHost: false,
        createConnection: () => socket,
      });
      req.on('error', fail);
      req.on('response', (res) => {
        clearTimeout(timer);
        res.on('error', () => {}); // 错误由 read() 抛出
        resolve(new Response(req, res, url, timeout, cleanup));
      });
      timer = setTimeout(() => fail(new Error('timed out')), timeout);
      signal.addEventListener('abort', onAbort);
      req.end();
      if (signal.aborted) onAbort();
    } catch (err) {
      fail(err);
    }
  });
}

async function httpRequest(method, url, headers, timeout, ssl, proxy, sourceIp, maxRedirects, cookies, signal) {
  let current = url;
  let verb = method;
  for (let hop = 0; hop <= maxRedirects; hop += 1) {
    const { host } = urlsplit(current);
    const send = { ...headers };
    if (cookies && !Object.keys(send).some((k) => k.toLowerCase() === 'cookie')) {
      const cookie = cookies.headerFor(host);
      if (cookie) send.Cookie = cookie;
    }
    const { socket, absolute } = await openConnection(current, timeout, ssl, proxy, sourceIp, signal);
    const resp = await sendRequest(verb, current, send, timeout, socket, absolute, signal);
    if (cookies) cookies.absorb(host, resp.headerList.filter(([k]) => k === 'set-cookie').map(([, v]) => v));
    if (![301, 302, 303, 307, 308].includes(resp.status)) return resp;
    const loc = resp.get('location');
    resp.close();
    if (!loc) throw new FatalError(`redirect without Location from ${current}`);
    // Location 里的非 ASCII 字节原样做百分号编码
    const safeLoc = loc.replace(/[\x80-\xff]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());
    const next = urljoin(current, safeLoc);
    if (resp.status === 303 && verb !== 'HEAD') verb = 'GET';
    current = next;
  }
  throw new FatalError(`too many redirects: ${url}`);
}

const makeSsl = (acceptCerts, acceptHosts) => ({ acceptCerts, acceptHosts });

// ---------------------------------------------------------------- 元数据

function parseMeta(resp) {
  let size = null;
  const length = resp.get('content-length');
  if (resp.status === 206) {
    const match = /^bytes (\d+)-(\d+)\/(\d+|\*)/.exec(resp.get('content-range') || '');
    if (match && match[3] !== '*') size = Number(match[3]);
  } else if (length && /^\d+$/.test(length)) {
    size = Number(length);
  }
  const ar = (resp.get('accept-ranges') || '').toLowerCase();
  let ranges = null;
  if (ar.includes('none')) ranges = false;
  else if (ar.includes('bytes')) ranges = true;
  if (resp.status === 206) ranges = true;
  return {
    url: resp.finalUrl,
    size,
    etag: resp.get('etag'),
    lastModified: resp.get('last-modified'),
    filename: filenameFromCd(resp.get('content-disposition')),
    acceptRanges: ranges,
  };
}

async function fetchMeta(args, url, headers, ssl, cookies, sourceIp) {
  const timeout = Math.max(args.pullTimeout, 1);
  const parsed = urlsplit(url);
  const proxy = resolveProxy(args.proxy, parsed.scheme, parsed.host);
  const { signal } = interrupt;
  const request = (verb, hdrs) =>
    httpRequest(verb, url, hdrs, timeout, ssl, proxy, sourceIp, args.maxRedirects, cookies, signal);
  const pause = async (ms) => {
    if (await wait(ms, signal)) throw new Interrupted();
  };
  const fatalStatus = (resp) => {
    resp.close();
    return new FatalError(errMsg(new HttpFailure(resp.status, resp.reason, resp.finalUrl)));
  };

  async function attemptHead() {
    for (let attempt = 1; attempt <= args.maxTries; attempt += 1) {
      try {
        const resp = await request('HEAD', headers);
        try {
          if (args.verbose) eprint(`HEAD ${resp.finalUrl} -> ${resp.status}`);
          if ([401, 404, 410].includes(resp.status)) throw fatalStatus(resp);
          if (resp.status >= 400) return null;
          return parseMeta(resp);
        } finally {
          resp.close();
        }
      } catch (err) {
        if (err instanceof FatalError || err instanceof Interrupted) throw err;
        if (attempt >= args.maxTries) return null;
        if (args.verbose) eprint(t('meta-fail', { err: errMsg(err) }));
        await pause(args.retryGap);
      }
    }
    return null;
  }

  const meta = await attemptHead();
  const needProbe =
    meta === null ||
    (meta.acceptRanges === null &&
      meta.size !== null &&
      args.connections > 1 &&
      (args.minChunkSize <= 0 || meta.size >= args.minChunkSize)) ||
    meta.size === null;
  if (!needProbe) return meta;

  const probeHeaders = { ...headers, Range: 'bytes=0-0' };
  let resp = null;
  let lastErr = null;
  let deniedStatus = 0;
  for (let attempt = 1; attempt <= args.maxTries; attempt += 1) {
    let candidate;
    try {
      candidate = await request('GET', probeHeaders);
    } catch (err) {
      if (err instanceof FatalError || err instanceof Interrupted) throw err;
      lastErr = err;
      if (attempt < args.maxTries) {
        await pause(args.retryGap * attempt);
        continue;
      }
      break;
    }
    if (args.verbose) eprint(`GET ${candidate.finalUrl} -> ${candidate.status}`);
    if ([401, 404, 410].includes(candidate.status)) throw fatalStatus(candidate);
    if (RETRY_STATUS.includes(candidate.status)) {
      deniedStatus = candidate.status;
      candidate.close();
      lastErr = new HttpFailure(candidate.status, candidate.reason, candidate.finalUrl);
      if (attempt < args.maxTries) {
        await pause(args.retryGap * attempt);
        continue;
      }
      break;
    }
    if (candidate.status >= 400 && candidate.status !== 416) throw fatalStatus(candidate);
    resp = candidate;
    break;
  }

  if (resp === null) {
    // 探测一直失败: 如果 HEAD 已经拿到了大小, 乐观地按支持 Range 继续, 由 worker 去重试
    if (meta !== null) {
      if (meta.acceptRanges === null && meta.size !== null) meta.acceptRanges = true;
      return meta;
    }
    throw new FatalError(t('meta-fail', { err: lastErr ? errMsg(lastErr) : `HTTP ${deniedStatus}` }));
  }

  try {
    const probed = parseMeta(resp);
    if (resp.status === 200 || resp.status === 206) {
      try {
        await resp.read();
      } catch {
        /* ignore */
      }
    }
    if (probed.acceptRanges === null) probed.acceptRanges = resp.status === 206;
    if (meta !== null) {
      if (probed.size === null) probed.size = meta.size;
      probed.etag = probed.etag || meta.etag;
      probed.lastModified = probed.lastModified || meta.lastModified;
      probed.filename = probed.filename || meta.filename;
      if (probed.url === url) probed.url = meta.url;
    }
    return probed;
  } finally {
    resp.close();
  }
}

// ---------------------------------------------------------------- 下载

const result = (gid, kind, speed, target, error = null, interrupted = false) => ({
  gid,
  kind,
  speed,
  target,
  error,
  interrupted,
});

async function checkResumeIdentity(args, saved, meta) {
  const savedSize = saved.file_size ?? null;
  if (savedSize !== null && savedSize !== meta.size && meta.size !== null) {
    if (!(await confirm(args.yes, t('size-mismatch', { saved: savedSize, new: meta.size })))) return false;
  }
  const savedEtag = saved.etag ?? null;
  if (savedEtag !== meta.etag) {
    if (savedEtag === null) {
      if (!(await confirm(args.yes, t('no-etag')))) return false;
    } else if (!(await confirm(args.yes, t('etag-mismatch', { saved: savedEtag, new: meta.etag })))) {
      return false;
    }
  } else if (typeof savedEtag === 'string' && savedEtag.startsWith('W/')) {
    if (!(await confirm(args.yes, t('weak-etag', { etag: savedEtag })))) return false;
  }
  const savedLm = saved.last_modified ?? null;
  if (savedLm !== meta.lastModified && (savedLm || meta.lastModified)) {
    if (!(await confirm(args.yes, t('lm-mismatch', { saved: savedLm, new: meta.lastModified })))) return false;
  }
  return true;
}

function drawBar(ranges, fileSize, width, curr, start, avgSpeed) {
  const elapsed = (performance.now() - start) / 1000;
  let line1;
  let left = null;
  if (fileSize <= 0) {
    const bar = BLOCK_CHARS[0].repeat(width);
    line1 = `|${bar}| ${(0).toFixed(2).padStart(6)}% (${formatSize(curr).padStart(8)}/Unknown)`;
  } else {
    const percent = (curr * 100) / fileSize;
    const per = fileSize / width;
    const merged = mergeRanges(ranges);
    let chars = '';
    let index = 0;
    for (let i = 0; i < width; i += 1) {
      const b0 = Math.trunc(i * per);
      const b1 = Math.trunc((i + 1) * per);
      let block = 0;
      while (index < merged.length && merged[index][1] <= b0) index += 1;
      for (let j = index; j < merged.length && merged[j][0] < b1; j += 1) {
        const overlap = Math.min(merged[j][1], b1) - Math.max(merged[j][0], b0);
        if (overlap > 0) block += overlap;
      }
      let level = per ? Math.round((block / per) * (BLOCK_CHARS.length - 1)) : 0;
      level = Math.max(0, Math.min(BLOCK_CHARS.length - 1, level));
      chars += BLOCK_CHARS[level];
    }
    line1 = `|${chars}| ${percent.toFixed(2).padStart(6)}% (${formatSize(curr).padStart(8)}/${formatSize(fileSize)})`;
    left = avgSpeed > 1 ? (fileSize - curr) / avgSpeed : null;
  }
  const line2 = t('bar-desc', {
    spent: formatTime(elapsed),
    speed: formatSize(avgSpeed).padStart(8),
    left: fileSize ? formatTime(left) : unknownText(),
  });
  return [line1, line2];
}

function printSummary(results) {
  print('Download Results:');
  print('gid   |stat|avg speed  |path/URI');
  print('======+====+===========+=======================================================');
  const stats = { OK: 'OK  ', ERR: 'ERR ', CNCL: 'CNCL' };
  for (const item of results) {
    print(`${item.gid}|${stats[item.kind] || 'ERR '}|${formatSpeedCell(item.speed)}|${item.target}`);
  }
  print();
  print('Status Legend:');
  const kinds = new Set(results.map((r) => r.kind));
  if (kinds.has('OK') || !kinds.size) print('(OK):download completed.');
  if (kinds.has('ERR')) print('(ERR):error occurred.');
  if (kinds.has('CNCL')) print('(CNCL):download cancelled.');
}

/** 下载提前结束时, 打印还缺多少数据。文件大小未知时无法计算, 直接跳过。 */
function reportMissing(total, progress) {
  if (!total) return;
  const holes = missingRanges(progress.snapshot(), total);
  const left = holes.reduce((sum, [s, e]) => sum + (e - s), 0);
  if (left <= 0) return;
  eprint(
    t('missing', {
      missing: formatSize(left),
      missing_bytes: left,
      segments: holes.length,
      percentage: (((total - left) * 100) / total).toFixed(1),
    })
  );
}

async function downloadOne(args, url, sourceCycle) {
  const gid = crypto.randomBytes(3).toString('hex');
  try {
    return await downloadInner(args, url, gid, sourceCycle);
  } catch (err) {
    if (err instanceof Interrupted || interrupt.signal.aborted) {
      return result(gid, 'ERR', null, url, 'interrupted', true);
    }
    eprint(t('fail', { url }));
    eprint(t('reason', { err: errMsg(err) }));
    return result(gid, 'ERR', null, url, errMsg(err));
  }
}

function freeSpace(directory) {
  if (!fs.statfsSync) return null;
  try {
    const st = fs.statfsSync(directory);
    return st.bavail * st.bsize;
  } catch {
    return null;
  }
}

async function downloadInner(args, url, gid, sourceCycle) {
  const headers = buildHeaders(args, url);
  const ssl = makeSsl(args.acceptInvalidCerts, args.acceptInvalidHostnames);
  const cookies = args.cookieStore ? new CookieJar() : null;
  const sourceIp = sourceCycle.length ? sourceCycle[0] : null;
  const meta = await fetchMeta(args, url, headers, ssl, cookies, sourceIp);
  const finalUrl = meta.url || url;
  const directory = path.resolve(args.directory);
  fs.mkdirSync(directory, { recursive: true });
  let dest;
  if (args.out) {
    dest = safeFilename(directory, args.out);
    fs.mkdirSync(path.dirname(dest), { recursive: true });
  } else {
    dest = path.join(directory, meta.filename || filenameFromUrl(finalUrl));
  }
  const ctrl = dest + CTRL_SUFFIX;
  let threads = 1;
  if (meta.size && meta.acceptRanges === true) {
    const planned = splitRanges([[0, meta.size]], args.connections, args.minChunkSize, args.maxChunkSize);
    threads = Math.max(1, Math.min(args.connections, planned.length));
  }

  let saved = loadControl(ctrl);
  const localSize = isFile(dest) ? fs.statSync(dest).size : null;
  let complete = false;
  if (args.cont && !args.force && isFile(dest)) {
    if (saved === null && meta.size !== null && localSize === meta.size) complete = true;
    else if (saved !== null && meta.size !== null && covered(saved.progress) >= meta.size) complete = true;
  }

  eprint(
    t('url-info', {
      name: path.basename(dest),
      size: meta.size !== null ? formatSize(meta.size) : 'Unknown',
      size_in_bytes: meta.size !== null ? meta.size : 'Unknown',
      path: dest,
      concurrent: threads,
    })
  );
  if (meta.etag) eprint(t('etag', { etag: meta.etag }));
  if (meta.lastModified) eprint(t('last-modified', { last_modified: meta.lastModified }));

  if (complete) {
    if (saved !== null && isFile(ctrl)) fs.unlinkSync(ctrl);
    registryRemove(dest);
    eprint(t('already'));
    eprint(t('output', { path: dest }));
    return result(gid, 'OK', null, dest);
  }

  let resumeFromCtrl = false;
  let initial = [];
  let elapsedMs = 0;
  const resumeLine = (done) =>
    eprint(
      t('progress-line', {
        completed: formatSize(done),
        total: formatSize(meta.size),
        percentage: Math.floor((done * 100) / meta.size),
      })
    );

  if (isFile(dest) && !args.force) {
    if (args.cont && saved !== null && meta.size !== null) {
      if (!(await checkResumeIdentity(args, saved, meta))) {
        eprint(t('cancel'));
        return result(gid, 'CNCL', null, dest);
      }
      initial = [...saved.progress];
      elapsedMs = toInt(saved.elapsed_ms || 0);
      resumeFromCtrl = true;
      const done = covered(initial);
      eprint(t('resume'));
      if (meta.size) resumeLine(done);
    } else if (args.cont && saved === null && meta.size !== null && localSize !== null) {
      if (localSize > meta.size) {
        eprint(t('bigger'));
        return result(gid, 'ERR', null, dest, t('bigger'));
      }
      if (localSize > 0) {
        initial = [[0, localSize]];
        resumeFromCtrl = true;
        eprint(t('resume'));
        resumeLine(localSize);
      }
    } else if (!(await confirm(args.yes, t('overwrite')))) {
      eprint(t('cancel'));
      return result(gid, 'CNCL', null, dest);
    } else {
      initial = [];
      saved = null;
    }
  } else if (isFile(dest) && args.force) {
    initial = [];
    saved = null;
  }

  if (meta.size === 0) {
    fs.writeFileSync(dest, Buffer.alloc(0));
    if (isFile(ctrl)) fs.unlinkSync(ctrl);
    registryRemove(dest);
    eprint(t('output', { path: dest }));
    return result(gid, 'OK', null, dest);
  }

  const remaining = meta.size !== null ? meta.size - covered(initial) : null;
  if (remaining) {
    const free = freeSpace(directory);
    if (free !== null && free < remaining) {
      eprint(t('no-space', { size: formatSize(remaining - free) }));
      eprint(t('cancel'));
      return result(gid, 'CNCL', null, dest);
    }
  }

  if (sourceCycle.length) eprint(t('available-ips', { ips: sourceCycle.join(', ') }));

  const fresh = !resumeFromCtrl;
  const fd = fs.openSync(dest, fs.constants.O_RDWR | fs.constants.O_CREAT, 0o644);
  let retired = 0;
  let workersN = 0;
  let progress;
  let sessionStart;
  try {
    if (fresh) {
      fs.ftruncateSync(fd, 0);
      initial = [];
    }
    if (meta.size !== null && fs.fstatSync(fd).size < meta.size) fs.ftruncateSync(fd, meta.size);
    progress = new Progress(initial);
    const stop = new AbortController();
    setMaxListeners(0, stop.signal); // 每个连接都会监听
    const onInterrupt = () => stop.abort();
    interrupt.signal.addEventListener('abort', onInterrupt);
    if (interrupt.signal.aborted) stop.abort();
    const errors = [];
    sessionStart = performance.now();
    const displayStart = sessionStart - elapsedMs;
    const ctrlData = {
      url: finalUrl,
      file_size: meta.size,
      etag: meta.etag,
      last_modified: meta.lastModified,
      progress: progress.snapshot(),
      elapsed_ms: elapsedMs,
    };
    await saveControl(ctrl, ctrlData);

    const persist = async () => {
      const snap = progress.snapshot();
      ctrlData.progress = snap;
      ctrlData.elapsed_ms = elapsedMs + Math.trunc(performance.now() - sessionStart);
      await saveControl(ctrl, ctrlData);
      registryUpsert({
        path: dest,
        url: finalUrl,
        file_name: path.basename(dest),
        file_size: meta.size,
        etag: meta.etag,
        last_modified: meta.lastModified,
        progress: snap,
        elapsed_ms: ctrlData.elapsed_ms,
      });
    };

    let pieces;
    if (!(meta.size !== null && meta.acceptRanges === true)) {
      const startAt = resumeFromCtrl && initial.length ? covered(initial) : 0;
      pieces = [[startAt, meta.size]];
      workersN = 1;
    } else {
      const holes = missingRanges(progress.snapshot(), meta.size);
      pieces = splitRanges(holes, args.connections, args.minChunkSize, args.maxChunkSize);
      workersN = pieces.length ? Math.min(Math.max(1, args.connections), pieces.length) : 0;
    }

    const work = [...pieces];
    const slots = new Set(); // 当前活动连接的 AbortController
    let ipIndex = 0;
    const nextIp = () => (sourceCycle.length ? sourceCycle[ipIndex++ % sourceCycle.length] : null);

    const active = new Set();
    for (let i = 1; i <= workersN; i += 1) active.add(i);
    const lastLimit = Math.max(args.maxTries * 3, 10);
    const retireAfter = Math.max(1, args.retireAfter);

    const worker = async (wid) => {
      let strikes = 0;
      try {
        // 错开启动, 避免同一瞬间把服务端并发限制打满
        if (await wait(50 * (wid - 1), stop.signal)) return;
        while (!stop.signal.aborted && work.length) {
          const [start, end] = work.shift();
          try {
            await fetchPiece(args, finalUrl, headers, ssl, cookies, nextIp(), fd, progress, start, end, stop.signal, wid, slots);
            strikes = 0;
          } catch (err) {
            if (!(err instanceof PieceRetry)) throw err;
            // 把没下完的部分放回队列, 让别的连接接手
            if (end === null || err.pos < end) work.push([err.pos, end]);
            strikes += 1;
            if (args.verbose) eprint(`worker ${wid} strike ${strikes}: ${err.message}`);
            const alone = active.size <= 1;
            if (!alone && strikes >= retireAfter) {
              active.delete(wid);
              retired += 1;
              return;
            }
            if (alone && strikes >= lastLimit) {
              if (err.status) throw new FatalError(t('persist-denied', { status: err.status }));
              throw new FatalError(err.message);
            }
            const delay = Math.min(8000, args.retryGap * 2 ** Math.min(strikes, 4));
            if (await wait(delay, stop.signal)) return;
          }
        }
      } catch (err) {
        if (!(err instanceof Interrupted)) {
          errors.push(err);
          stop.abort();
        }
      } finally {
        active.delete(wid);
      }
    };

    let running = workersN;
    const allDone = new AbortController();
    const tasks = [];
    for (let i = 1; i <= workersN; i += 1) {
      tasks.push(
        worker(i).finally(() => {
          running -= 1;
          if (running === 0) allDone.abort();
        })
      );
    }

    const tty = Boolean(process.stderr.isTTY);
    let shown = false;
    let prev = progress.total();
    let avg = 0;
    let lastPaint = performance.now();
    const alpha = 0.9;
    let width = args.progressWidth;
    if (width === null) {
      const cols = Number(process.env.COLUMNS) || process.stdout.columns || 80;
      width = Math.max(10, Math.min(80, cols - 36));
    }
    width = Math.max(0, width);

    const paintOnce = (final = false) => {
      const snap = progress.snapshot();
      const curr = covered(snap);
      const now = performance.now();
      const dt = Math.max((now - lastPaint) / 1000, 1e-6);
      const inst = (curr - prev) / dt;
      avg = avg ? avg * alpha + inst * (1 - alpha) : inst;
      prev = curr;
      lastPaint = now;
      const [line1, line2] = drawBar(snap, meta.size || 0, width, curr, displayStart, avg);
      if (tty) {
        if (shown) process.stderr.write('\x1b[2A\r');
        process.stderr.write(line1 + '\x1b[K\n' + line2 + '\x1b[K\n');
        shown = true;
      } else if (final) {
        process.stderr.write('\n' + line1 + '  ' + line2 + '\n');
      } else {
        process.stderr.write('\r' + line1 + ' ' + line2 + '\x1b[K');
      }
    };

    // ---- 尾部慢速自动重连 ----
    const tailOn = !args.noTailReconnect && meta.size !== null && meta.acceptRanges === true;
    const TAIL_WINDOW = 15; // 秒
    const samples = [];
    let peak = 0;
    let slowSecs = 0;
    let sampleAt = performance.now();
    let sampleBytes = progress.total();
    const median = (arr) => {
      const s = [...arr].sort((a, b) => a - b);
      const m = s.length >> 1;
      return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
    };
    const notice = (msg) => {
      if (tty && shown) {
        process.stderr.write('\x1b[2A\r\x1b[J'); // 擦掉进度条, 消息打完再重画
        shown = false;
      } else if (!tty) {
        process.stderr.write('\n');
      }
      eprint(msg);
    };
    const sampleTick = () => {
      const now = performance.now();
      const dt = (now - sampleAt) / 1000;
      if (dt < 1) return;
      const curr = progress.total();
      const speed = (curr - sampleBytes) / dt;
      sampleAt = now;
      sampleBytes = curr;
      samples.push(speed);
      if (samples.length > TAIL_WINDOW) samples.shift();
      // 峰值 = 15 秒滚动中位数的历史最大值, 单秒瞬时高速会被中位数过滤掉
      if (samples.length === TAIL_WINDOW) peak = Math.max(peak, median(samples));
      const inTail = curr >= meta.size * (1 - args.tailPercent / 100);
      if (inTail && peak > 0 && speed * args.tailSlowFactor <= peak) slowSecs += dt;
      else slowSecs = 0;
      if (slowSecs >= args.tailSlowSecs) {
        const n = slots.size;
        if (n > 0) {
          notice(
            t('tail-reconnect', {
              pct: args.tailPercent,
              cur: formatSize(speed),
              peak: formatSize(peak),
              secs: Math.round(slowSecs),
              n,
            })
          );
          for (const c of [...slots]) c.abort();
        }
        slowSecs = 0;
      }
    };

    if (tty) process.stderr.write('\x1b[?25l');
    try {
      while (running > 0 && !interrupt.signal.aborted) {
        try {
          paintOnce();
          await persist();
        } catch {
          /* 进度保存失败不影响下载 */
        }
        if (tailOn) {
          try {
            sampleTick();
          } catch {
            /* ignore */
          }
        }
        if (meta.size && progress.total() >= meta.size) break;
        await wait(args.repaintGap, allDone.signal);
      }
      await Promise.all(tasks);
    } finally {
      interrupt.signal.removeEventListener('abort', onInterrupt);
      try {
        paintOnce(true);
      } catch {
        /* ignore */
      }
      if (tty) process.stderr.write('\x1b[?25h');
    }

    if (interrupt.signal.aborted) {
      await persist();
      reportMissing(meta.size, progress);
      eprint(t('keep', { path: dest }));
      return result(gid, 'ERR', null, url, 'interrupted', true);
    }

    if (retired) eprint(t('throttled', { n: retired, m: Math.max(1, workersN - retired) }));

    const incomplete = meta.size !== null && progress.total() < meta.size;
    if (errors.length || incomplete) {
      await persist();
      const reason = errors.length ? errMsg(errors[0]) : 'incomplete';
      eprint(t('fail', { url: finalUrl }));
      eprint(t('reason', { err: reason }));
      reportMissing(meta.size, progress);
      eprint(t('keep', { path: dest }));
      return result(gid, 'ERR', null, url, reason);
    }

    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }

  if (isFile(ctrl)) fs.unlinkSync(ctrl);
  registryRemove(dest);
  const session = Math.max((performance.now() - sessionStart) / 1000, 1e-6);
  const wrote = progress.total() - covered(initial);
  eprint(t('output', { path: dest }));
  return result(gid, 'OK', wrote > 0 ? wrote / session : 0, dest);
}

async function pwrite(fd, data, offset) {
  let done = 0;
  while (done < data.length) {
    const { bytesWritten } = await writeAsync(fd, data, done, data.length - done, offset + done);
    if (bytesWritten <= 0) throw new Error('short write');
    done += bytesWritten;
  }
}

/**
 * 下载 [start, end)。
 *
 * - 401/404/410: FatalError, 整个下载失败。
 * - 403/429/5xx: 抛 PieceRetry, 由 worker 把剩余部分放回队列, 其他连接接手。
 * - 网络错误: 本地重试 maxTries 次, 仍失败则抛 PieceRetry。
 * - 尾部慢速重连: slots 里的 controller 被 abort 时, 不计失败, 从当前位置重新发 Range 请求。
 */
async function fetchPiece(args, url, headers, ssl, cookies, sourceIp, fd, progress, start, end, signal, wid, slots) {
  const timeout = Math.max(args.pullTimeout, 1);
  const parsed = urlsplit(url);
  const proxy = resolveProxy(args.proxy, parsed.scheme, parsed.host);
  let pos = start;
  let tries = 0;
  while (!signal.aborted) {
    if (end !== null && pos >= end) return;
    const hdrs = { ...headers };
    const ranged = end !== null || pos > 0;
    if (ranged) hdrs.Range = end === null ? `bytes=${pos}-` : `bytes=${pos}-${end - 1}`;
    // 每次连接一个独立的 controller: 总中断或"尾部慢速重连"都会触发它
    const local = new AbortController();
    const onMain = () => local.abort();
    signal.addEventListener('abort', onMain, { once: true });
    slots.add(local);
    try {
      if (args.verbose) eprint(`worker ${wid} GET ${hdrs.Range || 'full'} ${url}`);
      const resp = await httpRequest('GET', url, hdrs, timeout, ssl, proxy, sourceIp, args.maxRedirects, cookies, local.signal);
      const onLocal = () => resp.close(); // 中断时直接关掉连接, 让 read() 立刻抛错
      local.signal.addEventListener('abort', onLocal, { once: true });
      try {
        if (local.signal.aborted) throw new Interrupted();
        const { status, reason, finalUrl } = resp;
        if ([401, 404, 410].includes(status)) {
          throw new FatalError(errMsg(new HttpFailure(status, reason, finalUrl)));
        }
        if (RETRY_STATUS.includes(status)) throw new PieceRetry(pos, status, `HTTP ${status} ${reason}`.trim());
        if (status === 416) {
          if (end !== null) progress.add(pos, end);
          return;
        }
        if (status >= 400) throw new HttpFailure(status, reason, finalUrl);
        if (ranged && status !== 206 && status !== 200) throw new HttpFailure(status, reason, finalUrl);
        if (ranged && status === 200 && pos !== 0) {
          throw new FatalError('server ignored Range; cannot resume this segment');
        }
        while (!signal.aborted) {
          if (local.signal.aborted) throw new Interrupted();
          if (end !== null && pos >= end) return;
          let buf = await resp.read();
          if (buf === null) break;
          if (end !== null && buf.length > end - pos) buf = buf.subarray(0, end - pos);
          await pwrite(fd, buf, pos);
          progress.add(pos, pos + buf.length);
          pos += buf.length;
          tries = 0;
        }
        if (signal.aborted) return;
        if (end === null || pos >= end) return;
        throw new HttpFailure(0, 'short read', url);
      } finally {
        local.signal.removeEventListener('abort', onLocal);
        resp.close();
      }
    } catch (err) {
      if (signal.aborted) return;
      if (err instanceof FatalError || err instanceof PieceRetry) throw err;
      if (local.signal.aborted) {
        // 主动重连: 不计失败次数, 从 pos 接着下
        if (args.verbose) eprint(`worker ${wid} reconnect at ${pos}`);
        continue;
      }
      tries += 1;
      if (args.verbose) eprint(`worker ${wid} ${errMsg(err)}`);
      if (tries >= args.maxTries) throw new PieceRetry(pos, 0, errMsg(err));
      if (await wait(args.retryGap, signal)) return;
    } finally {
      slots.delete(local);
      signal.removeEventListener('abort', onMain);
    }
  }
}

// ---------------------------------------------------------------- list 子命令

function cmdList(details) {
  const file = registryPath();
  let items = {};
  try {
    items = JSON.parse(fs.readFileSync(file, 'utf8')).items || {};
  } catch {
    items = {};
  }
  const records = Object.values(items);
  if (!records.length) {
    print(t('list-empty'));
    return 0;
  }
  for (const rec of records) {
    const done = covered((rec.progress || []).map(([a, b]) => [toInt(a), toInt(b)]));
    print(show(rec.file_name));
    print(`  path: ${show(rec.path)}`);
    print(`  size: ${formatSize(rec.file_size || 0)}  progress: ${formatSize(done)}`);
    print(`  url: ${show(rec.url)}`);
    if (details) {
      print(`  etag: ${show(rec.etag)}`);
      print(`  last-modified: ${show(rec.last_modified)}`);
      print(`  elapsed_ms: ${show(rec.elapsed_ms)}`);
      const preview = (rec.progress || [])
        .slice(0, 12)
        .map(([a, b]) => `(${a},${toInt(b) - 1})`)
        .join(' ');
      print(`  ranges: ${preview}`);
    }
    print();
  }
  return 0;
}

// ---------------------------------------------------------------- 命令行参数

const USAGE = `usage: fd [-h] [-c] [-f] [-d DIRECTORY] [-x CONNECTIONS] [-o OUT] [-p PROXY]
          [-H Key: Value] [--user-agent USER_AGENT] [--referer REFERER]
          [--min-chunk-size MIN_CHUNK_SIZE] [--max-chunk-size MAX_CHUNK_SIZE]
          [--retire-after RETIRE_AFTER] [--retry-gap RETRY_GAP]
          [--repaint-gap REPAINT_GAP] [--pull-timeout PULL_TIMEOUT]
          [-m MAX_TRIES] [--browser] [-y] [-v] [--accept-invalid-certs]
          [--accept-invalid-hostnames] [--max-redirects MAX_REDIRECTS]
          [--cookie-store] [--no-tail-reconnect] [--tail-percent N]
          [--tail-slow-factor N] [--tail-slow-secs N]
          [--progress-width PROGRESS_WIDTH] [--ip IPS]
          URL [URL ...]
`;

const HELP = `${USAGE}
fast-down — 多线程下载器 (aria2c 风格参数)

positional arguments:
  URL                   要下载的 URL, 可以多个

options:
  -h, --help            show this help message and exit
  -c, --continue        断点续传。文件已下完时再次执行会立刻完成
  -f, --force           强制覆盖已有文件, 重新下载
  -d DIRECTORY, --dir DIRECTORY
                        保存目录 (默认: .)
  -x CONNECTIONS, --max-connection-per-server CONNECTIONS
                        每个服务器的最大连接数 (默认: 32), 例如 -x16
  -o OUT, --out OUT     自定义文件名 (仅单个 URL)
  -p PROXY, --proxy PROXY, --all-proxy PROXY
                        代理, 如 http://host:port 。-p "" 表示不使用代理
  -H Key: Value, --header Key: Value
                        自定义请求头, 可重复
  --user-agent USER_AGENT
                        HTTP User-Agent, 与 aria2c 相同
  --referer REFERER     HTTP Referer。设为 * 时使用下载 URL 本身, 与 aria2c 相同
  --min-chunk-size MIN_CHUNK_SIZE
                        最小分片大小, 字节 (默认: 1048576)
  --max-chunk-size MAX_CHUNK_SIZE
                        最大分片大小, 字节 (默认: 67108864)。分片越小, 被拒绝的连接退出后越容易被其他连接接手; 0
                        表示不限制
  --retire-after RETIRE_AFTER
                        单个连接连续失败(403/限流/网络错误)多少次后退出, 降低并发 (默认: 3)
  --retry-gap RETRY_GAP
                        重试间隔, 毫秒 (默认: 500)
  --repaint-gap REPAINT_GAP
                        进度条重绘间隔, 毫秒 (默认: 200)
  --pull-timeout PULL_TIMEOUT
                        拉取超时, 毫秒 (默认: 5000)
  -m MAX_TRIES, --max-tries MAX_TRIES
                        每个分片最大尝试次数 (默认: 5)
  --browser             补上浏览器常见的 Origin / Referer / User-Agent
  -y, --yes             全部确认
  -v, --verbose         详细输出
  --accept-invalid-certs
                        允许无效证书
  --accept-invalid-hostnames
                        允许无效主机名
  --max-redirects MAX_REDIRECTS
                        最大重定向次数 (默认: 20)
  --cookie-store        记住 Set-Cookie 并在后续请求带上
  --progress-width PROGRESS_WIDTH
                        进度条宽度
  --no-tail-reconnect   关闭"尾部慢速自动重连" (默认开启)
  --tail-percent N      进入尾部的剩余比例, 默认 3 (即最后 3%)
  --tail-slow-factor N  比峰值慢多少倍算慢, 默认 5
  --tail-slow-secs N    持续多少秒后断开重连, 默认 20
  --ip IPS              绑定本地 IP, 可重复

示例:
  fd -x16 -d DIR --user-agent='Mozilla/5.0 ...' --referer='https://example.com/' URL
  fd -c -x16 -d '专辑/VIDEO_TS' URL
  fd -c URL1 URL2

下载结束后会像 aria2c 一样打印 Download Results (OK / ERR)。
已完成的文件再加 -c 会立刻结束, 不会重新下载。
部分连接被 403/限流时, 只会放弃那几条连接, 其余连接继续下载。
`;

const LIST_USAGE = 'usage: fd list [-h] [-d]\n';
const LIST_HELP = `${LIST_USAGE}
显示未完成的下载

options:
  -h, --help     show this help message and exit
  -d, --details  显示详细信息
`;

// [选项名列表, 目标字段, 类型]
const OPTIONS = [
  [['-h', '--help'], 'help', 'flag'],
  [['-c', '--continue'], 'cont', 'flag'],
  [['-f', '--force'], 'force', 'flag'],
  [['-d', '--dir'], 'directory', 'str'],
  [['-x', '--max-connection-per-server'], 'connections', 'int'],
  [['-o', '--out'], 'out', 'str'],
  [['-p', '--proxy', '--all-proxy'], 'proxy', 'str'],
  [['-H', '--header'], 'headers', 'list'],
  [['--user-agent'], 'userAgent', 'str'],
  [['--referer'], 'referer', 'str'],
  [['--min-chunk-size'], 'minChunkSize', 'int'],
  [['--max-chunk-size'], 'maxChunkSize', 'int'],
  [['--retire-after'], 'retireAfter', 'int'],
  [['--retry-gap'], 'retryGap', 'int'],
  [['--repaint-gap'], 'repaintGap', 'int'],
  [['--pull-timeout'], 'pullTimeout', 'int'],
  [['-m', '--max-tries'], 'maxTries', 'int'],
  [['--browser'], 'browser', 'flag'],
  [['-y', '--yes'], 'yes', 'flag'],
  [['-v', '--verbose'], 'verbose', 'flag'],
  [['--accept-invalid-certs'], 'acceptInvalidCerts', 'flag'],
  [['--accept-invalid-hostnames'], 'acceptInvalidHostnames', 'flag'],
  [['--max-redirects'], 'maxRedirects', 'int'],
  [['--cookie-store'], 'cookieStore', 'flag'],
  [['--progress-width'], 'progressWidth', 'int'],
  [['--ip'], 'ips', 'list'],
  [['--no-tail-reconnect'], 'noTailReconnect', 'flag'],
  [['--tail-percent'], 'tailPercent', 'int'],
  [['--tail-slow-factor'], 'tailSlowFactor', 'int'],
  [['--tail-slow-secs'], 'tailSlowSecs', 'int'],
];

const KNOWN = new Map();
for (const [names, dest, type] of OPTIONS) {
  for (const name of names) KNOWN.set(name, { names, dest, type });
}
const LONGS = [...KNOWN.keys()].filter((o) => o.startsWith('--'));

class ExitSignal extends Error {
  constructor(code) {
    super('exit');
    this.exitCode = code;
  }
}

function parserError(message, usage = USAGE, prog = 'fd') {
  process.stderr.write(`${usage}${prog}: error: ${message}\n`);
  throw new ExitSignal(2);
}

function longMatch(key) {
  if (KNOWN.has(key)) return key;
  const matches = LONGS.filter((o) => o.startsWith(key));
  return matches.length === 1 ? matches[0] : null;
}

/** 去掉不认识的参数 (连同它可能带的值), 打印提示后继续。 */
function dropUnknownOptions(argv) {
  const urlRe = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;
  const kept = [];
  let i = 0;
  while (i < argv.length) {
    const tok = argv[i];
    if (tok === '--') {
      kept.push(...argv.slice(i));
      break;
    }
    if (tok.length < 2 || !tok.startsWith('-') || /^\d+$/.test(tok.slice(1).replace('.', ''))) {
      kept.push(tok);
      i += 1;
      continue;
    }
    let key;
    let real;
    if (tok.startsWith('--')) {
      key = tok.split('=')[0];
      real = longMatch(key);
    } else {
      key = tok.slice(0, 2);
      real = KNOWN.has(key) ? key : null;
    }
    if (real !== null) {
      kept.push(tok);
      const exact = (tok === key && tok === real) || (tok.startsWith('--') && !tok.includes('='));
      if (exact && KNOWN.get(real).type !== 'flag' && i + 1 < argv.length) {
        kept.push(argv[i + 1]);
        i += 2;
        continue;
      }
      i += 1;
      continue;
    }
    // 不认识的参数
    let shown = tok;
    i += 1;
    if (!tok.includes('=') && i < argv.length) {
      const next = argv[i];
      if (!next.startsWith('-') && !urlRe.test(next)) {
        shown = `${tok} ${next}`;
        i += 1;
      }
    }
    eprint(t('unknown-opt', { opt: shown }));
  }
  return kept;
}

function parseDownloadArgs(argv) {
  const ns = {
    urls: [],
    cont: false,
    force: false,
    directory: '.',
    connections: 32,
    out: null,
    proxy: null,
    headers: [],
    userAgent: null,
    referer: null,
    minChunkSize: 1024 * 1024,
    maxChunkSize: 64 * 1024 * 1024,
    retireAfter: 3,
    retryGap: 500,
    repaintGap: 200,
    pullTimeout: 5000,
    maxTries: 5,
    browser: false,
    yes: false,
    verbose: false,
    acceptInvalidCerts: false,
    acceptInvalidHostnames: false,
    maxRedirects: 20,
    cookieStore: false,
    progressWidth: null,
    ips: [],
    noTailReconnect: false,
    tailPercent: 3,
    tailSlowFactor: 5,
    tailSlowSecs: 20,
  };
  const label = (opt) => opt.names.join('/');
  const assign = (opt, value) => {
    if (opt.type === 'int') {
      if (!/^\s*[+-]?\d+(_\d+)*\s*$/.test(value)) {
        parserError(`argument ${label(opt)}: invalid int value: '${value}'`);
      }
      ns[opt.dest] = Number(value.trim().replace(/_/g, ''));
    } else if (opt.type === 'list') {
      ns[opt.dest].push(value);
    } else {
      ns[opt.dest] = value;
    }
  };

  let i = 0;
  const takeValue = (opt) => {
    const next = argv[i + 1];
    const looksLikeOption =
      next !== undefined && next.length > 1 && next.startsWith('-') && !/^-(\d+|\d*\.\d+)$/.test(next) && !next.includes(' ');
    if (next === undefined || looksLikeOption) parserError(`argument ${label(opt)}: expected one argument`);
    i += 1;
    return next;
  };
  const showHelp = () => {
    process.stdout.write(HELP);
    throw new ExitSignal(0);
  };

  for (; i < argv.length; i += 1) {
    const tok = argv[i];
    if (tok === '--') {
      ns.urls.push(...argv.slice(i + 1));
      break;
    }
    if (tok.length < 2 || !tok.startsWith('-') || /^-(\d+|\d*\.\d+)$/.test(tok)) {
      ns.urls.push(tok);
      continue;
    }
    if (tok.startsWith('--')) {
      const eq = tok.indexOf('=');
      const key = eq >= 0 ? tok.slice(0, eq) : tok;
      const real = longMatch(key);
      if (real === null) parserError(`unrecognized arguments: ${tok}`);
      const opt = KNOWN.get(real);
      if (opt.type === 'flag') {
        if (eq >= 0) parserError(`argument ${label(opt)}: ignored explicit argument '${tok.slice(eq + 1)}'`);
        if (opt.dest === 'help') showHelp();
        ns[opt.dest] = true;
      } else {
        assign(opt, eq >= 0 ? tok.slice(eq + 1) : takeValue(opt));
      }
      continue;
    }
    // 短参数: 支持 -x16 / -x=16 / -x 16 / -cy
    for (let j = 1; j < tok.length; j += 1) {
      const opt = KNOWN.get('-' + tok[j]);
      if (!opt) parserError(`unrecognized arguments: -${tok.slice(j)}`);
      if (opt.type === 'flag') {
        if (opt.dest === 'help') showHelp();
        ns[opt.dest] = true;
        continue;
      }
      let rest = tok.slice(j + 1);
      if (rest.startsWith('=')) assign(opt, rest.slice(1));
      else if (rest) assign(opt, rest);
      else assign(opt, takeValue(opt));
      break;
    }
  }
  if (!ns.urls.length) parserError('the following arguments are required: URL');
  return ns;
}

function parseArgs(argv) {
  let rest = [...argv];
  if (rest[0] === 'list') {
    let details = false;
    for (const tok of rest.slice(1)) {
      if (tok === '-h' || (tok.length > 2 && '--help'.startsWith(tok))) {
        process.stdout.write(LIST_HELP);
        throw new ExitSignal(0);
      } else if (tok === '-d' || (tok.length > 2 && '--details'.startsWith(tok))) {
        details = true;
      } else {
        parserError(`unrecognized arguments: ${tok}`, LIST_USAGE, 'fd list');
      }
    }
    return { cmd: 'list', details };
  }
  if (rest[0] === 'download') rest = rest.slice(1);
  const ns = parseDownloadArgs(dropUnknownOptions(rest));
  ns.cmd = 'download';
  if (ns.connections < 1) parserError('-x 必须 >= 1');
  if (ns.maxTries < 1) parserError('-m/--max-tries 必须 >= 1');
  if (ns.minChunkSize < 1) parserError('--min-chunk-size 必须 >= 1');
  if (ns.maxChunkSize < 0) parserError('--max-chunk-size 必须 >= 0');
  if (ns.retireAfter < 1) parserError('--retire-after 必须 >= 1');
  if (ns.tailPercent < 1 || ns.tailPercent > 100) parserError('--tail-percent 必须在 1~100');
  if (ns.tailSlowFactor < 2) parserError('--tail-slow-factor 必须 >= 2');
  if (ns.tailSlowSecs < 1) parserError('--tail-slow-secs 必须 >= 1');
  if (ns.out && ns.urls.length !== 1) parserError(t('bad-out'));
  return ns;
}

async function main(argv = process.argv.slice(2)) {
  let args;
  try {
    args = parseArgs(argv);
  } catch (err) {
    if (err instanceof ExitSignal) return err.exitCode;
    throw err;
  }
  if (args.cmd === 'list') return cmdList(args.details);
  process.on('SIGINT', onSigint);
  eprint(`fast-down v${VERSION}`);
  const results = [];
  const cycle = [...args.ips];
  for (const url of args.urls) {
    const item = await downloadOne(args, url, cycle);
    results.push(item);
    if (item.interrupted) break;
  }
  process.removeListener('SIGINT', onSigint);
  printSummary(results);
  return results.some((r) => r.kind === 'ERR') ? 1 : 0;
}

if (require.main === module) {
  main().then(
    (code) => {
      process.exitCode = code;
    },
    (err) => {
      console.error(err);
      process.exitCode = 1;
    }
  );
}

module.exports = { main };

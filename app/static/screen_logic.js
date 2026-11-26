/* 投屏端字幕缓存 / 许可逻辑（纯逻辑，页面与 node 测试共用）。
 *
 * 规则：
 *  - 预取响应中的字幕带 license_expiry（服务器时钟），过期即丢弃 → 清屏。
 *  - 响应中的 revoked 列表：立即从缓存移除并加入墓碑集合，永不复播。
 *  - 晚到的旧响应（乱序到达）若仍携带已撤下字幕，墓碑集合会拦截。
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.ScreenLogic = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  function createPlayer() {
    return {
      broadcastStart: null, // 开播时刻（服务器时钟 epoch 秒）
      cache: new Map(),     // id -> {id, text, start, end, licenseExpiry}
      tombstones: new Set() // 已撤下字幕 id：晚到响应/重连都不能复活
    };
  }

  /* 应用一次预取响应；返回需要向服务器确认（ack）的字幕 id 列表。 */
  function applyPrefetch(player, resp) {
    if (resp.started) {
      player.broadcastStart = resp.now - resp.elapsed;
    } else {
      player.broadcastStart = null;
    }
    var revoked = resp.revoked || [];
    for (var i = 0; i < revoked.length; i++) {
      var id = revoked[i];
      player.tombstones.add(id);
      player.cache.delete(id); // 立即清除该条（若正在播则随即清屏）
    }
    var subs = resp.subtitles || [];
    for (var j = 0; j < subs.length; j++) {
      var raw = subs[j];
      if (player.tombstones.has(raw.id)) continue; // 晚到响应不能复活已撤下字幕
      // 兼容服务端 license_expiry(snake_case) 与测试夹具 licenseExpiry
      var s = raw;
      if (s.licenseExpiry == null && raw.license_expiry != null) {
        s = {
          id: raw.id, text: raw.text, start: raw.start, end: raw.end,
          licenseExpiry: raw.license_expiry,
          license_expiry: raw.license_expiry
        };
      }
      var old = player.cache.get(s.id);
      if (old && old.licenseExpiry > s.licenseExpiry) continue; // 晚到的旧响应不缩短已有许可
      player.cache.set(s.id, s);
    }
    return revoked.slice();
  }

  /* 当前应显示的字幕；serverNow 为服务器时钟的当前时刻（epoch 秒）。
   * 许可过期的条目就地丢弃（断线后许可到期 → 清屏）。 */
  function currentSubtitle(player, serverNow) {
    if (player.broadcastStart === null) return null;
    var elapsed = serverNow - player.broadcastStart;
    var cur = null;
    player.cache.forEach(function (s, id) {
      if (s.licenseExpiry <= serverNow) { player.cache.delete(id); return; }
      if (player.tombstones.has(id)) return;
      if (s.start <= elapsed && elapsed < s.end) cur = s;
    });
    return cur;
  }

  /* ============================================================
   * 上屏核对记录器（frame recorder）
   *
   * 规则（与任务约定一一对应）：
   *  - 每个投屏页打开实例对应一个 recorder / pageId；刷新页面 = 新建实例，
   *    新旧实例之间绝不配对绘制。
   *  - draw(text, t) 表示 t 时刻发生了一次绘制。若此前已有绘制，就把
   *    [last.t, t) 记成一条画面记录，内容取“前一次”绘制时显示的文字；
   *    text 为 null/undefined/空白时记为空屏（text=null, blank=true）。
   *  - 尚未遇到下一次绘制的当前帧保持 open（在 last 上），不产生记录，
   *    因此两次相邻绘制是记录的最小边界。
   *  - 断网时记录留在 outbox 里，联网后整批补报；ack 后才移除。
   *    服务端按区间补缺合并，重传/乱序均幂等。
   * ============================================================ */

  function genPageId() {
    var rnd = "";
    try {
      if (typeof crypto !== "undefined" && crypto && crypto.randomUUID) {
        return crypto.randomUUID();
      }
    } catch (e) { /* 某些非安全上下文没有 randomUUID */ }
    rnd = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    return "page-" + Date.now().toString(36) + "-" + rnd;
  }

  function isBlankDrawText(text) {
    return text === null || text === undefined || String(text).trim() === "";
  }

  function createFrameRecorder(opts) {
    opts = opts || {};
    return {
      pageId: opts.pageId || genPageId(),
      seq: 0,
      cidSeq: 0,
      last: null,        // 上一次绘制 {t, text, blank}
      outbox: [],        // 已闭合、尚未被服务端确认的记录（掉线时持续累积）
      all: [],           // 本次打开页面内全部已闭合记录
      maxOutbox: opts.maxOutbox || 100000
    };
  }

  /* 记录一次绘制；闭合并返回“前两次绘制之间”的那条记录，否则返回 null。 */
  function drawFrame(rec, text, t) {
    t = Number(t);
    if (!isFinite(t)) return null;
    var blank = isBlankDrawText(text);
    var value = blank ? null : String(text);
    var closed = null;

    if (rec.last && t > rec.last.t) {
      rec.seq += 1;
      rec.cidSeq += 1;
      closed = {
        cid: rec.pageId + "#" + rec.cidSeq,
        page_id: rec.pageId,
        seq: rec.seq,
        start: rec.last.t,   // epoch 秒（页面换算后的服务器时钟）
        end: t,
        text: rec.last.blank ? null : rec.last.text,
        blank: !!rec.last.blank
      };
      rec.all.push(closed);
      rec.outbox.push(closed);
      if (rec.outbox.length > rec.maxOutbox) {
        rec.outbox.splice(0, rec.outbox.length - rec.maxOutbox);
      }
    }
    // t <= last.t（同时钟回退/零时长）时，旧帧没有可记录时长，直接重新锚定。
    rec.last = { t: t, text: value, blank: blank };
    return closed;
  }

  /* 取最多 limit 条待报记录（不移除；ackRecords 成功后才移除）。 */
  function takeBatch(rec, limit) {
    return rec.outbox.slice(0, limit || 200);
  }

  function pendingCount(rec) {
    return rec.outbox.length;
  }

  /* 服务端确认后删除；ids 元素可以是 cid 字符串或带 cid 的记录对象。 */
  function ackRecords(rec, ids) {
    var set = {};
    (ids || []).forEach(function (x) {
      if (x && typeof x === "object") set[x.cid] = true;
      else set[x] = true;
    });
    rec.outbox = rec.outbox.filter(function (r) { return !set[r.cid]; });
  }

  function sameFrameText(a, b) {
    if (a.blank || b.blank) return !!(a.blank && b.blank);
    return a.text === b.text;
  }

  /* 把时间上首尾相接、内容相同的相邻记录合并（仅用于展示/压缩）。 */
  function mergeAdjacent(records) {
    var out = [];
    (records || []).forEach(function (r) {
      var copy = { start: r.start, end: r.end, text: r.text, blank: !!r.blank };
      var prev = out[out.length - 1];
      if (prev && sameFrameText(prev, copy) && Math.abs(prev.end - copy.start) < 1e-6) {
        prev.end = copy.end;
      } else {
        out.push(copy);
      }
    });
    return out;
  }

  return {
    createPlayer: createPlayer,
    applyPrefetch: applyPrefetch,
    currentSubtitle: currentSubtitle,
    // 核对记录
    genPageId: genPageId,
    isBlankDrawText: isBlankDrawText,
    createFrameRecorder: createFrameRecorder,
    createRecorder: createFrameRecorder, // 别名
    drawFrame: drawFrame,
    draw: drawFrame,
    takeBatch: takeBatch,
    pendingCount: pendingCount,
    ackRecords: ackRecords,
    mergeAdjacent: mergeAdjacent
  };
});

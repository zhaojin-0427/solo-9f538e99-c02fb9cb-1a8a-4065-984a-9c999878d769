/* 投屏端字幕缓存 / 许可 / 实播记录逻辑（纯逻辑，页面与 node 测试共用）。
 *
 * 字幕规则：
 *  - 预取响应中的字幕带 license_expiry（服务器时钟），过期即丢弃 → 清屏。
 *  - 响应中的 revoked 列表：立即从缓存移除并加入墓碑集合，永不复播。
 *  - 晚到的旧响应（乱序到达）若仍携带已撤下字幕，墓碑集合会拦截。
 *
 * 实播核对规则：
 *  - 每次打开投屏页生成一个 page_session；刷新即新页面会话，记录从新页面的首次绘制重新开始。
 *  - recordDraw 在每次绘制时调用，只记录同一次打开内两次相邻绘制之间的画面，
 *    以前一次绘制显示的文字或空屏为准（前一画面段在新绘制时刻封口）。
 *  - 掉线期间继续本地记录；flushQueue 取走已封口且未确认的记录用于上报，
 *    上报失败可重新入队；ackRecords 按 rid 确认后丢弃，重传由服务端幂等兜底。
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
      var s = subs[j];
      if (player.tombstones.has(s.id)) continue; // 晚到响应不能复活已撤下字幕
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

  /* ---------------- 实播画面记录器 ---------------- */

  function createRecorder(pageSession) {
    return {
      pageSession: pageSession, // 本次打开投屏页的会话 id（刷新即换新）
      nextRid: 1,
      open: null,               // 尚未封口的画面段（自上一次绘制起）
      closed: [],               // 已封口、待上报/待确认的画面段
      confirmed: Object.create(null) // rid -> true
    };
  }

  function sigOf(kind, text) {
    return kind === "blank" ? "\0blank" : ("\0text:" + text);
  }

  /* 一次绘制：serverNow 为绘制时刻（服务器时钟），cur 为本次绘制显示的字幕（null=空屏）。
   * 只记录相邻两次绘制之间的画面，以前一次绘制为准。返回本次绘制的画面签名。 */
  function recordDraw(rec, serverNow, cur) {
    var kind = cur ? "text" : "blank";
    var text = cur ? cur.text : null;
    var sig = sigOf(kind, text);

    if (rec.open === null) {
      // 本页面的首次绘制：开始一个开放段，刷新后的记录从这里重新起算
      rec.open = { start: serverNow, end: null, kind: kind, text: text, sig: sig };
      return sig;
    }

    if (rec.open.sig === sig) {
      return sig; // 画面未变，开放段继续
    }

    // 画面变化：前一次绘制的画面段在当前时刻封口
    rec.open.end = serverNow;
    var seg = {
      rid: String(rec.nextRid++),
      start: rec.open.start,
      end: rec.open.end,
      kind: rec.open.kind,
      text: rec.open.text
    };
    rec.closed.push(seg);
    rec.open = { start: serverNow, end: null, kind: kind, text: text, sig: sig };
    return sig;
  }

  /* 每秒切割一次：在本次绘制时刻把开放段封口并以同一画面重开，
   * 使稳定画面也能每秒产出一段完整记录（切割点本身就是一次绘制，
   * 仍满足"相邻两次绘制之间、以前一次绘制为准"）。 */
  function tickCut(rec, serverNow, interval) {
    if (rec.open && rec.open.end === null && serverNow - rec.open.start >= interval) {
      var prev = rec.open;
      rec.open = null;
      rec.closed.push({
        rid: String(rec.nextRid++),
        start: prev.start,
        end: serverNow,
        kind: prev.kind,
        text: prev.text
      });
      rec.open = { start: serverNow, end: null, kind: prev.kind, text: prev.text, sig: prev.sig };
    }
  }

  /* 结束核对时调用：把当前开放段也封口（结束时刻之前的画面仍以前一次绘制为准）。 */
  function closeOpen(rec, serverNow) {
    if (rec.open && rec.open.end === null && serverNow > rec.open.start) {
      rec.open.end = serverNow;
      rec.closed.push({
        rid: String(rec.nextRid++),
        start: rec.open.start,
        end: rec.open.end,
        kind: rec.open.kind,
        text: rec.open.text
      });
      rec.open = null;
    }
  }

  /* 取走所有已封口且未确认的记录，用于上报；上报失败时用 requeue 放回。 */
  function flushQueue(rec) {
    var out = rec.closed;
    rec.closed = [];
    return out;
  }

  function requeue(rec, segments) {
    // 放回队首，保持时间顺序；已确认的不再放回
    rec.closed = segments.filter(function (s) { return !rec.confirmed[s.rid]; }).concat(rec.closed);
  }

  /* 服务端受理后按 rid 确认。返回新确认的 rid 列表。 */
  function ackRecords(rec, rids) {
    var newly = [];
    rids.forEach(function (rid) {
      if (!rec.confirmed[rid]) {
        rec.confirmed[rid] = true;
        newly.push(rid);
      }
    });
    rec.closed = rec.closed.filter(function (s) { return !rec.confirmed[s.rid]; });
    return newly;
  }

  function newPageSession() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID();
    return "ps-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  return {
    createPlayer: createPlayer,
    applyPrefetch: applyPrefetch,
    currentSubtitle: currentSubtitle,
    createRecorder: createRecorder,
    recordDraw: recordDraw,
    tickCut: tickCut,
    closeOpen: closeOpen,
    flushQueue: flushQueue,
    requeue: requeue,
    ackRecords: ackRecords,
    newPageSession: newPageSession
  };
});

/* 上屏核对：绘制记录 + 服务端同构的区间合并/时间线纯逻辑。
 *
 * 同时被投屏页（浏览器全局 RecordLogic）与 node 测试使用：
 *   node tests/record_logic_test.js
 *
 * 核心约定：
 *  - 一条记录 [start,end) 表示“相邻两次绘制之间”屏幕保持的画面，
 *    内容是前一次绘制的文字；blank=true / text=null 表示已确认空屏。
 *  - 每次打开投屏页生成新的 pageId；刷新即新实例，不跨实例配对。
 *  - buildTimeline 按“到达顺序优先”把记录补进窗口：
 *    已被先到记录确认的区间绝不覆盖；后到记录只填待查空洞。
 *    因此重传（同区间）与乱序到达都得到同一份已确认画面。
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.RecordLogic = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  function genPageId() {
    var rnd = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    try {
      if (typeof crypto !== "undefined" && crypto && crypto.randomUUID) return crypto.randomUUID();
    } catch (e) { /* ignore */ }
    return "page-" + Date.now().toString(36) + "-" + rnd;
  }

  function isBlankText(text) {
    return text === null || text === undefined || String(text).trim() === "";
  }

  function createRecorder(opts) {
    opts = opts || {};
    return {
      pageId: opts.pageId || genPageId(),
      seq: 0,
      cidSeq: 0,
      last: null,
      outbox: [],
      all: []
    };
  }

  /* t 时刻发生一次绘制；返回用“前一次画面”闭合出的记录（若有）。 */
  function draw(rec, text, t) {
    t = Number(t);
    if (!isFinite(t)) return null;
    var blank = isBlankText(text);
    var value = blank ? null : String(text);
    var closed = null;
    if (rec.last && t > rec.last.t) {
      rec.seq += 1;
      rec.cidSeq += 1;
      closed = {
        cid: rec.pageId + "#" + rec.cidSeq,
        page_id: rec.pageId,
        seq: rec.seq,
        start: rec.last.t,
        end: t,
        text: rec.last.blank ? null : rec.last.text,
        blank: !!rec.last.blank
      };
      rec.all.push(closed);
      rec.outbox.push(closed);
    }
    rec.last = { t: t, text: value, blank: blank };
    return closed;
  }

  function takeBatch(rec, limit) { return rec.outbox.slice(0, limit || 500); }
  function pendingCount(rec) { return rec.outbox.length; }

  function ack(rec, ids) {
    var set = {};
    (ids || []).forEach(function (x) { set[x && typeof x === "object" ? x.cid : x] = true; });
    rec.outbox = rec.outbox.filter(function (r) { return !set[r.cid]; });
  }

  /* 把一条记录按“只填空洞”的方式画进已有帧集合。
   * frames 已按 start 排序且互不重叠。直接修改并返回 frames。 */
  function paintHole(frames, start, end, frame) {
    if (!(end > start)) return frames;
    var cursor = start;
    var holes = [];
    for (var i = 0; i < frames.length; i++) {
      var f = frames[i];
      if (f.end <= start) continue;
      if (f.start >= end) break;
      if (f.start > cursor + 1e-9) holes.push([cursor, Math.min(f.start, end)]);
      if (f.end > cursor) cursor = f.end;
      if (cursor >= end - 1e-9) break;
    }
    if (cursor < end - 1e-9) holes.push([cursor, end]);
    holes.forEach(function (h) {
      if (h[1] > h[0]) {
        frames.push({ start: h[0], end: h[1], text: frame.text, blank: !!frame.blank });
      }
    });
    frames.sort(function (a, b) { return a.start - b.start; });
    return frames;
  }

  function sameContent(a, b) {
    if (a.blank || b.blank) return !!(a.blank && b.blank);
    return a.text === b.text;
  }

  /* 由到达顺序的记录构造 [winStart, winEnd) 内的时间线。
   * 返回 [{start,end,kind:'text'|'blank'|'unknown', text?}]，相邻同类合并。 */
  function buildTimeline(records, winStart, winEnd) {
    var frames = [];
    (records || []).forEach(function (r) {
      var rs = Math.max(Number(r.start), winStart);
      var re = Math.min(Number(r.end), winEnd);
      if (!(re > rs)) return;
      var blank = r.blank || isBlankText(r.text);
      paintHole(frames, rs, re, { text: blank ? null : String(r.text), blank: blank });
    });

    var out = [];
    var cursor = winStart;
    function pushSeg(s, e, kind, text) {
      if (!(e > s + 1e-9)) return;
      var last = out[out.length - 1];
      if (last && last.kind === kind && Math.abs(last.end - s) < 1e-7 &&
          (kind !== "text" || last.text === text)) {
        last.end = e;
      } else {
        var seg = { start: s, end: e, kind: kind };
        if (kind === "text") seg.text = text;
        if (kind === "blank") seg.blank = true;
        out.push(seg);
      }
    }
    frames.forEach(function (f) {
      if (f.start > cursor + 1e-7) pushSeg(cursor, f.start, "unknown");
      else if (f.start > cursor) { /* 浮点贴合 */ }
      var s = Math.max(f.start, cursor);
      pushSeg(s, f.end, f.blank ? "blank" : "text", f.text);
      cursor = Math.max(cursor, f.end);
    });
    if (cursor < winEnd - 1e-7) pushSeg(cursor, winEnd, "unknown");
    return out;
  }

  function summarize(timeline) {
    var stats = { duration: 0, text: 0, blank: 0, unknown: 0, text_segments: 0 };
    timeline.forEach(function (s) {
      var d = Math.max(0, s.end - s.start);
      stats.duration += d;
      if (s.kind === "text") { stats.text += d; stats.text_segments += 1; }
      else stats[s.kind] += d;
    });
    stats.covered = stats.text + stats.blank;
    stats.coverage = stats.duration > 0 ? stats.covered / stats.duration : 0;
    return stats;
  }

  return {
    genPageId: genPageId,
    isBlankText: isBlankText,
    createRecorder: createRecorder,
    draw: draw,
    drawFrame: draw,
    takeBatch: takeBatch,
    pendingCount: pendingCount,
    ack: ack,
    ackRecords: ack,
    paintHole: paintHole,
    buildTimeline: buildTimeline,
    summarize: summarize,
    mergeAdjacent: function (records) {
      var out = [];
      (records || []).forEach(function (r) {
        var blank = r.blank || isBlankText(r.text);
        var c = { start: r.start, end: r.end, text: blank ? null : r.text, blank: blank };
        var prev = out[out.length - 1];
        if (prev && sameContent(prev, c) && Math.abs(prev.end - c.start) < 1e-6) prev.end = c.end;
        else out.push(c);
      });
      return out;
    }
  };
});

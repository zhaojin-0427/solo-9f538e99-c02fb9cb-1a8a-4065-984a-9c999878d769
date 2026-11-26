/* 投屏端缓存/许可逻辑测试（node tests/screen_logic_test.js） */
"use strict";
const L = require("../app/static/screen_logic.js");
let failed = 0;
function check(name, cond) {
  console.log(`[${cond ? "PASS" : "FAIL"}] ${name}`);
  if (!cond) failed++;
}

// A. 断线后续播 + 许可到期清屏
{
  const p = L.createPlayer();
  L.applyPrefetch(p, { started: true, now: 1000, elapsed: 0, revoked: [],
    subtitles: [{ id: 1, text: "甲", start: 2, end: 8, licenseExpiry: 1005 }] });
  check("断线后许可期内按原时段续播", (L.currentSubtitle(p, 1003) || {}).text === "甲");
  check("时段前不显示", L.currentSubtitle(p, 1001) === null);
  check("许可到期即清屏", L.currentSubtitle(p, 1005.5) === null);
  check("过期条目从缓存移除", p.cache.size === 0);
}

// B. 撤下：立即清除 + 晚到响应不复活 + 其他字幕照常
{
  const p = L.createPlayer();
  const staleResp = { started: true, now: 1000, elapsed: 0, revoked: [], subtitles: [
    { id: 1, text: "甲", start: 2, end: 8, licenseExpiry: 1005 },
    { id: 2, text: "乙", start: 10, end: 16, licenseExpiry: 1005 }] };
  L.applyPrefetch(p, staleResp);
  const acks = L.applyPrefetch(p, { started: true, now: 1001, elapsed: 1, revoked: [1], subtitles: [
    { id: 2, text: "乙", start: 10, end: 16, licenseExpiry: 1020 }] });
  check("撤下后需向服务器确认该条", acks.join(",") === "1");
  check("该条立即从缓存清除", !p.cache.has(1));
  check("撤下后该条不再显示", L.currentSubtitle(p, 1003) === null);
  L.applyPrefetch(p, staleResp); // 晚到的旧响应（仍携带 #1）
  check("晚到响应不能复活已撤下字幕", !p.cache.has(1) && L.currentSubtitle(p, 1003) === null);
  check("其他字幕照常播放", (L.currentSubtitle(p, 1011) || {}).text === "乙");
}

// C. 许可到期后重连：收到撤下通知需确认，且不复播
{
  const p = L.createPlayer();
  L.applyPrefetch(p, { started: true, now: 1000, elapsed: 0, revoked: [],
    subtitles: [{ id: 1, text: "甲", start: 2, end: 8, licenseExpiry: 1005 }] });
  const acks = L.applyPrefetch(p, { started: true, now: 1006, elapsed: 6, subtitles: [], revoked: [1] });
  check("重连收到撤下通知需确认", acks.join(",") === "1");
  check("重连后该条不复播", L.currentSubtitle(p, 1006.5) === null);
}

// D. 未开播
{
  const p = L.createPlayer();
  L.applyPrefetch(p, { started: false, now: 1000, subtitles: [], revoked: [] });
  check("未开播不显示", L.currentSubtitle(p, 1001) === null);
}

// E. 画面记录：只记相邻两次绘制之间的画面，以前一次绘制为准；刷新即新会话
{
  const r1 = L.createRecorder("ps-A");
  check("新页面会话首次绘制前没有开放段", r1.open === null && r1.closed.length === 0);
  L.recordDraw(r1, 1000, null);            // 首次绘制：空屏
  check("首次绘制只开开放段、不封口", r1.open !== null && r1.closed.length === 0);
  L.recordDraw(r1, 1001, null);            // 仍是空屏
  check("画面不变不封口", r1.closed.length === 0 && r1.open.start === 1000);
  L.recordDraw(r1, 1002, { text: "甲" });  // 变为文字：空屏段 [1000,1002] 封口
  check("空屏段在画面变化时封口（前一次绘制为准）",
    r1.closed.length === 1 && r1.closed[0].kind === "blank" &&
    r1.closed[0].start === 1000 && r1.closed[0].end === 1002);
  check("新开放段以当前文字开始", r1.open.kind === "text" && r1.open.text === "甲");
  L.recordDraw(r1, 1005, { text: "乙" });  // 文字变化
  check("文字段按前一次绘制内容封口",
    r1.closed[1].kind === "text" && r1.closed[1].text === "甲" &&
    r1.closed[1].start === 1002 && r1.closed[1].end === 1005);
  L.recordDraw(r1, 1006, null);            // 变回空屏
  check("第二段文字正确封口",
    r1.closed[2].text === "乙" && r1.closed[2].start === 1005 && r1.closed[2].end === 1006);
  L.closeOpen(r1, 1009);                   // 核对结束：开放段按结束时刻封口
  check("结束核对时开放段封口",
    r1.closed[3].kind === "blank" && r1.closed[3].start === 1006 && r1.closed[3].end === 1009);
  check("封口后无开放段", r1.open === null);

  // 稳定画面的整段切割：每秒在绘制时刻封口并以同一画面重开
  const rt = L.createRecorder("ps-T");
  L.recordDraw(rt, 3000, { text: "长画面" });
  L.tickCut(rt, 3000.5, 1.0); // 不足 1 秒：不切割
  check("不足切割间隔不产生新段", rt.closed.length === 0 && rt.open.start === 3000);
  L.tickCut(rt, 3001.0, 1.0); // 满 1 秒：切割
  check("稳定画面每秒切割出完整段",
    rt.closed.length === 1 && rt.closed[0].start === 3000 &&
    rt.closed[0].end === 3001 && rt.closed[0].text === "长画面");
  check("切割后以同一画面重开开放段", rt.open.start === 3001 && rt.open.text === "长画面");
  L.tickCut(rt, 3002.0, 1.0);
  check("第二次切割相邻同内容、rid 连续",
    rt.closed.length === 2 && rt.closed[1].rid === "2" &&
    rt.closed[1].start === 3001 && rt.closed[1].end === 3002);

  // 刷新 = 新页面会话：从新页面的首次绘制重新记
  const r2 = L.createRecorder("ps-B");
  L.recordDraw(r2, 2000, { text: "丙" });
  check("刷新后新会话从首次绘制重新记录", r2.pageSession === "ps-B" &&
    r2.closed.length === 0 && r2.open.start === 2000 && r2.open.text === "丙");
  check("页面会话 id 可生成且唯一", L.newPageSession() !== L.newPageSession());
}

// F. 掉线本地继续记录 + 重连补报：队列、失败重排、确认幂等
{
  const r = L.createRecorder("ps-C");
  L.recordDraw(r, 1000, null);
  L.recordDraw(r, 1002, { text: "甲" });   // 掉线期间画面照样变化、照样封口
  L.recordDraw(r, 1004, null);
  L.recordDraw(r, 1006, { text: "乙" });
  check("掉线期间持续本地记录", r.closed.length === 3);
  const pending = L.flushQueue(r);
  check("flushQueue 取走全部已封口段", pending.length === 3 && r.closed.length === 0);
  check("段带稳定 rid 与页面会话归属",
    pending[0].rid === "1" && pending[1].rid === "2" && pending[2].rid === "3");
  L.requeue(r, pending);                   // 上报失败：放回，重连后补报
  check("上报失败后记录重新入队", r.closed.length === 3 && r.closed[0].rid === "1");
  const again = L.flushQueue(r);
  L.ackRecords(r, again.map(s => s.rid));  // 服务端受理确认
  check("确认后队列清空", r.closed.length === 0);
  L.requeue(r, again);                     // 模拟重复触发：已确认的不再入队
  check("已确认记录不会重复入队", r.closed.length === 0);
  // 重传同一批 rid（服务端幂等由接口测试覆盖，这里校验客户端确认幂等）
  const newly = L.ackRecords(r, ["1", "2"]);
  check("重复确认幂等", newly.length === 0);
}

console.log(failed ? `== ${failed} 项失败 ==` : "== 全部通过 ==");
process.exit(failed ? 1 : 0);

/* 核对记录器 / 时间线合并逻辑测试
 * 运行: node tests/record_logic_test.js
 */
"use strict";
const R = require("../app/static/record_logic.js");
let failed = 0;
function check(name, cond, extra) {
  console.log(`[${cond ? "PASS" : "FAIL"}] ${name}` + (cond ? "" : extra ? "  " + extra : ""));
  if (!cond) failed++;
}
function eq(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

// A. 相邻绘制：区间以前一次画面为准，第二次绘制才闭合第一条
{
  const rec = R.createRecorder({ pageId: "p1" });
  check("首次绘制不产生记录", R.draw(rec, "甲", 1.0) === null);
  const r1 = R.draw(rec, "乙", 3.0);
  check("第二次绘制闭合[1,3)且内容是前一次的'甲'",
    r1 && r1.start === 1 && r1.end === 3 && r1.text === "甲" && r1.blank === false,
    JSON.stringify(r1));
  const r2 = R.draw(rec, null, 5.0);
  check("第三次绘制闭合[3,5)且内容是'乙'", r2 && r2.text === "乙", JSON.stringify(r2));
  const r3 = R.draw(rec, "丙", 7.0);
  check("空屏被记为 blank/text=null",
    r3 && r3.blank === true && r3.text === null && r3.start === 5 && r3.end === 7,
    JSON.stringify(r3));
  check("三条闭合记录都在待报队列", R.pendingCount(rec) === 3);
  check("记录带本页 pageId 与递增 cid",
    r1.page_id === "p1" && /p1#\d+/.test(r1.cid) && r2.cid !== r3.cid);
}

// B. 空白字符串/undefined 也算空屏
{
  const rec = R.createRecorder();
  R.draw(rec, "   ", 0);
  const r = R.draw(rec, "x", 1);
  check("纯空白文本按空屏记录", r.blank === true && r.text === null);
  const rec2 = R.createRecorder();
  R.draw(rec2, undefined, 0);
  const r2 = R.draw(rec2, "x", 1);
  check("undefined 按空屏记录", r2.blank === true);
}

// C. 同一次打开内同文本连续绘制：原始段保留，mergeAdjacent 合并
{
  const rec = R.createRecorder();
  R.draw(rec, "甲", 0);
  R.draw(rec, "甲", 0.1);
  R.draw(rec, "甲", 0.2);
  R.draw(rec, null, 0.3); // 闭合 [0.2,0.3)，按前一次仍是“甲”
  R.draw(rec, null, 0.4); // 闭合 [0.3,0.4)，这才是空屏
  check("每次相邻绘制都有原始段（4 条）", rec.all.length === 4, String(rec.all.length));
  const merged = R.mergeAdjacent(rec.all);
  check("相邻同文本合并为 [0,0.3) 甲 + [0.3,0.4) 空",
    merged.length === 2 && merged[0].start === 0 && merged[0].end === 0.3 &&
    merged[0].text === "甲" && merged[1].blank === true && merged[1].start === 0.3,
    JSON.stringify(merged));
}

// D. 刷新 = 新 recorder/pageId：两个实例之间不配对，缺口留给时间线 unknown
{
  const page1 = R.createRecorder({ pageId: "A" });
  R.draw(page1, "甲", 0);
  R.draw(page1, "甲", 4); // [0,4)
  const page2 = R.createRecorder({ pageId: "B" }); // 刷新：5s 才完成首次绘制
  check("新页面 pageId 不同", page1.pageId !== page2.pageId);
  R.draw(page2, "甲", 5);
  R.draw(page2, "乙", 8); // [5,8)
  const recs = page1.all.concat(page2.all);
  const tl = R.buildTimeline(recs, 0, 10);
  const kinds = tl.map(s => s.kind);
  check("刷新间隙 [4,5) 与尾部 [8,10) 为待查",
    eq(kinds, ["text", "unknown", "text", "unknown"]), JSON.stringify(tl));
  check("待查区间恰为 4-5 与 8-10",
    tl[1].start === 4 && tl[1].end === 5 && tl[3].start === 8 && tl[3].end === 10,
    JSON.stringify(tl));
}

// E. 掉线 outbox 保留，ack 后移除；重传同一批幂等
{
  const rec = R.createRecorder();
  R.draw(rec, "甲", 0); R.draw(rec, null, 2);
  R.draw(rec, "乙", 3); R.draw(rec, null, 5);
  const batch = R.takeBatch(rec, 10);
  check("掉线时可反复取批但不移除", batch.length === 3 && R.pendingCount(rec) === 3);
  R.ack(rec, batch.map(r => r.cid));
  check("ack 后 outbox 清空", R.pendingCount(rec) === 0);
  // 服务端重传幂等由 buildTimeline 的先到先得保证：同一批再“到达”一次结果不变
  const tl1 = R.buildTimeline(batch, 0, 5);
  const tl2 = R.buildTimeline(batch.concat(batch), 0, 5);
  check("整批重传不产生重复/变化", eq(tl1, tl2), JSON.stringify(tl2));
}

// F. 乱序到达：先到区间先确认，后到记录只补空洞，不覆盖
{
  // 先到 [2,4) 乙，再到 [0,2) 甲，最后到重叠的 [1,3) 丙（不得覆盖任何已确认部分）
  const arrival = [
    { start: 2, end: 4, text: "乙" },
    { start: 0, end: 2, text: "甲" },
    { start: 1, end: 3, text: "丙" }
  ];
  const tl = R.buildTimeline(arrival, 0, 5);
  check("乱序后时间线有序且先到画面保留",
    eq(tl.map(s => [s.start, s.end, s.kind, s.text || null]), [
      [0, 2, "text", "甲"],
      [2, 4, "text", "乙"],
      [4, 5, "unknown", null]
    ]), JSON.stringify(tl));
}

// G. 晚到记录只补核对窗口内待查时段，窗口外被裁剪
{
  const first = [{ start: 2, end: 4, text: "甲" }];
  let tl = R.buildTimeline(first, 1, 8);
  check("初始：[1,2)待查 [2,4)甲 [4,8)待查",
    eq(tl.map(s => s.kind), ["unknown", "text", "unknown"]), JSON.stringify(tl));
  const late = first.concat([
    { start: 0, end: 2, blank: true }, // 只有 [1,2) 在窗口内 -> 空屏
    { start: 4, end: 9, text: "乙" }    // 裁到 [4,8)
  ]);
  tl = R.buildTimeline(late, 1, 8);
  check("晚到记录补齐两端待查且不改动甲",
    eq(tl.map(s => [s.start, s.end, s.kind, s.text || null]), [
      [1, 2, "blank", null],
      [2, 4, "text", "甲"],
      [4, 8, "text", "乙"]
    ]), JSON.stringify(tl));
}

// H. 统计
{
  const tl = R.buildTimeline([
    { start: 1, end: 3, text: "甲" },
    { start: 3, end: 4, blank: true }
  ], 0, 5);
  const st = R.summarize(tl);
  check("统计 text=2 blank=1 unknown=2 duration=5 coverage=0.6",
    st.text === 2 && st.blank === 1 && st.unknown === 2 &&
    st.duration === 5 && Math.abs(st.coverage - 0.6) < 1e-9, JSON.stringify(st));
}

console.log(failed ? `== ${failed} 项失败 ==` : "== 全部通过 ==");
process.exit(failed ? 1 : 0);

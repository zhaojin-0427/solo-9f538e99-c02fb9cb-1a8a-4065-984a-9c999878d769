#!/usr/bin/env python3
"""端到端冒烟测试：模拟导播 + 投屏端，验证预取/许可/撤下/断线/重连与实播核对语义。

用法: python3 -I smoke_test.py [base_url]   默认 http://localhost:8000
仅依赖标准库。全程约 30 秒（许可 5 秒到期需要真实等待）。
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
FAILED = []


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def wait_elapsed(target, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, st = req("GET", "/api/state")
        if st["elapsed"] is not None and st["elapsed"] >= target:
            return
        time.sleep(0.1)
    raise TimeoutError(f"elapsed 未到 {target}s")


def sub_status(sid):
    _, st = req("GET", "/api/state")
    return next(s["status"] for s in st["subtitles"] if s["id"] == sid)


print(f"== 目标: {BASE} ==")
req("POST", "/api/reset")

# 1. 录入与校验
check("录入#1 [2,8]", req("POST", "/api/subtitles", {"start": 2, "end": 8, "text": "第一条"})[0] == 201)
check("录入#2 [10,16]", req("POST", "/api/subtitles", {"start": 10, "end": 16, "text": "第二条"})[0] == 201)
check("录入#3 [20,26]", req("POST", "/api/subtitles", {"start": 20, "end": 26, "text": "第三条"})[0] == 201)
check("重叠字幕被拒(409)", req("POST", "/api/subtitles", {"start": 5, "end": 6, "text": "x"})[0] == 409)
check("start>=end 被拒(400)", req("POST", "/api/subtitles", {"start": 8, "end": 6, "text": "x"})[0] == 400)
check("空文本被拒(400)", req("POST", "/api/subtitles", {"start": 30, "end": 32, "text": " "})[0] == 400)

# 2. 开播前预取
_, p = req("GET", "/api/prefetch")
check("开播前预取 started=false", p["started"] is False and p["subtitles"] == [])

# 3. 开播：预取窗口与许可时长
check("开播", req("POST", "/api/broadcast/start")[0] == 200)
check("重复开播被拒(409)", req("POST", "/api/broadcast/start")[0] == 409)
_, p = req("GET", "/api/prefetch")
ids = [s["id"] for s in p["subtitles"]]
check("预取窗口只含未来5秒内字幕(#1)", ids == [1], f"got {ids}")
lic = p["subtitles"][0]["license_expiry"] - p["now"]
check("许可自发出起约5秒", 4.0 < lic <= 5.2, f"{lic:.2f}s")

# 4. 在线撤下当前字幕：确认 → 已撤下
wait_elapsed(3.0)
req("GET", "/api/prefetch")  # 投屏在线，#1 持有许可
_, r = req("POST", "/api/subtitles/1/revoke")
check("撤下受理→撤下中", r["status"] == "revoking", r.get("status"))
_, p = req("GET", "/api/prefetch")
check("受理后立即停发#1许可", 1 not in [s["id"] for s in p["subtitles"]])
check("预取告知投屏清除#1", 1 in p["revoked"])
_, a = req("POST", "/api/subtitles/1/ack")  # 投屏清除后确认
check("收到确认→已撤下", a["status"] == "revoked", a.get("status"))
_, a2 = req("POST", "/api/subtitles/1/ack")
check("晚到的重复确认幂等，不改变状态", a2["status"] == "revoked")

# 5. 重连/续取：#1 永不复播
seen1 = False
for _ in range(3):
    _, p = req("GET", "/api/prefetch")
    seen1 = seen1 or 1 in [s["id"] for s in p["subtitles"]]
    time.sleep(0.4)
check("撤下后续取/重连不再发放#1", not seen1)

# 6. 断线期间撤下：无确认，旧许可到期自动转已撤下
wait_elapsed(10.5)
_, p = req("GET", "/api/prefetch")  # 掉线前最后一次预取
check("#2 在窗口内获得许可", 2 in [s["id"] for s in p["subtitles"]])
_, r = req("POST", "/api/subtitles/2/revoke")
check("撤下#2→撤下中（许可未到期）", r["status"] == "revoking", r.get("status"))
# 模拟投屏掉线：不再预取、不确认
deadline, flipped = time.time() + 8, False
while time.time() < deadline:
    if sub_status(2) == "revoked":
        flipped = True
        break
    time.sleep(0.3)
check("无确认时旧许可到期自动→已撤下", flipped)

# 7. 重连：#2 不复播，其他字幕照常；撤下中字幕经重连清除并确认
_, p = req("GET", "/api/prefetch")  # 重连
ids = [s["id"] for s in p["subtitles"]]
check("重连后#2不复播", 2 not in ids)
check("其他字幕照常发放(#3)", 3 in ids, f"got {ids}")
_, r = req("POST", "/api/subtitles/3/revoke")
check("撤下#3→撤下中", r["status"] == "revoking", r.get("status"))
time.sleep(2)  # 投屏离线 2 秒（#3 许可仍未到期）
_, p = req("GET", "/api/prefetch")  # 再次重连
check("重连预取告知清除#3", 3 in p["revoked"])
check("重连不再发放#3许可", 3 not in [s["id"] for s in p["subtitles"]])
_, a = req("POST", "/api/subtitles/3/ack")
check("确认后#3→已撤下", a["status"] == "revoked", a.get("status"))

# 8. 边界：首尾相接不算重叠；已撤下时段可复用
req("POST", "/api/reset")
req("POST", "/api/subtitles", {"start": 2, "end": 8, "text": "A"})
check("首尾相接不算重叠(201)", req("POST", "/api/subtitles", {"start": 8, "end": 10, "text": "B"})[0] == 201)
req("POST", "/api/subtitles/1/revoke")
check("已撤下时段可复用(201)", req("POST", "/api/subtitles", {"start": 3, "end": 5, "text": "C"})[0] == 201)
req("POST", "/api/reset")

# 9. 实播核对：开始/结束、按记录结算时间线、待查缺口
check("未开播不能开始核对(409)", req("POST", "/api/audit/start")[0] == 409)
req("POST", "/api/subtitles", {"start": 2, "end": 8, "text": "第一条"})
check("开播", req("POST", "/api/broadcast/start")[0] == 200)
_, st = req("GET", "/api/state")
_, a0 = req("POST", "/api/audit/start")
check("开始核对(201)", "audit_id" in a0 and a0["ended_at"] is None)
check("重复开始核对被拒(409)", req("POST", "/api/audit/start")[0] == 409)
audit_id = a0["audit_id"]
time.sleep(1.2)
_, st = req("GET", "/api/state")
t0 = st["now"]
# 投屏页面会话 ps-1：空屏 [t0-1.0, t0)，文字"上屏甲" [t0, t0+1.0)
rep = {"page_session": "ps-1", "records": [
    {"rid": "1", "start": t0 - 1.0, "end": t0, "kind": "blank"},
    {"rid": "2", "start": t0, "end": t0 + 1.0, "kind": "text", "text": "上屏甲"},
]}
code, r = req("POST", "/api/audit/report", rep)
check("画面记录上报成功", code == 200 and r["duplicate"] == 0 and len(r["accepted"]) == 2)
_, gmid = req("GET", "/api/audit")
check("进行中核对的实时视图可结算", gmid["active"] is not None and
      any(t["kind"] in ("text", "blank") for t in gmid["active"]["timeline"]))
time.sleep(0.6)
_, a1 = req("POST", "/api/audit/end")
check("结束核对返回时间线", a1["audit_id"] == audit_id and a1["ended_at"] is not None)
kinds = [t["kind"] for t in a1["timeline"]]
check("时间线含已确认空屏", "blank" in kinds)
check("时间线含实播文字", any(t["kind"] == "text" and t["text"] == "上屏甲" for t in a1["timeline"]))
check("无记录时段标为待查", "pending" in kinds)
check("待查区间数量与统计一致", a1["counts"]["pending"] == kinds.count("pending"))

# 10. 重传幂等 + 乱序先到先得：已确认画面不被覆盖
code, r = req("POST", "/api/audit/report", rep)  # 完全重传
check("重传按记录 id 幂等去重", code == 200 and r["duplicate"] == 2 and r["accepted"] == [])
# 乱序晚到：另一个页面会话声称同一时段是别的文字 → 只能补待查，不能覆盖
rep_stale = {"page_session": "ps-9", "records": [
    {"rid": "7", "start": t0, "end": t0 + 1.0, "kind": "text", "text": "乱序晚到"},
]}
code, r = req("POST", "/api/audit/report", rep_stale)
check("乱序到达不覆盖已确认画面", code == 200 and r["accepted"] == [])
_, g = req("GET", "/api/audit")
view0 = g["history"][0]
check("已确认文字保持原样", all(t.get("text") != "乱序晚到" for t in view0["timeline"]))

# 11. 晚到记录只补核对起止之间的待查时段
_, st = req("GET", "/api/state")
now1 = st["now"]
rep_late = {"page_session": "ps-1", "records": [
    {"rid": "20", "start": now1 + 20, "end": now1 + 21, "kind": "text", "text": "核对外"},
    {"rid": "21", "start": a1["started_at"] - 5, "end": a1["started_at"] + 0.2,
     "kind": "text", "text": "跨开始边界"},
]}
code, r = req("POST", "/api/audit/report", rep_late)
accepted_rids = {x["rid"] for x in r["accepted"]}
check("核对起止之外的记录被忽略/裁剪", code == 200 and "20" not in accepted_rids and "21" in accepted_rids)
_, g = req("GET", "/api/audit")
view1 = g["history"][0]
check("跨边界晚到记录只补进核对范围内的待查",
      any(t["kind"] == "text" and t["text"] == "跨开始边界" and
          t["start"] >= a1["started_at"] - 1e-9 for t in view1["timeline"]))
check("起止之外的晚到文字没有进入时间线",
      all(t.get("text") != "核对外" for t in view1["timeline"]))

# 12. 投屏掉线时导播仍可结束核对并立即查看结果；重连后补报填补待查
req("POST", "/api/reset")
req("POST", "/api/subtitles", {"start": 2, "end": 40, "text": "长字幕"})
req("POST", "/api/broadcast/start")
_, a2 = req("POST", "/api/audit/start")
time.sleep(0.8)
# 投屏掉线：导播先结束核对（投屏没有任何上报）
time.sleep(0.5)
_, a3 = req("POST", "/api/audit/end")
check("投屏掉线时仍可结束核对", a3["ended_at"] is not None)
check("无上报时整段为待查", all(t["kind"] == "pending" for t in a3["timeline"]))
# 投屏重连后补报掉线期间记录（起止之内）→ 填补待查，不产生新覆盖
rep_back = {"page_session": "ps-2", "records": [
    {"rid": "1", "start": a2["started_at"] + 0.1, "end": a3["ended_at"] - 0.1,
     "kind": "text", "text": "补报文字"},
]}
code, r = req("POST", "/api/audit/report", rep_back)
check("重连补报被受理并裁剪在核对范围内", code == 200 and len(r["accepted"]) == 1 and
      r["accepted"][0]["start"] >= a2["started_at"] - 1e-9 and
      r["accepted"][0]["end"] <= a3["ended_at"] + 1e-9)
_, g = req("GET", "/api/audit")
view2 = g["history"][0]
check("补报后待查被实播文字填补", any(t["kind"] == "text" and t["text"] == "补报文字"
                                  for t in view2["timeline"]))
check("核对范围两端之外仍是待查", view2["timeline"][0]["kind"] == "pending" and
      view2["timeline"][-1]["kind"] == "pending")

# 13. 刷新 = 新页面会话：两段会话分别上报，缺口留待查
req("POST", "/api/reset")
req("POST", "/api/broadcast/start")
_, a4 = req("POST", "/api/audit/start")
_, st = req("GET", "/api/state")
u = st["now"]
req("POST", "/api/audit/report", {"page_session": "ps-old", "records": [
    {"rid": "1", "start": u + 0.1, "end": u + 0.8, "kind": "blank"}]})
req("POST", "/api/audit/report", {"page_session": "ps-new", "records": [
    {"rid": "1", "start": u + 1.6, "end": u + 2.2, "kind": "text", "text": "刷新后首绘"}]})
time.sleep(2.6)  # 让核对窗口越过 u+2.2，结束前完整覆盖两段记录
_, a5 = req("POST", "/api/audit/end")
sessions = a5["screen_page_sessions"]
check("两次页面会话都被记录", set(sessions) == {"ps-old", "ps-new"})
check("刷新缺口留作待查", any(t["kind"] == "pending" for t in a5["timeline"]))
check("刷新后新会话记录正常上屏",
      any(t["kind"] == "text" and t["text"] == "刷新后首绘" for t in a5["timeline"]))

# 14. 预取通告进行中的核对；结束后不再通告
req("POST", "/api/reset")
req("POST", "/api/broadcast/start")
_, pf0 = req("GET", "/api/prefetch")
check("无核对时预取 audit 为空", pf0["audit"] is None)
_, a6 = req("POST", "/api/audit/start")
_, pf1 = req("GET", "/api/prefetch")
check("预取通告进行中的核对", pf1["audit"] and pf1["audit"]["audit_id"] == a6["audit_id"]
      and pf1["audit"]["ended_at"] is None)
req("POST", "/api/audit/end")
_, pf2 = req("GET", "/api/prefetch")
check("核对结束后预取不再通告", pf2["audit"] is None)
req("POST", "/api/reset")

print("== " + ("全部通过" if not FAILED else f"{len(FAILED)} 项失败: {FAILED}") + " ==")
sys.exit(1 if FAILED else 0)

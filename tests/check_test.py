#!/usr/bin/env python3
"""上屏核对功能的服务端端到端测试（仅标准库，坐标用显式开播相对秒，快速确定）。

用法: python3 check_test.py [base_url]   默认 http://localhost:8000
覆盖:
  * 开播后才能开始核对；开始/结束生命周期
  * 相邻绘制记录 -> 实播文字 / 已确认空屏 / 待查时段
  * 乱序、重传、冲突后到：先确认的画面保留
  * 晚到记录在结束后只补核对窗口内的待查时段
  * 刷新产生新 page_id，页间缺口永远待查
  * 投屏无任何上报时，导播仍可结束并立即拿到结果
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
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def reset():
    req("POST", "/api/reset")


def kinds(d):
    return [(round(s["start"], 3), round(s["end"], 3), s["kind"], s.get("text"))
            for s in d["timeline"]]


print(f"== 目标: {BASE} ==")

# 1. 未开播不能开始核对 ------------------------------------------------
reset()
code, _ = req("POST", "/api/checks/start")
check("未开播开始核对被拒(4xx)", 400 <= code < 500, f"code={code}")

# 2. 显式窗口核对：实播文字/空屏/待查 + 乱序 + 覆盖冲突 + 重传 ----------
reset()
code, d = req("POST", "/api/checks", {"start": 0, "end": 10})
check("创建显式窗口核对 201/200", code in (200, 201), f"code={code}")
cid = d["id"]
check("新核对状态为已结束(显式窗口)", d.get("status") == "ended", d.get("status"))

records = [
    {"start": 2, "end": 4, "text": "甲"},                 # 先到
    {"start": 0, "end": 2, "text": "乙"},                 # 乱序提前
    {"start": 1, "end": 3, "text": "丙"},                 # 重叠冲突，不能覆盖
    {"start": 4, "end": 6, "blank": True},                # 已确认空屏
    {"start": 2, "end": 4, "text": "甲-被改写"},           # 重传/冲突
]
code, r = req("POST", "/api/records", {"page_id": "p1", "records": records})
check("上报记录 200 且全部接收", code == 200 and r.get("accepted") == 5, f"{code} {r}")

_, d = req("GET", f"/api/checks/{cid}")
expect = [
    (0.0, 2.0, "text", "乙"),
    (2.0, 4.0, "text", "甲"),
    (4.0, 6.0, "blank", None),
    (6.0, 10.0, "unknown", None),
]
check("时间线=乙/甲/空屏/待查，先到画面保留", kinds(d) == expect, f"\n got {kinds(d)} \n exp {expect}")
st = d["stats"]
check("统计 text=4 blank=2 unknown=4",
      st["text"] == 4 and st["blank"] == 2 and st["unknown"] == 4, json.dumps(st))
check("gaps 别名给出 1 段待查[6,10]",
      len(d.get("gaps", [])) == 1 and d["gaps"][0]["start"] == 6 and d["gaps"][0]["end"] == 10)

# 3. 结束后晚到记录只补窗口内待查，不覆盖已确认 --------------------------
reset()
_, d = req("POST", "/api/checks", {"start": 10, "end": 20})
cid = d["id"]
req("POST", "/api/records", {"records": [{"start": 12, "end": 15, "text": "A"}]})
_, d = req("GET", f"/api/checks/{cid}")
check("初始待查 [10,12) 与 [15,20]",
      [ (g["start"], g["end"]) for g in d["gaps"] ] == [(10.0, 12.0), (15.0, 20.0)],
      json.dumps(d["gaps"]))
req("POST", "/api/records", {"records": [
    {"start": 9, "end": 12, "blank": True},   # 只有 [10,12) 在窗口
    {"start": 15, "end": 21, "text": "B"},    # 只有 [15,20) 在窗口
    {"start": 12, "end": 15, "text": "HACK"}, # 已确认，不能改
]})
_, d = req("GET", f"/api/checks/{cid}")
expect = [
    (10.0, 12.0, "blank", None),
    (12.0, 15.0, "text", "A"),
    (15.0, 20.0, "text", "B"),
]
check("晚到记录补齐待查且 A 不被覆盖", kinds(d) == expect, f"\n got {kinds(d)}")
check("补全后无待查", d["stats"]["unknown"] == 0, json.dumps(d["stats"]))

# 4. cid 重传幂等 -------------------------------------------------------
reset()
_, d = req("POST", "/api/checks", {"start": 0, "end": 5})
cid = d["id"]
body = {"records": [{"cid": "r1", "start": 0, "end": 2, "text": "X"}]}
req("POST", "/api/records", body)
body["records"][0]["text"] = "Y"  # 同 cid 重传且内容不同
req("POST", "/api/records", body)
_, d = req("GET", f"/api/checks/{cid}")
check("同 cid 重传保留首次内容 X",
      kinds(d) == [(0.0, 2.0, "text", "X"), (2.0, 5.0, "unknown", None)],
      json.dumps(kinds(d)))

# 5. 刷新：两个 page 实例，页间缺口保留为待查 -----------------------------
reset()
_, d = req("POST", "/api/checks", {"start": 0, "end": 10})
cid = d["id"]
req("POST", "/api/records", {"records": [
    {"page_id": "PAGE-A", "start": 0, "end": 4, "text": "同一句"},
    {"page_id": "PAGE-B", "start": 5, "end": 8, "text": "同一句"},
]})
_, d = req("GET", f"/api/checks/{cid}")
expect = [
    (0.0, 4.0, "text", "同一句"),
    (4.0, 5.0, "unknown", None),   # 刷新卸载->新页首次绘制之间
    (5.0, 8.0, "text", "同一句"),
    (8.0, 10.0, "unknown", None),
]
check("刷新间隙留待查，不跨页面配对", kinds(d) == expect, f"\n got {kinds(d)}")
check("detail 记录 2 个投屏页实例", d.get("page_count") == 2, str(d.get("pages")))

# 6. 真实生命周期：投屏零上报也能结束并立即看结果；晚到再补 ---------------
reset()
check("开播", req("POST", "/api/broadcast/start")[0] == 200)
code, d = req("POST", "/api/checks/start")
check("开播后开始核对 200", code == 200 and d.get("active") is True, f"code={code}")
acid = d["id"]
code, _ = req("POST", "/api/checks/start")
check("重复开始核对被拒(409)", code == 409, f"code={code}")

_, st = req("GET", "/api/state")
check("/api/state 反映 check_active", st["check_active"] is True and st["active_check_id"] == acid)

time.sleep(0.5)  # 让核对窗口有确定的正时长（模拟导播核对了一段时间）
code, d = req("POST", "/api/checks/end", {})
check("投屏无上报时结束核对仍 200 且立即返回时间线",
      code == 200 and d["status"] == "ended" and isinstance(d.get("timeline"), list),
      f"code={code}")
check("结束瞬间整段为待查", d["stats"]["unknown"] > 0 and d["stats"]["coverage"] == 0,
      json.dumps(d["stats"]))
_, st = req("GET", "/api/state")
check("结束后 state check_active=False", st["check_active"] is False)

# “掉线期间结束、重连补报”：按结束返回的窗口补一整条空屏记录
req("POST", "/api/records", {"page_id": "backfill", "records": [
    {"start": d["start"] - 1, "end": d["end"] + 1, "blank": True}]})
_, d2 = req("GET", f"/api/checks/{acid}")
check("重连补报后该核对无待查（整段空屏）",
      d2["stats"]["unknown"] == 0 and abs(d2["stats"]["coverage"] - 1) < 1e-6,
      json.dumps(d2["stats"]))

# 重复 end 幂等
code, d3 = req("POST", "/api/checks/end", {})
check("重复结束幂等 200 且结果一致", code == 200 and d3["id"] == acid)

# 7. current / 列表 / 任意窗口时间线 / 别名 ------------------------------
_, cur = req("GET", "/api/checks/current")
check("current 返回最近一次核对", cur.get("id") == acid)
_, lst = req("GET", "/api/checks")
check("checks 列表非空", len(lst.get("checks", [])) >= 1)
_, tl = req("GET", "/api/timeline?start=0&end=3")
check("任意窗口 timeline 可用", len(tl["timeline"]) >= 1 and tl["start"] == 0)
code, _ = req("POST", "/api/screen/records", {"records": [{"start": 0, "end": 1}]})
check("别名 /api/screen/records 可用", code == 200)
code, _ = req("GET", "/api/check/result")
check("别名 /api/check/result 可用", code == 200)

# 8. 兼容性：嵌套 check 别名、数组式记录、at+duration 形式 --------------
_, d = req("POST", "/api/checks", {"start": 30, "end": 34})
cid8 = d["id"]
check("detail.check.id 嵌套别名可用", d.get("check", {}).get("id") == cid8)
code, r = req("POST", "/api/records", [
    [30, 31, "数组台词"],
    {"at": 31, "duration": 1, "text": "单点时长台词"},
    {"range": [32, 34], "blank": True},
])
check("数组式/at+duration/range 记录被接收", code == 200 and r.get("skipped") == 0, f"{code} {r}")
_, d = req("GET", f"/api/checks/{cid8}")
texts = [s.get("text") for s in d["timeline"] if s["kind"] == "text"]
check("三种替代格式都进入时间线",
      "数组台词" in texts and "单点时长台词" in texts and d["stats"]["blank"] == 2,
      json.dumps(kinds(d), ensure_ascii=False))
_, raw = req("GET", "/api/records?check_id=" + str(cid8))
check("GET /api/records?check_id= 返回记录", raw.get("total", 0) >= 3)

req("POST", "/api/reset")
print("== " + ("全部通过" if not FAILED else f"{len(FAILED)} 项失败: {FAILED}") + " ==")
sys.exit(1 if FAILED else 0)

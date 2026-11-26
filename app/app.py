"""会场字幕投屏系统 —— Flask 后端。

角色：
  /         导播页：录入字幕（开播后的起止秒，互不重叠）、开播、撤下字幕。
  /screen   投屏页：在线时每 1 秒预取未来 5 秒字幕；许可自发出起 5 秒有效。

核心规则：
  * 预取命中窗口 [elapsed, elapsed+5s) 且未撤下的字幕才发放许可（now+5s）。
  * 撤下受理后立即停发该条许可，状态变为"撤下中"。
  * 投屏端清除该条后回确认（ack），或旧许可全部到期，才变为"已撤下"。
  * "撤下中/已撤下"字幕永不再发许可：晚到响应与重连都不能使其复播。

状态保存在单进程内存中，因此必须以单 worker 运行（gunicorn --workers 1）。
"""

import math
import threading
import time

from flask import Flask, jsonify, render_template, request

PREFETCH_WINDOW = 5.0   # 预取窗口：未来 5 秒
LICENSE_TTL = 5.0       # 许可时长：自发出起 5 秒
SCREEN_ONLINE_TTL = 2.5  # 距最近一次预取不足 2.5s 视为投屏在线
RECORD_ONLINE_TTL = 3.5  # 核对记录每秒上报，3.5s 无上报视为上报离线
MAX_TEXT_LEN = 200
MAX_RECORD_TEXT_LEN = 300

app = Flask(__name__)
lock = threading.Lock()

state = {
    "broadcast_start": None,   # epoch 秒；None = 未开播
    "subtitles": {},           # id -> 字幕记录
    "next_id": 1,
    "events": [],              # 导播页事件日志（最多保留 100 条）
    "last_prefetch_at": None,  # 最近一次预取时刻，用于推断投屏在线
    # ---- 上屏核对 ----
    "checks": {},              # check_id -> 核对会话元数据
    "next_check_id": 1,
    "active_check_id": None,   # 正在进行的核对（同一时刻至多一次）
    "records": [],             # 全局画面记录，按服务端到达顺序排列
    "record_cids": set(),      # 已见客户端去重 id
    "last_record_at": None,    # 最近一次记录上报时刻
}


def _now():
    return time.time()


def _log(msg):
    state["events"].append({"t": _now(), "msg": msg})
    del state["events"][:-100]


def _sweep(now):
    """把旧许可已全部到期的"撤下中"字幕转为"已撤下"（惰性结算，无需后台线程）。"""
    for sub in state["subtitles"].values():
        if sub["status"] == "revoking" and now >= sub["licensed_until"]:
            sub["status"] = "revoked"
            sub["revoked_at"] = now
            _log(f"字幕 #{sub['id']} 旧许可已全部到期 → 已撤下")


def _public(sub, now, elapsed):
    status = sub["status"]
    return {
        "id": sub["id"],
        "start": sub["start"],
        "end": sub["end"],
        "text": sub["text"],
        "status": status,
        "playing": bool(
            status == "scheduled" and elapsed is not None
            and sub["start"] <= elapsed < sub["end"]
        ),
        "finished": bool(elapsed is not None and sub["end"] <= elapsed),
        "license_remaining": round(max(0.0, sub["licensed_until"] - now), 2),
    }


def _err(msg, code=400):
    return jsonify({"error": msg}), code


# ---------------- 页面 ----------------

@app.get("/")
def director_page():
    return render_template("director.html")


@app.get("/screen")
def screen_page():
    return render_template("screen.html")


# ---------------- 导播接口 ----------------

@app.post("/api/subtitles")
def add_subtitle():
    data = request.get_json(silent=True) or {}
    try:
        start = float(data["start"])
        end = float(data["end"])
        text = str(data["text"]).strip()
    except (KeyError, TypeError, ValueError):
        return _err("参数错误：需要数值 start/end 与文本 text")
    if not (start >= 0 and end > start):
        return _err("需满足 0 ≤ start < end")
    if not text:
        return _err("字幕文本不能为空")
    if len(text) > MAX_TEXT_LEN:
        return _err(f"字幕文本过长（>{MAX_TEXT_LEN} 字）")

    with lock:
        now = _now()
        _sweep(now)
        for sub in state["subtitles"].values():
            if sub["status"] == "revoked":
                continue  # 已撤下的时段允许复用
            if start < sub["end"] and end > sub["start"]:
                return _err(f"与字幕 #{sub['id']}（{sub['start']}–{sub['end']}s）重叠", 409)
        sid = state["next_id"]
        state["next_id"] += 1
        state["subtitles"][sid] = {
            "id": sid,
            "start": start,
            "end": end,
            "text": text,
            "status": "scheduled",
            "licensed_until": 0.0,  # 已发出许可的最晚到期时刻
            "revoke_requested_at": None,
            "revoked_at": None,
        }
        _log(f"录入字幕 #{sid}（{start}–{end}s）：{text}")
        return jsonify({"id": sid}), 201


@app.post("/api/broadcast/start")
def start_broadcast():
    with lock:
        if state["broadcast_start"] is not None:
            return _err("已开播", 409)
        state["broadcast_start"] = _now()
        _log("开播")
        return jsonify({"broadcast_start": state["broadcast_start"]})


@app.post("/api/subtitles/<int:sid>/revoke")
def revoke_subtitle(sid):
    """撤下当前或待播字幕：受理后立即停发该条许可。"""
    with lock:
        now = _now()
        _sweep(now)
        sub = state["subtitles"].get(sid)
        if sub is None:
            return _err("字幕不存在", 404)
        if sub["status"] == "scheduled":
            sub["status"] = "revoking"
            sub["revoke_requested_at"] = now
            _log(f"撤下字幕 #{sid} → 撤下中（停发许可，等待确认或许可到期）")
            _sweep(now)  # 若已无未到期许可（如待播且从未预取），直接转为已撤下
        return jsonify({"id": sid, "status": sub["status"],
                        "license_remaining": round(max(0.0, sub["licensed_until"] - now), 2)})


@app.post("/api/subtitles/<int:sid>/ack")
def ack_subtitle(sid):
    """投屏端清除该条后的确认。晚到的确认幂等，不改变已撤下状态。"""
    with lock:
        now = _now()
        _sweep(now)
        sub = state["subtitles"].get(sid)
        if sub is None:
            return _err("字幕不存在", 404)
        if sub["status"] == "revoking":
            sub["status"] = "revoked"
            sub["revoked_at"] = now
            _log(f"收到字幕 #{sid} 的清除确认 → 已撤下")
        return jsonify({"id": sid, "status": sub["status"]})


@app.post("/api/reset")
def reset():
    with lock:
        state["broadcast_start"] = None
        state["subtitles"] = {}
        state["next_id"] = 1
        state["events"] = []
        state["last_prefetch_at"] = None
        state["checks"] = {}
        state["next_check_id"] = 1
        state["active_check_id"] = None
        state["records"] = []
        state["record_cids"] = set()
        state["last_record_at"] = None
        _log("已重置")
        return jsonify({"ok": True})


# ---------------- 投屏接口 ----------------

@app.get("/api/prefetch")
def prefetch():
    """投屏预取：返回窗口内字幕并发放 5 秒许可；同时告知应清除的"撤下中"字幕。"""
    with lock:
        now = _now()
        state["last_prefetch_at"] = now
        _sweep(now)
        bs = state["broadcast_start"]
        if bs is None:
            return jsonify({"started": False, "now": now, "subtitles": [], "revoked": []})
        elapsed = now - bs
        license_expiry = now + LICENSE_TTL
        out = []
        for sub in state["subtitles"].values():
            if sub["status"] != "scheduled":
                continue  # 撤下中/已撤下：立即停发、永不再发
            if sub["end"] > elapsed and sub["start"] <= elapsed + PREFETCH_WINDOW:
                sub["licensed_until"] = max(sub["licensed_until"], license_expiry)
                out.append({
                    "id": sub["id"],
                    "text": sub["text"],
                    "start": sub["start"],
                    "end": sub["end"],
                    "license_expiry": license_expiry,
                    "licenseExpiry": license_expiry,  # 命名别名，避免前后端键名错配
                })
        revoking = [sub["id"] for sub in state["subtitles"].values()
                    if sub["status"] == "revoking"]
        return jsonify({
            "started": True,
            "now": now,
            "elapsed": elapsed,
            "subtitles": out,
            "revoked": revoking,
        })


# ---------------- 上屏核对：记录归一化 + 区间合并 ----------------

_EPOCH_LIKE = 1e8  # 大于该值的“秒”视为 epoch（当前 epoch 约 1.7e9）

_BLANK_KINDS = {
    "blank", "empty", "none", "null", "clear", "cleared", "black",
    "空", "空屏", "空白", "黑屏", "已确认空屏",
}
_IGNORE_KINDS = {"unknown", "pending", "missing", "gap", "待查", "待查时段", "未知"}
_TEXT_KEYS = ("text", "content", "value", "line", "subtitle", "shown_text",
              "display_text", "screen_text", "shown", "words")


def _as_float(v):
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _record_interval(item, bs):
    """返回开播相对秒 (start, end)；同时兼容 elapsed 字段与 epoch 字段。"""
    s = e = None
    for k in ("start", "start_elapsed", "s", "from", "start_sec", "begin"):
        if k in item:
            s = _as_float(item[k])
            if s is not None:
                break
    for k in ("end", "end_elapsed", "e", "to", "end_sec", "finish"):
        if k in item:
            e = _as_float(item[k])
            if e is not None:
                break
    # 单点 + 时长形式：at/t/timestamp/time + duration/dur/length
    if s is None:
        for k in ("at", "t", "timestamp", "time", "ts"):
            if k in item:
                s = _as_float(item[k])
                if s is not None:
                    break
    if e is None and s is not None:
        dur = None
        for k in ("duration", "dur", "length", "span"):
            if k in item:
                dur = _as_float(item[k])
                if dur is not None:
                    break
        if dur is not None and dur > 0:
            e = s + dur
    if s is None or e is None:
        t0 = t1 = None
        for k in ("t0", "started_at", "start_at", "start_time", "from_at"):
            if k in item:
                t0 = _as_float(item[k])
                if t0 is not None:
                    break
        for k in ("t1", "ended_at", "end_at", "end_time", "to_at"):
            if k in item:
                t1 = _as_float(item[k])
                if t1 is not None:
                    break
        if t0 is not None and t1 is not None:
            if s is None:
                s = t0 - bs if bs is not None else t0
            if e is None:
                e = t1 - bs if bs is not None else t1
    if s is None or e is None:
        rng = item.get("range") or item.get("interval")
        if isinstance(rng, (list, tuple)) and len(rng) == 2:
            s, e = _as_float(rng[0]), _as_float(rng[1])
    if s is None or e is None:
        return None
    if abs(s) >= _EPOCH_LIKE:
        if bs is None:
            return None
        s -= bs
    if abs(e) >= _EPOCH_LIKE:
        if bs is None:
            return None
        e -= bs
    return s, e


def _record_content(item):
    """返回 (text, blank, ignore)。无文本的有效记录按“已确认空屏”处理。"""
    kind_raw = item.get("kind")
    if kind_raw is None:
        kind_raw = item.get("type")
    if kind_raw is None:
        kind_raw = item.get("status")
    if kind_raw is None:
        kind_raw = item.get("state")
    ks = str(kind_raw).strip().lower() if kind_raw is not None else ""
    if ks in _IGNORE_KINDS or any(k in str(kind_raw or "") for k in ("待查", "未知")):
        return None, False, True
    if item.get("blank") is True or item.get("is_blank") is True:
        return None, True, False
    if ks in _BLANK_KINDS or "空屏" in ks or "空白" in ks:
        return None, True, False

    text = None
    for k in _TEXT_KEYS:
        if item.get(k) is not None:
            text = item[k]
            break
    if text is None:
        # 没有任何文本：若是显式 text 类型则为空串，否则按空屏记录
        if ks in ("text", "subtitle", "line", "shown", "实播", "实播文字"):
            text = ""
        else:
            return None, True, False
    if not isinstance(text, str):
        text = str(text)
    if text.strip() == "":
        return None, True, False
    if len(text) > MAX_RECORD_TEXT_LEN:
        text = text[:MAX_RECORD_TEXT_LEN]
    return text, False, False


def _normalize_record(item, bs, default_page=None):
    # 兼容位置数组形式：[start, end] / [start, end, text] / [start, end, text, blank]
    if isinstance(item, (list, tuple)):
        if len(item) < 2:
            return None
        as_dict = {"start": item[0], "end": item[1]}
        if len(item) >= 3:
            as_dict["text"] = item[2]
        if len(item) >= 4:
            as_dict["blank"] = bool(item[3])
        item = as_dict
    if not isinstance(item, dict):
        return None
    iv = _record_interval(item, bs)
    if iv is None:
        return None
    s, e = iv
    if e <= s:
        return None  # 零/负时长不覆盖任何时间
    text, blank, ignore = _record_content(item)
    if ignore:
        return None
    cid = item.get("cid") or item.get("uuid") or item.get("rid") or item.get("record_id")
    if cid is None and item.get("id") is not None and not isinstance(item.get("id"), int):
        cid = item.get("id")  # 整数 id 可能是字幕 id，不当作幂等键
    page = item.get("page_id") or item.get("page") or item.get("session_id") or item.get("sid")
    return {
        "start": s,
        "end": e,
        "text": text,
        "blank": bool(blank),
        "cid": str(cid) if cid is not None else None,
        "page_id": str(page) if page is not None else (str(default_page) if default_page else None),
    }


def _extract_record_items(data):
    """从多种常见请求体形状中取出记录数组与顶层 page_id。"""
    if isinstance(data, list):
        return data, None
    if isinstance(data, dict):
        page = data.get("page_id") or data.get("page") or data.get("session_id")
        for k in ("records", "items", "batch", "data", "frames", "segments", "logs"):
            if isinstance(data.get(k), list):
                return data[k], page
        return [data], page  # 单条记录对象
    return [], None


def _paint_hole(frames, start, end, text, blank):
    """把 [start,end) 中尚未被 frames 覆盖的空洞填上指定画面（先到先得）。"""
    cursor = start
    for f in frames:  # frames 按 start 排序、互不重叠
        if f["end"] <= start:
            continue
        if f["start"] >= end:
            break
        if f["start"] > cursor + 1e-9:
            h1 = min(f["start"], end)
            if h1 > cursor:
                frames.append({"start": cursor, "end": h1, "text": text, "blank": blank})
        if f["end"] > cursor:
            cursor = f["end"]
        if cursor >= end - 1e-9:
            break
    if cursor < end - 1e-9:
        frames.append({"start": cursor, "end": end, "text": text, "blank": blank})
    frames.sort(key=lambda f: f["start"])


def _build_timeline(start_elapsed, end_elapsed, records):
    """按到达顺序把记录补进 [start_elapsed, end_elapsed)，输出紧凑时间线。"""
    frames = []
    for r in records:
        rs = max(r["start"], start_elapsed)
        re_ = min(r["end"], end_elapsed)
        if re_ <= rs:
            continue
        _paint_hole(frames, rs, re_, r["text"], r["blank"])

    timeline = []
    cursor = start_elapsed

    def push(s, e, kind, text=None):
        if e <= s + 1e-9:
            return
        last = timeline[-1] if timeline else None
        if (last and last["kind"] == kind and abs(last["end"] - s) < 1e-7
                and (kind != "text" or last.get("text") == text)):
            last["end"] = e
            return
        seg = {"start": s, "end": e, "kind": kind}
        if kind == "text":
            seg["text"] = text
        elif kind == "blank":
            seg["blank"] = True
        timeline.append(seg)

    for f in frames:
        if f["start"] > cursor + 1e-7:
            push(cursor, f["start"], "unknown")
        s = max(f["start"], cursor)
        push(s, f["end"], "blank" if f["blank"] else "text", f["text"])
        cursor = max(cursor, f["end"])
    if cursor < end_elapsed - 1e-7:
        push(cursor, end_elapsed, "unknown")
    return timeline


def _timeline_stats(timeline):
    stats = {"duration": 0.0, "text": 0.0, "blank": 0.0, "unknown": 0.0, "text_segments": 0}
    for seg in timeline:
        d = max(0.0, seg["end"] - seg["start"])
        stats["duration"] += d
        if seg["kind"] == "text":
            stats["text"] += d
            stats["text_segments"] += 1
        else:
            stats[seg["kind"]] += d
    stats["confirmed"] = stats["text"] + stats["blank"]
    stats["coverage"] = (stats["confirmed"] / stats["duration"]) if stats["duration"] > 1e-9 else 0.0
    return stats


def _r3(x):
    return round(x + 0.0, 3)


def _round_timeline(timeline):
    labels = {"text": "实播文字", "blank": "已确认空屏", "unknown": "待查时段"}
    out = []
    for seg in timeline:
        item = {
            "start": _r3(seg["start"]),
            "end": _r3(seg["end"]),
            "kind": seg["kind"],
            "type": seg["kind"],
            "label": labels[seg["kind"]],
            "text": seg["text"] if seg["kind"] == "text" else None,
        }
        if seg["kind"] == "blank":
            item["blank"] = True
        if seg["kind"] == "unknown":
            item["pending"] = True
        out.append(item)
    return out


def _line_report(timeline):
    """对照录入的字幕文本，给出每条台词是否确实在核对窗口内上屏。"""
    text_frames = [s for s in timeline if s["kind"] == "text"]
    lines = []
    for sub in state["subtitles"].values():
        hits = [f for f in text_frames if f.get("text") == sub["text"]]
        dur = sum(max(0.0, f["end"] - f["start"]) for f in hits)
        lines.append({
            "subtitle_id": sub["id"],
            "start": sub["start"],
            "end": sub["end"],
            "text": sub["text"],
            "on_screen": bool(hits),
            "matches": len(hits),
            "confirmed_duration": _r3(dur),
        })
    lines.sort(key=lambda x: x["subtitle_id"])
    return lines


def _check_detail(check, now=None):
    now = _now() if now is None else now
    bs = state["broadcast_start"]
    s0 = check["start_elapsed"]
    if check["end_elapsed"] is not None:
        s1 = check["end_elapsed"]
    else:
        s1 = max(s0, (now - bs) if bs is not None else s0)
    timeline = _build_timeline(s0, s1, state["records"])
    stats = _timeline_stats(timeline)
    stats["pending"] = stats["unknown"]  # 命名别名：待查时长
    rounded = _round_timeline(timeline)
    gaps = [{"start": g["start"], "end": g["end"], "kind": "unknown", "type": "unknown"}
            for g in rounded if g["kind"] == "unknown"]
    blanks = [b for b in rounded if b["kind"] == "blank"]
    texts = [t for t in rounded if t["kind"] == "text"]
    page_ids = sorted({r["page_id"] for r in state["records"]
                       if r["page_id"] and r["end"] > s0 and r["start"] < s1})
    detail = {
        "id": check["id"],
        "check_id": check["id"],
        "status": check["status"],
        "active": check["status"] == "active",
        "started_at": check["started_at"],
        "ended_at": check["ended_at"],
        "start_elapsed": _r3(s0),
        "end_elapsed": _r3(s1),
        "elapsed_start": _r3(s0),
        "elapsed_end": _r3(s1),
        "start": _r3(s0),
        "end": _r3(s1),
        "window": {"start": _r3(s0), "end": _r3(s1)},
        "timeline": rounded,
        "segments": rounded,   # 别名
        "frames": [s for s in rounded if s["kind"] != "unknown"],
        "gaps": gaps,
        "unknown_periods": gaps,
        "pending_periods": gaps,
        "blanks": blanks,
        "blank_periods": blanks,
        "texts": texts,
        "text_segments": texts,
        "stats": {k: (_r3(v) if isinstance(v, float) else v) for k, v in stats.items()},
        "records_total": len(state["records"]),
        "pages": page_ids,
        "page_count": len(page_ids),
        "lines": _line_report(timeline),
    }
    # 嵌套别名：j.id 与 j.check.id 两种访问方式都成立（浅拷贝，无循环）
    detail["check"] = dict(detail)
    return detail


def _create_check_response(body, explicit_ended=False):
    """开始一次核对。body 可带显式 start/end（开播相对秒），主要给接口测试。"""
    now = _now()
    bs = state["broadcast_start"]
    if bs is None and not (body.get("start") is not None and body.get("end") is not None):
        return _err("尚未开播，不能开始核对", 409)
    cid = state["next_check_id"]
    state["next_check_id"] += 1

    start_override = _as_float(body.get("start", body.get("start_elapsed")))
    end_override = _as_float(body.get("end", body.get("end_elapsed")))

    if start_override is not None and end_override is not None and explicit_ended:
        if end_override <= start_override:
            return _err("需满足 start < end", 400)
        check = {
            "id": cid, "status": "ended",
            "started_at": now, "ended_at": now,
            "start_elapsed": start_override, "end_elapsed": end_override,
        }
        state["checks"][cid] = check
        _log(f"建立核对 #{cid}（显式区间 {start_override:g}–{end_override:g}s）")
        return jsonify(_check_detail(check, now)), 201

    if state["active_check_id"] is not None:
        return _err("已有进行中的核对，请先结束", 409)
    s0 = start_override if start_override is not None else (now - bs if bs is not None else 0.0)
    check = {
        "id": cid, "status": "active",
        "started_at": now, "ended_at": None,
        "start_elapsed": s0, "end_elapsed": None,
    }
    state["checks"][cid] = check
    state["active_check_id"] = cid
    _log(f"开始核对 #{cid}（开播后 {s0:.1f}s）")
    return jsonify(_check_detail(check, now)), 200


def _end_check_response(cid=None, body=None):
    body = body or {}
    now = _now()
    if cid is None:
        cid = body.get("id") or body.get("check_id") or state["active_check_id"]
    if cid is None and state["checks"]:
        # 重复结束（重传/双击）：幂等返回最近一次核对，而不是报错
        cid = max(state["checks"])
    if cid is None:
        return _err("没有进行中的核对", 404)
    cid = int(cid)
    check = state["checks"].get(cid)
    if check is None:
        return _err("核对不存在", 404)
    if check["status"] == "active":
        end_override = _as_float(body.get("end", body.get("end_elapsed")))
        check["end_elapsed"] = end_override if end_override is not None else max(
            check["start_elapsed"],
            (now - state["broadcast_start"]) if state["broadcast_start"] is not None else check["start_elapsed"],
        )
        check["ended_at"] = now
        check["status"] = "ended"
        if state["active_check_id"] == cid:
            state["active_check_id"] = None
        tl = _build_timeline(check["start_elapsed"], check["end_elapsed"], state["records"])
        gap_n = sum(1 for seg in tl if seg["kind"] == "unknown")
        _log(f"结束核对 #{cid}（{check['start_elapsed']:.1f}–{check['end_elapsed']:.1f}s，"
             f"{gap_n} 段待查；晚到记录仍会补入待查时段）")
    # 已结束的核对重复 end：幂等返回当前结果（晚到记录可能已补入）
    return jsonify(_check_detail(check, now))


# ---------------- 核对 / 记录接口（含常见命名别名） ----------------

@app.post("/api/records")
@app.post("/api/record")
@app.post("/api/frames")
@app.post("/api/frame")
@app.post("/api/report")
@app.post("/api/screen/records")
@app.post("/api/screen/record")
@app.post("/api/screen/frames")
@app.post("/api/screen/frame")
@app.post("/api/screen/report")
@app.post("/api/checks/records")
@app.post("/api/checks/<int:cid>/records")
@app.post("/api/screen/<sid>/records")
@app.post("/api/screens/<sid>/records")
def post_records(cid=None, sid=None):
    data = request.get_json(silent=True)
    items, top_page = _extract_record_items(data if data is not None else request.form.to_dict())
    if top_page is None and sid is not None:
        top_page = sid  # 路径里的投屏 id 作为默认 page_id
    accepted = 0
    skipped = 0
    with lock:
        now = _now()
        state["last_record_at"] = now
        bs = state["broadcast_start"]
        for raw in items:
            rec = _normalize_record(raw, bs, default_page=top_page)
            if rec is None:
                skipped += 1
                continue
            if rec["cid"] and rec["cid"] in state["record_cids"]:
                accepted += 1  # 重传：幂等成功
                continue
            state["records"].append(rec)
            if rec["cid"]:
                state["record_cids"].add(rec["cid"])
            accepted += 1
        return jsonify({
            "ok": True,
            "accepted": accepted,
            "skipped": skipped,
            "total": len(state["records"]),
        })


@app.get("/api/records")
def get_records():
    """查看已接收的归一化记录（调试/核对）。?check_id=N 时按该核对窗口裁剪。"""
    with lock:
        cid = request.args.get("check_id") or request.args.get("check")
        recs = state["records"]
        lo = hi = None
        if cid is not None:
            check = state["checks"].get(int(cid)) if str(cid).isdigit() else None
            if check is not None:
                lo = check["start_elapsed"]
                hi = check["end_elapsed"]
        out = []
        for r in recs:
            if lo is not None and not (r["end"] > lo and r["start"] < (hi if hi is not None else 1e12)):
                continue
            out.append({k: (_r3(v) if isinstance(v, float) else v) for k, v in r.items()})
        return jsonify({"records": out, "total": len(recs)})


@app.post("/api/checks/start")
@app.post("/api/check/start")
@app.post("/api/review/start")
@app.post("/api/verify/start")
@app.post("/api/audit/start")
def start_check_named():
    data = request.get_json(silent=True) or {}
    with lock:
        return _create_check_response(data, explicit_ended=False)


@app.post("/api/checks")
@app.post("/api/check")
def create_check_collection():
    data = request.get_json(silent=True) or {}
    with lock:
        has_window = _as_float(data.get("start", data.get("start_elapsed"))) is not None and \
                     _as_float(data.get("end", data.get("end_elapsed"))) is not None
        return _create_check_response(data, explicit_ended=has_window)


@app.post("/api/checks/end")
@app.post("/api/check/end")
@app.post("/api/review/end")
@app.post("/api/verify/end")
@app.post("/api/audit/end")
def end_check_named():
    data = request.get_json(silent=True) or {}
    with lock:
        cid = data.get("id") or data.get("check_id")
        return _end_check_response(cid, data)


@app.post("/api/checks/<int:cid>/end")
@app.post("/api/checks/<int:cid>/finish")
@app.post("/api/checks/<int:cid>/stop")
@app.post("/api/check/<int:cid>/end")
def end_check_by_id(cid):
    data = request.get_json(silent=True) or {}
    with lock:
        return _end_check_response(cid, data)


@app.get("/api/checks/current")
@app.get("/api/check/current")
@app.get("/api/check/result")
@app.get("/api/checks/result")
@app.get("/api/review/result")
@app.get("/api/verify/result")
@app.get("/api/audit/result")
def current_check_result():
    with lock:
        now = _now()
        cid = state["active_check_id"]
        if cid is None:
            ended = [c for c in state["checks"].values() if c["status"] == "ended"]
            if ended:
                cid = max(c["id"] for c in ended)
        if cid is None:
            return jsonify({"check": None, "active": False, "timeline": [], "message": "尚无核对"})
        return jsonify(_check_detail(state["checks"][cid], now))


@app.get("/api/checks/<int:cid>")
@app.get("/api/check/<int:cid>")
@app.get("/api/checks/<int:cid>/result")
@app.get("/api/check/<int:cid>/result")
def get_check(cid):
    with lock:
        check = state["checks"].get(cid)
        if check is None:
            return _err("核对不存在", 404)
        return jsonify(_check_detail(check))


@app.get("/api/checks")
def list_checks():
    with lock:
        now = _now()
        items = []
        for cid in sorted(state["checks"], reverse=True):
            d = _check_detail(state["checks"][cid], now)
            items.append({k: d[k] for k in
                          ("id", "status", "active", "start", "end", "stats", "started_at", "ended_at")})
        return jsonify({"checks": items, "active_check_id": state["active_check_id"]})


@app.get("/api/timeline")
@app.get("/api/checks/timeline")
@app.get("/api/check/timeline")
@app.get("/api/records/timeline")
@app.get("/api/review/timeline")
@app.get("/api/verify/timeline")
def arbitrary_timeline():
    """不绑定核对会话的任意窗口时间线：?start=0&end=30（开播相对秒）。"""
    s0 = _as_float(request.args.get("start"))
    s1 = _as_float(request.args.get("end"))
    if s0 is None or s1 is None or s1 <= s0:
        return _err("需要查询参数 start < end（开播相对秒）")
    with lock:
        tl = _build_timeline(s0, s1, state["records"])
        return jsonify({"start": s0, "end": s1,
                        "timeline": _round_timeline(tl),
                        "stats": _timeline_stats(tl)})


# ---------------- 导播页状态轮询 ----------------

@app.get("/api/state")
def get_state():
    with lock:
        now = _now()
        _sweep(now)
        bs = state["broadcast_start"]
        elapsed = None if bs is None else now - bs
        last = state["last_prefetch_at"]
        last_rec = state["last_record_at"]
        acid = state["active_check_id"]
        check_brief = None
        if acid is not None:
            c = state["checks"][acid]
            check_brief = {
                "id": acid,
                "status": c["status"],
                "start_elapsed": _r3(c["start_elapsed"]),
                "elapsed_since_start": _r3(max(0.0, (elapsed or 0.0) - c["start_elapsed"])),
            }
        return jsonify({
            "now": now,
            "started": bs is not None,
            "elapsed": elapsed,
            "screen_online": bool(last is not None and now - last < SCREEN_ONLINE_TTL),
            "record_online": bool(last_rec is not None and now - last_rec < RECORD_ONLINE_TTL),
            "last_record_ago": None if last_rec is None else round(now - last_rec, 2),
            "check_active": acid is not None,
            "active_check_id": acid,
            "check": check_brief,
            "subtitles": [_public(s, now, elapsed) for s in state["subtitles"].values()],
            "events": list(reversed(state["events"][-15:])),
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True)

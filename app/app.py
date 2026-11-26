"""会场字幕投屏系统 —— Flask 后端。

角色：
  /         导播页：录入字幕（开播后的起止秒，互不重叠）、开播、撤下字幕、开始/结束核对。
  /screen   投屏页：在线时每 1 秒预取未来 5 秒字幕；许可自发出起 5 秒有效。

核心规则（字幕播出）：
  * 预取命中窗口 [elapsed, elapsed+5s) 且未撤下的字幕才发放许可（now+5s）。
  * 撤下受理后立即停发该条许可，状态变为"撤下中"。
  * 投屏端清除该条后回确认（ack），或旧许可全部到期，才变为"已撤下"。
  * "撤下中/已撤下"字幕永不再发许可：晚到响应与重连都不能使其复播。

核心规则（实播核对）：
  * 导播可开始/结束一次核对；核对会话以服务器时间为起止（epoch 秒）。
  * 投屏页每次打开生成一个页面会话 id；只记录同一次打开内两次相邻绘制之间的画面，
    以前一次绘制显示的文字或空屏为准。刷新即新页面会话，未覆盖的时段留作待查。
  * 投屏在线时每秒批量上报；掉线时本地继续记录，重连后补报；重传按记录 id 幂等去重，
    乱序到达先到先得，已确认的画面不被覆盖；晚到的记录只补核对起止之间的待查时段。
  * 投屏掉线不影响导播结束核对：立即返回已有结果，缺失时段为"待查"。

状态保存在单进程内存中，因此必须以单 worker 运行（gunicorn --workers 1）。
"""

import threading
import time
import uuid

from flask import Flask, jsonify, render_template, request

PREFETCH_WINDOW = 5.0   # 预取窗口：未来 5 秒
LICENSE_TTL = 5.0       # 许可时长：自发出起 5 秒
SCREEN_ONLINE_TTL = 2.5  # 距最近一次预取不足 2.5s 视为投屏在线
MAX_TEXT_LEN = 200
MAX_EVENTS = 100
MAX_AUDIT_SESSIONS = 10   # 最多保留的核对会话数
MAX_SEGMENTS_PER_SESSION = 20000
MAX_SEGMENTS_PER_REPORT = 2000

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True  # 模板改动即时生效，避免调试期拿到旧页面
lock = threading.Lock()

state = {
    "broadcast_start": None,   # epoch 秒；None = 未开播
    "subtitles": {},           # id -> 字幕记录
    "next_id": 1,
    "events": [],              # 导播页事件日志（最多保留 MAX_EVENTS 条）
    "last_prefetch_at": None,  # 最近一次预取时刻，用于推断投屏在线
    "audits": {},              # audit_id -> 核对会话
    "audit_order": [],         # 核对会话 id，按开始时间从旧到新
}


def _now():
    return time.time()


def _log(msg):
    state["events"].append({"t": _now(), "msg": msg})
    del state["events"][:-MAX_EVENTS]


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


# ---------------- 核对会话 ----------------

def _active_audit():
    for aid in reversed(state["audit_order"]):
        a = state["audits"].get(aid)
        if a and a["ended_at"] is None:
            return a
    return None


def _audit_public(a):
    """构造对外的核对会话视图：把已确认的画面记录结算成时间线，缺口标待查。"""
    bs = state["broadcast_start"]
    segs = sorted(a["segments"].values(), key=lambda s: (s["start"], s["client_id"], s["rid"]))
    timeline = []
    cursor = a["started_at"]
    # 进行中的会话以当前时刻为右界，已结束的以结束时刻为右界
    end_cap = a["ended_at"] if a["ended_at"] is not None else _now()
    for s in segs:
        # 记录只允许落在核对起止之间（入库时已裁剪），这里再防御一次
        lo = max(s["start"], cursor)
        hi = min(s["end"], end_cap)
        if hi <= lo:
            continue
        if lo > cursor + 1e-9:
            timeline.append({"kind": "pending", "start": cursor, "end": lo, "text": None})
        # 合并相邻同内容段，便于导播阅读
        if timeline and timeline[-1]["kind"] == s["kind"] and \
                timeline[-1].get("text") == s["text"] and \
                abs(timeline[-1]["end"] - lo) <= 1e-9:
            timeline[-1]["end"] = hi
        else:
            timeline.append({"kind": s["kind"], "start": lo, "end": hi, "text": s["text"]})
        cursor = hi
    if end_cap is not None and cursor < end_cap - 1e-9:
        timeline.append({"kind": "pending", "start": cursor, "end": end_cap, "text": None})

    confirmed = [t for t in timeline if t["kind"] != "pending"]
    pending = [t for t in timeline if t["kind"] == "pending"]
    return {
        "audit_id": a["audit_id"],
        "started_at": a["started_at"],
        "ended_at": a["ended_at"],
        "broadcast_start": bs,
        "screen_page_sessions": sorted(a["page_sessions"]),
        "counts": {
            "text": sum(1 for t in timeline if t["kind"] == "text"),
            "blank": sum(1 for t in timeline if t["kind"] == "blank"),
            "pending": len(pending),
            "records": len(a["segments"]),
        },
        "timeline": timeline,
        "confirmed_intervals": confirmed,
        "pending_intervals": pending,
    }


def _find_audit_for_range(start, end):
    """把记录归属到核对会话：取最新一个起点不晚于记录起点、且与记录相交的会话。

    记录起点早于所有核对时，归最早一个与之相交的会话；起止之外的部分由上报接口
    裁剪（晚到记录只补核对起止之间的待查时段）。这样旧核对的晚到记录不会误入新核对。
    """
    audits = [state["audits"][a] for a in state["audit_order"]]
    for a in reversed(audits):
        cap = a["ended_at"] if a["ended_at"] is not None else float("inf")
        if a["started_at"] <= start and end > a["started_at"] and start < cap:
            return a
    for a in audits:
        cap = a["ended_at"] if a["ended_at"] is not None else float("inf")
        if end > a["started_at"] and start < cap:
            return a
    return None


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
        state["audits"] = {}
        state["audit_order"] = []
        _log("已重置")
        return jsonify({"ok": True})


# ---------------- 实播核对接口 ----------------

@app.post("/api/audit/start")
def audit_start():
    """开始一次核对。核对只能在开播后进行，且同一时刻只允许一次。"""
    with lock:
        now = _now()
        if state["broadcast_start"] is None:
            return _err("尚未开播，无法开始核对", 409)
        active = _active_audit()
        if active is not None:
            return _err("已有进行中的核对，请先结束", 409)
        aid = uuid.uuid4().hex[:12]
        state["audits"][aid] = {
            "audit_id": aid,
            "started_at": now,
            "ended_at": None,
            "segments": {},      # (page_session, rid) -> {start,end,kind,text,client_id}
            "page_sessions": set(),
        }
        state["audit_order"].append(aid)
        if len(state["audit_order"]) > MAX_AUDIT_SESSIONS:
            for old_id in state["audit_order"][:-MAX_AUDIT_SESSIONS]:
                state["audits"].pop(old_id, None)
            del state["audit_order"][:-MAX_AUDIT_SESSIONS]
        _log(f"开始核对 {aid}（开播后 {now - state['broadcast_start']:.1f}s）")
        return jsonify(_audit_public(state["audits"][aid])), 201


@app.post("/api/audit/end")
def audit_end():
    """结束核对。投屏掉线也可立即结束：已有画面照常确认，缺口留作待查。"""
    with lock:
        now = _now()
        active = _active_audit()
        if active is None:
            return _err("没有进行中的核对", 409)
        active["ended_at"] = now
        _log(f"结束核对 {active['audit_id']}（收到 {len(active['segments'])} 条画面记录）")
        return jsonify(_audit_public(active))


@app.get("/api/audit")
def audit_get():
    """查看核对结果：进行中的会话实时结算，另附最近几次历史会话摘要。"""
    with lock:
        active = _active_audit()
        history = []
        for aid in reversed(state["audit_order"]):
            a = state["audits"][aid]
            if a is active:
                continue
            view = _audit_public(a)
            history.append({k: view[k] for k in
                            ("audit_id", "started_at", "ended_at", "counts", "timeline")})
            if len(history) >= MAX_AUDIT_SESSIONS:
                break
        return jsonify({
            "active": _audit_public(active) if active else None,
            "history": history,
        })


@app.post("/api/audit/report")
def audit_report():
    """投屏页上报画面记录。

    每条记录描述同一次页面打开内两次相邻绘制之间的画面（以前一次绘制为准）：
      {page_session, rid, start, end, kind: text|blank, text?}
    重传按 (page_session, rid) 幂等；乱序到达先到先得，已确认画面不被覆盖；
    晚到记录只补核对起止之间的待查时段（裁剪到范围内，不产生新覆盖）。
    """
    data = request.get_json(silent=True) or {}
    records = data.get("records")
    page_session = data.get("page_session")
    if not isinstance(records, list) or not isinstance(page_session, str) or not page_session:
        return _err("参数错误：需要 page_session 与 records 列表")
    if len(records) > MAX_SEGMENTS_PER_REPORT:
        return _err(f"单次上报不能超过 {MAX_SEGMENTS_PER_REPORT} 条")

    with lock:
        accepted, duplicate, ignored = [], 0, 0
        for r in records:
            try:
                rid = str(r["rid"])
                start = float(r["start"])
                end = float(r["end"])
                kind = r["kind"]
                text = r.get("text")
            except (KeyError, TypeError, ValueError):
                ignored += 1
                continue
            if kind not in ("text", "blank") or end <= start:
                ignored += 1
                continue
            if kind == "text":
                if not isinstance(text, str) or not text.strip():
                    ignored += 1
                    continue
                text = text[:MAX_TEXT_LEN]
            else:
                text = None

            audit = _find_audit_for_range(start, end)
            if audit is None:
                ignored += 1  # 不属于任何核对（起止之外、或尚无核对）
                continue

            # 晚到的记录只补核对起止之间的待查时段：裁剪到核对范围内
            lo = max(start, audit["started_at"])
            hi = min(end, audit["ended_at"] if audit["ended_at"] is not None else float("inf"))
            if hi <= lo:
                ignored += 1
                continue

            key = (page_session, rid)
            if key in audit["segments"]:
                duplicate += 1  # 重传幂等：保留已确认画面
                continue

            # 乱序到达：先到先得。与已确认画面重叠的部分不覆盖，只保留待查缺口
            clipped = [(lo, hi)]
            for existing in audit["segments"].values():
                nxt = []
                for c_lo, c_hi in clipped:
                    if c_hi <= existing["start"] or c_lo >= existing["end"]:
                        nxt.append((c_lo, c_hi))
                    else:
                        if c_lo < existing["start"]:
                            nxt.append((c_lo, existing["start"]))
                        if existing["end"] < c_hi:
                            nxt.append((existing["end"], c_hi))
                clipped = [(a2, b2) for a2, b2 in nxt if b2 - a2 > 1e-9]
                if not clipped:
                    break
            if not clipped:
                ignored += 1
                continue
            if len(audit["segments"]) >= MAX_SEGMENTS_PER_SESSION:
                ignored += 1
                continue

            audit["page_sessions"].add(page_session)
            for idx, (c_lo, c_hi) in enumerate(clipped):
                store_rid = f"{rid}.{idx}" if idx else rid
                audit["segments"][(page_session, store_rid)] = {
                    "rid": store_rid,
                    "start": c_lo, "end": c_hi, "kind": kind, "text": text,
                    "client_id": page_session,
                }
                accepted.append({"rid": rid, "part": idx, "start": c_lo, "end": c_hi})

        return jsonify({
            "ok": True,
            "accepted": accepted,
            "duplicate": duplicate,
            "ignored": ignored,
        })


# ---------------- 投屏接口 ----------------

@app.get("/api/prefetch")
def prefetch():
    """投屏预取：返回窗口内字幕并发放 5 秒许可；同时告知应清除的"撤下中"字幕。"""
    with lock:
        now = _now()
        state["last_prefetch_at"] = now
        _sweep(now)
        bs = state["broadcast_start"]
        active = _active_audit()
        audit_info = None
        if active is not None:
            # 仅通告进行中的核对；结束后投屏端自行封口并停止记录
            audit_info = {
                "audit_id": active["audit_id"],
                "started_at": active["started_at"],
                "ended_at": None,
            }
        if bs is None:
            return jsonify({"started": False, "now": now, "subtitles": [],
                            "revoked": [], "audit": audit_info})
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
                })
        revoking = [sub["id"] for sub in state["subtitles"].values()
                    if sub["status"] == "revoking"]
        return jsonify({
            "started": True,
            "now": now,
            "elapsed": elapsed,
            "subtitles": out,
            "revoked": revoking,
            "audit": audit_info,
        })


# ---------------- 导播页状态轮询 ----------------

@app.get("/api/state")
def get_state():
    with lock:
        now = _now()
        _sweep(now)
        bs = state["broadcast_start"]
        elapsed = None if bs is None else now - bs
        last = state["last_prefetch_at"]
        active = _active_audit()
        return jsonify({
            "now": now,
            "started": bs is not None,
            "elapsed": elapsed,
            "screen_online": bool(last is not None and now - last < SCREEN_ONLINE_TTL),
            "subtitles": [_public(s, now, elapsed) for s in state["subtitles"].values()],
            "events": list(reversed(state["events"][-15:])),
            "audit_active": active is not None,
            "audit_id": active["audit_id"] if active else None,
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True)

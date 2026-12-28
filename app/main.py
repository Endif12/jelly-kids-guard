"""Jelly Kids Guard - visual screen-time guard for Jellyfin.

No hand-written configs: server, users, libraries and per-weekday
(episode, minutes) rules are all edited in the web UI and stored in
data/settings.json. Drop-downs are fetched live from Jellyfin.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

from nicegui import app, run, ui

from locker import Guard
from store import COUNT_SCOPES, WEEKDAYS, SettingsStore

DATA_DIR = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)

# 界面版本号：每次改动 +0.1（v1.0 -> v1.1 -> ... -> v1.9 -> v2.0）。
APP_VERSION = "1.1"

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("kids-guard")

settings = SettingsStore()
guard = Guard(settings)


def _bg_loop():
    """真正的后台守护：不依赖任何浏览器页面开着。

    之前轮询寄生在页面定时器上，没人开网页时守护完全停摆——
    该恢复的媒体库不恢复（小孩打开 Jellyfin 全空）、该锁的也不锁。
    """
    while True:
        try:
            if settings.is_configured():
                guard.check_all()
        except Exception:  # noqa: BLE001
            logger.exception("background poll failed")
        interval = max(0.2, float(settings.data.get("polling_minutes", 1.0) or 1.0)) * 60
        time.sleep(interval)


threading.Thread(target=_bg_loop, daemon=True, name="guard-poll").start()

users_cache: dict[str, str] = {}
libs_cache: dict[str, str] = {}
# 每个浏览器连接自己的容器（按 client id），避免多标签页互相覆盖：
# 全局单容器时，后开的页会抢走重绘目标，先开的页永远不更新。
panels: dict[str, dict] = {}


def current_panels() -> dict:
    cid = ui.context.client.id
    return panels.get(cid, {})


def refresh_all_panels():
    render_dashboard()
    render_rules()


# ----- helpers ---------------------------------------------------------
def refresh_caches() -> str:
    global users_cache, libs_cache
    if not settings.is_configured():
        return "请先填写服务器地址和 API Key"
    guard.reconnect()
    users_cache = guard.client.get_users()
    libs_cache = guard.client.get_libraries()
    msg = f"用户 {len(users_cache)} 个，媒体库 {len(libs_cache)} 个"
    if not users_cache:
        return "拉取失败：" + msg + "（检查地址/Key/网络）"
    # prune nothing; keep rules for deleted users but mark them
    return "已同步：" + msg


def fmt_limit(v: int) -> str:
    return "不限" if v <= 0 else str(v)


def fmt_dur(secs) -> str:
    secs = int(secs or 0)
    if secs >= 3600:
        return f"{secs // 3600}时{(secs % 3600) // 60:02d}分"
    return f"{secs // 60}分{secs % 60:02d}秒"


# ----- webhook triggers (for Jellyfin webhooks / manual curl) -----------
@app.get("/trigger/{user_id}")
def trigger_one(user_id: str):
    if not settings.is_configured():
        return {"error": "not configured"}
    try:
        st = guard.check_user(user_id)
        return {"ok": True, "locked": st["locked"], "reason": st["reason"]}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


@app.get("/trigger")
def trigger_all():
    guard.check_all()
    return {"ok": True}


@app.get("/api/status")
def api_status():
    return {"configured": settings.is_configured(), "status": guard.status}


# ----- dashboard -------------------------------------------------------
def user_card(box, user_id: str):
    rule = settings.get_user(user_id)
    name = users_cache.get(user_id, user_id)
    st = guard.status.get(user_id, {})
    seps, smins = st.get("sess_eps", 0), st.get("sess_mins", 0)
    deps, dmins = st.get("day_eps", 0), st.get("day_mins", 0)
    day = rule["days"][str(settings.weekday())]
    max_eps = st.get("max_eps", day["max_eps"])
    soft_b = st.get("soft_b", day.get("soft_minutes", 0))
    hard_c = st.get("hard_c", day.get("hard_total", 0))
    locked = st.get("locked", False)
    with box:
        with ui.card().classes("w-full"):
            with ui.row().classes("items-center justify-between w-full"):
                ui.label(f"{name}（{WEEKDAYS[settings.weekday()]}）").classes("text-lg font-bold")
                badge = "播放中" if st.get("ongoing") else ("已锁定" if locked else "正常")
                ui.badge(badge, color="blue" if st.get("ongoing") and not locked
                         else ("red" if locked else "green")).set_text(badge)
            ui.label(f"本次：{seps} 集 / {fmt_dur(st.get('sess_secs', smins * 60))} ｜ "
                     f"今日：{deps} 集 / {fmt_dur(st.get('day_secs', dmins * 60))}").classes("break-words")
            ui.label(f"本次上限：{fmt_limit(max_eps)} 集 / "
                     f"B {fmt_limit(soft_b)} 分钟 / C {fmt_limit(hard_c)} 分钟 ｜ "
                     f"保障 A：{rule.get('min_minutes', 0)} 分钟").classes("break-words")
            est = st.get("est_next") or st.get("last_est")
            if est:
                src = st.get("est_src") or st.get("last_est_src") or ""
                label = {"next": "真实下一集", "series_avg": "本剧平均",
                         "last_ep": "上集时长", "fallback": "兜底值",
                         "today_avg": "今日平均"}.get(src, "估算")
                ui.label(f"下集预判约 {est} 分钟（{label}）").classes(
                    "text-sm text-gray-500 break-words")
            if st.get("sess_max"):
                sess_line = f"今日已完成 {st.get('sess_used', 0)} 次 / 上限 {st['sess_max']} 次"
                if st.get("resume_at"):
                    sess_line += f"，冷却至 {st['resume_at']}"
                ui.label(sess_line).classes("text-sm text-gray-500 break-words")
            if st.get("reason"):
                ui.label(st["reason"]).classes("text-sm text-gray-500 break-words")
            if st.get("bonus_eps") or st.get("bonus_min"):
                bparts = []
                if st.get("bonus_eps"):
                    bparts.append(f"剩 {st['bonus_eps']} 集")
                if st.get("bonus_min"):
                    bparts.append(f"剩约 {st['bonus_min']} 分钟")
                ui.label("规则外加时（" + " / ".join(bparts) + "）"
                         ).classes("text-sm text-blue-600 break-words")
            if st.get("playing_title"):
                ui.label(f"正在播放：{st['playing_title']}").classes("text-sm break-words")
            if st.get("checked_at"):
                ui.label(f"数据截至 {st['checked_at']}").classes("text-xs text-gray-400 break-words")
            try:
                ui.label(f"媒体库权限：{len(st.get('folders') or [])} 个 ｜ "
                         f"备份：{guard.backup_count(user_id)} 个"
                         ).classes("text-xs text-gray-400 break-words")
            except Exception:  # noqa: BLE001
                pass
            with ui.row().classes("flex-wrap"):
                ui.button("+5 分钟", on_click=lambda: grant_extra(user_id, "min"))
                ui.button("+1 集", on_click=lambda: grant_extra(user_id, "eps"))
                ui.button("撤销加时", on_click=lambda: undo_extra(user_id))
                ui.button("重置今日", color="orange", on_click=lambda: ask_reset(user_id))
                ui.button("立即锁", color="red", on_click=lambda: do_hardlock(user_id))
                if "手动锁定" in st.get("reason", ""):
                    ui.button("撤销立即锁", color="green", on_click=lambda: do_undo_lock(user_id))
        groups = st.get("episode_groups") or []
        if not groups and st.get("episodes"):
            groups = [{"label": "", "episodes": st["episodes"]}]
        if groups:
            ui.label("明细时长（播放时长 / 总时长）").classes(
                "text-xs text-gray-500 mt-2 break-words")
            for g in groups[-20:]:
                if g.get("label"):
                    head = g["label"]
                    if g.get("eps") is not None:
                        head += f"（{g.get('eps', 0)} 集 / {fmt_dur(g.get('secs', 0))}）"
                    ui.label(head).classes(
                        "text-xs font-bold text-gray-600 mt-1 break-words")
                for e in (g.get("episodes") or [])[-50:]:
                    total = fmt_dur(e["total"]) if e.get("total") else "未知"
                    suffix = ""
                    notes = []
                    if not e.get("meta_ok"):
                        notes.append("未取到条目信息")
                    if e.get("capped"):
                        notes.append("暂停/挂机已扣除")
                    if not e.get("counted", True):
                        notes.append("不足 2 分钟，不计集数")
                    if notes:
                        suffix = "｜" + "，".join(notes)
                    ui.label(f"{e['series']}：{fmt_dur(e.get('played', 0))} / {total}{suffix}"
                             ).classes("text-sm break-words")


_refresh_lock = asyncio.Lock()


async def _locked_check_all() -> bool:
    """串行跑全量检查：已在跑就跳过，避免连点导致两次交错、数据对不上。"""
    if _refresh_lock.locked():
        return False
    async with _refresh_lock:
        await run.io_bound(guard.check_all)
    return True


async def grant_extra(user_id: str, kind: str):
    if kind == "min":
        await run.io_bound(guard.grant_minutes, user_id, 5)
        ui.notify("已加 5 分钟（规则外，播完当前集前不锁）")
    else:
        await run.io_bound(guard.grant_episode, user_id)
        ui.notify("已加 1 集（规则外，下集可播）")
    await run.io_bound(guard.check_user, user_id)
    refresh_all_panels()


async def undo_extra(user_id: str):
    await run.io_bound(guard.clear_bonus, user_id)
    await run.io_bound(guard.check_user, user_id)
    ui.notify("已撤销加时，规则恢复")
    refresh_all_panels()


reset_box = {"dlg": None, "uid": None}


def ask_reset(user_id: str):
    reset_box["uid"] = user_id
    if reset_box["dlg"] is not None:
        reset_box["dlg"].open()
    else:
        ui.notify("确认框未就绪，请刷新页面")


async def do_reset():
    uid = reset_box["uid"]
    if reset_box["dlg"] is not None:
        reset_box["dlg"].close()
    if not uid:
        return
    ok, msg = await run.io_bound(guard.reset_today, uid)
    await run.io_bound(guard.check_user, uid)
    ui.notify(msg, color="green" if ok else "red")
    refresh_all_panels()


async def do_hardlock(user_id: str):
    ok, msg = await run.io_bound(guard.hard_lock, user_id)
    ui.notify(msg, color="green" if ok else "orange")
    await asyncio.sleep(2)  # 等客户端执行停止指令后再重查，徽标一次翻转到位
    await run.io_bound(guard.check_user, user_id)
    render_dashboard()


async def do_undo_lock(user_id: str):
    await run.io_bound(guard.manual_unlock, user_id)
    await run.io_bound(guard.check_user, user_id)
    ui.notify("已撤销立即锁，回到锁定前状态")
    render_dashboard()


def note(text: str):
    ui.label(text).classes("text-amber-800 bg-amber-100 p-3 rounded w-full")


def render_dashboard():
    box = current_panels().get("dash")
    if box is None:
        return
    box.clear()
    if not settings.is_configured():
        with box:
            note("还没有配置 Jellyfin 服务器，请先到「服务器」页填写地址和 API Key，点保存后再点「同步用户/媒体库」。")
        return
    for uid, rule in settings.data.get("users", {}).items():
        if rule.get("enabled"):
            user_card(box, uid)
    if not any(r.get("enabled") for r in settings.data.get("users", {}).values()):
        with box:
            note("还没有启用任何受控用户，去「规则设置」页添加。")


# ----- pages -----------------------------------------------------------
@ui.page("/", title="Jelly Kids Guard")
def index():
    ui.label("Jelly Kids Guard｜儿童观影守护").classes("text-2xl font-bold break-words")
    ui.label("规则语义（A ≤ B ≤ C）").classes("text-sm font-bold text-gray-600 break-words")
    ui.label("A — 最低保障时长：不论放了多少集，至少保证看满 A 分钟才允许停止。"
             "例：A=30，儿歌 2 分钟一集——按集数早该停了，但没看满 30 分钟就继续放。"
             ).classes("text-xs text-gray-500 break-words")
    ui.label("B — 软上限：与集数同时生效，谁先到按谁停。例：B=35、集数=2 ——"
             "放到第 3 集共 32 分钟：A 已满足，集数超上限 → 停止；"
             "放到第 1 集共 36 分钟：单集超 B → 该集播完即停。"
             ).classes("text-xs text-gray-500 break-words")
    ui.label("C — 硬上限（下集预判）：在下一集开播前拦截。例：C=60 ——放了 1 集共 31 分钟，"
             "B 和集数都没超；预估下一集约 31 分钟，31+31=62 > 60 → 不再起播下一集，"
             "当前集播完即停。"
             ).classes("text-xs text-gray-500 break-words")
    ui.label("触发软锁：收回媒体库，正在播的一集允许播完，下一集打不开"
             "（自动连播起播的下一集也会被中断）。一次完整触发 = 已完成 1 次。"
             ).classes("text-xs text-gray-500 break-words")

    with ui.dialog() as dlg, ui.card():
        ui.label("确定清零今日播放记录吗？").classes("font-bold break-words")
        ui.label("该用户的今日集数和分钟归零，加时同步撤销，且不可恢复。").classes("text-sm text-gray-500 break-words")
        with ui.row():
            ui.button("确认清零", color="red", on_click=do_reset)
            ui.button("取消", on_click=dlg.close)
    reset_box["dlg"] = dlg

    with ui.tabs() as tabs:
        tab_dash = ui.tab("看板")
        tab_rules = ui.tab("规则设置")
        tab_server = ui.tab("服务器")
    with ui.tab_panels(tabs, value=tab_dash).classes("w-full"):
        with ui.tab_panel(tab_dash):
            with ui.row():
                ui.button("刷新状态", on_click=manual_refresh)
                ui.button("同步用户/媒体库", on_click=sync_all)
            dash_box = ui.column().classes("w-full")
        with ui.tab_panel(tab_rules):
            rules_box = ui.column().classes("w-full")
        with ui.tab_panel(tab_server):
            server_panel()

    cid = ui.context.client.id
    panels[cid] = {"dash": dash_box, "rules": rules_box}
    ui.context.client.on_disconnect(lambda c_id=cid: panels.pop(c_id, None))
    render_dashboard()
    render_rules()

    ui.timer(15.0, poll_due)
    ui.timer(1.0, bootstrap, once=True)
    ver = ui.label(f"版本 v{APP_VERSION}").classes("text-xs text-gray-400 mt-2")
    build = os.environ.get("BUILD_SHA", "")
    if build and build != "dev":
        ver.tooltip(f"构建 {build[:8]}")


def poll_due():
    """页面定时器只负责重绘（数据由后台线程持续更新）。"""
    if settings.is_configured():
        render_dashboard()


async def manual_refresh():
    if await _locked_check_all():
        render_dashboard()
        ui.notify("已刷新 " + time.strftime("%H:%M:%S"))
    else:
        ui.notify("正在刷新，稍等…")


async def sync_all():
    msg = await run.io_bound(refresh_caches)
    ui.notify(msg)
    refresh_all_panels()


async def bootstrap():
    """打开页面 1 秒后跑一次：数据+名单都拉齐再画，避免首屏旧数。"""
    if not settings.is_configured():
        return
    await _locked_check_all()
    if not users_cache:
        await run.io_bound(refresh_caches)
    render_dashboard()
    render_rules()


def render_rules():
    box = current_panels().get("rules")
    if box is None:
        return
    box.clear()
    options = dict(users_cache) or {uid: uid for uid in settings.data.get("users", {})}
    if not options:
        with box:
            note(f"还没有用户数据（当前缓存：用户 {len(users_cache)} 个，媒体库 {len(libs_cache)} 个）："
                 "请先到「服务器」页保存并同步；若同步后仍是 0 个，请看容器日志里的 GET /Users 报错。")
        return
    with box:
        rules_editor(options)


def rules_editor(options):
    saved = next(iter(settings.data.get("users", {}).keys()), None)
    current = {"uid": saved if saved in options else next(iter(options))}

    def editor(uid: str):
        box.clear()
        rule = settings.get_user(uid)
        with box:
            ui.label(f"用户：{users_cache.get(uid, uid)}").classes("font-bold break-words")
            ui.checkbox("启用管控", value=rule.get("enabled", True),
                        on_change=lambda e: save_field(uid, "enabled", e.value))
            ui.number("A 最低保障分钟", value=rule.get("min_minutes", 0), min=0,
                      step=5, on_change=lambda e: save_field(uid, "min_minutes", int(e.value or 0)))
            ui.label("没看够 A 不锁；0=关闭").classes("text-xs text-gray-500 break-words")
            lib_options = dict(libs_cache)
            ui.select(lib_options, multiple=True, label="超限保留媒体库",
                      value=[f for f in rule.get("keep_folders", []) if f in lib_options],
                      on_change=lambda e: save_field(uid, "keep_folders", list(e.value or []))).classes("w-full")
            ui.label("白名单：超限锁定后仍保留的库").classes("text-xs text-gray-500 break-words")
            ui.label("按星期设置每天上限（0 = 不限该项，需满足 A≤B≤C）").classes(
                "font-bold mt-2 break-words")
            with ui.grid(columns=6).classes("gap-2").style(
                    "grid-template-columns: 2.5em repeat(5, minmax(0, 1fr));"):
                for h in ["星期", "集数", "B(min)", "C(min)", "观看次数", "间隔(h)"]:
                    ui.label(h).classes("font-bold text-sm").style(
                        "white-space: normal; word-break: break-all;")
                for i, wd in enumerate(WEEKDAYS):
                    day = rule["days"][str(i)]
                    ui.label(wd).classes("text-sm").style("white-space: normal;")
                    ui.number(min=0, step=1, value=day["max_eps"],
                              on_change=lambda e, i=i: save_day(uid, i, "max_eps", int(e.value or 0))
                              ).classes("w-full").props("dense")
                    ui.number(min=0, step=5, value=day.get("soft_minutes", 0),
                              on_change=lambda e, i=i: save_day(uid, i, "soft_minutes", int(e.value or 0))
                              ).classes("w-full").props("dense")
                    ui.number(min=0, step=5, value=day.get("hard_total", 0),
                              on_change=lambda e, i=i: save_day(uid, i, "hard_total", int(e.value or 0))
                              ).classes("w-full").props("dense")
                    ui.number(min=0, step=1, value=day.get("max_sessions", 0),
                              on_change=lambda e, i=i: save_day(uid, i, "max_sessions", int(e.value or 0))
                              ).classes("w-full").props("dense")
                    ui.number(min=0, step=0.5, value=day.get("gap_hours", 0),
                              on_change=lambda e, i=i: save_day(uid, i, "gap_hours", float(e.value or 0))
                              ).classes("w-full").props("dense")
            with ui.row().classes("mt-2"):
                ui.button("保存", color="green", on_click=lambda: (settings.save(), ui.notify("已保存")))

    def save_field(uid: str, key: str, value):
        settings.get_user(uid)[key] = value
        settings.save()

    def save_day(uid: str, weekday: int, key: str, value: int):
        settings.get_user(uid)["days"][str(weekday)][key] = value
        settings.save()

    ui.select(options, label="选择要设置的用户（自动从 Jellyfin 获取）",
              value=current["uid"], on_change=lambda e: editor(e.value)).classes("w-full")
    box = ui.column().classes("w-full")
    editor(current["uid"])


def server_panel():
    srv = settings.server
    host_in = ui.input("Jellyfin 服务器地址", value=srv.get("host", "")).classes("w-full")
    ui.label("如 http://192.168.1.111:8096").classes("text-xs text-gray-500 break-words")
    token_in = ui.input("管理员 API Key", password=True, value=srv.get("token", "")).classes("w-full")
    poll_in = ui.number("轮询间隔（分钟）", value=settings.data.get("polling_minutes", 1.0),
                        min=0.2, step=0.1)
    scope_in = ui.select(COUNT_SCOPES, label="集数统计口径",
                         value=settings.data.get("count_scope", "episode")).classes("w-full")
    fallback_in = ui.number("下集预判兜底分钟",
                            value=settings.data.get("fallback_episode_minutes", 25), min=0, step=5)
    ui.label("拿不到真实下集/平均时长时使用").classes("text-xs text-gray-500 break-words")

    async def save():
        settings.server["host"] = (host_in.value or "").strip().rstrip("/")
        settings.server["token"] = (token_in.value or "").strip()
        settings.data["polling_minutes"] = float(poll_in.value or 1.0)
        settings.data["count_scope"] = scope_in.value
        settings.data["fallback_episode_minutes"] = int(fallback_in.value or 0)
        settings.save()
        guard.reconnect()
        ui.notify(await run.io_bound(refresh_caches))
        refresh_all_panels()

    async def test():
        guard.reconnect()
        ok, msg = await run.io_bound(guard.client.check_connection)
        ui.notify(msg, color="green" if ok else "red")
        if ok:
            ok2, msg2 = await run.io_bound(guard.client.check_playback_reporting)
            ui.notify(msg2, color="green" if ok2 else "red")

    with ui.row():
        ui.button("保存并同步", color="green", on_click=save)
        ui.button("测试连接", on_click=test)


if __name__ in ("__main__", "__mp_main__"):
    # reload 必须关：守护每轮都会写 settings.json/folders.bck，
    # uvicorn 的文件监视会因此反复重启进程，造成锁/恢复抽风。
    ui.run(host="0.0.0.0", port=8080, title="Jelly Kids Guard", reload=False)

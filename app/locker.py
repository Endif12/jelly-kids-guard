"""Enforcement loop: poll stats, soft-lock (revoke libraries) on over-limit.

Soft lock never cuts the running stream (Jellyfin keeps playing what
already started), which implements "等播完当前集再锁" automatically:
the next episode / movie can no longer be opened.
"""

from __future__ import annotations

import logging
import json
import os
import threading
import time
from datetime import datetime, timedelta

import yaml

from jellyfin_client import JellyfinClient
from rules import boundary_lock, next_gate, MIN_EPISODE_SECONDS
from stats import PlaybackStats
from store import SettingsStore

logger = logging.getLogger("kids-guard")

ITEM_TTL = 600  # 秒：条目元数据（剧名/总时长）缓存时长


class Guard:
    def __init__(self, settings: SettingsStore):
        self.settings = settings
        self.client: JellyfinClient | None = None
        self.stats: PlaybackStats | None = None
        self.backup_path = os.path.join(os.environ.get("DATA_DIR", "data"), "folders.bck")
        self.last_day = settings.today_key()
        self.status: dict[str, dict] = {}
        # 后台线程与网页按钮并发访问 Guard，用可重入锁保证
        # 轮次/次数/加时等状态不被双计数。
        self._lock = threading.RLock()
        self._item_cache: dict[str, tuple[float, dict]] = {}
        self._series_cache: dict[str, tuple[float, int]] = {}
        # 播放位置采样：{uid|item_id: {day, pos, rewound}}，用于区分
        # “暂停挂机”（插件会多算）与“后退回看”（应正常计入）。
        self._watch: dict[str, dict] = {}
        self._load_watch()
        self.reconnect()

    # ----- wiring -----------------------------------------------------
    def reconnect(self):
        from store import SCOPE_ITEM_TYPES

        srv = self.settings.server
        self.client = JellyfinClient(srv.get("host", ""), srv.get("token", ""))
        scope = self.settings.data.get("count_scope", "episode")
        self.stats = PlaybackStats(self.client, SCOPE_ITEM_TYPES.get(scope, ["Episode"]))

    # ----- folder backup ----------------------------------------------
    def _read_backup(self) -> dict:
        if os.path.isfile(self.backup_path):
            try:
                with open(self.backup_path, "r", encoding="utf-8") as fh:
                    return yaml.safe_load(fh) or {}
            except (ValueError, OSError):
                pass
        return {}

    def _write_backup(self, data: dict):
        os.makedirs(os.path.dirname(self.backup_path) or ".", exist_ok=True)
        with open(self.backup_path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh)

    def _remember(self, user_id: str, folders: list):
        if not folders:
            return
        data = self._read_backup()
        data[user_id] = list(folders)
        self._write_backup(data)

    def _recall(self, user_id: str) -> list:
        return list(self._read_backup().get(user_id, []) or [])

    # ----- playback position sampling ---------------------------------
    def _watch_path(self) -> str:
        return os.path.join(os.environ.get("DATA_DIR", "data"), "watch.json")

    def _load_watch(self):
        today = self.settings.today_key()
        try:
            with open(self._watch_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self._watch = {}
            return
        self._watch = {k: v for k, v in (data or {}).items()
                       if isinstance(v, dict) and v.get("day") == today}

    def _save_watch(self):
        try:
            path = self._watch_path()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._watch, fh)
            os.replace(tmp, path)
        except OSError:
            logger.exception("save watch.json failed")

    def _track_playback(self, detail: dict):
        """采样在播条目的播放位置，识别“后退回看”。

        暂停时位置不动 -> 不会误判；位置倒退超过 30 秒 -> 标记回看。
        之后该条目即使播放时长超过总时长，也按真实回看计入（不封顶）。
        """
        today = self.settings.today_key()
        changed = False
        for uid, d in (detail or {}).items():
            item = str(d.get("item_id") or "")
            pos = d.get("position_secs")
            if not item or pos is None:
                continue
            key = f"{uid}|{item}"
            st = self._watch.get(key)
            if not st or st.get("day") != today:
                self._watch[key] = {"day": today, "pos": int(pos), "rewound": False}
                continue
            if int(pos) < int(st.get("pos", pos)) - 30:
                st["rewound"] = True
                changed = True
            st["pos"] = int(pos)
        if changed:
            self._save_watch()

    def _rewound(self, user_id: str, item_id: str) -> bool:
        st = self._watch.get(f"{user_id}|{item_id}") or {}
        return bool(st.get("rewound"))

    def _normalize_records(self, user_id: str, records: list[dict]) -> list[dict]:
        """暂停封顶 + 短试看不计集数。

        Playback Reporting 只在客户端上报“暂停”时才扣暂停时间；有些客户端
        暂停后不再上报进度，插件就会把挂机时间算成播放（22 分钟的集显示
        33 分钟）。这里用“总时长 + 是否发生过后退”来纠正：
        真回看（有后退）照常计入，挂机则封顶到总时长。

        另外：只看了不到 2 分钟就换台（觉得不好看）的记录不计入集数；
        条目本身总时长就 < 2 分钟的短片照常计入。
        """
        if not records:
            return records
        meta = self._item_meta(user_id, [r["item_id"] for r in records])
        out = []
        for r in records:
            m = meta.get(r["item_id"]) or {}
            total = int(m.get("total_secs") or 0)
            rec = dict(r)
            if (total > 0 and r["secs"] > total + 30
                    and not self._rewound(user_id, r["item_id"])):
                rec["secs"] = total
                rec["capped"] = True
            short_preview = r["secs"] < MIN_EPISODE_SECONDS
            really_short_item = 0 < total < MIN_EPISODE_SECONDS
            rec["counted"] = not (short_preview and not really_short_item)
            out.append(rec)
        return out

    def _day_totals(self, user_id: str) -> tuple[int, int]:
        """(计入集数, 今日分钟)，与看板同一口径。"""
        start, end = self._day_range()
        records = self._normalize_records(
            user_id, self.stats.today_records(user_id, start, end))
        return (sum(1 for r in records if r.get("counted", True)),
                sum(r["secs"] for r in records) // 60)

    # ----- main loop ---------------------------------------------------
    def _day_range(self):
        now = datetime.now()
        return now.strftime("%Y-%m-%d"), (now + timedelta(days=1)).strftime("%Y-%m-%d")

    def _maybe_new_day(self):
        with self._lock:
            today = self.settings.today_key()
            if today != self.last_day:
                logger.info("new day %s: reset bonus/sitting + restore folders", today)
                self.last_day = today
                self._watch = {}
                for uid, rule in self.settings.data.get("users", {}).items():
                    rule["bonus_eps"] = 0
                    rule["bonus_eps_base"] = None
                    rule["bonus_min"] = 0
                    rule["bonus_min_base"] = None
                    rule["bonus_day"] = ""
                    rule["manual_locked"] = False
                    sess = rule.setdefault("sess", {})
                    sess.update({"date": today, "used": 0, "since": None,
                                 "cooldown_until": None, "open": True,
                                 "last_eps": None, "last_mins": None,
                                 "last_secs": None, "last_since": None,
                                 "locked_item": None, "last_reason": None,
                                 "last_est": 0, "last_est_src": "", "last_at": "",
                                 "rounds": []})
                    if rule.get("enabled"):
                        backup = self._recall(uid)
                        if backup:
                            self.client.set_enabled_folders(uid, backup)
                self.settings.save()

    def estimate_next_minutes(self, user_id: str, last_item_id: str = "",
                              last_mins: int = 0) -> tuple[int, str]:
        """Cascade: real NextUp > series average > last episode > fallback.

        不再用“今日平均”当下一集：一天里长短条目混杂（比如只看了一条 33 分钟
        的合辑），今日平均会把 C 门控算歪，导致明明没到 B/集数就被 C 提前锁掉。
        """
        try:
            est, src = self.client.next_episode_minutes(user_id)
        except Exception:  # noqa: BLE001
            logger.exception("next-episode lookup failed for %s", user_id)
            est, src = 0, ""
        if est > 0:
            return est, src
        # 没在播（或随机点播）拿不到 NextUp：用上一条记录所属剧集的平均集长
        if last_item_id:
            info = self._item_meta(user_id, [last_item_id]).get(last_item_id) or {}
            series_id = info.get("series_id") or ""
            if series_id:
                now_ts = time.time()
                cached = self._series_cache.get(series_id)
                if cached and now_ts - cached[0] <= ITEM_TTL:
                    avg = cached[1]
                else:
                    try:
                        avg, _ = self.client.series_average_minutes(user_id, series_id)
                    except Exception:  # noqa: BLE001
                        logger.exception("series average failed")
                        avg = 0
                    self._series_cache[series_id] = (now_ts, avg)
                if avg > 0:
                    return int(avg), "series_avg"
        if last_mins > 0:
            return int(last_mins), "last_ep"
        fallback = int(self.settings.data.get("fallback_episode_minutes", 25) or 0)
        return (fallback, "fallback") if fallback > 0 else (0, "")

    def _ensure_bonus_day(self, rule: dict):
        if rule.get("bonus_day") != self.settings.today_key():
            rule["bonus_day"] = self.settings.today_key()
            rule["bonus_eps"] = 0
            rule["bonus_eps_base"] = None
            rule["bonus_min"] = 0
            rule["bonus_min_base"] = None

    def _sess(self, user_id: str) -> dict:
        """取今日 sitting 状态（含跨天滚动与旧版状态自愈），调用方改完后需 save。"""
        from datetime import datetime

        rule = self.settings.get_user(user_id)
        st = rule.setdefault("sess", {"date": "", "used": 0, "since": None,
                                      "cooldown_until": None, "open": True,
                                      "last_eps": None, "last_mins": None,
                                      "last_secs": None, "last_since": None,
                                      "locked_item": None, "last_reason": None,
                                      "last_est": 0, "last_est_src": "", "last_at": "",
                                      "rounds": []})
        st.setdefault("rounds", [])
        today = self.settings.today_key()
        if st.get("date") != today:
            st.update({"date": today, "used": 0, "since": None, "cooldown_until": None,
                       "open": True, "last_eps": None, "last_mins": None,
                       "last_secs": None, "last_since": None, "locked_item": None,
                       "last_reason": None, "last_est": 0, "last_est_src": "",
                       "last_at": "", "rounds": []})
        # 旧版本 settings.json 缺 open/since 字段时会出现
        # “轮开着、起点未知、但次数已消耗”的矛盾状态：把本轮起点定为现在，
        # 避免把今天全部记录再算一轮、重复触发。
        if st.get("open", True) and st.get("used", 0) > 0 and not st.get("since"):
            st["since"] = datetime.now().isoformat(timespec="seconds")
        return st

    @staticmethod
    def _parse(ts):
        from datetime import datetime

        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts)
        except ValueError:
            return None

    def _reset_sitting(self, user_id: str):
        """开启新的一轮（冷却到点 / 手动解锁 / 加时发放时调用，不碰 quota）。"""
        from datetime import datetime

        st = self._sess(user_id)
        st["since"] = datetime.now().isoformat(timespec="seconds")
        st["cooldown_until"] = None
        st["open"] = True

    def bonus_remaining(self, user_id: str, day_eps: int, day_mins: int) -> tuple[int, int]:
        """规则外剩余加时 (剩几集, 剩几分钟)，按发放时刻的今日累计扣减."""
        rule = self.settings.get_user(user_id)
        if rule.get("bonus_day") != self.settings.today_key():
            return 0, 0
        eps_left, min_left = 0, 0
        if int(rule.get("bonus_eps", 0) or 0) > 0:
            base = rule.get("bonus_eps_base")
            consumed = max(0, day_eps - base) if base is not None else 0
            eps_left = max(0, int(rule["bonus_eps"]) - consumed)
        if int(rule.get("bonus_min", 0) or 0) > 0:
            base = rule.get("bonus_min_base")
            consumed = max(0, day_mins - base) if base is not None else 0
            min_left = max(0, int(rule["bonus_min"]) - consumed)
        return eps_left, min_left

    def grant_episode(self, user_id: str):
        """规则外多看 1 集（跳过集数/时长/次数/冷却全部规则）。"""
        with self._lock:
            rule = self.settings.get_user(user_id)
            rule["manual_locked"] = False  # 显式放行盖过手动锁
            self._ensure_bonus_day(rule)
            if int(rule.get("bonus_eps", 0) or 0) <= 0:
                eps, _ = self._day_totals(user_id)
                rule["bonus_eps_base"] = eps
            rule["bonus_eps"] = int(rule.get("bonus_eps", 0) or 0) + 1
            if self.status.get(user_id, {}).get("locked"):
                self._reset_sitting(user_id)  # 上一轮已结束，加时开启新的一轮
            self.settings.save()

    def grant_minutes(self, user_id: str, minutes: int = 5):
        """规则外多看 N 分钟（跳过全部规则，当前集播完前不掐）。"""
        with self._lock:
            rule = self.settings.get_user(user_id)
            rule["manual_locked"] = False  # 显式放行盖过手动锁
            self._ensure_bonus_day(rule)
            if int(rule.get("bonus_min", 0) or 0) <= 0:
                _, mins = self._day_totals(user_id)
                rule["bonus_min_base"] = mins
            rule["bonus_min"] = int(rule.get("bonus_min", 0) or 0) + minutes
            if self.status.get(user_id, {}).get("locked"):
                self._reset_sitting(user_id)  # 上一轮已结束，加时开启新的一轮
            self.settings.save()

    def clear_bonus(self, user_id: str):
        """撤销加时（按错了用这个），规则立即恢复。"""
        with self._lock:
            rule = self.settings.get_user(user_id)
            rule["bonus_eps"] = 0
            rule["bonus_eps_base"] = None
            rule["bonus_min"] = 0
            rule["bonus_min_base"] = None
            rule["bonus_day"] = ""
            self.settings.save()

    def reset_today(self, user_id: str) -> tuple[bool, str]:
        """清零今日播放记录（测试用，不可恢复），同时撤销加时/手动锁、重置轮次，
        并立即从备份恢复媒体库（不等下次轮询）."""
        with self._lock:
            start, end = self._day_range()
            ok, msg = self.stats.reset_day(user_id, start, end)
            self.clear_bonus(user_id)
            rule = self.settings.get_user(user_id)
            rule["manual_locked"] = False
            sess = self._sess(user_id)
            sess.update({"used": 0, "since": None, "cooldown_until": None,
                         "open": True, "last_eps": None, "last_mins": None,
                         "last_secs": None, "last_since": None,
                         "locked_item": None, "last_reason": None,
                         "last_est": 0, "last_est_src": "", "last_at": "",
                         "rounds": [],
                         "date": self.settings.today_key()})
            self.settings.save()
            backup = self._recall(user_id)
            if backup:
                self.client.set_enabled_folders(user_id, backup)
                logger.info("reset_today restored folders for %s", user_id)
            elif ok and not self.client.get_enabled_folders(user_id):
                msg += "；注意：没有媒体库备份可恢复，请到 Jellyfin 后台手动给该用户勾选媒体库"
            return ok, msg

    def backup_count(self, user_id: str) -> int:
        """备份里存了多少个媒体库（诊断用）。"""
        return len(self._recall(user_id))

    def _apply_folders(self, user_id: str, folders: list, locked: bool, reason: str = ""):
        rule = self.settings.get_user(user_id)
        keep = [f for f in folders if f in (rule.get("keep_folders") or [])]
        if locked:
            only_unlimited = not folders or all(f in (rule.get("keep_folders") or []) for f in folders)
            if not only_unlimited:
                self._remember(user_id, folders)
            if folders != keep:
                self.client.set_enabled_folders(user_id, keep)
                logger.info("lock %s: %s", user_id, reason)
        else:
            if folders:
                self._remember(user_id, folders)
            backup = self._recall(user_id)
            if backup and len(backup) > len(folders):
                self.client.set_enabled_folders(user_id, backup)
                logger.info("restore %s", user_id)

    def check_user(self, user_id: str, playing: dict | None = None) -> dict:
        """Poll one user, enforce, return status dict for the UI.

        A/B/C settle per viewing session (counters reset each time);
        the day only carries quota + cooldown. playing optionally
        carries one shared /Sessions snapshot for all users.
        """
        with self._lock:
            return self._check_user_locked(user_id, playing)

    def _item_meta(self, user_id: str, item_ids: list[str]) -> dict[str, dict]:
        """Item metadata with TTL cache; batch lookup, never raises.

        查不到剧名也没有总时长的条目不入缓存，下轮轮询自动重试。
        """
        now_ts = time.time()

        def usable(info: dict) -> bool:
            return bool(info.get("series")) or int(info.get("total_secs") or 0) > 0

        need = [iid for iid in dict.fromkeys(item_ids) if iid
                and (iid not in self._item_cache
                     or now_ts - self._item_cache[iid][0] > ITEM_TTL
                     or not usable(self._item_cache[iid][1]))]
        if need:
            try:
                infos = self.client.items_info(user_id, need)
            except Exception:  # noqa: BLE001
                logger.exception("items_info failed")
                infos = {}
            for iid, info in infos.items():
                if usable(info):
                    self._item_cache[iid] = (now_ts, info)
        out = {}
        for iid in item_ids:
            cached = self._item_cache.get(iid)
            if cached and usable(cached[1]):
                out[iid] = cached[1]
        return out

    _CN_NUM = "一二三四五六七八九十"

    def _cn_ordinal(self, n: int) -> str:
        if n <= 10:
            return f"第{self._CN_NUM[n - 1]}次"
        if n < 20:
            return f"第十{self._CN_NUM[n - 11]}次"
        tens, ones = divmod(n, 10)
        head = "十" if tens == 1 else f"{self._CN_NUM[tens - 1]}十"
        return f"第{head}{self._CN_NUM[ones - 1] if ones else ''}次"

    def _round_windows(self, sess: dict) -> list[dict]:
        """今日各次观看的时间窗（按时间顺序，含当前轮）。

        旧版 settings.json 没有 rounds 列表时，用 last_since/since 还原
        刚结束的那一轮，再早的记录会归到第一段。
        """
        windows = [{"since": self._parse(r.get("since")),
                    "until": self._parse(r.get("until"))}
                   for r in (sess.get("rounds") or []) if isinstance(r, dict)]
        if not windows and sess.get("last_since") and sess.get("last_eps") is not None:
            windows.append({"since": self._parse(sess.get("last_since")),
                            "until": self._parse(sess.get("since"))})
        if sess.get("open", True):
            windows.append({"since": self._parse(sess.get("since")), "until": None})
        if not windows:
            windows = [{"since": None, "until": None}]
        return windows

    def _episode_groups(self, user_id: str, sess: dict,
                        records: list[dict]) -> list[dict]:
        """把今日记录按“第几次”分段，供看板明细分组展示。"""
        if not records:
            return []
        windows = self._round_windows(sess)
        first_since = windows[0].get("since") if windows else None
        if (first_since is not None
                and any(r["ts"] < first_since for r in records)):
            windows.insert(0, {"since": None, "until": first_since})
        buckets: list[list[dict]] = [[] for _ in windows]
        for r in records:
            idx = 0
            for i, w in enumerate(windows):
                s = w.get("since")
                if s is None or r["ts"] >= s:
                    idx = i
            buckets[idx].append(r)
        groups = []
        n = 0
        for recs in buckets:
            if not recs:
                continue
            recs = sorted(recs, key=lambda r: r["ts"])
            n += 1
            groups.append({
                "label": self._cn_ordinal(n),
                "eps": sum(1 for r in recs if r.get("counted", True)),
                "secs": sum(r["secs"] for r in recs),
                "episodes": self._build_episodes(user_id, recs),
            })
        return groups

    def _attach_episodes(self, st: dict, user_id: str, sess: dict,
                         records: list[dict]):
        groups = self._episode_groups(user_id, sess, records)
        st["episode_groups"] = groups
        st["episodes"] = [e for g in groups for e in g["episodes"]]

    def _build_episodes(self, user_id: str, records: list[dict]) -> list[dict]:
        """把记录转成看板明细行：剧名（海报页标题）+ 播放时长/总时长."""
        if not records:
            return []
        meta = self._item_meta(user_id, [r["item_id"] for r in records])
        episodes = []
        for r in records:
            m = meta.get(r["item_id"], {})
            series = m.get("series") or r.get("name") or "未知节目"
            episodes.append({"series": series, "played": r["secs"],
                             "total": int(m.get("total_secs") or 0),
                             "meta_ok": bool(m), "capped": bool(r.get("capped")),
                             "counted": bool(r.get("counted", True))})
        return episodes

    def _check_user_locked(self, user_id: str, playing: dict | None = None) -> dict:
        from datetime import datetime, timedelta

        start, end = self._day_range()
        now = datetime.now()
        # 单快照：今日和本次都从同一批明细行算，避免两次查询之间
        # 正在播的记录又涨了几分钟导致两边对不上。
        records = self.stats.today_records(user_id, start, end)
        records = self._normalize_records(user_id, records)
        day_secs = sum(r["secs"] for r in records)
        day_eps = sum(1 for r in records if r.get("counted", True))
        day_mins = day_secs // 60
        max_eps, soft_b, hard_c, min_a = self.settings.effective_limits(user_id)
        day = self.settings.today_rule(user_id)
        max_sess = int(day.get("max_sessions", 0) or 0)
        gap_h = float(day.get("gap_hours", 0) or 0)
        sess = self._sess(user_id)
        dirty = False

        if self.settings.get_user(user_id).get("manual_locked"):
            since = self._parse(sess.get("since"))
            cur_recs = [r for r in records if since is None or r["ts"] >= since]
            st = {
                "sess_eps": sum(1 for r in cur_recs if r.get("counted", True)),
                "sess_mins": sum(r["secs"] for r in cur_recs) // 60,
                "sess_secs": sum(r["secs"] for r in cur_recs),
                "day_eps": day_eps, "day_mins": day_mins,
                "day_secs": day_secs,
                "ongoing": bool(playing) and user_id in (playing or {}),
                "max_eps": max_eps, "soft_b": soft_b, "hard_c": hard_c,
                "min_a": min_a, "est_next": 0, "est_src": "",
                "sess_used": int(sess.get("used", 0) or 0), "sess_max": max_sess,
                "bonus_eps": 0, "bonus_min": 0,
                "resume_at": "",
                "checked_at": now.strftime("%H:%M:%S"),
                "playing_title": (playing or {}).get(user_id, ""),
                "locked": True,
                "reason": "手动锁定（立即锁），点撤销立即锁恢复",
                "folders": self.client.get_enabled_folders(user_id),
            }
            self._attach_episodes(st, user_id, sess, records)
            self._apply_folders(user_id, st["folders"], locked=True, reason=st["reason"])
            self._enforce_stop(user_id, sess, playing, manual=True)
            self.status[user_id] = st
            return st

        bonus_eps, bonus_min = self.bonus_remaining(user_id, day_eps, day_mins)
        if bonus_eps > 0 or bonus_min > 0:
            since = self._parse(sess.get("since"))
            cur_recs = [r for r in records if since is None or r["ts"] >= since]
            st = {
                "sess_eps": sum(1 for r in cur_recs if r.get("counted", True)),
                "sess_mins": sum(r["secs"] for r in cur_recs) // 60,
                "sess_secs": sum(r["secs"] for r in cur_recs),
                "day_eps": day_eps, "day_mins": day_mins,
                "day_secs": day_secs,
                "ongoing": bool(playing) and user_id in (playing or {}),
                "max_eps": max_eps, "soft_b": soft_b, "hard_c": hard_c,
                "min_a": min_a, "est_next": 0, "est_src": "",
                "sess_used": int(sess.get("used", 0) or 0), "sess_max": max_sess,
                "bonus_eps": bonus_eps, "bonus_min": bonus_min,
                "resume_at": "",
                "checked_at": now.strftime("%H:%M:%S"),
                "playing_title": (playing or {}).get(user_id, ""),
                "locked": False,
                "reason": ("规则外加时中（" + " / ".join(
                    ([f"剩 {bonus_eps} 集"] if bonus_eps else []) +
                    ([f"剩约 {bonus_min} 分钟"] if bonus_min else [])) + "），本次播完前不锁"),
                "folders": self.client.get_enabled_folders(user_id),
            }
            self._attach_episodes(st, user_id, sess, records)
            self._apply_folders(user_id, st["folders"], locked=False)
            self.status[user_id] = st
            return st

        # 冷却到点 -> 自动解锁并开启新的一轮
        cd = self._parse(sess.get("cooldown_until"))
        if cd is not None and now >= cd:
            self._reset_sitting(user_id)
            dirty = True

        open_round = bool(sess.get("open", True))
        since = self._parse(sess.get("since"))
        if open_round:
            cur_recs = [r for r in records if since is None or r["ts"] >= since]
        else:
            cur_recs = []  # 轮已结束：锁后还播的尾巴不计入任何一轮
        sess_eps = sum(1 for r in cur_recs if r.get("counted", True))
        sess_mins = sum(r["secs"] for r in cur_recs) // 60
        locked, reason = False, ""
        abc_fired = False
        est_next, est_src = 0, ""
        if open_round:
            locked, reason = boundary_lock(sess_eps, sess_mins, max_eps, soft_b, min_a)
            abc_fired = locked
            if not locked and hard_c > 0 and sess_mins > 0:
                last_rec = cur_recs[-1] if cur_recs else {}
                est_next, est_src = self.estimate_next_minutes(
                    user_id, str(last_rec.get("item_id") or ""),
                    int(last_rec.get("secs") or 0) // 60)
                locked, reason = next_gate(sess_mins, est_next, hard_c)
                abc_fired = abc_fired or locked
                logger.info("gate %s: %s min + next ~%s (%s) vs C %s -> %s",
                            user_id, sess_mins, est_next, est_src or "?",
                            hard_c, "LOCK" if locked else "allow")
        resume_at = None
        used = int(sess.get("used", 0) or 0)
        if not locked and max_sess > 0:
            if used >= max_sess:
                locked = True
                reason = f"今日已完成 {used} 次（上限 {max_sess} 次），明天再看"
                last_reason = sess.get("last_reason")
                if last_reason:
                    at = sess.get("last_at") or ""
                    reason += (f"；上一轮结束于 {at}：{last_reason}" if at
                               else f"；上一轮结束原因：{last_reason}")
            else:
                cd2 = self._parse(sess.get("cooldown_until"))
                if cd2 is not None and now < cd2:
                    left = cd2 - now
                    hrs, rem = divmod(int(left.total_seconds()), 3600)
                    desc = f"{hrs} 小时 {rem // 60} 分" if hrs else f"{rem // 60} 分"
                    locked = True
                    reason = f"冷却中，还差约 {desc}（{cd2.strftime('%H:%M')}后可看下一次）"
                    resume_at = cd2
        if locked and abc_fired and max_sess > 0:
            # ABC 触发 = 这一轮结束：冻结数字、记次数、关轮
            used += 1
            sess["used"] = used
            round_start = sess.get("since")
            round_end = now.isoformat(timespec="seconds")
            sess.setdefault("rounds", []).append({
                "since": round_start, "until": round_end,
                "eps": sess_eps, "mins": sess_mins,
                "secs": sum(r["secs"] for r in cur_recs),
            })
            sess["last_since"] = round_start  # 刚结束这轮的起点，明细展示用
            sess["since"] = round_end
            sess["open"] = False
            sess["last_eps"] = sess_eps
            sess["last_mins"] = sess_mins
            sess["last_secs"] = sum(r["secs"] for r in cur_recs)
            # 记下触发那一刻正在播的那集：它允许播完（你的规则），
            # 客户端“自动连播”起播的下一集将被立刻中断。
            try:
                detail = self.client.session_detail().get(user_id) or {}
                sess["locked_item"] = detail.get("item_id") or None
            except Exception:  # noqa: BLE001
                sess["locked_item"] = None
            if gap_h > 0 and used < max_sess:
                sess["cooldown_until"] = (now + timedelta(hours=gap_h)).isoformat(timespec="seconds")
                resume_at = now + timedelta(hours=gap_h)
                reason = reason + f"，第 {used} 次结束，冷却至 {resume_at.strftime('%H:%M')}"
            else:
                sess["cooldown_until"] = None
                if used < max_sess:
                    sess["open"] = True  # 间隔=0：新一轮紧接着开
            # 记住这一轮是怎么结束的：配额用完后卡片仍能解释“为什么已完成”
            sess["last_reason"] = reason
            sess["last_est"] = est_next
            sess["last_est_src"] = est_src
            sess["last_at"] = now.strftime("%H:%M")
            dirty = True
        if dirty:
            self.settings.save()
        folders = self.client.get_enabled_folders(user_id)
        self._apply_folders(user_id, folders, locked, reason if locked else "")
        if locked:
            # 软锁管不住已在播放器里的“自动连播”：被锁后起播的新集直接中断
            self._enforce_stop(user_id, sess, playing)

        # 展示：开轮显示实时累计；关轮显示刚结束这一轮的冻结数字。
        # “本次”永远只代表这一次观看，不与今日合计混用。
        if sess.get("open", True) or sess.get("last_eps") is None:
            disp_eps, disp_mins = sess_eps, sess_mins
            disp_secs = sum(r["secs"] for r in cur_recs)
        else:
            disp_eps, disp_mins = sess["last_eps"], sess["last_mins"]
            disp_secs = sess.get("last_secs") or disp_mins * 60
        st = {
            "sess_eps": disp_eps, "sess_mins": disp_mins, "sess_secs": disp_secs,
            "day_eps": day_eps, "day_mins": day_mins,
            "day_secs": day_secs,
            "ongoing": bool(playing) and user_id in (playing or {}),
            "max_eps": max_eps, "soft_b": soft_b, "hard_c": hard_c,
            "min_a": min_a, "est_next": est_next, "est_src": est_src,
            "last_est": int(sess.get("last_est") or 0),
            "last_est_src": sess.get("last_est_src") or "",
            "last_at": sess.get("last_at") or "",
            "sess_used": used, "sess_max": max_sess,
            "bonus_eps": 0, "bonus_min": 0,
            "resume_at": resume_at.strftime("%H:%M") if resume_at else "",
            "checked_at": now.strftime("%H:%M:%S"),
            "playing_title": (playing or {}).get(user_id, ""),
            "locked": locked, "reason": reason,
            "folders": folders,
        }
        self._attach_episodes(st, user_id, sess, records)
        self.status[user_id] = st
        return st

    def _enforce_stop(self, user_id: str, sess: dict, playing: dict, manual: bool = False):
        """锁定状态下发现仍在播：非触发时的那一集就中断.

        manual=True（手动锁）时无条件中断任何在播会话。
        """
        if not playing or user_id not in playing:
            return
        try:
            detail = (self.client.session_detail() or {}).get(user_id) or {}
        except Exception:  # noqa: BLE001
            return
        cur_item = str(detail.get("item_id") or "")
        if manual:
            stopped, msg = self.client.stop_playback(user_id)
            logger.info("manual lock stop %s: %s", user_id, msg)
            return
        if not cur_item:
            return
        locked_item = sess.get("locked_item")
        if locked_item is None:
            # 没记录过（旧状态）：把当前在播的当作“允许播完的那集”
            sess["locked_item"] = cur_item
            self.settings.save()
            return
        if cur_item != str(locked_item):
            stopped, msg = self.client.stop_playback(user_id)
            logger.info("autoplay guard %s: post-lock playback stopped (%s)", user_id, msg)

    def check_all(self):
        with self._lock:
            self._maybe_new_day()
            if not self.settings.is_configured():
                return {}
            try:
                detail = self.client.session_detail()
            except Exception:  # noqa: BLE001
                detail = {}
            playing = {uid: d.get("title", "") for uid, d in detail.items()
                       if d.get("title")}
            self._track_playback(detail)
            for uid, rule in self.settings.data.get("users", {}).items():
                if rule.get("enabled"):
                    try:
                        self.check_user(uid, playing)
                    except Exception:  # keep polling other users
                        logger.exception("check failed for %s", uid)
            return self.status

    def manual_lock(self, user_id: str):
        with self._lock:
            rule = self.settings.get_user(user_id)
            folders = self.client.get_enabled_folders(user_id)
            if folders:
                self._remember(user_id, folders)
            keep = [f for f in folders if f in (rule.get("keep_folders") or [])]
            self.client.set_enabled_folders(user_id, keep)

    def manual_unlock(self, user_id: str):
        """撤销立即锁（点错了当没发生过）：只解开关，不碰轮次/计数/加时。"""
        with self._lock:
            rule = self.settings.get_user(user_id)
            rule["manual_locked"] = False
            self.settings.save()
            backup = self._recall(user_id)
            if backup:
                self.client.set_enabled_folders(user_id, backup)

    def hard_lock(self, user_id: str) -> tuple[bool, str]:
        """立即锁：中断当前播放 + 持久锁定（轮询/重启不消失，跨天清零）。"""
        with self._lock:
            self.clear_bonus(user_id)
            rule = self.settings.get_user(user_id)
            rule["manual_locked"] = True
            self.settings.save()
            stopped, detail = self.client.stop_playback(user_id)
            self.manual_lock(user_id)  # 立刻收回媒体库
            if stopped and "没有在播" in detail:
                return True, "已锁定（当前没有在播）"
            if stopped:
                return True, f"已锁定，{detail}"
            return False, f"已锁定媒体库，但{detail}——当前集播完后无法再播"

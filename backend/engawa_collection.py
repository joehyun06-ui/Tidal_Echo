"""Per-turn public choices and atomic publication of one Engawa catalog edit."""

from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

EDITS = ("shelf_add", "shelf_remove", "hobby_add", "hobby_remove")
OWNER = "guiting.engawa"
# These are public search terms, never a prompt, a private message or a profile.
# The model can also pick a new short subject from a public headline it just read.
TOPICS = (  # noqa: SIM905 - group related public topics for maintainers
    "建筑 建筑史 景观设计 园林 城市规划 旧城改造 城市漫步 建筑摄影 家具设计 灯光设计 "
    "意大利建筑 哥特式建筑 现代主义 文艺复兴 考古学 古地图 文物修复 博物馆 艺术展览 油画 "
    "水彩 版画 雕塑 当代艺术 玻璃艺术 书法 字体设计 插画 摄影 胶片摄影 动画 电影 电影史 "
    "戏剧 歌剧 爵士乐 古典音乐 钢琴 大提琴 文学 诗歌 短篇小说 读书 翻译 意大利语 语言学 "
    "园艺 花艺 兰花 植物学 森林 观鸟 猫头鹰 大熊猫 海洋 海洋生物 深海 珊瑚 鲸鱼 水母 "
    "生态保护 自然史 古生物 地质学 天文学 观星 天文摄影 月球 日食 极光 航天 物理学 "
    "数学 人工智能 机器人 哲学 心理学 历史 旅行 徒步 骑行 帆船 攀岩 围棋 棋艺 桌游 "
    "陶艺 木工 编织 刺绣 折纸 手工书 装帧 烹饪 烘焙 酸面包 咖啡 茶文化 "
    "astronomy architecture photography illustration poetry gardening jazz ceramics sourdough wildlife"
).split()
SUBJECT = re.compile(r"[一-鿿ぁ-ゟァ-ヿ]{2,12}|[A-Za-zÀ-ÖØ-öø-ÿ]{2,24}(?:[ -][A-Za-zÀ-ÖØ-öø-ÿ]{2,20}){0,2}")


def _source_bytes(path):
    try:
        if path.is_symlink() or path.stat().st_size > 512 * 1024:
            raise ValueError("invalid_catalog")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _index(data, is_shelf):
    from .vendor.engawa_mcp import hobby, shelf

    if is_shelf:
        if not isinstance(data, dict) or not all(shelf.entry_valid(k, v) for k, v in data.items()):
            raise ValueError("invalid_shelf")
        return data
    topics = data["topics"]
    if not isinstance(topics, list) or not all(hobby.record_valid(item) for item in topics):
        raise ValueError("invalid_hobbies")
    entries = {hobby.key(item["topic"]): item for item in topics}
    if len(entries) != len(topics):
        raise ValueError("duplicate_hobbies")
    return entries


def _snapshot(folder, is_shelf):
    path = folder / ("shelf.json" if is_shelf else "hobbies.json")
    raw = _source_bytes(path)
    data = json.loads(raw) if raw is not None else ({} if is_shelf else {"topics": []})
    return path, raw, data, _index(data, is_shelf)


def _public_subject(choice, titles):
    if choice in TOPICS:
        return choice
    if len(choice) > 32 or not SUBJECT.fullmatch(choice):
        return None
    pattern = re.escape(choice)
    if choice[0].isascii():
        pattern = r"\b" + pattern + r"\b"
    for title in titles:
        match = re.search(pattern, title, re.IGNORECASE)
        if match:
            return match.group()  # Forward the public spelling, never the supplied string.
    return None


class Catalog:
    """References belong to one chat generation or isolated wake turn."""

    def __init__(self):
        self.offered = set()
        self.owned = {}
        self.titles = []
        self.attempted = False

    def describe(self, folder, action, value):
        if action == "shelf_suggest":
            self.offered.update(row["name"] for row in value["entries"] if not row.get("on_shelf"))
            value["hobby_choices"] = TOPICS.copy()
            return
        if action != "shelf":
            return
        from .vendor.engawa_mcp import shelf

        for is_shelf, field, remove in (
            (True, "my_sources", "shelf_remove"),
            (False, "my_hobbies", "hobby_remove"),
        ):
            try:
                records = _snapshot(folder, is_shelf)[3]
            except (OSError, ValueError, TypeError, KeyError):
                value["catalog_unavailable"] = True
                continue
            value[field] = []
            for key, item in records.items():
                if item.get("picked_by") != OWNER or (is_shelf and key in shelf.BUILTIN):
                    continue
                name = key if is_shelf else item["topic"]
                value[field].append(name)
                self.owned[remove, name] = item

    def _addition(self, is_shelf, choice, articles):
        from .vendor.engawa_mcp import shelf

        if not is_shelf:
            subject = _public_subject(choice, self.titles)
            if subject:
                return {"topic": subject, "picked_by": OWNER}
        elif choice in self.offered and choice in shelf.SUGGEST:
            row = shelf.SUGGEST[choice]
            return {"url": row["url"], "name": choice, "tags": ",".join(row["tags"]), "picked_by": OWNER}
        elif choice in articles:
            # Only the public site's HTTPS origin. Discard the article path and any query.
            host = urlsplit(articles[choice]).hostname
            if host and "." in host and re.fullmatch(r"[A-Za-z0-9.-]{3,253}", host):
                origin = "https://" + host + "/"
                return {"url": origin, "name": shelf.auto_name(origin, set()), "picked_by": OWNER}
        return None

    async def edit(self, folder, action, choice, articles, exchange, authorized):
        """Keep upstream writes disposable until both the grant and original file are rechecked."""
        from .vendor.engawa_mcp import hobby, shelf

        def denied(status):
            return {"ok": False, "status": status, "retry": False}

        if action not in EDITS or not choice or self.attempted:
            return denied("not_available")
        is_shelf = action.startswith("shelf_")
        adding = action.endswith("_add")
        field = "name" if is_shelf else "topic"
        if adding:
            params = self._addition(is_shelf, choice, articles)
            if not params:
                return denied("invalid_choice")
        else:
            if (action, choice) not in self.owned:
                return denied("not_editable")
            params = {field: choice}

        name = params[field]
        key = name if is_shelf else hobby.key(name)
        path, raw, original, before = _snapshot(folder, is_shelf)
        if is_shelf and key in shelf.BUILTIN:
            return denied("not_editable")
        if adding:
            if key in before:
                return denied("already_present")
            if not is_shelf and len(before) >= hobby.TOPICS_MAX:
                return denied("full")
        elif before.get(key) != self.owned[action, choice]:
            return denied("changed")

        self.attempted = True
        # The relay's .stdio.lock covers the entire operation. Use a second lock
        # compatible with independent upstream writers only during publication.
        with TemporaryDirectory(dir=folder, prefix=".catalog-") as tmp:
            stage = Path(tmp)
            if raw is not None:
                (stage / path.name).write_bytes(raw)
            receipt = await exchange(stage, action, params)
            if receipt.get(field) != name or receipt.get("ok") is not True:
                return denied("unverified")
            staged = _snapshot(stage, is_shelf)[3]
            expected = set(before) | {key} if adding else set(before) - {key}
            if set(staged) != expected:
                return denied("unverified")
            if adding:
                item = staged[key]
                if item.get("picked_by") != OWNER:
                    return denied("unverified")
                if is_shelf and (
                    item["url"] != receipt.get("feed_url") or not item["url"].startswith("https://")
                ):
                    return denied("unverified")
                before[key] = item
            else:
                del before[key]
            # Merge precisely one change, preserving even unrecognized metadata
            # on the other records rather than replacing them with normalized copies.
            if not is_shelf:
                original["topics"] = list(before.values())
            with (folder / ("." + path.stem + ".lock")).open("a+b") as handle:
                if not shelf._try_flock(handle):
                    return denied("busy")
                try:
                    if not await authorized():
                        return denied("expired")
                    if _source_bytes(path) != raw:
                        return denied("changed")
                    shelf.atomic_write_json(path, original)
                finally:
                    shelf._unflock(handle)
        return {"status": "success", "ok": True, "action": action, field: name, "saved": True}

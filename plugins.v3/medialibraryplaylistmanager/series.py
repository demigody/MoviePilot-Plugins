"""
按电影库已有的 TMDB 电影编号查询系列归属。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import defaultdict

from .emby import EmbyAPIError, EmbyClient


class UnsafeSeries(Exception):
    """
    仅携带可向管理员展示的固定诊断。
    """


def require(condition, message="媒体库响应不完整或身份冲突，已停止"):
    """
    无法证明前置条件时停止。
    """
    if not condition:
        raise UnsafeSeries(message)


def identifier(value):
    """
    限定为单个正整数编号，禁止组合查询参数。
    """
    require(isinstance(value, (str, int)) and re.fullmatch(r"[1-9][0-9]{0,18}", str(value)))
    return str(value)


def fingerprint(value):
    """
    为预览和绑定生成稳定摘要，避免持久化文件路径。
    """
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def options(payload):
    """
    校验管理员选择。接管授权只供单次应用使用。

    :param payload: 预览参数
    :return: 规范化的扫描范围
    """
    server = payload.get("server_id")
    libraries = payload.get("library_ids")
    limit = payload.get("series_ids", [])
    adopt = payload.get("adopt", {})
    auto = payload.get("automatic", False)
    trial = payload.get("trial", False)
    require(isinstance(server, str) and server.strip() and isinstance(libraries, list) and libraries
            and isinstance(limit, list) and isinstance(adopt, dict) and isinstance(auto, bool) and isinstance(trial, bool),
            "请选择服务器和电影库，并检查系列与接管编号")
    result = dict(server_id=server, library_ids=sorted({identifier(i) for i in libraries}),
                  series_ids=sorted({identifier(i) for i in limit}), automatic=auto,
                  adopt={identifier(k): identifier(v) for k, v in adopt.items()})
    require(len(set(result["adopt"].values())) == len(adopt)
            and (not limit or set(adopt).issubset(result["series_ids"])), "接管目标重复或超出范围")
    if trial:
        require(len(result["series_ids"]) == 1 and not auto, "试迁需指定一个系列并关闭入库维护")
        result["trial"] = True
    return result


def provider(row):
    """
    拒绝矛盾或损坏的外部编号，空映射只表示尚无绑定。
    """
    ids = row.get("ProviderIds")
    require(isinstance(ids, dict))
    values = {identifier(v) for k, v in ids.items() if k.casefold() in {"tmdb", "tmdbid"}}
    require(len(values) <= 1)
    return next(iter(values), "")


def title(value):
    """
    比较合集名称时忽略标点、大小写及全半角差异。
    """
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def unlocked(row):
    """
    锁定状态必须明确，字段锁也受保护。
    """
    return row.get("LockData") is False and row.get("LockedFields") == []


class Scan:
    """
    一次扫描独享 TMDB 读取结果。每次应用重新构造，绝不跨预览复用归属。
    """

    def __init__(self, plugin, selection):
        """
        固定服务器、用户、配置和电影库范围。
        """
        self.plugin, self.selection = plugin, selection
        self.server = selection["server_id"]
        self.deadline = time.monotonic() + 1800
        conf = plugin._server_configs().get(self.server)
        require(conf and conf.get("enabled", True) and conf.get("kind") == "emby", "请选择已启用的 Emby 服务器")
        self.client = plugin._client(self.server)
        require(type(self.client) is EmbyClient and self.client.user_id, "仅支持明确的 Emby 用户")
        self.connection = fingerprint(conf)
        self.machine = self.server_identity()
        self.scope = fingerprint([self.machine, self.server, self.client.user_id, selection["library_ids"]])
        self.details, self.movies = {}, {}
        self.other_remotes = set()
        self.skipped = []

    def check(self):
        """
        在外部调用之间检查停止信号和扫描时限。
        """
        require(not self.plugin._stop.is_set() and time.monotonic() < self.deadline, "扫描超时或插件已停止")

    def server_identity(self):
        """
        核实服务器真实身份与库类型，防止失效的库编号退回全库。
        """
        self.check()
        raw = self.client._request("GET", "System/Info")
        require(isinstance(raw, dict) and isinstance(raw.get("Id"), str) and raw["Id"])
        libraries = {item["id"] for item in self.client.list_libraries() if item["collection_type"] == "movies"}
        require(libraries.issuperset(self.selection["library_ids"]), "库已失效或不是电影库")
        return raw["Id"]

    def guard(self):
        """
        写入前再次确认选择和服务器未改变。
        """
        require(self.plugin.get_state() and self.server_identity() == self.machine
                and fingerprint(self.plugin._server_configs().get(self.server)) == self.connection,
                "服务器或插件状态已变化，请重新预览")

    def rows(self, **params):
        """
        不按用户或媒体类型隐藏合集中的未知成员，分页重复即拒绝。
        """
        self.check()
        items = self.client._paged_raw("Items", {
            "GroupItemsIntoCollections": "false", "Recursive": "true",
            "Fields": "ProviderIds,DateCreated,Settings",
            **params}, deadline=self.deadline)
        result = {}
        for item in items:
            key = identifier(item.get("Id"))
            require(key not in result and item.get("ServerId", self.machine) == self.machine)
            result[key] = item
        return result

    def detail(self, key, kind):
        """
        读取类型和编号均匹配的对象详情。
        """
        self.check()
        item = self.client._request("GET", f"Users/{self.client._id(self.client.user_id)}/Items/{identifier(key)}")
        require(isinstance(item, dict) and item.get("Type") == kind and identifier(item.get("Id")) == key
                and item.get("ServerId", self.machine) == self.machine)
        return item

    def catalog(self):
        """
        全目录检查系列编号和名称冲突。
        """
        result = {}
        for key, row in self.rows(IncludeItemTypes="BoxSet").items():
            require(row.get("Type") == "BoxSet" and isinstance(row.get("Name"), str) and row["Name"].strip())
            result[key] = [row["Name"], provider(row)]
        return result

    def snapshot(self, key):
        """
        记录实际合集身份和完整成员映射，不对混合内容做过滤。
        """
        box = self.detail(key, "BoxSet")
        require(unlocked(box) and box.get("Name"), "合集锁定或名称缺失")
        rows = self.rows(ParentId=key, Recursive="false")
        require(box.get("ChildCount", len(rows)) == len(rows), "合集成员数不一致")
        members = {}
        for mid, row in rows.items():
            require(row.get("Type") == "Movie" and provider(row)
                    and row.get("LockData", False) is False and not row.get("LockedFields"), "含锁定、非电影或未知成员")
            members[mid] = provider(row)
        return dict(remote_id=key, created=box.get("DateCreated"), name=box["Name"],
                    provider=provider(box), members=members)

    def film(self, row):
        """
        同一轮中每个电影编号只查一次，区分无系列和查询失败。
        """
        number = provider(row)
        require(number, "缺少 TMDB 电影编号")
        require(not row.get("LockData") and not row.get("LockedFields"), "电影已锁定")
        if number not in self.details:
            self.check()

            def lookup():
                """查询当前电影，沿用宿主调用的并发上限。"""
                return self.plugin._host.movie_detail(int(number))

            result = self.plugin._calls.call(lookup, provider="series", timeout=30)
            if result.get("status") == "cooldown":
                # 冷却时本条尚未发出。等待上一条的冷却结束，不重试失败的电影。
                self.plugin._stop.wait(result["retry_after"])
                self.check()
                result = self.plugin._calls.call(lookup, provider="series", timeout=30)
            self.details[number] = result.get("value") if result.get("success") else None
        info = self.details[number]
        require(isinstance(info, dict) and info.get("id") == int(number)
                and "belongs_to_collection" in info, "无法查询电影的系列归属")
        series = info["belongs_to_collection"]
        if series is None:
            return dict(tmdb_id=number, series="", name="")
        require(isinstance(series, dict), "系列信息不完整")
        name = series.get("name")
        return dict(tmdb_id=number, series=identifier(series.get("id")),
                    name=name.strip() if isinstance(name, str) else "")

    def inventory(self):
        """
        仅枚举选定电影库。拒绝重复条目和类型错误。
        """
        result = {}
        for library in self.selection["library_ids"]:
            rows = self.rows(ParentId=library, IncludeItemTypes="Movie")
            require(not result.keys() & rows.keys() and all(r.get("Type") == "Movie" for r in rows.values()))
            result.update(rows)
        return result

    def plan(self, bindings, events=None):
        """
        统一按电影编号查询归属，入库事件只生成受影响系列的计划。

        :param bindings: 当前范围的已授权合集
        :param events: 入库的电影编号集合
        :return: 差异、保护原因与证据摘要
        """
        rows = self.inventory()
        catalog = self.catalog()
        requested = set(self.selection["series_ids"])
        groups = defaultdict(dict)
        seen, affected = set(), set()
        for key, row in sorted(rows.items()):
            try:
                movie = self.film(row)
            except UnsafeSeries as exc:
                self.skipped.append(dict(item=key, reason=str(exc)))
                continue
            self.movies[key] = movie
            seen.add(movie["tmdb_id"])
            cid = movie["series"]
            if cid:
                groups[cid][key] = movie
                if events and movie["tmdb_id"] in events:
                    affected.add(cid)
        targets = requested or (set(groups) | set(bindings))
        if events:
            affected.update(cid for cid, binding in bindings.items()
                            if events.intersection(binding["members"].values()))
            targets = targets & affected
        changes = []
        for cid in sorted(targets):
            group = groups.get(cid, {})
            try:
                require(len({r["tmdb_id"] for r in group.values()}) >= 2, "不足两个不同的 TMDB 电影编号")
                binding = bindings.get(cid)
                remote = binding["remote_id"] if binding else self.selection["adopt"].get(cid)
                name = next((r["name"] for r in group.values() if r["name"]), "")
                if remote:
                    require(not any(other != cid and b["remote_id"] == remote
                                    for other, b in bindings.items()), "远端合集存在重复绑定")
                    name = name or catalog.get(remote, [""])[0]
                require(name, "缺少合集名称")
                changes.append(self.change(cid, name, group, binding, catalog))
            except UnsafeSeries as exc:
                self.skipped.append(dict(series=cid, reason=str(exc)))
        selected = [r for r in self.movies.values() if not requested or r["series"] in requested]
        coverage = dict(total=len(rows), outside=len(self.movies) - len(selected), confirmed=len(selected),
                        distinct=len({r["tmdb_id"] for r in selected}), unconfirmed=len(rows) - len(self.movies))
        return dict(changes=changes, coverage=coverage, skipped=self.skipped,
                    pending=sorted((events or set()) - seen),
                    evidence=fingerprint([self.connection, self.scope, catalog, self.movies, bindings]))

    def change(self, cid, name, group, binding, catalog):
        """
        同一服务和库按远端编号与系列编号维护，保留用户自行增删的成员。

        :return: 包含添加、移除和完整前后成员的单系列计划
        """
        adopt = self.selection["adopt"].get(cid)
        remote = binding["remote_id"] if binding else adopt
        require(not adopt or not binding or remote == adopt, "已绑定其他合集")
        require(remote not in self.other_remotes, "远端合集已由另一范围管理")
        require(remote or len({m["tmdb_id"] for m in group.values()}) <= 100, "新系列超过单次创建上限")
        conflicts = [k for k, (n, p) in catalog.items()
                     if k != remote and (p == cid or (not binding and title(n) == title(name)))]
        require(not conflicts, "同名或同系列未接管，远端编号 " + ", ".join(conflicts))
        before = None
        if remote:
            require(remote in catalog, "绑定目标已失效")
            require(not any(target.server_id == self.server and target.collection.remote_id == remote
                            for item in self.plugin._lists for target in item.targets), "已由片单管理")
            before = self.snapshot(remote)
            require([before["name"], before["provider"]] == catalog[remote], "目录与详情冲突")
            current = before["members"]
            require(current and all(key in self.movies and self.movies[key]["tmdb_id"] == number
                                    for key, number in current.items()), "存在未知、锁定或库外成员")
            if binding:
                require(all(key in group or number != binding["members"].get(key)
                            or self.movies[key]["series"] for key, number in current.items()),
                        "未确认原成员的新系列，保留已有合集")
                require(binding.get("machine") == fingerprint(self.machine)
                        and before["provider"] in ("", cid) and binding.get("provider", "") in ("", cid),
                        "服务器或系列编号冲突")
                require(set(current) == set(binding["members"]), "合集成员曾被手工修改")
            else:
                require(before["provider"] == cid and current.keys() <= group.keys(),
                        "接管需匹配系列编号且所有成员均已确认属于该系列")
        current = before["members"] if before else {}
        chosen = {}
        for key in sorted(group, key=lambda k: (k not in current, int(k))):
            chosen.setdefault(group[key]["tmdb_id"], key)
        after = {key: number for number, key in chosen.items()}
        add, remove = sorted(after.keys() - current.keys()), sorted(current.keys() - after.keys())
        action = "create" if not remote else "adopt" if not binding else "update"
        if binding and not add and not remove and current == binding["members"]:
            action = "unchanged"
        return dict(series=cid, name=name, action=action, before=before, after=after, add=add, remove=remove)

    def verify_movies(self, change):
        """
        写前按当前库范围复核全部涉及电影，避免跨库移动、编号复用或加锁。
        """
        inventory = self.inventory()
        keys = set(change["after"]) | set(change["remove"])
        for key in keys:
            require(key in inventory and self.movies[key] == self.film(inventory[key]),
                    "电影已变化，请重新预览")

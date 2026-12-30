"""
系列维护独立存储、单次预览及可读回的成员写入。没有订阅或下载入口。
"""
from __future__ import annotations

import copy
import time
from contextlib import contextmanager
from uuid import uuid4

from .emby import EmbyAPIError
from .series import Scan, UnsafeSeries, fingerprint, identifier, options, require, title

STORE = "tmdb_series_v1"


@contextmanager
def exclusive(plugin):
    """
    同一数据目录的插件进程互斥。文件描述符关闭即释放，崩溃后仍检查未决记录。
    """
    with (plugin.get_data_path("MediaLibraryPlaylistManager") / "series.lock").open("a+b") as handle:
        try:
            try:
                import msvcrt
            except ImportError:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise UnsafeSeries("另一个系列任务正在执行") from error
        yield


def read_state(plugin):
    """
    读取独立状态，损坏时不以空绑定替代。
    """
    value = plugin.get_data(STORE)
    if value is None:
        return dict(bindings={}, automatic=None, pending=None, snapshots=[])
    require(isinstance(value, dict) and isinstance(value.get("bindings"), dict)
            and isinstance(value.get("snapshots"), list) and "pending" in value and "automatic" in value,
            "系列记录异常，请检查备份")
    return copy.deepcopy(value)


def save(plugin, state):
    """
    快照和绑定必须成功落盘并可读回。
    """
    plugin.save_data(STORE, copy.deepcopy(state))
    require(plugin.get_data(STORE) == state, "系列状态保存未通过读回校验")


def move(scan, before, target, progress):
    """
    先增后减。每次调用前后都要求完整快照与预期一致。

    :param scan: 本次已核验的作用域
    :param before: 写前完整快照
    :param target: 目标成员映射
    :param progress: 只记录已读回成功的中间状态
    """
    current = before
    remote = current["remote_id"]
    for adding, method in ((True, scan.client.add_collection_items), (False, scan.client.remove_collection_items)):
        source = current["members"]
        keys = sorted(target.keys() - source.keys() if adding else source.keys() - target.keys())
        for start in range(0, len(keys), 50):
            batch = keys[start:start + 50]
            members = dict(current["members"])
            for key in batch:
                if adding:
                    members[key] = target[key]
                else:
                    del members[key]
            expected = {**current, "members": members}
            scan.guard()
            require(scan.snapshot(remote) == current, "检测到并发修改")
            scan.check()
            method(remote, batch)
            require(scan.snapshot(remote) == expected, "写后读回不一致")
            current = expected
            progress.append(current)
    require(current["members"] == target and scan.snapshot(remote) == current, "最终成员不一致")
    return current


def apply_one(scan, state, change):
    """
    单个系列为恢复边界。只有已读回且未发生外部变动的已有合集才自动补偿。
    """
    plugin = scan.plugin
    cid, before = change["series"], change["before"]
    scan.verify_movies(change)
    scan.guard()
    catalog = scan.catalog()
    remote = before["remote_id"] if before else None
    managed = cid in state["bindings"].get(scan.scope, {})
    require(not any(key != remote and (number == cid or (not managed and title(name) == title(change["name"])))
                    for key, (name, number) in catalog.items()), "发现同名或同系列对象，已停止")
    if remote:
        require(remote in catalog and scan.snapshot(remote) == before, "合集已变化，已停止")
    record = dict(id=uuid4().hex, scope=scan.scope, series=cid, name=change["name"], before=before, target=change["after"],
                  selection={**scan.selection, "adopt": {}, "automatic": False})
    state["pending"] = record
    save(plugin, state)
    progress = []
    try:
        scan.guard()
        if before:
            final = move(scan, before, change["after"], progress)
        else:
            remote = identifier(scan.client.create_collection(change["name"], sorted(change["after"])))
            require(remote not in catalog, "新建返回已有编号")
            record["created_id"] = remote
            save(plugin, state)
            final = scan.snapshot(remote)
            require(final["name"] == change["name"] and final["provider"] in ("", cid)
                    and final["members"] == change["after"], "新建结果需人工核对")
            matching = [k for k, (n, p) in scan.catalog().items() if p == cid or title(n) == title(final["name"])]
            require(matching == [remote], "新建后目录存在冲突")
        scan.guard()
        bindings = state["bindings"].setdefault(scan.scope, {})
        record.update(after=final, previous=bindings.get(cid))
        bindings[cid] = {**final, "machine": fingerprint(scan.machine)}
        state["snapshots"] = (state["snapshots"] + [record])[-100:]
        state["pending"] = None
        save(plugin, state)
        return record["id"]
    except Exception as error:
        # 写超时可能仍在服务端执行。不能把一次读到原值当作未执行的证明。
        persisted = read_state(plugin)
        rejected = isinstance(error, EmbyAPIError) and getattr(error, "status", None) in (400, 401, 403, 422)
        if before and progress and rejected and persisted.get("pending") == record:
            scan.verify_movies(change)
            if scan.snapshot(remote) == progress[-1]:
                move(scan, progress[-1], before["members"], [])
                persisted["pending"] = None
                save(plugin, persisted)
                raise UnsafeSeries("写入中断，已回滚并读回原成员") from error
        raise UnsafeSeries("写入结果不确定，请停止自动维护并核对快照，禁止盲目重试") from error


def rollback(plugin, state, snapshot_id):
    """
    在完整写后状态仍匹配时撤销最近一次已有合集变更，不删除合集或媒体。
    """
    require(state["snapshots"] and state["snapshots"][-1]["id"] == snapshot_id, "请按倒序核对快照")
    record = state["snapshots"][-1]
    scan = Scan(plugin, record["selection"])
    after, before = record["after"], record["before"]
    require(not state["automatic"] and scan.scope == record["scope"], "请先停止自动维护并核对服务器")
    require(scan.snapshot(after["remote_id"]) == after, "当前成员与快照不同，拒绝覆盖")
    require(not any(t.server_id == scan.server and t.collection.remote_id == after["remote_id"]
                    for item in plugin._lists for t in item.targets), "已由片单管理")
    if not before:
        del state["bindings"][scan.scope][record["series"]]
        state["snapshots"].pop()
        save(plugin, state)
        return dict(released=after["remote_id"])
    inventory = scan.inventory()
    for key, number in (before["members"] | after["members"]).items():
        require(key in inventory and scan.film(inventory[key])["tmdb_id"] == number, "电影已变化，不能恢复")
    state["pending"] = dict(record, before=after, target=before["members"])
    save(plugin, state)
    move(scan, after, before["members"], [])
    bindings = state["bindings"][scan.scope]
    if record["previous"]:
        bindings[record["series"]] = record["previous"]
    else:
        del bindings[record["series"]]
    state["snapshots"].pop()
    state["pending"] = None
    save(plugin, state)
    return dict(restored=snapshot_id)


def reconcile(plugin, state, pending_id):
    """
    管理员确认已手动恢复且不存在在途写入后，仅核验原状并解除暂停。
    """
    pending = state["pending"]
    require(not state["automatic"] and pending and pending["id"] == pending_id, "请先停用并核对待处理编号")
    scan = Scan(plugin, pending["selection"])
    require(scan.scope == pending["scope"], "服务器身份变化")
    if before := pending["before"]:
        require(scan.snapshot(before["remote_id"]) == before, "原成员和身份尚未完全恢复")
    else:
        require(not any(key == pending.get("created_id") or cid == pending["series"]
                        or title(name) == title(pending["name"]) for key, (name, cid) in scan.catalog().items()),
                "目录中仍有疑似新建对象，请人工核对")
    state["pending"] = None
    save(plugin, state)
    return dict(reconciled=pending_id)


def blocked_reason(selection, plan, state):
    """
    没有有效覆盖时不签发令牌。试迁只允许增补一个已有合集，重跑可为不变。
    """
    if state["pending"]:
        return "存在待核对写入"
    coverage = plan["coverage"]
    if not coverage["confirmed"]:
        if coverage["unconfirmed"]:
            return "无法判断系列差异，请检查电影编号及查询结果"
        return "所选范围内没有电影，请检查电影库或系列编号"
    if selection.get("trial"):
        if state["automatic"]:
            return "试迁前请先停止入库维护"
        changes = plan["changes"]
        if len(changes) != 1 or changes[0]["action"] == "create" or changes[0]["remove"]:
            return "试迁只能增补一个已有合集，新建无法完整撤销，移除成员也不在试迁范围内"
        if changes[0]["action"] == "adopt" and not changes[0]["add"]:
            return "试迁没有可增补的成员，不单独接管"
    return ""


class SeriesSync:
    """
    片单发布锁内的系列任务。预览仅在当前插件生命周期内有效。
    """

    def __init__(self, plugin):
        """
        预览和事件开关均按插件实例隔离。
        """
        self.plugin = plugin
        self.preview = None
        self.automatic = bool(read_state(plugin)["automatic"])

    def status(self):
        """
        提供脱离片单配置的授权范围、快照和未决写入。
        """
        state = read_state(self.plugin)
        active = state["automatic"]
        return dict(automatic={"selection": active["selection"]} if active else None, pending=state["pending"], snapshots=state["snapshots"])

    def run(self, payload, events=None):
        """
        串行处理预览、应用、停用、回滚或入库事件。

        :param payload: 管理操作
        :param events: 仅由入库批处理传入的电影编号
        :return: 计划或执行结果
        """
        with exclusive(self.plugin):
            state = read_state(self.plugin)
            action = payload.get("action")
            if action == "disable":
                self.preview = None
                state["automatic"] = None
                save(self.plugin, state)
                self.automatic = False
                return dict(disabled=True)
            if action == "reconcile":
                self.preview = None
                return reconcile(self.plugin, state, payload.get("pending_id"))
            if action == "rollback":
                require(not state["pending"], "存在待核对写入")
                return rollback(self.plugin, state, payload.get("snapshot_id"))
            if action != "preview":
                require(not state["pending"], "存在待核对写入，禁止继续")
            if events:
                active = state["automatic"]
                require(active and self.plugin.get_state(), "自动维护已关闭")
                selection = options(active["selection"])
            elif action == "preview":
                self.preview = None
                selection = options(payload)
            else:
                previous, self.preview = self.preview, None
                require(action == "apply" and previous and previous["token"] == payload.get("token")
                        and time.monotonic() < previous["expires"], "预览失效，请重新预览")
                selection = previous["selection"]
            scan = Scan(self.plugin, selection)
            if events:
                require(scan.scope == active["scope"] and scan.connection == active["connection"], "服务器已变化")
            scan.other_remotes = {b["remote_id"] for scope, group in state["bindings"].items()
                                  for b in group.values() if scope != scan.scope
                                  and b["machine"] == fingerprint(scan.machine)}
            plan = scan.plan(state["bindings"].get(scan.scope, {}), events)
            digest = fingerprint([selection, plan, state])
            if action == "preview":
                reason = blocked_reason(selection, plan, state)
                token = None if reason else uuid4().hex
                if token:
                    self.preview = dict(token=token, selection=selection, digest=digest, expires=time.monotonic() + 900)
                return dict(**plan, token=token, selection=selection, blocked=bool(reason), blocked_reason=reason)
            if not events:
                require(digest == previous["digest"] and time.monotonic() < previous["expires"],
                        "预览已变化或过期，请重新预览")
            scan.guard()
            applied = []
            for change in plan["changes"]:
                if change["action"] != "unchanged":
                    applied.append(apply_one(scan, state, change))
            if not events and selection["automatic"]:
                active = dict(selection={**selection, "adopt": {}}, scope=scan.scope, connection=scan.connection)
                if active != state["automatic"]:
                    state["automatic"] = active
                    save(self.plugin, state)
                self.automatic = True
            return dict(**plan, applied=applied)

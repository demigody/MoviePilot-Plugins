"""
合成的 Emby 分页、元数据和故障，禁止实际网络与订阅。
"""
import copy
import logging
import time
from pathlib import Path

import pytest

from app.plugins.medialibraryplaylistmanager import MediaLibraryPlaylistManager
from app.plugins.medialibraryplaylistmanager.emby import EmbyAPIError, EmbyClient
from app.plugins.medialibraryplaylistmanager.host import Host
from app.plugins.medialibraryplaylistmanager.series import UnsafeSeries
from app.plugins.medialibraryplaylistmanager.series_sync import STORE, exclusive
from app.runtime.extensions.plugin.loader import PluginLoader
from app.sdk.plugin.base import _PluginBase


def movie(key, number):
    """
    合成只有已刮削编号的电影条目。
    """
    return dict(Type="Movie", Id=key, ProviderIds={"Tmdb": str(number)}, LockData=False, LockedFields=[])


class Server:
    """
    通过真实客户端的传输接口回放分页，保持服务端成员独立。
    """

    def __init__(self):
        """
        初始为两部电影、一个版本和一部独立电影。
        """
        self.movies = {"1": movie("1", 11), "2": movie("2", 12), "3": movie("3", 11), "4": movie("4", 44)}
        self.boxes, self.members, self.writes = {}, {}, []
        self.calls, self.details = [], []
        self.failure = None
        self.machine = "synthetic"

    def box(self, members, number="91", name="系列甲"):
        """
        建立已有合集或空外部编号的手工合集。
        """
        self.boxes["9"] = dict(Id="9", Type="BoxSet", Name=name, LockData=False, LockedFields=[],
                               DateCreated="2020-01-01", ProviderIds={"Tmdb": number} if number else {})
        self.members["9"] = list(members)

    def movie_detail(self, number):
        """
        电影 44 无系列，其他属同一测试系列。
        """
        self.details.append(number)
        return dict(id=number,
                    belongs_to_collection=None if number == 44 else dict(id=91, name="系列甲"))

    def request(self, method, path, params, **_kwargs):
        """
        严格限定允许的读写操作，所有变更仅施加到内存。
        """
        self.calls.append((method, path, params))
        if method != "GET":
            self.writes.append((method, path, params))
            ids = params["Ids"].split(",")
            if path == "emby/Collections":
                assert not self.boxes
                self.box(ids, "", params["Name"])
                if self.failure == "timeout":
                    raise TimeoutError
                return {"Id": "9"}
            assert path == "emby/Collections/9/Items"
            if method == "DELETE":
                if self.failure == "delete":
                    self.failure = None
                    raise EmbyAPIError("拒绝写入", status=403)
                for key in ids:
                    self.members["9"].remove(key)
            else:
                self.members["9"].extend(ids)
                if self.failure == "race":
                    self.members["9"].append("4")
            return {}
        if path == "emby/System/Info":
            return {"Id": self.machine}
        if path.startswith("emby/Users/u/Items/"):
            key = path.split("/")[-1]
            return copy.deepcopy((self.movies | self.boxes)[key])
        if path == "emby/Library/VirtualFolders/Query":
            values = [dict(ItemId="7", CollectionType="movies"), dict(ItemId="8", CollectionType="tvshows")]
        elif path == "emby/Items" and params.get("IncludeItemTypes") == "BoxSet":
            values = list(self.boxes.values())
        elif path == "emby/Items" and params["ParentId"] == "7":
            values = list(self.movies.values())
        else:
            assert path == "emby/Items" and params["ParentId"] == "9" and "IncludeItemTypes" not in params
            values = [self.movies[key] for key in self.members["9"]]
        start = params["StartIndex"]
        page = copy.deepcopy(values[start:start + params["Limit"]])
        return dict(Items=page, TotalRecordCount=len(values), StartIndex=start)


@pytest.fixture
def setup(tmp_path):
    """
    使用本地临时锁目录及合成传输，不调用任何真实服务。
    """
    plugin = MediaLibraryPlaylistManager()
    plugin.init_plugin({"enabled": True})
    plugin.get_data_path = lambda *_args: tmp_path
    server = Server()
    plugin._host = server
    plugin._server_configs = lambda: {"test": dict(kind="emby")}
    plugin._clients["test"] = EmbyClient("http://example.invalid", "dummy", "u", server, page_size=2)
    yield plugin, server
    plugin.stop_service()


def preview(plugin, **params):
    """
    通过真实预览入口建立一次性授权。
    """
    return plugin._series.run(dict(action="preview", server_id="test", library_ids=["7"]) | params)


def apply(plugin, result):
    """
    应用服务端保存的计划，不发送客户端成员。
    """
    return plugin._series.run(dict(action="apply", token=result["token"]))


def test_create_incremental_repeat_and_replay(setup):
    """
    两部不同电影建一个合集，重复事件不产生新的远端写入。
    """
    plugin, server = setup
    plan = preview(plugin, automatic=True)
    assert plan["changes"][0]["add"] == ["1", "2"]
    assert not server.writes and ".mkv" not in str(plan)
    apply(plugin, plan)
    with pytest.raises(UnsafeSeries):
        apply(plugin, plan)
    assert len(server.writes) == 1
    assert not apply(plugin, preview(plugin))["applied"]
    server.movies["5"] = movie("5", 13)
    server.details.clear()
    for _ in range(2):
        result = plugin._series_attempt({"13"}, None, True)
        assert result["results"][0]["success"]
    assert server.details.count(11) == 2
    assert server.members["9"] == ["1", "2", "5"] and len(server.writes) == 2
    assert plugin._series_attempt({"88"}, None, True)["retry"]
    assert plugin._lists == [] and plugin._subscriptions == {}
    assert plugin.get_data(STORE)["automatic"]["selection"]["adopt"] == {}


def test_exact_takeover_dedupe_and_revert(setup):
    """
    无授权阻止同名接管。明确授权后保留一版，回滚恢复原成员。
    """
    plugin, server = setup
    server.box(["3", "1"])
    assert not preview(plugin)["changes"]
    assert not preview(plugin, adopt={"91": "8"})["changes"]
    plan = preview(plugin, adopt={"91": "9"})
    change = plan["changes"][0]
    assert change["action"] == "adopt" and change["remove"] == ["3"] and change["add"] == ["2"]
    snapshot = apply(plugin, plan)["applied"][0]
    assert server.members["9"] == ["1", "2"]
    plugin._series.run(dict(action="rollback", snapshot_id=snapshot))
    assert sorted(server.members["9"]) == ["1", "3"]
    assert not preview(plugin)["changes"]


def test_only_correct_verified_managed_member(setup):
    """
    原条目重新确认成系列外电影时才允许纠正。手工增项阻止接管。
    """
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["2"] = movie("2", 44)
    server.movies["5"] = movie("5", 13)
    plan = preview(plugin)
    assert plan["changes"][0]["remove"] == ["2"]
    apply(plugin, plan)
    assert server.members["9"] == ["1", "5"]
    server.members["9"].append("4")
    assert not preview(plugin)["changes"]


@pytest.mark.parametrize("case", ["missing", "locked", "conflict", "no_details", "bad_series", "wrong_id"])
def test_missing_or_conflicting_movie_id_is_skipped(setup, case):
    """单片多版本、查询失败和缺失编号不凑数。"""
    plugin, server = setup
    item = server.movies["2"]
    if case == "missing":
        item["ProviderIds"] = {}
    elif case == "locked":
        item["LockData"] = True
    elif case == "conflict":
        item["ProviderIds"]["TmdbId"] = "13"
    else:
        original = server.movie_detail
        broken = {"no_details": {}, "bad_series": dict(id=12, belongs_to_collection={}),
                  "wrong_id": original(13)}
        server.movie_detail = lambda n: original(n) if n != 12 else broken[case]
    plan = preview(plugin)
    assert not plan["changes"] and plan["skipped"] and not server.writes


@pytest.mark.parametrize("case", ["unknown", "mixed", "manual", "lock", "field", "no_lock", "wrong", "partial"])
def test_protect_existing(setup, case):
    """
    即使提供远端编号也不能覆盖不可靠的对象。
    """
    plugin, server = setup
    server.box(["1"])
    box = server.boxes["9"]
    if case in ("unknown", "mixed", "manual"):
        server.members["9"].append("4")
        server.movies["4"].update({"unknown": dict(ProviderIds={}), "mixed": dict(Type="Series"),
                                   "manual": {}}[case])
        if case == "mixed":
            server.movies["4"] = movie("4", 44)
            original = server.request

            def mixed(method, path, params, **kwargs):
                """
                模拟仅存在于合集中的电视剧。
                """
                result = original(method, path, params, **kwargs)
                if params.get("ParentId") == "9":
                    result["Items"][1]["Type"] = "Series"
                return result
            server.request = mixed
    if case == "no_lock":
        del box["LockData"]
    box.update(dict(lock=dict(LockData=True), field=dict(LockedFields=["Name"]), wrong=dict(ProviderIds={}),
                    partial=dict(ChildCount=2)).get(case, {}))
    assert not preview(plugin, adopt={"91": "9"})["changes"] and not server.writes


@pytest.mark.parametrize("case", ["duplicate", "truncated", "offset", "total", "missing_total"])
def test_bad_paging_stops_before_write(setup, case):
    """
    对所有分页验证重复身份、起点、记录总数和完整性。
    """
    plugin, server = setup
    original = server.request

    def bad_page(method, path, params, **kwargs):
        """
        仅破坏第二页。
        """
        result = original(method, path, params, **kwargs)
        if params.get("ParentId") == "7" and params["StartIndex"]:
            if case == "duplicate":
                result["Items"][0] = server.movies["1"]
            if case == "missing_total":
                del result["TotalRecordCount"]
            result.update(dict(truncated=dict(Items=[]), offset=dict(StartIndex=0),
                               total=dict(TotalRecordCount=5)).get(case, {}))
        return result

    server.request = bad_page
    with pytest.raises((EmbyAPIError, UnsafeSeries)):
        preview(plugin)
    assert not server.writes


@pytest.mark.parametrize("case", ["expiry", "changed", "server", "save", "lock"])
def test_invalidate_or_contend(setup, case):
    """
    过期、变化、锁竞争及快照落盘失败都不能写入。
    """
    plugin, server = setup
    plan = preview(plugin)
    if case == "expiry":
        plugin._series.preview["expires"] = 0
    if case == "changed":
        server.movies["2"]["ProviderIds"] = {"Tmdb": "13"}
    if case == "server":
        server.machine = "replacement"
    if case == "save":
        plugin.save_data = lambda *_args: None
    if case == "lock":
        with exclusive(plugin), pytest.raises(UnsafeSeries):
            apply(plugin, plan)
    else:
        with pytest.raises(UnsafeSeries):
            apply(plugin, plan)
    assert not server.writes


def test_compensate_only_verified_progress(setup):
    """
    第一步成功，第二步未执行，撤销已确认的增项。
    """
    plugin, server = setup
    server.box(["1", "3"])
    server.failure = "delete"
    with pytest.raises(UnsafeSeries, match="已回滚"):
        apply(plugin, preview(plugin, adopt={"91": "9"}))
    assert server.members["9"] == ["1", "3"] and not plugin._series.status()["pending"]


@pytest.mark.parametrize("case", ["timeout", "race"])
def test_ambiguous_writes_freeze(setup, case):
    """
    创建超时或写后发生并发修改，不推测结果或覆盖其他写入。
    """
    plugin, server = setup
    if case == "race":
        server.box(["1"])
    server.failure = case
    with pytest.raises(UnsafeSeries, match="不确定"):
        apply(plugin, preview(plugin, adopt={"91": "9"} if case == "race" else {}))
    assert plugin._series.status()["pending"]
    with pytest.raises(UnsafeSeries):
        apply(plugin, preview(plugin))
    assert len(server.writes) == 1


def test_host_chain_and_plugin_loader(monkeypatch):
    """
    用真实宿主发现插件，并在模块边界替换 TMDB 调用。
    """
    from app.chain.tmdb import TmdbChain
    from app.schemas.types import MediaType

    root = Path(__file__).resolve().parents[3] / "plugins.v3"
    loader = PluginLoader(plugins_root=root, import_preparer=lambda **_kwargs: None,
                          import_scanner=lambda **_kwargs: None, log=logging.getLogger(__name__))
    assert loader.load("MediaLibraryPlaylistManager", [], lambda cls: issubclass(cls, _PluginBase)) == [
        MediaLibraryPlaylistManager]
    monkeypatch.setattr(TmdbChain, "run_module_strict", lambda _self, method, **kw:
                        {"media_type": kw["mtype"], "id": kw["tmdbid"]} if method == "tmdb_info" else None)
    assert Host.movie_detail(11) == {"media_type": MediaType.MOVIE, "id": 11}


def test_async_management_and_event_gate(setup):
    """
    关闭时事件无行为，开启后仅发送电影编号；API 任务和片单发布互斥。
    """
    plugin, server = setup
    calls = []
    plugin._series_batch.notify = lambda keys, _ids: calls.append(keys)
    event = dict(mediainfo=dict(tmdb_id=11, type="movie"))
    plugin.on_transfer_complete(event)
    assert not calls and not server.calls
    with plugin._publish_lock:
        assert plugin.api_series({"action": "preview"})["error_code"] == "busy"
    job = plugin.api_series(dict(action="preview", server_id="test", library_ids=["7"], automatic=True))
    for _ in range(200):
        status = plugin.api_job(job["job_id"])
        if status["status"] != "running":
            break
        time.sleep(.01)
    assert status["status"] == "success"
    apply(plugin, status["series"])
    plugin.on_transfer_complete(event)
    plugin.on_transfer_complete(dict(mediainfo=dict(tmdb_id=22, type="tv")))
    assert calls == [{"11"}]
    plugin._series.run(dict(action="disable"))
    plugin.on_transfer_complete(event)
    assert calls == [{"11"}]


def test_reconcile_requires_exact_restoration_and_scope(setup):
    """
    超时创建不可盲目清除，人工核验复原后允许重新预览。
    """
    plugin, server = setup
    server.failure = "timeout"
    with pytest.raises(UnsafeSeries):
        apply(plugin, preview(plugin))
    pending = plugin._series.status()["pending"]
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="reconcile", pending_id=pending["id"]))
    server.boxes.clear()
    server.members.clear()
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="reconcile", pending_id="wrong"))
    plugin._series.run(dict(action="reconcile", pending_id=pending["id"]))
    assert not plugin._series.status()["pending"] and len(server.writes) == 1


def test_release_preserves_created_box_and_legacy_settings(setup):
    """
    解除管理保留原对象，配置重载不升级自动权限。
    """
    plugin, server = setup
    old = copy.deepcopy(plugin._stored_config)
    snap = apply(plugin, preview(plugin, series_ids=["91"]))["applied"][0]
    plugin.init_plugin(old)
    plugin._clients["test"] = EmbyClient("http://example.invalid", "dummy", "u", server)
    assert not plugin._series.automatic and not apply(plugin, preview(plugin))["applied"]
    plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert not preview(plugin)["changes"] and server.members["9"] == ["1", "2"]
    assert plugin._stored_config == old and len(server.writes) == 1


def test_multiple_servers_and_invalid_selection(setup):
    """
    未选中的服务不应创建客户端，禁止切到其它协议或非电影库。
    """
    plugin, server = setup
    plugin._server_configs = lambda: {"test": dict(kind="emby"), "other": dict(kind="plex")}
    for bad in (dict(library_ids=[]), dict(library_ids=["8"]), dict(library_ids=["7,8"]),
                dict(server_id="other"), dict(automatic="false"), dict(adopt={"91": "9", "92": "9"})):
        with pytest.raises(UnsafeSeries):
            preview(plugin, **bad)
    assert list(plugin._clients) == ["test"] and not server.writes


def test_binding_survives_metadata_drift_and_provider_completion(setup):
    """旧绑定不依赖创建时间或显示名，空系列号可补全。"""
    plugin, server = setup
    apply(plugin, preview(plugin, automatic=True))
    server.boxes["9"].update(DateCreated="2024-02-01", Name="自定义合集", ProviderIds={"Tmdb": "91"})
    assert preview(plugin)["changes"][0]["action"] == "unchanged"
    server.movies["5"] = movie("5", 13)
    assert preview(plugin)["changes"][0]["add"] == ["5"]
    result = plugin._series.run({}, events={"13"})
    assert len(result["applied"]) == 1 and server.members["9"] == ["1", "2", "5"]
    assert server.boxes["9"]["Name"] == "自定义合集"
    del server.boxes["9"]["DateCreated"]
    assert not apply(plugin, preview(plugin))["applied"]


@pytest.mark.parametrize("case", ["provider", "missing", "duplicate", "manual"])
def test_bound_collection_conflict_stops_preview_and_increment(setup, case):
    """不替换真实冲突的远端合集，也不覆盖用户加入的成员。"""
    plugin, server = setup
    apply(plugin, preview(plugin, automatic=True))
    server.movies["5"] = movie("5", 13)
    if case == "provider":
        server.boxes["9"]["ProviderIds"] = {"Tmdb": "92"}
    elif case == "missing":
        server.boxes.clear()
    elif case == "duplicate":
        server.boxes["8"] = dict(server.boxes["9"], Id="8", ProviderIds={"Tmdb": "91"})
    else:
        server.members["9"].append("4")
    assert not preview(plugin)["changes"]
    assert not plugin._series.run({}, events={"13"})["applied"]
    assert len(server.writes) == 1


def test_missing_series_never_removes_bound_movie(setup):
    """无归属与查询失败都不能作为删除原成员的依据。"""
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["5"] = movie("5", 13)
    original = server.movie_detail
    server.movie_detail = lambda n: original(n) if n != 12 else original(n) | dict(belongs_to_collection=None)
    assert not preview(plugin)["changes"] and len(server.writes) == 1


def test_provider_failure_never_interpreted_as_removal(setup):
    """
    超时与冷却不能变成空成员差异，错误不向外暴露。
    """
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["5"] = movie("5", 13)
    original = server.movie_detail

    def unavailable(number):
        """
        仅让已纳管的一部电影查询失败。
        """
        if number == 12:
            raise TimeoutError("do-not-echo")
        return original(number)

    server.movie_detail = unavailable
    plugin._calls.cooldown = 0.05
    server.details.clear()
    plan = preview(plugin)
    assert plan["coverage"]["unconfirmed"] == 1
    assert server.details == [11, 44, 13]
    assert "do-not-echo" not in str(plan) and not plan["changes"]
    assert len(server.writes) == 1


def test_rollback_refuses_drift(setup):
    """
    恢复前若成员变化，拒绝覆盖新加入的电影。
    """
    plugin, server = setup
    server.box(["1"])
    snap = apply(plugin, preview(plugin, adopt={"91": "9"}))["applied"][0]
    server.members["9"].append("4")
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert len(server.writes) == 1


def test_group_uses_only_scraped_ids_and_queries_once(setup):
    """列表只给电影编号即可分组，重复版本复用查询。"""
    plugin, server = setup
    plan = preview(plugin, series_ids=["91"])
    assert plan["coverage"] == dict(total=4, outside=1, confirmed=3, distinct=2, unconfirmed=0)
    assert sorted(server.details) == [11, 12, 44]
    assert plan["changes"][0]["add"] == ["1", "2"]
    server.movies["2"]["ProviderIds"] = {}
    with pytest.raises(UnsafeSeries):
        apply(plugin, plan)
    assert not server.writes


def test_missing_all_ids_cannot_authorize_automation(setup):
    """缺少全部电影编号时不签发预览令牌。"""
    plugin, server = setup
    for row in server.movies.values():
        row["ProviderIds"] = {}
    plan = preview(plugin, automatic=True)
    assert plan["blocked"] and not plan["token"] and plan["coverage"]["unconfirmed"] == 4
    assert not server.details and not server.writes


def test_trial_allows_only_reversible_addition_and_replay(setup):
    """
    单组试迁只增补原合集，重复执行不写，撤销后恢复原成员和原授权。
    """
    plugin, server = setup
    server.box(["1"])
    args = dict(trial=True, series_ids=["91"], adopt={"91": "9"})
    plan = preview(plugin, **args)
    snap = apply(plugin, plan)["applied"][0]
    assert server.members["9"] == ["1", "2"] and not plugin._series.automatic
    assert not apply(plugin, preview(plugin, **args))["applied"]
    assert len(server.writes) == 1
    plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert server.members["9"] == ["1"] and len(server.writes) == 2
    assert not preview(plugin, series_ids=["91"])["changes"]


@pytest.mark.parametrize("members", [None, ["1", "3"], ["1", "2"]])
def test_trial_blocks_creation_removal_and_empty_takeover(setup, members):
    """
    缺少对象级安全删除保证，试迁禁止新建，也不移除既有成员或仅接管。
    """
    plugin, server = setup
    if members:
        server.box(members)
    plan = preview(plugin, trial=True, series_ids=["91"], adopt={"91": "9"} if members else {})
    assert plan["changes"] and plan["blocked"] and plan["token"] is None
    with pytest.raises(UnsafeSeries):
        apply(plugin, plan)
    for args in ({}, dict(series_ids=["91", "92"]), dict(series_ids=["91"], automatic=True)):
        with pytest.raises(UnsafeSeries):
            preview(plugin, trial=True, **args)
    assert not server.writes and not plugin._series.automatic


def test_series_id_groups_across_localized_labels(setup):
    """归属按系列编号聚合，缺少一个本地化名称不影响其余成员。"""
    plugin, server = setup
    original = server.movie_detail
    server.movie_detail = lambda n: original(n) if n != 11 else dict(id=n, belongs_to_collection={"id": 91})
    change, = preview(plugin)["changes"]
    assert change["after"] == {"1": "11", "2": "12"} and change["name"] == "系列甲"


def test_incremental_failure_does_not_remove_members(setup):
    """一部电影查询失败不能导致原成员被移除。"""
    plugin, server = setup
    apply(plugin, preview(plugin, automatic=True))
    server.movies["5"] = movie("5", 13)
    original = server.movie_detail
    server.movie_detail = lambda n: {} if n == 12 else original(n)
    assert not plugin._series.run({}, events={"13"})["applied"]
    assert server.members["9"] == ["1", "2"] and len(server.writes) == 1

"""留出样段取用核查：精确系数合并、中间项复用、旧版精确匹配、待核与只读性。"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from app.config import settings
from app.recipe import RecipeError, expand_feature_coefficients, parse_coefficient
from app.schemas import HeldOutUsageCheckIn


# --------------------------------------------------------------------------- #
# 构造场景
# --------------------------------------------------------------------------- #
def archive(client, depth=3):
    r = client.post("/archive", json={
        "hole_code": "ZK-CHK", "indicator_code": "Au", "total_depth_m": depth,
    })
    assert r.status_code == 201, r.text
    return r.json()


def add(client, seg_no, s, e, grade, kind="original"):
    r = client.post("/assays", json={
        "seg_no": seg_no, "start_cm": s, "end_cm": e,
        "grade": grade, "kind": kind,
    })
    assert r.status_code == 201, r.text
    return r.json()


def check(client, held_out, features, recipe):
    return client.post("/checks/held-out-usage", json={
        "held_out_seg_nos": held_out,
        "features": features,
        "recipe": recipe,
    })


def term(meter_no, version, weight):
    return {"meter_no": meter_no, "version": version, "weight": weight}


def ref(name, weight):
    return {"ref": name, "weight": weight}


def by_feature(body):
    return {r["feature"]: r for r in body["results"]}


# --------------------------------------------------------------------------- #
# 精确合并与“净系数为零不算取用”
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "weights",
    [
        ["1/3", "1/3", "-2/3"],
        [0.1, 0.2, -0.3],                # 浮点 0.1+0.2-0.3 != 0，精确解析后为 0
        ["0.25", "-0.25"],
        [1, -1],
        ["1e-3", "-0.001"],
    ],
)
def test_zero_net_coefficient_means_not_used(client, weights):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    recipe = [{"id": "f", "terms": [term(1, 1, w) for w in weights]}]
    r = check(client, ["S1"], ["f"], recipe)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "passed"
    assert body["results"][0]["status"] == "passed"
    assert body["results"][0]["hits"] == []
    assert body["results"][0]["excluded_zero_net"] == [
        {"meter_no": 1, "version": 1}
    ]
    assert body["summary"]["referenced_version_count"] == 0


def test_nonzero_residual_hits_with_net_coefficient(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    recipe = [{"id": "f", "terms": [
        term(1, 1, "2/3"), term(1, 1, "1/3"), term(1, 1, "-1/2"),
    ]}]
    r = check(client, ["S1"], ["f"], recipe)
    body = r.json()
    assert body["status"] == "hit"
    hit = body["results"][0]["hits"][0]
    assert hit == {
        "seg_no": "S1", "meter_no": 1, "version": 1, "coefficient": "1/2",
    }


def test_coefficient_parsing_is_exact_and_rejects_junk():
    assert parse_coefficient("1/3") * 3 == 1
    assert parse_coefficient(0.1) == parse_coefficient("0.1")
    assert parse_coefficient(0.1) + parse_coefficient(0.2) == parse_coefficient("0.3")
    for bad in [True, "abc", "1/0", float("nan"), float("inf"), None]:
        with pytest.raises(ValueError):
            parse_coefficient(bad)


# --------------------------------------------------------------------------- #
# 中间项复用：一次展开，系数按路径合成
# --------------------------------------------------------------------------- #
def test_intermediate_reuse_multiplies_coefficients(client):
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    add(client, "S2", 100, 200, 4.0)

    recipe = [
        {"id": "base", "terms": [
            term(1, 1, "1/2"), term(2, 1, "1/2"),
        ]},
        # 两个特征都引用同一个中间项，各自再乘不同权重
        {"id": "f1", "terms": [ref("base", 2)]},
        {"id": "f2", "terms": [ref("base", "1/2"), term(2, 1, "1/4")]},
    ]
    r = check(client, ["S1", "S2"], ["f1", "f2"], recipe)
    assert r.status_code == 200, r.text
    features = by_feature(r.json())

    assert features["f1"]["hits"] == [
        {"seg_no": "S1", "meter_no": 1, "version": 1, "coefficient": "1"},
        {"seg_no": "S2", "meter_no": 2, "version": 1, "coefficient": "1"},
    ]
    # f2: S1 系数 1/2*1/2=1/4；S2 系数 1/4 + 1/4 = 1/2
    assert [(h["seg_no"], h["coefficient"]) for h in features["f2"]["hits"]] == [
        ("S1", "1/4"), ("S2", "1/2"),
    ]


def test_net_zero_after_reuse_is_not_used(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    recipe = [
        {"id": "half", "terms": [term(1, 1, "1/2")]},
        {"id": "f", "terms": [ref("half", 1), term(1, 1, "-1/2")]},
    ]
    r = check(client, ["S1"], ["f"], recipe)
    assert r.json()["status"] == "passed"


def test_deep_shared_recipe_does_not_expand_every_path(client):
    """40 层、每层两次引用同一中间项 -> 路径数 2^40；必须仍能即时算完。"""
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    depth = 40
    recipe = [{"id": "d0", "terms": [term(1, 1, "1/2")]}]
    for i in range(1, depth + 1):
        recipe.append({"id": f"d{i}", "terms": [ref(f"d{i-1}", "1/2"),
                                                ref(f"d{i-1}", "1/2")]})
    recipe.append({"id": "f", "terms": [ref(f"d{depth}", "1/2")]})

    started = time.perf_counter()
    r = check(client, ["S1"], ["f"], recipe)
    elapsed = time.perf_counter() - started

    assert r.status_code == 200, r.text
    hit = r.json()["results"][0]["hits"][0]
    # d0=1/2；每层把同一份系数加两次（1/2 + 1/2 = 1 倍）；f 再乘 1/2
    assert hit["coefficient"] == "1/4"
    assert elapsed < 5.0, f"疑似按路径展开，耗时 {elapsed:.2f}s"


def test_hundreds_of_terms_merge_to_one_version(client):
    """一份含数百项的配方：同一版被反复引用，系数精确汇总。"""
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    add(client, "S2", 100, 200, 4.0)

    # 300 项都指向 (1,1)，权重 1/100 + 1/50 + ...，总和应为整 1；
    # 另 200 项指向 (2,1)，总和 1/2。
    terms = [term(1, 1, "1/300") for _ in range(300)]
    terms += [term(2, 1, "1/400") for _ in range(200)]
    r = check(client, ["S1", "S2"], ["f"], [{"id": "f", "terms": terms}])
    assert r.status_code == 200, r.text
    body = r.json()
    hits = {(h["seg_no"], h["coefficient"]) for h in body["results"][0]["hits"]}
    assert hits == {("S1", "1"), ("S2", "1/2")}
    assert body["summary"]["referenced_version_count"] == 2


def test_cycle_and_bad_refs_rejected(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    cycle = [
        {"id": "a", "terms": [ref("b", 1)]},
        {"id": "b", "terms": [ref("a", 1)]},
    ]
    r = check(client, ["S1"], ["a"], cycle)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "recipe_cycle"
    assert r.json()["detail"]["cycle"] == ["a", "b", "a"]

    r = check(client, ["S1"], ["a"], [{"id": "a", "terms": [ref("nope", 1)]}])
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "recipe_unknown_ref"

    r = check(client, ["S1"], ["f"], [{"id": "a", "terms": [term(1, 1, 1)]}])
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "recipe_feature_not_defined"

    dup = [
        {"id": "a", "terms": [term(1, 1, 1)]},
        {"id": "a", "terms": [term(1, 1, 2)]},
    ]
    r = check(client, ["S1"], ["a"], dup)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "recipe_duplicate_definition"


# --------------------------------------------------------------------------- #
# 版本精确匹配：旧版命中，不能用现行版顶替
# --------------------------------------------------------------------------- #
def test_old_version_hit_not_replaced_by_current(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)        # 米1 v1 采用 S1
    add(client, "S1R", 0, 100, 3.0, "retest")  # 米1 v2 采用 S1R，S1 已不被取用

    current = client.get("/supply/meters/1").json()
    assert current["version"] == 2
    assert current["adopted"][0]["seg_no"] == "S1R"

    # 只引用旧版 v1：必须查 v1 的采用明细，命中 S1
    r = check(client, ["S1"], ["old"], [
        {"id": "old", "terms": [term(1, 1, 1)]},
    ])
    body = r.json()
    assert body["status"] == "hit"
    assert body["results"][0]["hits"] == [
        {"seg_no": "S1", "meter_no": 1, "version": 1, "coefficient": "1"},
    ]

    # 引用现行 v2：S1 不在 v2 的采用明细里 -> 通过
    r = check(client, ["S1"], ["current"], [
        {"id": "current", "terms": [term(1, 2, 1)]},
    ])
    assert r.json()["status"] == "passed"

    # 同一配方里同时引用 v1 和 v2：仍有 v1 的命中
    r = check(client, ["S1", "S1R"], ["both"], [
        {"id": "both", "terms": [term(1, 1, 1), term(1, 2, 1)]},
    ])
    got = {(h["seg_no"], h["version"]) for h in r.json()["results"][0]["hits"]}
    assert got == {("S1", 1), ("S1R", 2)}


def test_missing_or_no_output_version_is_pending(client):
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    # 米2 只覆盖半米 -> 该版 abnormal、不出品位
    add(client, "S2A", 100, 150, 4.0)

    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [term(1, 99, 1), term(2, 1, 1)]},
    ])
    body = r.json()
    assert body["status"] == "pending_review"
    assert body["results"][0]["hits"] == []
    reasons = {(p["meter_no"], p["version"]): p["reason"]
               for p in body["results"][0]["pending_review"]}
    assert reasons == {(1, 99): "version_not_found", (2, 1): "no_output"}
    assert body["summary"]["pending_count"] == 2


def test_implicit_v0_is_pending(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    r = check(client, ["S1"], ["f"], [{"id": "f", "terms": [term(1, 0, 1)]}])
    body = r.json()
    assert body["status"] == "pending_review"
    assert body["results"][0]["pending_review"][0]["reason"] == "implicit_baseline"


def test_hits_kept_alongside_pending(client):
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    add(client, "S2", 100, 200, 4.0)

    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [term(1, 1, 1), term(2, 77, 1)]},
    ])
    body = r.json()
    assert body["status"] == "hit"
    assert body["summary"]["hit_count"] == 1
    assert body["summary"]["pending_count"] == 1
    assert body["results"][0]["status"] == "hit"
    assert len(body["results"][0]["hits"]) == 1
    assert len(body["results"][0]["pending_review"]) == 1


def test_conflict_candidate_is_not_adoption(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)
    add(client, "R1", 0, 60, 5.0, "retest")
    add(client, "R2", 0, 60, 7.0, "retest")  # 与 R1 并列 -> [0,60) 冲突

    content = client.get("/supply/meters/1").json()
    assert content["status"] == "abnormal"
    candidates = {c["seg_no"] for c in content["conflicts"][0]["candidates"]}
    assert candidates == {"R1", "R2"}

    # 冲突候选不是采用样段；该版又未出数 -> 待核而不是命中
    # 版本轨迹：S1 -> v1；R1 复测 -> v2；R2 并列复测 -> v3（冲突、不出数）
    r = check(client, ["R1"], ["f"], [{"id": "f", "terms": [term(1, 3, 1)]}])
    body = r.json()
    assert body["status"] == "pending_review"
    assert body["results"][0]["hits"] == []
    assert body["results"][0]["pending_review"][0]["reason"] == "no_output"


# --------------------------------------------------------------------------- #
# 多特征 / 只读 / 校验
# --------------------------------------------------------------------------- #
def test_multiple_features_partition_results(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    r = check(client, ["S1"], ["hit_f", "pass_f", "pending_f"], [
        {"id": "hit_f", "terms": [term(1, 1, 1)]},
        {"id": "pass_f", "terms": [term(1, 1, 1), term(1, 1, -1)]},
        {"id": "pending_f", "terms": [term(1, 5, 1)]},
    ])
    body = r.json()
    assert body["status"] == "hit"
    assert body["summary"] == {
        "features_checked": 3,
        # 净系数非零的引用版本：(1,1) 与待核的 (1,5)
        "referenced_version_count": 2,
        "hit_count": 1,
        "pending_count": 1,
        "hit_features": 1,
        "pending_features": 1,
        "passed_features": 1,
    }
    assert [x["status"] for x in body["results"]] == [
        "hit", "passed", "pending_review",
    ]


def test_check_is_read_only(client, tmp_path):
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    add(client, "S2", 100, 200, 4.0)

    db_path = settings.db_path
    before = sqlite3.connect(db_path)
    try:
        snapshot = {
            table: before.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("assay", "assay_revision", "supply_version", "meter_state")
        }
        state_rows = before.execute("SELECT * FROM meter_state ORDER BY meter_no").fetchall()
    finally:
        before.close()

    r = check(client, ["S1", "S2"], ["f"], [
        {"id": "f", "terms": [term(1, 1, 1), term(2, 1, 1), term(2, 9, 1)]},
    ])
    assert r.status_code == 200

    after = sqlite3.connect(db_path)
    try:
        assert {
            table: after.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("assay", "assay_revision", "supply_version", "meter_state")
        } == snapshot
        assert after.execute(
            "SELECT * FROM meter_state ORDER BY meter_no"
        ).fetchall() == state_rows
    finally:
        after.close()


def test_check_uses_single_committed_snapshot():
    """一次核查只开一个只读事务，所有读取共享同一已提交快照。

    在核查读到第二个 SELECT（档案）之前的 trace 回调里，用另一连接
    提交一次归档更新；核查结果必须仍是旧快照的内容，而不是半新半旧。
    """
    import tempfile
    from pathlib import Path

    from app import db as app_db
    from app import service
    from app.schemas import ArchiveIn, AssayIn

    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "snap.db"
        conn = app_db.connect(db_file)
        writer = app_db.connect(db_file)
        try:
            service.create_archive(conn, ArchiveIn(total_depth_m=1))
            service.add_assay(conn, AssayIn(
                seg_no="S1", start_cm=0, end_cm=100, grade=2.0, kind="original"))

            payload = HeldOutUsageCheckIn.model_validate({
                "held_out_seg_nos": ["S1"],
                "features": ["f"],
                "recipe": [{"id": "f", "terms": [
                    {"meter_no": 1, "version": 1, "weight": 1},
                ]}],
            })

            traces: list[str] = []
            fired = {"done": False}

            def on_trace(sql: str) -> None:
                traces.append(sql)
                # 核查读档案时，另一连接把孔号改掉并提交。
                if not fired["done"] and "FROM archive" in sql:
                    fired["done"] = True
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "UPDATE archive SET hole_code = 'RENAMED' WHERE id = 1")
                    writer.commit()

            conn.set_trace_callback(on_trace)
            body = service.check_held_out_usage(conn, payload)

            assert fired["done"] is True
            # 核查看到的是事务开始时的快照，不是中途提交的新孔号。
            assert body["archive"]["hole_code"] == "ZK-001"
            assert body["status"] == "hit"

            begins = [s for s in traces if s.strip().upper().startswith("BEGIN")]
            commits = [s for s in traces if s.strip().upper().startswith("COMMIT")]
            writes = [
                s for s in traces
                if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            ]
            assert len(begins) == 1, traces
            assert commits == [], traces
            assert writes == [], traces

            # 核查结束后，新连接看到的是已提交的新孔号（核查没有回滚别人的写入）。
            fresh = app_db.connect(db_file)
            try:
                assert fresh.execute(
                    "SELECT hole_code FROM archive WHERE id = 1"
                ).fetchone()[0] == "RENAMED"
            finally:
                fresh.close()
        finally:
            writer.close()
            conn.close()


def test_payload_validation(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 2.0)

    # 直接项与 ref 互斥
    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [{"ref": "x", "meter_no": 1, "version": 1, "weight": 1}]},
    ])
    assert r.status_code == 422

    # 直接项缺少版号
    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [{"meter_no": 1, "weight": 1}]},
    ])
    assert r.status_code == 422

    # 非法权重
    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [term(1, 1, "abc")]},
    ])
    assert r.status_code == 422

    # 布尔权重
    r = check(client, ["S1"], ["f"], [
        {"id": "f", "terms": [term(1, 1, True)]},
    ])
    assert r.status_code == 422

    # 空特征
    r = check(client, ["S1"], [], [{"id": "f", "terms": [term(1, 1, 1)]}])
    assert r.status_code == 422


def test_archive_required(client):
    r = check(client, ["S1"], ["f"], [{"id": "f", "terms": [term(1, 1, 1)]}])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "archive_required"


def test_recipe_module_direct_expansion():
    """不经 API 直接验证展开结果（便于定位领域逻辑）。"""
    from app.schemas import RecipeDefinitionIn

    defs = [
        RecipeDefinitionIn.model_validate({"id": "a", "terms": [
            {"meter_no": 1, "version": 2, "weight": "1/3"},
            {"meter_no": 2, "version": 1, "weight": "2/3"},
        ]}),
        RecipeDefinitionIn.model_validate({"id": "b", "terms": [
            {"ref": "a", "weight": 3},
            {"meter_no": 2, "version": 1, "weight": -2},
        ]}),
    ]
    result = expand_feature_coefficients(defs, ["b"])
    assert result["b"] == {(1, 2): 1, (2, 1): 0}
    assert json.loads(json.dumps({"ok": True})) == {"ok": True}

    with pytest.raises(RecipeError):
        expand_feature_coefficients(defs, ["missing"])

"""人物库账号隔离（BUG-2026-1212-001）。

钉死的语义：
  1. `register(emb, ..., user_id)` 只在该账号的质心空间里匹配 —— 两个账号扫到
     同一张脸必须各建一个 P 编号，不能共用（否则改名/删除会互相影响）；
  2. `match()` 不看 `user_id=0` 的历史行（宁可多建一簇，也不能把别人的认成自己的）；
  3. `list_persons(user_id)` 只返回本账号的人物；不传则返回全库（排障脚本用）；
  4. 破坏性操作（改名/合并/删除/重建）都不能跨账号：传了 user_id 就必须命中归属；
  5. 模型登记按账号存（`emb_model:u{uid}`）—— 一个账号重建过不影响另一个账号扫描。
"""

import sqlite3

import numpy as np
import pytest

from vcr.persistence.person_store import PersonStore


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """临时 persons.db + 固定人脸模型（不依赖本机模型文件是否就位）。"""
    monkeypatch.setattr(PersonStore, "_active_rec_model", staticmethod(lambda: "w600k_rbf.onnx"))
    return PersonStore(str(tmp_path / "persons.db"))


def emb(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def test_same_face_in_two_accounts_gets_two_pids(store):
    e = emb([1.0, 0.0, 0.0, 0.0])
    pid1, _ = store.register(e, "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)
    pid2, _ = store.register(e, "D:/test/1.jpg", "(0, 0, 1, 1)", user_id=2)
    assert pid1 == "P001"
    assert pid2 == "P002", "同一个人脸在两个账号里必须是两条独立的人物"
    assert store.match(e, user_id=1)[0] == pid1
    assert store.match(e, user_id=2)[0] == pid2

    rows = {r["id"]: r["user_id"] for r in store.list_persons()}
    assert rows == {"P001": 1, "P002": 2}
    assert [r["id"] for r in store.list_persons(user_id=1)] == ["P001"]
    assert [r["id"] for r in store.list_persons(user_id=2)] == ["P002"]


def test_second_scan_of_same_account_merges_into_same_pid(store):
    e1 = emb([1.0, 0.1, 0.0, 0.0])
    e2 = emb([1.0, 0.05, 0.0, 0.0])
    pid_a, _ = store.register(e1, "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)
    pid_b, _ = store.register(e2, "D:/hao/2.jpg", "(0, 0, 1, 1)", user_id=1)
    assert pid_a == pid_b
    assert len(store.list_persons(user_id=1)) == 1


def test_legacy_rows_without_account_are_ignored_by_match(store):
    """user_id=0 是迁移前的历史行：不能被任何账号匹配到（宁可多建一簇）。"""
    e = emb([1.0, 0.0, 0.0, 0.0])
    with store._conn() as conn:  # noqa: SLF001 - 测试需要伪造历史数据
        conn.execute(
            "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) "
            "VALUES('P900','P900',?,1,'t',0)",
            (np.asarray(e, dtype=np.float32).tobytes(),),
        )
    assert store.match(e, user_id=1)[0] is None
    pid, _ = store.register(e, "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)
    assert pid == "P901"


def test_write_ops_reject_cross_account(store):
    e1 = emb([1.0, 0.0, 0.0, 0.0])
    e2 = emb([0.0, 1.0, 0.0, 0.0])
    pid1, _ = store.register(e1, "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)
    pid2, _ = store.register(e2, "D:/hao/2.jpg", "(0, 0, 1, 1)", user_id=1)

    # 改名：别的账号改不动
    assert store.rename(pid1, "妈妈", user_id=2) is False
    assert store.rename(pid1, "妈妈", user_id=1) is True
    assert {r["id"]: r["name"] for r in store.list_persons(user_id=1)}[pid1] == "妈妈"

    # 合并：跨账号直接拒绝（会把别人的质心拖进来）
    cross, _ = store.register(emb([0.0, 0.0, 1.0, 0.0]), "D:/test/1.jpg", "(0, 0, 1, 1)", user_id=2)
    assert store.merge(target=pid1, source=cross, user_id=1) is False
    assert store.merge(target=pid1, source=pid2, user_id=1) is True
    assert [r["id"] for r in store.list_persons(user_id=1)] == [pid1]
    assert [r["id"] for r in store.list_persons(user_id=2)] == [cross]

    # 删除：别的账号删不掉
    assert store.delete(cross, user_id=1) is False
    assert store.delete(cross, user_id=2) is True
    assert store.list_persons(user_id=2) == []


def test_rebuild_only_clears_own_account(store):
    store.register(emb([1.0, 0.0, 0.0, 0.0]), "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)
    store.register(emb([0.0, 1.0, 0.0, 0.0]), "D:/hao/2.jpg", "(0, 0, 1, 1)", user_id=1)
    store.register(emb([0.0, 0.0, 1.0, 0.0]), "D:/test/1.jpg", "(0, 0, 1, 1)", user_id=2)

    rep = store.rebuild(user_id=2)
    assert rep["persons"] == 1 and rep["faces"] == 1
    assert len(store.list_persons(user_id=1)) == 2, "别的账号的人物不能被动"
    assert store.list_persons(user_id=2) == []

    with store._conn() as conn:  # noqa: SLF001
        keys = {r[0] for r in conn.execute("SELECT key FROM meta")}
    assert "emb_model:u2" not in keys, "重建后该账号的模型登记要清掉（下次登记当前模型）"
    assert "emb_model:u1" in keys, "别的账号的模型登记不能被清"


def test_model_registration_is_per_account(store):
    store.register(emb([1.0, 0.0, 0.0, 0.0]), "D:/hao/1.jpg", "(0, 0, 1, 1)", user_id=1)

    # 模拟「用户 1 换了模型」：该账号被模型闸门挡住
    with store._conn() as conn:  # noqa: SLF001
        conn.execute("UPDATE meta SET value='w600k_mbf.onnx' WHERE key='emb_model:u1'")
    with pytest.raises(RuntimeError, match="模型已切换"):
        store.register(emb([1.0, 0.0, 0.0, 0.0]), "D:/hao/3.jpg", "(0, 0, 1, 1)", user_id=1)

    # 用户 2 没被换过模型 → 照常扫描
    pid, _ = store.register(emb([0.0, 1.0, 0.0, 0.0]), "D:/test/1.jpg", "(0, 0, 1, 1)", user_id=2)
    assert pid == "P002"

    # 该账号重建后重新登记当前模型 → 恢复扫描
    store.rebuild(user_id=1)
    pid, _ = store.register(emb([1.0, 0.0, 0.0, 0.0]), "D:/hao/3.jpg", "(0, 0, 1, 1)", user_id=1)
    assert pid is not None


def test_unmigrated_rows_reported_in_emb_model_info(store):
    """宿主预检能看见「还有没归属的历史行」，便于日志里说明为什么看不到人物。"""
    with store._conn() as conn:  # noqa: SLF001
        conn.execute(
            "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) "
            "VALUES('P900','P900',?,1,'t',0)",
            (np.zeros(4, dtype=np.float32).tobytes(),),
        )
    info = store.emb_model_info(user_id=1)
    assert info["unmigrated"] == 1
    assert info["persons"] == 0


def test_schema_is_idempotent_on_old_db(tmp_path, monkeypatch):
    """老库（无 user_id 列）打开时自动补列，不报错、不丢数据。"""
    monkeypatch.setattr(PersonStore, "_active_rec_model", staticmethod(lambda: "w600k_rbf.onnx"))
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE persons (id TEXT PRIMARY KEY, name TEXT NOT NULL, centroid BLOB NOT NULL,"
        " face_count INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE faces (id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT NOT NULL,"
        " photo_path TEXT NOT NULL, bbox TEXT NOT NULL, embedding BLOB NOT NULL,"
        " created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO persons VALUES('P001','P001',?,2,'t')",
        (np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32).tobytes(),),
    )
    conn.commit()
    conn.close()

    store = PersonStore(str(path))
    with store._conn() as c:  # noqa: SLF001
        cols = {r[1] for r in c.execute("PRAGMA table_info(persons)")}
    assert "user_id" in cols
    assert store.list_persons() == [
        {
            "id": "P001",
            "name": "P001",
            "face_count": 2,
            "created_at": "t",
            "user_id": 0,
            "photo_count": 0,
        }
    ]

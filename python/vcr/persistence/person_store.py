"""持久层：人物注册表（SQLite）

表结构：
  persons(id TEXT PK, name TEXT, centroid BLOB, face_count INT, created_at TEXT,
          user_id INT)
    centroid: 512 维归一化均值向量（float32 小端，ArcFace 嵌入）
    user_id : 该人物**归属的账号**（BUG-2026-1212-001 账号隔离）。
              match() 只在该账号的人物里比质心 —— 两个账号的照片互不参与
              对方的聚类；persons.id 仍用**全局**递增的 P 编号（不按账号
              重新从 P001 开始），这样 pid 在全库唯一，photos.db 的
              person_ids、头像/封面缓存文件名都不必带账号维度。
  faces(id INTEGER PK AUTOINCREMENT, person_id TEXT, photo_path TEXT,
        bbox TEXT, embedding BLOB, created_at TEXT, user_id INT)
    user_id : 登记这张脸时**扫描方**的账号（与所属人物的 user_id 一致；
              仅用于归属审计与按账号清理，查询按 person_id 即可）
  meta(key TEXT PK, value TEXT)
    emb_model：登记本库嵌入向量所用的 ArcFace 模型文件名。**换模型即换向量
    空间**：register() 发现不匹配会直接报错（而不是静默把新向量与旧质心
    余弦后随机归簇/全部新建），由宿主引导用户重建人物库。

职责：
  - match(embedding, user_id) → 与该账号的 person 质心做余弦相似度，
    ≥FACE_SIM 返回最相近者（跨账号绝不匹配）
  - register(embedding, photo, bbox, user_id) → 命中则并入，否则新建 P 编号
  - emb_model_info() → 宿主扫描前预检（registered vs active）
  - rebuild(user_id) → 备份后清空**该账号**的人物（换模型/修复错乱）
    user_id=None 时清全库（仅限单账号的老语义 / 排障脚本）
  - merge/rename/list/delete 供前端管理人物（均按 user_id 收口）
仅 Python 侧使用，与 Rust 相册库完全解耦（独立 persons.db）。
"""
import json
import os
import re
import sqlite3
import time

import numpy as np

from .. import config

EMB_DIM = 128

# face_overrides.person_id 的哨兵值：用户明确「这个人脸不属于任何人物」
NO_PERSON = "__none__"


class PersonStore:
    def __init__(self, db_path: str = config.PERSONS_DB):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS persons (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    centroid BLOB NOT NULL,
                    face_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 0)"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS faces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    person_id TEXT NOT NULL,
                    photo_path TEXT NOT NULL,
                    bbox TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 0)"""
            )
            # BUG-2026-1212-001：老库补 user_id 列（幂等）。默认 0 = 尚未归属任何
            # 账号，由宿主启动时的一次性迁移按「相册目录 → 账号」回填；那次迁移
            # 落地前 register() 会忽略 user_id=0 的行（宁可少认，不跨账号乱认）。
            for table in ("persons", "faces"):
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if "user_id" not in cols:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0"
                    )
            # 按账号列人物 / 按账号列人脸都要走 user_id 前缀，避免全表扫
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_persons_user ON persons(user_id, id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_faces_user_person "
                "ON faces(user_id, person_id)"
            )
            # FEAT-237d：人脸 5 点关键点。历史库没有这列，用 ALTER 幂等补上。
            #
            # 为什么值得存：废片补测算「闭眼 / 人脸清晰度」只需要 5 点 + 眼部 crop，
            # 而 SCRFD 检测是这条腿最贵的一段（~5~12ms/张）。扫描时本来就算出了 kps，
            # 存下来就能让补测直接读表，不必再检测一遍（用户诉求）。
            cols = {r[1] for r in conn.execute("PRAGMA table_info(faces)")}
            if "kps" not in cols:
                conn.execute("ALTER TABLE faces ADD COLUMN kps TEXT")
            # BUG-2026-1208-001：按人物统计「去重照片数」要走 (person_id, photo_path)，
            # 没有索引时每次统计都是 faces 全表扫描（人脸库可达十万行级）。
            # 幂等创建，历史库下次启动自动补上。
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_faces_person_photo "
                "ON faces(person_id, photo_path)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL)"""
            )
            # 人工修正覆盖表：用户把某张脸「移到别的人物 / 移出所有人物」后，
            # 记录 (照片, 人脸框) → 目标人物，扫描时优先于质心匹配。
            # person_id 为 NO_PERSON 表示「明确不属于任何人」。
            # 为什么必须单开一张表：faces 表在重扫时是「再插一行」的，
            # 光改 faces 的 person_id 挡不住下次扫描按质心重新认错。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS face_overrides (
                    photo_path TEXT NOT NULL,
                    bbox TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (photo_path, bbox))"""
            )
            # 旧库迁移：历史库没有 meta.emb_model，但全部是 w600k_mbf 时代的向量。
            # 补记真实模型，让「换到 r50」的预检能正确报错，而不是把新旧向量
            # 当同一空间静默混聚。库为空（全新安装）则不记，首次 register 时写。
            n = conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0]
            has_meta = conn.execute(
                "SELECT 1 FROM meta WHERE key='emb_model'"
            ).fetchone()
            if n > 0 and not has_meta:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('emb_model', 'w600k_mbf.onnx')"
                )

    # ------------------------------------------------------------------
    @staticmethod
    def _to_blob(emb: np.ndarray) -> bytes:
        return np.asarray(emb, dtype=np.float32).tobytes()

    @staticmethod
    def _from_blob(blob: bytes) -> np.ndarray:
        return np.frombuffer(blob, dtype=np.float32).copy()

    @staticmethod
    def _active_rec_model() -> str | None:
        """当前实际会加载的识别模型（当前档位的文件真实存在才返回；都没有 → None）。

        ！不要回落到“候选列表的第一个名字”：（BUG-2026-1001-016）模型文件缺失时
        报出一个并不存在的档位，宿主预检会误判“模型已切换/一致”，而人脸通道其实是
        静默降级（person_ids 全空）—— 用户看到的只是“扫完没人物”。
        """
        for m in config.face_rec_models():
            if os.path.isfile(os.path.join(config.MODEL_DIR, m)):
                return m
        return None

    @staticmethod
    def missing_face_models() -> list[str]:
        """缺失的人脸模型文件名（当前档位的检测+识别，供宿主报清楚“缺什么、在哪找”）。"""
        want = list(config.face_rec_models()) + list(config.face_det_models())
        return [m for m in want if not os.path.isfile(os.path.join(config.MODEL_DIR, m))]

    def _emb_model(self, conn: sqlite3.Connection, user_id: int | None = None) -> str | None:
        """登记过的嵌入模型名。

        读取顺序：该账号的 key（``emb_model:u{uid}``）→ 全局旧 key（``emb_model``，
        单账号时代的口径）→ None。

        为什么按账号分开记：换模型 = 换向量空间。两个账号可以处在不同空间
        （一个重建过、一个没重建），用一个全局 key 表达不了；于是用户 A 重建后
        会把用户 B 的旧质心一起判为「模型不匹配」而阻断扫描。
        """
        if user_id is not None:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (f"emb_model:u{user_id}",)
            ).fetchone()
            if row is not None:
                return row[0]
        row = conn.execute("SELECT value FROM meta WHERE key='emb_model'").fetchone()
        return row[0] if row is not None else None

    @staticmethod
    def _set_emb_model(conn: sqlite3.Connection, user_id: int, model: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"emb_model:u{user_id}", model),
        )

    def emb_model_info(self, user_id: int | None = None) -> dict:
        """宿主扫描前预检用：登记模型 vs 当前将加载的模型 + 人物数 + 模型文件就绪情况。

        persons 计数默认是**全库**（模型一致性是库级契约，任何账号换模型都会
        让所有人的旧质心失效）；传 user_id 时只报该账号的人物数（界面展示用）。
        """
        with self._conn() as conn:
            registered = self._emb_model(conn, user_id)
            if user_id is None:
                n = conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0]
            else:
                n = conn.execute(
                    "SELECT COUNT(*) FROM persons WHERE user_id=?", (user_id,)
                ).fetchone()[0]
            unmigrated = conn.execute(
                "SELECT COUNT(*) FROM persons WHERE user_id=0"
            ).fetchone()[0]
        active = self._active_rec_model()
        missing = self.missing_face_models()
        return {
            "registered": registered,
            "active": active,
            "persons": n,
            "unmigrated": unmigrated,
            "ready": active is not None and not missing,
            "missing": missing,
            "model_dir": config.MODEL_DIR,
            "tier": config.active_face_tier(),
        }

    def rebuild(self, user_id: int | None = None) -> dict:
        """备份后清空人物（换模型 / 修复错乱的显式动作，宿主二次确认后调用）。

        - `user_id` 给定（正常路径）：只清**该账号**的 persons/faces 与该账号照片
          上的 face_overrides，其他账号的人物毫发无损；同时删掉该账号的
          `emb_model:u{uid}` 登记，下次 register 写入当前激活模型→宿主预检
          （registered=None）放行，行为与该账号全新安装一致。全局旧 key 不动
          （其他账号还在用它）。
        - `user_id=None`：清全库（单账号时代的老语义 / 排障脚本）。

        备份文件与库同目录（persons.db.bak-YYYYmmdd-HHMMSS），失败不删原库。
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{self.db_path}.bak-{stamp}"
        # 先统计（库为空也允许重建），再 checkpoint 合入 wal，最后物理备份 ——
        # wal_checkpoint(TRUNCATE) 不能在自身写事务内执行，顺序必须这样
        scope_sql = "" if user_id is None else "WHERE user_id=?"
        scope_args: tuple = () if user_id is None else (int(user_id),)
        with self._conn() as conn:
            persons = conn.execute(
                f"SELECT COUNT(*) FROM persons {scope_sql}", scope_args
            ).fetchone()[0]
            faces = conn.execute(
                f"SELECT COUNT(*) FROM faces {scope_sql}", scope_args
            ).fetchone()[0]
        conn = self._conn()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        import shutil

        shutil.copy2(self.db_path, backup)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if user_id is None:
                    conn.execute("DELETE FROM faces")
                    conn.execute("DELETE FROM persons")
                    conn.execute("DELETE FROM meta")
                else:
                    # 覆盖记录按照片路径存，先把该账号的路径圈出来再清
                    conn.execute(
                        "DELETE FROM face_overrides WHERE photo_path IN "
                        "(SELECT photo_path FROM faces WHERE user_id=?)",
                        (int(user_id),),
                    )
                    conn.execute("DELETE FROM faces WHERE user_id=?", (int(user_id),))
                    conn.execute("DELETE FROM persons WHERE user_id=?", (int(user_id),))
                    conn.execute(
                        "DELETE FROM meta WHERE key=?", (f"emb_model:u{int(user_id)}",)
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {"backup": backup, "persons": persons, "faces": faces}

    def _next_id(self, conn: sqlite3.Connection) -> str:
        # P 编号用**全库**递增（不按账号从 P001 重编）：pid 全局唯一 → photos.db 的
        # person_ids、avatar_{pid}.jpg / cover_{pid}.jpg 缓存名都不必带账号维度。
        row = conn.execute("SELECT MAX(CAST(SUBSTR(id,2) AS INTEGER)) AS m FROM persons").fetchone()
        n = (row["m"] or 0) + 1
        return f"P{n:03d}"

    # ------------------------------------------------------------------
    # 人工修正覆盖（宿主在人物页执行「移出 / 移动到其他人物」时写入）
    #
    # 为什么要有这张表：`register()` 每次扫描都是「匹配质心 → 插一行 faces」，
    # 光改 faces.person_id 挡不住下次扫描按质心重新认错。覆盖表以
    # (photo_path, bbox) 为主键，扫描时优先于质心匹配，且与 faces 解耦 ——
    # 重建人物库清空 faces 时覆盖记录仍在（目标人物不存在则自动失效回退）。
    # ------------------------------------------------------------------
    def lookup_override(self, photo_path: str, bbox: str) -> str | None:
        """返回该人脸的覆盖目标人物；无记录返回 None，NO_PERSON 表示移出全部人物。"""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT person_id FROM face_overrides WHERE photo_path=? AND bbox=?",
                (photo_path, bbox),
            ).fetchone()
        return row["person_id"] if row else None

    def set_overrides(self, items: list[tuple[str, str, str]]) -> int:
        """批量写覆盖项 (photo_path, bbox, person_id)；person_id=NO_PERSON 表示移出。"""
        if not items:
            return 0
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO face_overrides(photo_path, bbox, person_id, created_at)"
                " VALUES(?,?,?,?)",
                [(p, b, pid, now) for (p, b, pid) in items],
            )
        return len(items)

    def clear_overrides(self, photo_paths: list[str]) -> int:
        """清掉这些照片的全部覆盖（清除识别数据时调用，让照片回到全新状态）。"""
        n = 0
        paths = [p for p in photo_paths if p]
        with self._conn() as conn:
            for i in range(0, len(paths), 400):
                chunk = paths[i:i + 400]
                holders = ",".join("?" * len(chunk))
                n += conn.execute(
                    f"DELETE FROM face_overrides WHERE photo_path IN ({holders})", chunk
                ).rowcount
        return n

    def _person_exists(self, pid: str, user_id: int | None = None) -> bool:
        with self._conn() as conn:
            if user_id is None:
                return (
                    conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone()
                    is not None
                )
            return (
                conn.execute(
                    "SELECT 1 FROM persons WHERE id=? AND user_id=?", (pid, int(user_id))
                ).fetchone()
                is not None
            )


    # ------------------------------------------------------------------
    def match(self, emb: np.ndarray, user_id: int = 0) -> tuple[str | None, float]:
        """返回 (person_id, sim) 或 (None, 0)。只与**该账号**的质心比较。

        user_id=0 的行是尚未按账号归属的历史数据（宿主启动迁移前）；故意
        不让它们参与其他账号的匹配 —— 宁可多建一个簇，也不能把自己的人
        认成别人的那个人（漏归能手工合并，错归会污染两个账号的名字/封面）。
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, centroid FROM persons WHERE user_id=?", (int(user_id),)
            ).fetchall()
        best_id, best_sim = None, 0.0
        for r in rows:
            centroid = self._from_blob(r["centroid"])
            if centroid.shape != emb.shape:
                # 向量空间防混的兵底：不同模型档位的质心维度不同（128 / 512），
                # 直接点积会抛 ValueError 把整批变 500。跳过而不是崩。
                continue
            sim = float(np.dot(emb, centroid) / (np.linalg.norm(emb) * np.linalg.norm(centroid) + 1e-9))
            if sim > best_sim:
                best_sim, best_id = sim, r["id"]
        return (best_id, best_sim) if best_sim >= config.FACE_SIM else (None, best_sim)

    def register(
        self,
        emb: np.ndarray,
        photo_path: str,
        bbox: str,
        user_id: int = 0,
        *,
        allow_new: bool = True,
        update_centroid: bool = True,
        kps: str | None = None,
    ) -> tuple[str | None, float]:
        """匹配或新建人物，返回 (person_id, sim)。

        user_id：本次扫描的账号。只在该账号的人物里做质心匹配，新建人物也归属
        该账号（BUG-2026-1212-001 账号隔离）。

        allow_new/update_centroid 是给“边缘质量脸”（极端侧脸/小脸/轻模糊）用的：
        它们是真脸，并入已有簇无害，但**不能用来新建人物、也不该更新质心**——
        实测垃圾簇（如 P111）都是从“一张烂脸开出一个新 P 编号、把质心拖向自己、
        再吸更多烂脸”开始。默认 True 保持原有调用点语义不变。

        allow_new=False 且未匹配上 → 返回 (None, sim)，**不入库**（宁可不标号）。
        """
        user_id = int(user_id or 0)
        emb = np.asarray(emb, dtype=np.float32)
        norm = np.linalg.norm(emb)
        if norm > 0:
            emb = emb / norm
        # 人工修正优先：用户把这个 (照片, 人脸框) 指定给了某个人物，或指定为
        # 「不属于任何人」。命中覆盖就不再跑质心匹配 —— 这就是「重新扫描
        # 不覆盖人工修正」的落点。目标人物已被删除（如重建人物库）时覆盖失效，
        # 回退到正常匹配，避免把脸挂到不存在的编号上。
        override = self.lookup_override(photo_path, bbox)
        if override == NO_PERSON:
            return None, 0.0
        if override is not None and not self._person_exists(override, user_id):
            # 覆盖指向的是别的账号的人物（或已被删）→ 当没覆盖，回退质心匹配。
            # 不报错：照片被导到另一个账号是合法操作。
            override = None
        if override is not None:
            person_id, sim = override, 1.0
        else:
            person_id, sim = self.match(emb, user_id)
        if person_id is None and not allow_new:
            return None, sim
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        active = self._active_rec_model()
        if active is None:
            # 模型文件缺失：绝不在 meta 里写“幻觉档位”，也不静默把脸归入新建人物
            # （那样会粉饰成“扫出来了”。必须报错，由宿主报给用户）
            raise RuntimeError(
                f"人脸识别模型文件缺失（{config.MODEL_DIR}）：缺少 "
                + "、".join(self.missing_face_models())
            )
        with self._conn() as conn:
            # 向量空间防混（换模型后旧质心与新嵌入不可比，混聚 = 静默错挂）：
            # 该账号已有登记但模型不匹配 → 直接报错，由宿主引导重建人物库。
            # 无登记（全新安装 / 刚重建）→ 记下当前模型后正常登记。
            registered = self._emb_model(conn, user_id)
            if registered is not None and registered != active:
                raise RuntimeError(
                    f"人脸识别模型已切换（{registered} → {active}），"
                    "旧人物库的向量与新模型不可比；请在「人物」页执行「重建人物库」后重新扫描"
                )
            if registered is None:
                self._set_emb_model(conn, user_id, active)
            if person_id is None:
                person_id = self._next_id(conn)
                conn.execute(
                    "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) "
                    "VALUES(?,?,?,1,?,?)",
                    (person_id, person_id, self._to_blob(emb), now, user_id),
                )
            else:
                row = conn.execute(
                    "SELECT centroid, face_count FROM persons WHERE id=?", (person_id,)
                ).fetchone()
                if update_centroid:
                    # 增量均值并归一化
                    c = self._from_blob(row["centroid"])
                    n = row["face_count"]
                    c = (c * n + emb) / (n + 1)
                    c = c / (np.linalg.norm(c) + 1e-9)
                    conn.execute(
                        "UPDATE persons SET centroid=?, face_count=? WHERE id=?",
                        (self._to_blob(c), n + 1, person_id),
                    )
                else:
                    # 边缘质量脸：计数照加（“张脸”要真实），但质心不动
                    conn.execute(
                        "UPDATE persons SET face_count=? WHERE id=?",
                        (row["face_count"] + 1, person_id),
                    )
            conn.execute(
                "INSERT INTO faces(person_id, photo_path, bbox, embedding, created_at, kps, user_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (person_id, photo_path, bbox, self._to_blob(emb), now, kps, user_id),
            )
        return person_id, sim

    # ------------------------------------------------------------------
    def list_persons(self, user_id: int | None = None) -> list[dict]:
        """列出人物（传 `user_id` 时只返回该账号的人物）。

        `face_count` 是**脸数**（faces 行数）；`photo_count` 是**去重照片数**
        （同一人出现在同一张照片的多张脸上只算一张）。两者语义不同，
        展示「N 张照片」必须用 photo_count（BUG-2026-1208-001）。
        """
        where = "" if user_id is None else "WHERE p.user_id = ?"
        args: tuple = () if user_id is None else (int(user_id),)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT p.id, p.name, p.face_count, p.created_at, p.user_id, "
                "COALESCE(f.cnt, 0) AS photo_count "
                "FROM persons p "
                "LEFT JOIN (SELECT person_id, COUNT(DISTINCT photo_path) AS cnt "
                "           FROM faces GROUP BY person_id) f ON f.person_id = p.id "
                f"{where} "
                "ORDER BY p.id",
                args,
            ).fetchall()
        return [dict(r) for r in rows]

    def merge(self, target: str, source: str, user_id: int | None = None) -> bool:
        """把 source 的人脸与计数并入 target，删除 source。

        传 `user_id` 时两人必须都属于该账号，否则拒绝（跨账号合并会把别人的
        人拖进自己的库里，质心也跟着被污染）。
        """
        with self._conn() as conn:
            t = conn.execute(
                "SELECT centroid, face_count, user_id FROM persons WHERE id=?", (target,)
            ).fetchone()
            s = conn.execute(
                "SELECT centroid, face_count, user_id FROM persons WHERE id=?", (source,)
            ).fetchone()
            if t is None or s is None or target == source:
                return False
            if user_id is not None and (
                int(t["user_id"]) != int(user_id) or int(s["user_id"]) != int(user_id)
            ):
                return False
            tc = self._from_blob(t["centroid"]) * t["face_count"]
            sc = self._from_blob(s["centroid"]) * s["face_count"]
            nc = (tc + sc) / (t["face_count"] + s["face_count"])
            nc = nc / (np.linalg.norm(nc) + 1e-9)
            conn.execute(
                "UPDATE persons SET centroid=?, face_count=? WHERE id=?",
                (self._to_blob(nc), t["face_count"] + s["face_count"], target),
            )
            conn.execute("UPDATE faces SET person_id=? WHERE person_id=?", (target, source))
            # 覆盖记录跟着人脸走：否则下次扫描会被覆盖表拉回已删除的 source。
            conn.execute("UPDATE face_overrides SET person_id=? WHERE person_id=?", (target, source))
            conn.execute("DELETE FROM persons WHERE id=?", (source,))
        return True

    def rename(self, person_id: str, name: str, user_id: int | None = None) -> bool:
        """改名；传 `user_id` 时只改属于该账号的人物。"""
        sql = "UPDATE persons SET name=? WHERE id=?" + (
            "" if user_id is None else " AND user_id=?"
        )
        args: tuple = (name, person_id) if user_id is None else (name, person_id, int(user_id))
        with self._conn() as conn:
            cur = conn.execute(sql, args)
            return cur.rowcount > 0

    def delete(self, person_id: str, user_id: int | None = None) -> bool:
        """删人物（连带 faces / 覆盖）；传 `user_id` 时只删属于该账号的。"""
        with self._conn() as conn:
            if user_id is not None:
                owned = conn.execute(
                    "SELECT 1 FROM persons WHERE id=? AND user_id=?",
                    (person_id, int(user_id)),
                ).fetchone()
                if owned is None:
                    return False
            conn.execute("DELETE FROM faces WHERE person_id=?", (person_id,))
            # 人物被删 = 放弃这组聚类，覆盖记录一并清掉，让这些脸能被重新聚类。
            conn.execute("DELETE FROM face_overrides WHERE person_id=?", (person_id,))
            cur = conn.execute("DELETE FROM persons WHERE id=?", (person_id,))
            return cur.rowcount > 0

    def kps_by_photos(
        self, photo_paths: list[str]
    ) -> dict[str, list[list[float]]]:
        """FEAT-237d：批量取「照片 → 已入库的 5 点关键点」。只读。

        废片补测靠它实現「已经检测过就读表」：扫描时算过的 kps 存进了 faces.kps，
        补测直接拿来算闭眼/清晰度，不必再跑 SCRFD。

        口径：只返回**有 kps 且完整（10 个数）**的脸；一张照片只要有一张脸缺
        kps，调用方就应退回检测（否则会少算人）。历史库里 kps 全为 NULL。
        """
        out: dict[str, list[list[float]]] = {}
        uniq = list(dict.fromkeys(photo_paths))
        with self._conn() as conn:
            for i in range(0, len(uniq), 400):
                chunk = uniq[i:i + 400]
                marks = ",".join("?" * len(chunk))
                try:
                    rows = conn.execute(
                        f"SELECT photo_path, bbox, kps FROM faces WHERE photo_path IN ({marks})",
                        chunk,
                    ).fetchall()
                except Exception:  # noqa: BLE001
                    continue
                for path, bbox, kps in rows:
                    got = _parse_kps(kps)
                    if got is None:
                        # 有一条缺 kps → 整张照片标「不可信」，让调用方去检测
                        out[path] = []
                        continue
                    out.setdefault(path, []).append(got)
        return out

    def representative_face(self, person_id: str) -> tuple[str, str] | None:
        """返回该人物的代表脸 (photo_path, bbox)，无脸时返回 None。

        代表脸取「与质心最相似」的一张（而非最早登记）：质心是该人物所有脸的
        均值方向，与它最相似的脸就是最典型的正面大脸——最早登记的可能是远处
        小脸/侧脸，裁出来糊成一片（FEAT：人物封面质量）。并列时取 bbox 面积
        更大者，再并列取 id 小者，保证稳定不跳变。
        bbox 为 "(x1, y1, x2, y2)" 字符串，由检测端写入。
        """
        with self._conn() as conn:
            prow = conn.execute(
                "SELECT centroid FROM persons WHERE id=?", (person_id,)
            ).fetchone()
            if prow is None:
                return None
            centroid = self._from_blob(prow[0])
            cn = np.linalg.norm(centroid)
            if cn <= 0:
                return None
            rows = conn.execute(
                "SELECT id, photo_path, bbox, embedding FROM faces WHERE person_id=? "
                "ORDER BY created_at ASC, id ASC",
                (person_id,),
            ).fetchall()
        best: tuple[float, int, int, str, str] | None = None  # (-sim, -area, id, path, bbox)
        for r in rows:
            e = self._from_blob(r[3])
            en = np.linalg.norm(e)
            if en <= 0:
                continue
            sim = float(np.dot(e, centroid) / (en * cn))
            nums = [int(v) for v in re.findall(r"-?\d+", r[2])][:4]
            area = (nums[2] - nums[0]) * (nums[3] - nums[1]) if len(nums) >= 4 else 0
            key = (-sim, -area, r[0], r[1], r[2])
            if best is None or key[:3] < best[:3]:
                best = key
        if best is None:
            return None
        return (best[3], best[4])


_store: PersonStore | None = None


def _parse_kps(raw: str | None) -> list[float] | None:
    """faces.kps → 10 个浮点数（5 点 × (x,y)）；缺失/畸型返回 None。"""
    if not raw:
        return None
    try:
        vals = json.loads(raw)
        if not isinstance(vals, list) or len(vals) != 10:
            return None
        return [float(v) for v in vals]
    except Exception:  # noqa: BLE001
        return None


def get_store() -> PersonStore:
    global _store
    if _store is None:
        _store = PersonStore()
    return _store

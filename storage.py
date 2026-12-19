import json
import re
import sqlite3
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import APP_DIR, get_db_path
from study_schema import STUDY_SCHEMA

DB_PATH = APP_DIR / "wtranslator.db"
OVERDUE_DAYS = 7.0  # 超过 7 天（一周）未复习标红


def normalize_term(text: str) -> str:
    """将词或短语归一化为小写单空格分隔的键。"""
    cleaned = re.sub(r"\s+", " ", text.strip())
    cleaned = cleaned.strip(".,;:!?\"'()[]{}“”‘’")
    return cleaned.lower()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_elapsed(seconds: float) -> str:
    """将秒数格式化为可读的中文时间跨度。"""
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{int(seconds)}秒"
    minutes = seconds / 60
    if minutes < 60:
        return f"{int(minutes)}分钟"
    hours = minutes / 60
    if hours < 24:
        return f"{int(hours)}小时{int(minutes % 60)}分"
    days = int(hours // 24)
    rem_hours = int(hours % 24)
    return f"{days}天{rem_hours}小时" if rem_hours > 0 else f"{days}天"


class _ConnectionContext:
    """轻量级非断开上下文包装器。

    退出 with 块时不关闭物理连接（由线程本地缓存复用），仅在异常时回滚；
    正常退出时若仍有未提交事务则提交，保证既有 ``with storage._connect()``
    调用方式的行为稳定。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is not None:
                self._conn.rollback()
            elif self._conn.in_transaction:
                self._conn.commit()
        except sqlite3.Error:
            try:
                self._conn.rollback()
            except sqlite3.Error:
                pass
            raise
        return False


class VocabStorage:
    """管理生词、短语、历史例句及复习卡片状态机的 SQLite 存储层。

    每个线程持有自己的持久 SQLite 连接（线程本地缓存），避免每次读写都
    重新建立连接、重复执行 PRAGMA；WAL 模式仍保证多线程读写互不阻塞。
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._explicit_db_path = db_path
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._explicit_db_path if self._explicit_db_path is not None else get_db_path()

    # ------------------------------------------------------------------
    # 连接生命周期
    # ------------------------------------------------------------------
    def _resolved_path(self) -> Path:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return path.resolve()
        except OSError:
            return path.absolute()

    def _close_thread_connection(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local.conn = None
        self._local.conn_path = None

    def _connection(self) -> sqlite3.Connection:
        current_path = self._resolved_path()
        conn = getattr(self._local, "conn", None)
        conn_path = getattr(self._local, "conn_path", None)
        if conn is not None and conn_path != current_path:
            self._close_thread_connection()
            conn = None

        if conn is None:
            conn = sqlite3.connect(str(current_path))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            self._local.conn = conn
            self._local.conn_path = current_path
            # 每个新连接首次建立时确认一次表与索引（全部 IF NOT EXISTS），
            # 之后该线程的调用直接复用连接，不再执行 PRAGMA / DDL。
            with self._init_lock:
                self._ensure_schema(conn)
        return conn

    def _connect(self) -> _ConnectionContext:
        """返回线程本地持久连接的上下文包装器；退出 with 时不关闭连接。"""
        return _ConnectionContext(self._connection())

    def close(self) -> None:
        """关闭当前线程缓存的连接（目录迁移或程序退出前调用）。"""
        self._close_thread_connection()

    def _init_db(self) -> None:
        with self._connect():
            pass

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vocab (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    term_key TEXT UNIQUE NOT NULL,
                    term TEXT NOT NULL,
                    term_type TEXT NOT NULL,          -- 'word' | 'phrase'
                    phonetic TEXT DEFAULT '',
                    meanings_json TEXT DEFAULT '[]',  -- [{"pos": "n.", "meaning": "..."}]
                    card_state TEXT DEFAULT 'normal', -- 'normal' | 'deleted' | 'returned'
                    ever_returned INTEGER DEFAULT 0,
                    review_count INTEGER DEFAULT 0,
                    last_interval_sec REAL DEFAULT 0,
                    last_reviewed_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sentences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vocab_id INTEGER NOT NULL,
                    sentence TEXT NOT NULL,
                    translation TEXT DEFAULT '',
                    usage_note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (vocab_id) REFERENCES vocab(id)
                );

                CREATE INDEX IF NOT EXISTS idx_sentences_vocab_id ON sentences(vocab_id);
                CREATE INDEX IF NOT EXISTS idx_vocab_state_id ON vocab(card_state, id DESC);
                """ + STUDY_SCHEMA
            )

    @staticmethod
    def _queue_analysis(conn, vocab_id, sentence):
        sid = 0
        if sentence:
            row = conn.execute(
                "SELECT id FROM sentences WHERE vocab_id=? AND sentence=?",
                (vocab_id, sentence),
            ).fetchone()
            if not row:
                return
            sid = row[0]
        elif conn.execute("SELECT 1 FROM analysis_jobs WHERE vocab_id=?", (vocab_id,)).fetchone():
            return
        conn.execute("INSERT OR IGNORE INTO analysis_jobs(vocab_id, sentence_id) VALUES (?, ?)",
                     (vocab_id, sid))

    # ------------------------------------------------------------------
    # 查询与写入
    # ------------------------------------------------------------------
    def get_by_term(self, term: str) -> Optional[Dict[str, Any]]:
        """根据单词或短语查询本地记录（含已软删除记录及全部历史例句）。"""
        key = normalize_term(term)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM vocab WHERE term_key = ?", (key,)
            ).fetchone()
            if not row:
                return None
            return self._enrich_row(conn, dict(row))

    def save_new_vocab(
        self,
        term: str,
        term_type: str,
        phonetic: str,
        meanings: List[Dict[str, str]],
        sentence: str = "",
        sentence_translation: str = "",
        usage_note: str = "",
        *, auto_analyze: bool = False,
    ) -> Dict[str, Any]:
        """首次保存新单词或新短语，及可选的首条上下文句子。"""
        key = normalize_term(term)
        display_term = re.sub(r"\s+", " ", term.strip()).strip(".,;:!?\"'()[]{}“”‘’")
        ts = now_iso()
        meanings_str = json.dumps(meanings, ensure_ascii=False)
        sentence = re.sub(r"\s+", " ", sentence.strip())

        with self._connect() as conn:
            # 并发查同一个词时，将查重和写入放在同一写事务里。
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id FROM vocab WHERE term_key = ?", (key,)
            ).fetchone()
            if existing:
                return self.incremental_update(
                    term=term,
                    sentence=sentence,
                    sentence_translation=sentence_translation,
                    usage_note=usage_note,
                    auto_analyze=auto_analyze,
                )

            cur = conn.execute(
                """
                INSERT INTO vocab (
                    term_key, term, term_type, phonetic, meanings_json,
                    card_state, ever_returned, review_count, last_interval_sec,
                    last_reviewed_at, created_at
                ) VALUES (?, ?, ?, ?, ?, 'normal', 0, 0, 0, ?, ?)
                """,
                (key, display_term, term_type, phonetic, meanings_str, ts, ts),
            )
            vocab_id = cur.lastrowid

            if sentence and sentence.strip():
                conn.execute(
                    """
                    INSERT INTO sentences (vocab_id, sentence, translation, usage_note, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        vocab_id,
                        sentence.strip(),
                        sentence_translation.strip(),
                        usage_note.strip(),
                        ts,
                    ),
                )
            if auto_analyze:
                self._queue_analysis(conn, vocab_id, sentence)
            conn.commit()
            row = conn.execute(
                "SELECT * FROM vocab WHERE id = ?", (vocab_id,)
            ).fetchone()
            return self._enrich_row(conn, dict(row))

    def incremental_update(
        self,
        term: str,
        sentence: str = "",
        sentence_translation: str = "",
        usage_note: str = "",
        *, auto_analyze: bool = False,
    ) -> Dict[str, Any]:
        """
        重复划词增量更新：
        1. 若卡片此前被软删除 ('deleted')，将其重新激活为 'returned'（黄框：“又回来啦”）；
        2. 若提供了新句子且未重复，则追加存入 sentences 表。
        """
        key = normalize_term(term)
        ts = now_iso()
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM vocab WHERE term_key = ?", (key,)
            ).fetchone()
            if not row:
                raise ValueError(f"Term not found for incremental update: {term}")

            vocab_id = row["id"]
            was_deleted = row["card_state"] == "deleted"

            if was_deleted:
                conn.execute(
                    """
                    UPDATE vocab
                    SET card_state = 'returned',
                        ever_returned = 1,
                        last_reviewed_at = ?
                    WHERE id = ?
                    """,
                    (ts, vocab_id),
                )

            if sentence and sentence.strip():
                norm_sent = re.sub(r"\s+", " ", sentence.strip())
                dup = conn.execute(
                    "SELECT id FROM sentences WHERE vocab_id = ? AND sentence = ?",
                    (vocab_id, norm_sent),
                ).fetchone()
                if not dup:
                    conn.execute(
                        """
                        INSERT INTO sentences (vocab_id, sentence, translation, usage_note, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            vocab_id,
                            norm_sent,
                            sentence_translation.strip(),
                            usage_note.strip(),
                            ts,
                        ),
                    )
                elif usage_note or sentence_translation:
                    conn.execute(
                        """
                        UPDATE sentences
                        SET translation = COALESCE(NULLIF(?, ''), translation),
                            usage_note = COALESCE(NULLIF(?, ''), usage_note)
                        WHERE id = ?
                        """,
                        (sentence_translation.strip(), usage_note.strip(), dup["id"]),
                    )

            if auto_analyze:
                self._queue_analysis(conn, vocab_id, re.sub(r"\s+", " ", sentence.strip()))
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM vocab WHERE id = ?", (vocab_id,)
            ).fetchone()
            res = self._enrich_row(conn, dict(updated))
            res["just_resurrected"] = was_deleted
            return res

    def mark_reviewed(self, vocab_id: int, *, include_sentences=True) -> Optional[Dict[str, Any]]:
        """
        点击卡片完成一次复习：
        - 复习次数 +1
        - 记录距离上次复习的时间跨度 (last_interval_sec)
        - 更新 last_reviewed_at 为当前时间
        - 无论此前是红框（超期）还是黄框（又回来啦），恢复为正常蓝色卡片框 ('normal')
        """
        now_dt = datetime.now(timezone.utc)
        ts = now_dt.isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM vocab WHERE id = ?", (vocab_id,)
            ).fetchone()
            if not row:
                return None

            last_dt = datetime.fromisoformat(row["last_reviewed_at"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            interval_sec = max(0.0, (now_dt - last_dt).total_seconds())

            conn.execute(
                """
                UPDATE vocab
                SET review_count = review_count + 1,
                    last_interval_sec = ?,
                    last_reviewed_at = ?,
                    card_state = 'normal'
                WHERE id = ?
                """,
                (interval_sec, ts, vocab_id),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM vocab WHERE id = ?", (vocab_id,)
            ).fetchone()
            return self._enrich_row(conn, dict(updated), None if include_sentences else [])

    def soft_delete_card(self, vocab_id: int) -> None:
        """软删除卡片（仅从复习面板隐藏，保留词条和例句，下次划到触发黄框“又回来啦”）。"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE vocab SET card_state = 'deleted' WHERE id = ?", (vocab_id,)
            )
            conn.commit()

    def list_summaries(self, vocab_id=None):
        """只取列表必要字段，不预载例句、关联词或大图。"""
        sql = """
            SELECT v.*, (SELECT count(*) FROM sentences s WHERE s.vocab_id=v.id) AS sentence_count,
              (SELECT group_concat(DISTINCT t.domain || char(31) || t.purpose)
                 FROM usage_tags t WHERE t.vocab_id=v.id AND (t.domain!='' OR t.purpose!='')) AS scenes
            FROM vocab v WHERE v.card_state!='deleted'
        """
        args = ()
        if vocab_id is not None:
            sql += " AND v.id=?"
            args = (vocab_id,)
        now = datetime.now(timezone.utc)
        with self._connect() as conn:
            cards = []
            for row in conn.execute(sql, args):
                card = self._enrich_row(None, dict(row), sentences=[], now_dt=now)
                card.pop("sentences")
                card["scenes"] = [tuple(item.split("\x1f")) for item in
                                  (card["scenes"] or "").split(",") if item]
                cards.append(card)
        cards.sort(key=lambda card: ({"red": 0, "yellow": 1, "blue": 2}[card["box_color"]], -card["id"]))
        return cards

    def examples(self, vocab_id):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("""
                SELECT s.*, t.domain, t.purpose, t.locked, t.origin
                FROM sentences s LEFT JOIN usage_tags t
                  ON s.vocab_id=t.vocab_id AND s.id=t.sentence_id
                WHERE s.vocab_id=? ORDER BY s.id DESC
            """, (vocab_id,))]

    def list_active_cards(self) -> List[Dict[str, Any]]:
        """批量获取所有未删除卡片及其例句（固定 2 条 SQL，无 N+1 查询）。"""
        now_dt = datetime.now(timezone.utc)
        with self._connect() as conn:
            vocab_rows = conn.execute(
                "SELECT * FROM vocab WHERE card_state != 'deleted' ORDER BY id DESC"
            ).fetchall()
            sentence_rows = conn.execute(
                "SELECT s.* FROM sentences s "
                "INNER JOIN vocab v ON v.id = s.vocab_id "
                "WHERE v.card_state != 'deleted' "
                "ORDER BY s.id DESC"
            ).fetchall()

        sentences_by_vocab: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for row in sentence_rows:
            sentences_by_vocab[row["vocab_id"]].append(dict(row))

        cards = [
            self._enrich_row(
                None,
                dict(row),
                sentences=sentences_by_vocab.get(row["id"], []),
                now_dt=now_dt,
            )
            for row in vocab_rows
        ]
        # 排序优先级：红框(超期) -> 黄框(又回来啦) -> 蓝框(正常)
        priority = {"red": 0, "yellow": 1, "blue": 2}
        cards.sort(key=lambda c: (priority.get(c["box_color"], 3), -c["id"]))
        return cards

    def _enrich_row(
        self,
        conn: Optional[sqlite3.Connection],
        data: Dict[str, Any],
        sentences: Optional[List[Dict[str, Any]]] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """解析 JSON 字段、关联例句，并计算卡片框颜色与距离上次复习时间。"""
        try:
            data["meanings"] = json.loads(data.get("meanings_json") or "[]")
        except Exception:
            data["meanings"] = []

        if sentences is None:
            if conn is None:
                sentences = []
            else:
                rows = conn.execute(
                    "SELECT * FROM sentences WHERE vocab_id = ? ORDER BY id DESC",
                    (data["id"],),
                ).fetchall()
                sentences = [dict(s) for s in rows]
        data["sentences"] = sentences

        # 纯文本检索字段：只拼接真实词条、音标、词性值与释义，不包含
        # JSON 结构符或 "meanings"/"pos" 等键名，避免搜索误命中全部卡片。
        blob_parts: List[str] = [str(data.get("term") or ""), str(data.get("phonetic") or "")]
        for item in data.get("meanings") or []:
            if isinstance(item, dict):
                pos = str(item.get("pos") or "").strip()
                meaning = str(item.get("meaning") or "").strip()
                if pos:
                    blob_parts.append(pos)
                if meaning:
                    blob_parts.append(meaning)
            elif isinstance(item, str) and item.strip():
                blob_parts.append(item.strip())
        data["search_blob"] = " ".join(part for part in blob_parts if part).lower()

        effective_now = now_dt or datetime.now(timezone.utc)
        try:
            last_dt = datetime.fromisoformat(data["last_reviewed_at"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except Exception:
            last_dt = effective_now

        elapsed_sec = max(0.0, (effective_now - last_dt).total_seconds())
        days_since = elapsed_sec / 86400.0
        data["elapsed_sec"] = elapsed_sec
        data["days_since"] = days_since
        data["elapsed_text"] = format_elapsed(elapsed_sec)
        data["last_interval_text"] = (
            format_elapsed(data["last_interval_sec"])
            if data.get("last_interval_sec", 0) > 0
            else "首次复习"
        )

        # 颜色判定规则：
        # 1. 距离上次复习（或首次收录）超过 7 天 -> 红色卡片框 ('red')
        # 2. 曾被删除后再次划到 ('returned') -> 黄色卡片框 ('yellow')
        # 3. 其余正常状态 -> 蓝色卡片框 ('blue')
        if days_since > OVERDUE_DAYS:
            data["box_color"] = "red"
        elif data.get("card_state") == "returned":
            data["box_color"] = "yellow"
        else:
            data["box_color"] = "blue"

        return data

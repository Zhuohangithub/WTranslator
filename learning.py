"""按例句整理复习库。网络请求不持有 SQLite 事务，落库前再次检查人工标记。"""
import json
import re

import httpx
from PySide6.QtCore import QObject, QTimer, Signal

from async_tasks import TaskRunner
from config import load_config
from llm_service import LLMService
from storage import normalize_term
from ui_theme import format_user_error

DOMAINS = ("学术论文", "实验与方法", "学术交流", "邮件", "会议", "日常阅读", "其他")
PURPOSES = ("描述趋势", "数据比较", "因果关系", "机理解释", "结果归纳", "提出假设",
            "证据支持", "限定结论", "转折让步", "强调", "衔接", "其他")
KINDS = ("派生词", "屈折变化", "近义词", "反义词", "相关词")

ANALYZE = """结合例句和当前义项整理英语学习卡。选择一个领域和一个表达功能，缺少例句或证据不足时两者填空串。
领域限定为 %s。功能限定为 %s。
输出 {"domain":"领域","purpose":"功能","relations":[{"sense":"原词的中文义项","kind":"关系",
"term":"英文关联词","pos":"关联词词性","meaning":"中文义","collocation":"典型英文搭配",
"contrast":"中文说明区别及在何种场合不可替换"}]}。
关系限定为 %s。根据词性寻找真实派生词，时态、分词、单复数等形态变化归屈折变化。
分清近义、反义和仅语义相关，不勉强构造反义词。优先例句所用义项。
固定短语以可替换的搭配为主。不重复原词，最多 12 项，无可靠关联可返回空数组。""" % (
    "、".join(DOMAINS), "、".join(PURPOSES), "、".join(KINDS)
)


def analyze(service, job):
    data = service.structured(ANALYZE, {
        "term": job["term"], "meanings": json.loads(job["meanings_json"]),
        "sentence": job["sentence"] or "", "usage": job["usage_note"] or "",
    })
    domain, purpose = data["domain"], data["purpose"]
    if domain not in (*DOMAINS, "") or purpose not in (*PURPOSES, ""):
        raise ValueError("分类不在词表内")
    if not job["sentence"] or not (domain and purpose):
        domain = purpose = ""
    if not isinstance(data["relations"], list):
        raise ValueError("关联词列表格式错误")
    relations = []
    for item in data["relations"][:12]:
        fields = ("sense", "kind", "term", "pos", "meaning", "collocation", "contrast")
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) for k in fields):
            raise ValueError("关联词缺少必要信息")
        row = {k: item[k].strip() for k in fields}
        if (row["kind"] not in KINDS or not row["pos"] or not row["sense"]
                or not row["meaning"] or not re.fullmatch(r"[a-zA-Z][a-zA-Z '\-’]{0,89}", row["term"])):
            continue
        row["term"] = " ".join(row["term"].split())
        if normalize_term(row["term"]) != normalize_term(job["term"]):
            relations.append(row)
    return domain, purpose, relations


def set_scene(store, vid, sid, domain, purpose, locked=True, origin="manual"):
    if domain not in DOMAINS or purpose not in PURPOSES:
        raise ValueError("请选择领域和表达功能。")
    with store._connect() as db:
        if sid and not db.execute("SELECT 1 FROM sentences WHERE id=? AND vocab_id=?", (sid, vid)).fetchone():
            raise ValueError("例句与词条不匹配。")
        db.execute("""
            INSERT INTO usage_tags(vocab_id,sentence_id,domain,purpose,locked,origin)
            VALUES (?,?,?,?,?,?) ON CONFLICT(vocab_id,sentence_id) DO UPDATE SET
            domain=excluded.domain, purpose=excluded.purpose, locked=excluded.locked,
            origin=excluded.origin WHERE excluded.origin='manual' OR
            (usage_tags.locked=0 AND usage_tags.origin!='manual')
        """, (vid, sid, domain, purpose, int(locked), origin))


def reclassify(store, vid, sid):
    """仅在用户显式要求时撤销人工分类并重新排队。"""
    with store._connect() as db:
        if not sid or not db.execute(
            "SELECT 1 FROM sentences WHERE id=? AND vocab_id=?", (sid, vid)
        ).fetchone():
            raise ValueError("需要选择一条真实例句。")
        db.execute("DELETE FROM usage_tags WHERE vocab_id=? AND sentence_id=?", (vid, sid))
        db.execute("""
            INSERT INTO analysis_jobs(vocab_id,sentence_id) VALUES (?,?)
            ON CONFLICT(vocab_id,sentence_id) DO UPDATE SET
              origin='auto',state='pending',failure=''
        """, (vid, sid))


def scene_rows(store, vid):
    with store._connect() as db:
        base = db.execute("SELECT * FROM usage_tags WHERE vocab_id=? AND sentence_id=0", (vid,)).fetchone()
    rows = store.examples(vid)
    if not rows or (base and base["domain"]):
        rows.insert(0, {**dict(base or {}), "id": 0, "sentence": "词条整体分类"})
    return rows


def get_relations(store, vid):
    with store._connect() as db:
        items = [dict(row) for row in db.execute("""
            SELECT r.*,v.card_state FROM word_relations r
            LEFT JOIN vocab v ON v.term_key=lower(r.term)
            WHERE r.vocab_id=? ORDER BY r.id
        """, (vid,))]
    return sorted(items, key=lambda item: (item["sense"], KINDS.index(item["kind"]), item["pos"]))


def add_relation(store, item):
    """使用已经生成的释义，无需再请求模型或递归展开。"""
    return store.save_new_vocab(
        item["term"], "phrase" if " " in item["term"] else "word", "",
        [{"meaning": item["meaning"], "pos": item["pos"]}],
    )


# 旧库按每个词的实际例句安排任务。无例句的词只做词族分析。
_UNPROCESSED = """
    FROM vocab v LEFT JOIN sentences s ON s.vocab_id=v.id
    LEFT JOIN analysis_jobs j ON j.vocab_id=v.id AND j.sentence_id=coalesce(s.id,0)
    WHERE v.card_state!='deleted' AND j.id IS NULL
"""


def estimate(store):
    with store._connect() as db:
        return db.execute("SELECT count(*) " + _UNPROCESSED).fetchone()[0]


def queue_backfill(store):
    with store._connect() as db:
        return db.execute("""
            INSERT OR IGNORE INTO analysis_jobs(vocab_id, sentence_id, origin)
            SELECT v.id, coalesce(s.id,0), 'batch'
        """ + _UNPROCESSED).rowcount


def job_status(store):
    with store._connect() as db:
        rows = db.execute("""
            SELECT j.origin,j.state,count(*) FROM analysis_jobs j JOIN vocab v ON v.id=j.vocab_id
             WHERE v.card_state!='deleted' GROUP BY j.origin,j.state
        """)
        return {(r[0], r[1]): r[2] for r in rows}


def failures(store):
    with store._connect() as db:
        return [dict(r) for r in db.execute("""
            SELECT j.id,v.term,s.sentence,j.failure FROM analysis_jobs j
            JOIN vocab v ON v.id=j.vocab_id LEFT JOIN sentences s ON s.id=j.sentence_id
            WHERE j.state='failed' AND v.card_state!='deleted' ORDER BY j.id DESC
        """)]


def next_job(store, include_batch):
    with store._connect() as db:
        row = db.execute("""
            SELECT j.*,v.term,v.meanings_json,s.sentence,s.usage_note
            FROM analysis_jobs j JOIN vocab v ON j.vocab_id=v.id
            LEFT JOIN sentences s ON s.id=j.sentence_id AND s.vocab_id=v.id
            WHERE j.state='pending' AND v.card_state!='deleted' AND (j.origin='auto' OR ?)
            ORDER BY j.origin, j.id LIMIT 1
        """, (int(include_batch),)).fetchone()
    return dict(row) if row else None


def commit_job(store, job, result=None, failure=""):
    with store._connect() as db:
        changed = db.execute("""
            UPDATE analysis_jobs SET state=?,failure=? WHERE id=? AND state='pending'
        """, ("failed" if failure else "done", failure, job["id"])).rowcount
        if not changed or failure:
            return
        domain, purpose, relations = result
        vid, sid = job["vocab_id"], job["sentence_id"]
        if domain and purpose:
            db.execute("""
                INSERT INTO usage_tags(vocab_id,sentence_id,domain,purpose) VALUES (?,?,?,?)
                ON CONFLICT(vocab_id,sentence_id) DO UPDATE SET
                domain=excluded.domain,purpose=excluded.purpose
                WHERE usage_tags.locked=0 AND usage_tags.origin='auto'
            """, (vid, sid, domain, purpose))
        db.executemany("""
            INSERT OR IGNORE INTO word_relations
                (vocab_id,sense,kind,term,pos,meaning,collocation,contrast)
            VALUES (:vid,:sense,:kind,:term,:pos,:meaning,:collocation,:contrast)
        """, [dict(item, vid=vid) for item in relations])


class LibraryRunner(QObject):
    """同一时间只处理一个请求。未提交的任务保持 pending，重启可恢复。"""
    changed = Signal(int)
    progress = Signal()

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.runner = TaskRunner(self)
        self.batch = False
        self.current = None
        self.message = ""
        self.blocked = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.step)

    def start_batch(self):
        queue_backfill(self.store)
        self.batch = True
        self.step(resume=True)

    def pause(self):
        self.batch = False
        self.progress.emit()

    def retry(self):
        with self.store._connect() as db:
            db.execute("UPDATE analysis_jobs SET state='pending',failure='' WHERE state='failed'")
        self.batch = True
        self.step(resume=True)

    def reset(self):
        self.timer.stop()
        self.runner.cancel_pending()
        self.current = None
        self.batch = False
        self.message = ""
        self.blocked = False

    def step(self, *, resume=False):
        if resume:
            self.blocked = False
        if self.current is not None or self.blocked:
            return
        self.message = ""
        job = next_job(self.store, self.batch)
        cfg = load_config()
        if not job or not cfg.get("api_key", "").strip():
            self.batch = False
            if job:
                self.message = "请先在设置中配置模型和 API Key。"
            self.progress.emit()
            return
        self.current = job
        path = self.store.db_path.resolve()
        service = LLMService.from_config(cfg)
        self.progress.emit()

        def finish(result=None, failure=""):
            if self.store.db_path.resolve() != path:
                return
            try:
                commit_job(self.store, job, result, failure)
                if not failure:
                    self.changed.emit(job["vocab_id"])
            except Exception as exc:
                self.message = format_user_error(exc)
                self.batch = False

        def failed(exc):
            # 账户和限流错误会影响后续每条请求。保留当前失败项，余下仍然待处理。
            if (isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in (401, 402, 403, 404, 429)):
                self.blocked = True
                self.batch = False
                self.message = "整理已暂停。" + format_user_error(exc)
            finish(failure=format_user_error(exc))

        def done():
            self.current = None
            self.progress.emit()
            if not self.message:
                self.timer.start(250)

        self.runner.run_latest(lambda: analyze(service, job), finish, failed, done)

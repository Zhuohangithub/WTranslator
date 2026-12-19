"""训练任务、版本和低分辨率历史记录。高清图仅留在当前训练页。"""
import json

from storage import now_iso
from papers import TrainingError


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class TrainingStore:
    def __init__(self, storage):
        self.store = storage

    def used(self):
        with self.store._connect() as db:
            rows = db.execute("SELECT segment_key,pmcid FROM writing_tasks").fetchall()
        return {r[0] for r in rows}, {r[1] for r in rows}

    def create(self, task):
        stamp = now_iso()
        with self.store._connect() as db:
            row = db.execute("""
                INSERT INTO writing_tasks(segment_key,pmcid,doi,journal,title,year,section,
                    source_json,original,chinese,created_at,updated_at)
                VALUES (:segment_key,:pmcid,:doi,:journal,:title,:year,:section,
                    :source_json,:original,:chinese,:stamp,:stamp)
            """, dict(task, source_json=_json(task["source"]), stamp=stamp))
            tid = row.lastrowid
            if not task["figures"]:
                raise TrainingError("无法创建没有原图的训练。")
            db.executemany("""
                INSERT INTO writing_figures(task_id,figure_id,label,original,chinese,resource,thumbnail)
                VALUES (:tid,:figure_id,:label,:original,:chinese,:resource,:thumbnail)
            """, [dict(f, tid=tid) for f in task["figures"]])
            return tid

    def load(self, tid=None):
        with self.store._connect() as db:
            if tid is None:
                entry = db.execute("""
                    SELECT * FROM writing_tasks WHERE archived=0
                    ORDER BY updated_at DESC, id DESC LIMIT 1
                """).fetchone()
            else:
                entry = db.execute("SELECT * FROM writing_tasks WHERE id=?", (tid,)).fetchone()
            if entry is None:
                return None
            task = dict(entry)
            task["source"] = json.loads(task.pop("source_json"))
            task["figures"] = [dict(r) for r in db.execute(
                "SELECT * FROM writing_figures WHERE task_id=? ORDER BY rowid", (entry["id"],))]
            return task

    def save_draft(self, tid, draft):
        with self.store._connect() as db:
            changed = db.execute("""UPDATE writing_tasks SET draft=?,updated_at=?
                          WHERE id=? AND archived=0 AND draft!=?""", (draft, now_iso(), tid, draft))
            if not changed.rowcount and not db.execute(
                "SELECT 1 FROM writing_tasks WHERE id=? AND archived=0 AND draft=?", (tid, draft)
            ).fetchone():
                raise TrainingError("题目已归档或不存在，无法保存草稿。请先复制当前作答。")

    def correct(self, tid, chinese, captions, issue):
        if not chinese.strip() or not all(s.strip() for s in captions):
            raise TrainingError("题面和图注不能为空。")
        with self.store._connect() as db:
            figures = db.execute("SELECT figure_id FROM writing_figures WHERE task_id=? ORDER BY rowid",
                                 (tid,)).fetchall()
            if len(figures) != len(captions):
                raise TrainingError("图注数量与题目不符。")
            if not db.execute("""
                UPDATE writing_tasks SET chinese=?,issue=?,updated_at=? WHERE id=? AND archived=0
            """, (chinese, issue, now_iso(), tid)).rowcount:
                raise TrainingError("已归档的题目无法改动。")
            db.executemany("UPDATE writing_figures SET chinese=? WHERE task_id=? AND figure_id=?",
                           [(text, tid, row[0]) for text, row in zip(captions, figures)])

    def submit(self, tid, attempt):
        with self.store._connect() as db:
            if not db.execute("""
                    UPDATE writing_tasks SET updated_at=? WHERE id=? AND archived=0
                """, (now_iso(), tid)).rowcount:
                raise TrainingError("题目已归档或不存在。")
            row = db.execute("""
                INSERT INTO writing_attempts(task_id,version,body,score,grade,model,
                        prompt_json,feedback_json,created_at)
                VALUES (:tid,(SELECT coalesce(max(version),0)+1 FROM writing_attempts WHERE task_id=:tid),
                        :body,:score,:grade,:model,:prompt_json,:feedback_json,:stamp)
            """, dict(attempt, tid=tid, prompt_json=_json(attempt["prompt"]),
                      feedback_json=_json(attempt["feedback"]), stamp=now_iso()))
            return row.lastrowid

    def versions(self, tid):
        with self.store._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT id,version,score,grade,created_at FROM writing_attempts
                WHERE task_id=? ORDER BY version DESC
            """, (tid,))]

    def attempt(self, tid, aid):
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM writing_attempts WHERE id=? AND task_id=?",
                             (aid, tid)).fetchone()
            if row is None:
                raise TrainingError("找不到当前作答记录。")
            result = dict(row)
        for field in ("feedback", "prompt", "comparison"):
            raw = result.pop(field + "_json")
            result[field] = json.loads(raw) if raw else None
        return result

    def save_comparison(self, tid, aid, result):
        with self.store._connect() as db:
            if not db.execute("""
                UPDATE writing_attempts SET comparison_json=? WHERE id=? AND task_id=?
            """, (_json(result), aid, tid)).rowcount:
                raise TrainingError("找不到需要对照的作答记录。")

    def archive(self, tid):
        with self.store._connect() as db:
            if not db.execute("""
                UPDATE writing_tasks SET archived=1,updated_at=? WHERE id=?
                AND EXISTS(SELECT 1 FROM writing_attempts WHERE task_id=?)
            """, (now_iso(), tid, tid)).rowcount:
                raise TrainingError("请先提交一次作答，再完成训练。")

    def journals(self):
        with self.store._connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT journal FROM writing_tasks ORDER BY journal")]

    def history(self, keyword="", journal="", start="", end="", minimum=None, maximum=None,
                *, limit=None, offset=0):
        query = """
            SELECT t.id,t.title,t.journal,t.doi,t.updated_at,t.archived,
                a.score,a.grade,a.version
            FROM writing_tasks t
            LEFT JOIN writing_attempts a ON a.id=(
                SELECT id FROM writing_attempts WHERE task_id=t.id ORDER BY version DESC LIMIT 1)
            WHERE 1
        """
        params = []
        if keyword.strip():
            query += """ AND (instr(lower(t.title || ' ' || t.original || ' ' || t.chinese || ' ' ||
                         t.doi || ' ' || t.draft),lower(?))>0 OR EXISTS(
                       SELECT 1 FROM writing_attempts wa WHERE wa.task_id=t.id
                       AND instr(lower(wa.body),lower(?))>0))"""
            params.extend([keyword.strip()] * 2)
        for condition, value in [
            ("t.journal=?", journal),
            ("date(t.updated_at,'localtime')>=?", start),
            ("date(t.updated_at,'localtime')<=?", end),
            ("a.score>=?", minimum), ("a.score<=?", maximum)
        ]:
            if value is not None and value != "":
                query += " AND " + condition
                params.append(value)
        query += " ORDER BY t.updated_at DESC, t.id DESC"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        with self.store._connect() as db:
            return [dict(r) for r in db.execute(query, params)]

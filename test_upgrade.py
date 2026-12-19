"""v1.2 回归。隔离数据目录、模拟模型和剪贴板，不使用用户密钥、窗口或数据。"""
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

import config
import learning
import papers
import training
import windows_selection as win
from extractor import make_context
from llm_service import LLMService, process_selection
from storage import VocabStorage
from training_store import TrainingStore
from ui_review import ReviewMainWindow


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(config, "_CONFIG_CACHE", dict(config.DEFAULT_CONFIG, api_key="unit-test",
                                                      base_url="https://test.invalid/v1"))
    monkeypatch.setattr(config, "_CONFIG_LISTENERS", [])

    def no_network(*args, **kwargs):
        raise AssertionError("隔离测试不允许访问外部服务")

    monkeypatch.setattr(httpx.Client, "send", no_network)


@pytest.fixture
def store():
    s = VocabStorage()
    yield s
    s.close()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def pump(app, condition=None):
    end = time.monotonic() + 4
    while True:
        for _ in range(6):
            app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if not condition or condition():
            return
        assert time.monotonic() < end
        time.sleep(0.005)


def test_versions_consistent():
    import updater
    data = json.loads(Path("version.json").read_text(encoding="utf-8"))
    assert config.get_current_version() == "1.2.0"
    assert updater.DEFAULT_SYNC_FILES == data["files"]
    for f in data["files"]:
        assert Path(f).is_file() and updater._safe_update_name(f)


def test_old_exe_after_script_update(app, store, monkeypatch):
    import sys
    import ui_review
    from updater import UpdateInfo

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(ui_review, "_needs_full_package", lambda: True)
    monkeypatch.setitem(sys.modules, "ui_training", None)
    monkeypatch.setattr(ui_review.UpdateDialog, "_check_now", lambda dialog: None)
    window = ReviewMainWindow(store)
    try:
        assert not window.package_notice.isHidden()
        assert window.package_notice.openExternalLinks()
        assert "github.com/Zhuohangithub/WTranslator/releases/tag/v1.2.0" in window.package_notice.text()
        window.training_nav.click()
        assert window._training is None and window.review_nav.isChecked()
        assert "完整安装包" in window.notice.text()
        dialog = ui_review.UpdateDialog(window)
        dialog._on_check_result(UpdateInfo(False, "1.2.0", "1.2.0"))
        assert "缺少的组件" in dialog.status_lbl.text()
        dialog.close()
    finally:
        window.close()
        pump(app)


def test_hotkey_and_context():
    assert win.parse_hotkey("Ctrl+Alt+T") == (0x4003, 84)
    assert win.parse_hotkey("Ctrl+Shift+F10") == (0x4006, 121)
    for k in ("", "T", "F12", "Ctrl+Ctrl+A", "Ctrl+Alt+F12"):
        with pytest.raises(ValueError):
            win.parse_hotkey(k)
    pair = ("change", "We may change the outcome.")
    assert make_context(pair, "global_uia", 2).sentence_over_limit
    assert make_context(pair, "global_uia", 2, True).sentence == pair[1]


def test_clipboard_reject_rich_busy_and_restore(monkeypatch):
    cb, copy = MagicMock(), Mock()
    monkeypatch.setattr(win, "clipboard", cb)
    monkeypatch.setattr(win, "_send_copy", copy)
    monkeypatch.setattr(win, "foreign_window", lambda: 42)
    monkeypatch.setattr(win, "win32gui", NS(GetClassName=lambda h: "EDIT"))
    monkeypatch.setattr(win, "win32process", NS(GetWindowThreadProcessId=lambda h: (1, h)))
    cb.EnumClipboardFormats.side_effect = [13, 8, 0]
    with pytest.raises(win.SelectionBlocked):
        win._copy_selection(42, 3, lambda: False)
    copy.assert_not_called()
    cb.EmptyClipboard.assert_not_called()
    cb.EnumClipboardFormats.side_effect = [13, 0]
    cb.GetClipboardData.side_effect = ["original", "selected"]
    cb.GetClipboardSequenceNumber.side_effect = [10, 10, 11]
    cb.GetClipboardOwner.return_value = 42
    assert win._copy_selection(42, 3, lambda: False) == "selected"
    cb.SetClipboardText.assert_called_once_with("original", 13)
    cb.reset_mock()
    cb.EnumClipboardFormats.side_effect = [0]
    cb.GetClipboardSequenceNumber.side_effect = [11, 11, 12]
    cb.GetClipboardOwner.return_value = 999
    with pytest.raises(win.SelectionBlocked):
        win._copy_selection(42, 3, lambda: False)
    cb.EmptyClipboard.assert_not_called()


def test_uia_locates_repeated_word_and_blocks_password(monkeypatch):
    rng, left, right = MagicMock(), MagicMock(), MagicMock()
    rng.GetText.return_value = "account"
    rng.Clone.side_effect = [left, right]
    left.GetText.return_value = "This account is closed. The gaps may "
    right.GetText.return_value = " for that change. Next topic."
    api = NS(TextPatternRangeEndpoint_Start=0, TextPatternRangeEndpoint_End=1, TextUnit_Character=0)
    assert win._read_range(rng, api) == ("account", "The gaps may account for that change.")
    reader = win.AutomationReader.__new__(win.AutomationReader)
    reader.client = MagicMock()
    reader.client.GetFocusedElement.return_value.CurrentIsPassword = True
    monkeypatch.setattr(win, "foreign_window", lambda: 7)
    copy = Mock()
    monkeypatch.setattr(win, "_copy_selection", copy)
    with pytest.raises(win.SelectionBlocked):
        reader.read(win.Probe(1, 7, (10, 10), None, True, 3), lambda: False)
    copy.assert_not_called()


def test_automatic_analysis_new_sentence_only_and_no_correction(store, monkeypatch):
    monkeypatch.setattr(LLMService, "query_word", lambda *a: dict(
        phonetic="", meanings=[{"pos": "v.", "meaning": "增加"}],
        context_usage="上升", sentence_translation="转化率可能提高。"))
    pair = ("increase", "Conversion may increase.")
    ctx = make_context(pair, "global_uia")
    for _ in range(2):
        assert process_selection(ctx, store, config.load_config()).stored
    assert learning.job_status(store) == {("auto", "pending"): 1}
    monkeypatch.setattr(LLMService, "query_correction", lambda *a: {})
    correction = make_context(("error", "An error was found."), "global_uia")
    assert not process_selection(correction, store, config.load_config(), "correction").stored
    assert store.get_by_term("error") is None
    assert len(store.list_active_cards()) == 1


def _relation():
    return dict(sense="增强", kind="派生词", term="enhancement", pos="n.",
                meaning="增强", collocation="a marked enhancement", contrast="名词，不能直接作谓语")


def test_multi_scene_lock_and_relation(store, app):
    v = store.save_new_vocab("enhance", "word", "", [], "This may enhance conversion.")
    v = store.incremental_update("enhance", "Could you enhance the resolution?")
    assert learning.estimate(store) == 2
    assert learning.queue_backfill(store) == 2
    assert learning.queue_backfill(store) == 0
    assert not learning.next_job(store, False)
    job = learning.next_job(store, True)
    learning.set_scene(store, v["id"], job["sentence_id"], "学术论文", "机理解释")
    learning.commit_job(store, job, ("其他", "强调", [_relation()]))
    other = learning.next_job(store, True)
    learning.commit_job(store, other, ("邮件", "其他", [_relation()]))
    assert len(learning.get_relations(store, v["id"])) == 1
    assert not learning.next_job(store, True)
    store.close()
    row = store.list_summaries()[0]
    assert len(row["scenes"]) == 2
    assert "sentences" not in row
    assert row["sentence_count"] == 2
    w = ReviewMainWindow(store)
    try:
        w.domain_combo.setCurrentText("学术论文")
        w.purpose_combo.setCurrentText("其他")
        assert not w._card_widgets  # 两个过滤条件必须在同一例句成立
        w.purpose_combo.setCurrentText("机理解释")
        widget = w._card_widgets[v["id"]]
        widget._toggle_related()
        assert widget.related_layout.count() == 2
        for _ in range(2):
            learning.add_relation(store, _relation())
        assert len(store.list_summaries()) == 2
        assert learning.next_job(store, False) is None
    finally:
        w.close()
        pump(app)


def test_pause_persist_and_retry(store, app, monkeypatch):
    for word in ("enhance", "clarify", "reduce"):
        store.save_new_vocab(word, "word", "", [])
    gate = threading.Event()
    jobs = []

    def service(self, instructions, data):
        jobs.append(data["term"])
        gate.wait(2)
        if len(jobs) == 1:
            raise TimeoutError("private details")
        return {"domain": "会议", "purpose": "强调", "relations": []}

    monkeypatch.setattr(LLMService, "structured", service)
    runner = learning.LibraryRunner(store)
    runner.start_batch()
    runner.pause()
    gate.set()
    pump(app, lambda: not runner.current)
    runner.reset()
    store.close()
    assert len(jobs) == 1
    assert "private details" not in learning.failures(store)[0]["failure"]
    assert learning.job_status(store)[("batch", "pending")] == 2
    runner.retry()
    pump(app, lambda: not runner.batch)
    assert len(jobs) == 4
    assert not learning.failures(store)
    assert all(not card["scenes"] for card in store.list_summaries())  # 无例句


def test_virtual_scroll_and_tray(store, app, monkeypatch):
    with store._connect() as db:
        stamp = "2025-01-01T10:00:00+00:00"
        db.executemany("""INSERT INTO vocab(term,term_key,term_type,last_reviewed_at,created_at)
                           VALUES (?,?,'word',?,?)""",
                       [(f"test{i}", f"test{i}", stamp, stamp) for i in range(3000)])
    w = ReviewMainWindow(store)
    w.show()
    pump(app)
    bar = w.scroll.verticalScrollBar()
    for i in range(1, 14):
        bar.setValue(int(bar.maximum()*i/13))
        pump(app)
        assert len(w._widget_pool) <= 40
    assert 1 in w._card_widgets
    w.close()
    pump(app)
    assert not w._widget_pool and not w._all_cards
    with monkeypatch.context() as mp:
        mp.setattr(store, "list_summaries", Mock(side_effect=AssertionError("unexpected full refresh")))
        w.vocab_updated()
    w.show()
    pump(app)
    assert len(w._all_cards) == 3000
    w.close()
    pump(app)


def sample_image():
    img = QImage(1200, 760, QImage.Format.Format_RGB32)
    img.fill(0xFF738191)
    return papers.encode_image(img, "PNG", 95)


def _metadata():
    return dict(pmcid="PMC7788", version=1, doi="10.1234/team.12",
                is_pmc_openaccess=True, license_code="CC BY", is_manuscript=False, is_retracted=False,
                media_urls=["s3://pmc-oa-opendata/PMC7788.1/plot.webp?md5=fake"])


def _xml():
    return ("""<article xmlns:xlink="http://www.w3.org/1999/xlink" article-type="research-article">
      <front><journal-meta><issn>2041-1723</issn></journal-meta>
      <article-meta><article-id pub-id-type="doi">10.1234/team.12</article-id>
      <title-group><article-title>Energy conversion</article-title></title-group>
      <pub-date><year>2024</year></pub-date>
      <permissions><license xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>
      </article-meta></front>
      <body><sec><title>Results and discussion</title><sec><title>Conversion</title>
      <p>Figure <xref ref-type="fig" rid="F1">1a</xref> shows a 25% increase at 40 °C.
      """ + "The differences are likely due to changes in temperature. " * 10 + """
      </p><fig id="F1"><label>Fig. 1</label><caption><p>Conversion at 40 °C.</p></caption>
      <graphic xlink:href="plot.webp"/></fig></sec></sec></body></article>""").encode()


def _parsed(xml=None, md=None, used=()):
    return papers.candidates(xml or _xml(), md or _metadata(),
                             {"2041-1723": {"title": "Nature Communications", "oa_start": 2015}},
                             2020, 2026, used)


def sample_task():
    task = _parsed()[0]
    task["chinese"] = "图 1a 所示结果表明，40 °C 时转化率上升了 25%。"
    img = sample_image()
    task["figures"][0].update(chinese="40 °C 时的转化率。", thumbnail=papers.thumbnail(img), image=img)
    return task


@pytest.mark.parametrize("mutation", [
    {"license_code": "CC BY-ND"}, {"is_manuscript": True}, {"is_retracted": True},
    {"is_pmc_openaccess": False}, {"doi": "10.1234/different"},
])
def test_uncertain_article_rejected(mutation):
    with pytest.raises(papers.SkipPaper):
        _parsed(md=dict(_metadata(), **mutation))


def test_section_rights_media_and_deduplication():
    task = _parsed()[0]
    assert task["figures"][0]["label"] == "Fig. 1"
    assert not _parsed(used=[task["segment_key"]])
    assert not _parsed(md=dict(_metadata(), media_urls=[]))
    for old, new in [
        (b'plot.webp', b'missing.webp'), (b'rid="F1"', b'rid="F2"'),
        (b"Results and discussion", b"Introduction"),
        (b"<caption>", b"<caption>Reproduced with permission. "),
        (b"<caption>", b"<permissions/><caption>"),
    ]:
        assert not _parsed(xml=_xml().replace(old, new))
    for old, new in [(b"research-article", b"review-article"), (b"2024", b"2010"),
                     (b"2041-1723", b"9999-9999"), (b"<pub-date>", b'<related-article related-article-type="expression-of-concern"/><pub-date>')]:
        with pytest.raises(papers.SkipPaper):
            _parsed(xml=_xml().replace(old, new))
    for uri in ["s3://untrusted/PMC7788.1/file.pdf", "s3://pmc-oa-opendata/PMC7788.1/../abc",
                "s3://pmc-oa-opendata/PMC9999.1/plot.webp"]:
        with pytest.raises(papers.SkipPaper):
            papers._check_resource(uri, "PMC7788")


def test_doaj_and_article_filtering():
    with papers.PaperClient() as client:
        client.get = Mock(return_value=json.dumps({"results": [
            {"bibjson": {"title": "Other", "eissn": "2222-2222", "oa_start": 2014}},
            {"bibjson": {"title": "Nature Communications", "eissn": "2041-1723", "oa_start": 2015}},
        ]}))
        approved = client.approved(["Nature Communications"])
        assert list(approved) == ["2041-1723"]
        with pytest.raises(papers.TrainingError):
            client.approved(["Unlisted"])
        client.get.return_value = json.dumps({"esearchresult": {"idlist": ["7788"]}})
        assert client.search(approved, papers.options({})) == ["PMC7788"]
        query = client.get.call_args.kwargs["params"]["term"]
        assert "hasexpressionofconcernin" in query and "hasretractionin" in query
        assert '"cc by license"[filter]' in query


def test_numeric_and_figure_checks():
    s = "Fig. 3b shows an increase of 1.5 mg at 40 °C."
    masked, anchors = training.protect(s)
    assert anchors == ["Fig. 3b", "1.5 mg", "40 °C"]
    text = "[[0]] 中，在 [[2]] 时增加了 [[1]]。"
    assert "1.5 mg" in training.checked_translation(text, s, anchors)
    for wrong in (text.replace("[[1]]", "1.6 mg"), text.replace("[[0]]", "图 2b"),
                  text.replace("[[2]]", "[[1]]"), text + "降低了10%"):
        assert not training.checked_translation(wrong, s, anchors)
    r = _parsed()[0]
    assert not training.prepare(Mock(structured=lambda *_: {"usable": False}), r)
    assert not training.prepare(Mock(structured=lambda *_: dict(usable=True, chinese=text, captions=[])), r)


def grade_response():
    return dict(scores=dict(training.RUBRIC), reasons={k: "符合要求" for k in training.RUBRIC},
                issues=[], strength="数据与表述吻合", image_checked=True, image_notes="图 1a")


def test_blind_evaluation_fallback_and_limits(app):
    task = sample_task()
    service = Mock(model="test")
    service.structured.return_value = grade_response()
    answer = "The conversion increased by 25% at 40 °C."
    result = training.evaluate(service, task, answer, [sample_image()])
    instructions, data = service.structured.call_args.args
    sent = json.dumps(data)
    assert task["original"] not in sent and "Energy conversion" not in sent
    assert task["figures"][0]["original"] not in sent
    assert "改述" in instructions
    assert result["score"] == 100 and result["feedback"]["image_checked"]
    assert service.structured.call_args.kwargs["images"][0].startswith("data:image/")
    response = httpx.Response(415, request=httpx.Request("POST", "https://test.invalid"))
    service.structured.side_effect = [httpx.HTTPStatusError("image", request=response.request, response=response),
                                      grade_response()]
    text = training.evaluate(service, task, answer, [sample_image()])
    assert not text["feedback"]["image_checked"] and not text["feedback"]["image_notes"]
    assert not service.structured.call_args.kwargs
    wrong = grade_response()
    wrong["scores"]["科学准确性"] = 31
    service.structured.side_effect = [wrong]
    with pytest.raises(papers.TrainingError):
        training.evaluate(service, task, answer)
    assert [training.grade_for(n) for n in (100, 90, 89, 80, 79, 70, 69, 60, 59, 0)] == list("AABBCCDDEE")


def test_history_revision_migration_and_thumbnails(app, store, tmp_path):
    repo = TrainingStore(store)
    task = sample_task()
    tid = repo.create(task)
    repo.save_draft(tid, "test answer")
    model = Mock(model="unit")
    model.structured.return_value = grade_response()
    initial = training.evaluate(model, task, "first answer")
    a1 = repo.submit(tid, initial)
    repo.save_comparison(tid, a1, {"rewrite": "alternative wording"})
    repo.correct(tid, "人工修正", ["更正图注"], "检查单位")
    a2 = repo.submit(tid, training.evaluate(model, repo.load(tid), "new answer"))
    repo.archive(tid)
    assert repo.load() is None
    target = tmp_path / "old-empty"
    empty = VocabStorage(target / "wtranslator.db")
    empty.close()
    config.migrate_data_dir(str(target), before_migrate=store.close)
    loaded = repo.load(tid)
    assert loaded["draft"] == "test answer" and loaded["archived"]
    assert repo.attempt(tid, a1)["prompt"]["chinese"] == task["chinese"]
    assert repo.attempt(tid, a1)["comparison"]["rewrite"] == "alternative wording"
    assert repo.attempt(tid, a2)["prompt"]["chinese"] == "人工修正"
    assert len(repo.versions(tid)) == 2
    assert len(repo.history(keyword="first answer", journal=task["journal"], minimum=90)) == 1
    assert not repo.history(end="1999-01-01") and not repo.history(maximum=50)
    fig = loaded["figures"][0]
    assert "image" not in fig and fig["thumbnail"][8:12] == b"WEBP"
    size = papers.decode_image(fig["thumbnail"]).size()
    assert max(size.width(), size.height()) <= 640
    store.save_new_vocab("another", "word", "", [])
    config.migrate_data_dir("", before_migrate=store.close)
    # 目标含训练历史、无词卡，也不可被另一词库覆盖。
    assert not store.list_summaries() and repo.load(tid)["archived"]


def test_dialog_flow_resume_interrupt_revise(app, store, monkeypatch):
    w = ReviewMainWindow(store)
    w.resize(1340, 860)
    w.show()
    w.show_training()
    page = w._training
    task = sample_task()
    monkeypatch.setattr("ui_training.select_task", lambda *a: task)
    monkeypatch.setattr("ui_training.fetch_images", lambda *a: [sample_image()])
    monkeypatch.setattr(LLMService, "structured", lambda *a, **k: grade_response())
    page.first.click()
    pump(app, lambda: not page._busy)
    assert page.task["original"] == task["original"]
    assert not page.question.isHidden() and not page.right.isHidden()
    assert page.compare_btn.isHidden()
    page.editor.setPlainText("This is my draft.")
    w.close()
    pump(app)
    w.show()
    pump(app, lambda: not w._training._busy)
    page = w._training
    assert page.editor.toPlainText() == "This is my draft."
    gate = threading.Event()
    real = training.evaluate

    def delayed(*args):
        gate.wait(2)
        return real(*args)

    monkeypatch.setattr("ui_training.evaluate", delayed)
    page.grade()
    page.cancel()
    gate.set()
    pump(app, lambda: not page.runner.is_busy())
    assert page.repo.versions(page.task["id"]) == []
    assert page.editor.toPlainText() == "This is my draft."
    page.grade()
    pump(app, lambda: not page._busy)
    assert page.attempt["score"] == 100
    page.revise.click()
    page.editor.setPlainText("Revised answer.")
    page.grade()
    pump(app, lambda: not page._busy)
    assert page.version.count() == 2
    page.version.setCurrentIndex(1)
    assert page.attempt["body"] == "This is my draft."
    w.resize(1000, 640)
    pump(app)
    assert page.question.isHidden()
    page.prompt_btn.click()
    assert page.right.isHidden() and not page.question.isHidden()
    assert w.centralWidget().minimumSizeHint().width() <= 1000
    page.archive()
    assert not page.images and page.editor.isReadOnly()
    w.close()
    pump(app)


def test_word_retries_in_own_cache_on_permission_error(tmp_path, monkeypatch):
    import importlib
    import sys

    client = object()
    module = NS(gen_py=NS(__path__=[]))
    monkeypatch.setitem(sys.modules, "win32com", module)
    load = Mock(side_effect=[PermissionError(), client])
    monkeypatch.setattr(config.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(importlib, "import_module", load)
    assert config.windows_com_client() is client
    assert load.call_count == 2
    assert module.gen_py.__path__ == [module.__gen_path__]
    assert Path(module.__gen_path__).is_relative_to(tmp_path) and Path(module.__gen_path__).is_dir()


def test_word_duplicate_context_and_foreground_guard(monkeypatch):
    import extractor
    text = "We used Fig. 2. The peaks indicate growth. This is independent."
    begin = text.index("indicate")
    data = NS(Text="indicate", Start=begin, End=begin+8,
              Paragraphs=lambda _: NS(Range=NS(Duplicate=NS(Text=text, Start=0))))
    app = NS(Selection=NS(Range=data), ActiveWindow=NS(Hwnd=12))
    monkeypatch.setattr(extractor, "win32gui", NS(GetForegroundWindow=lambda: 12,
                                                 GetClassName=lambda _: "OpusApp"))
    monkeypatch.setattr(extractor, "windows_com_client", lambda: NS(GetActiveObject=lambda _: app))
    assert extractor.has_word_selection_fast()
    assert extractor._extract_from_word_com() == ("indicate", "The peaks indicate growth.")
    app.ActiveWindow.Hwnd = 13
    assert not extractor.has_word_selection_fast()
    assert extractor._extract_from_word_com() is None


def test_selection_click_only_and_stale_foreground(app, store, monkeypatch):
    import ui_floating
    from PySide6.QtCore import QPoint

    coord = ui_floating.SelectionCoordinator(store)
    coord._poll_timer.stop()
    coord._global = True
    coord._schedule_process = Mock()
    monkeypatch.setattr(ui_floating, "foreign_window", lambda: 25)
    pos = QPoint(50, 55)
    snapshot = ("indicate", "The peaks indicate growth.", "global_uia")
    probe = win.Probe(coord._serial, 25, (50, 55), pos, False, 0)
    coord.t_icon.show_near = Mock()
    coord.popup.show_loading = Mock()
    try:
        coord._on_probe(probe, snapshot, "")
        coord.t_icon.show_near.assert_called_once()
        coord._schedule_process.assert_not_called()
        coord._on_t_icon_clicked(pos)
        ctx, mode, _ = coord._schedule_process.call_args.args
        assert ctx.selected_text == "indicate" and ctx.source_app == "global_uia" and mode == "translate"
        coord._on_probe(probe, snapshot, "")
        assert not coord._snapshot
        second = win.Probe(coord._serial, 25, (50, 55), pos, False, 0)
        coord._on_probe(second, snapshot, "")
        monkeypatch.setattr(ui_floating, "foreign_window", lambda: 50)
        coord._on_correction_icon_clicked(pos)
        assert coord._schedule_process.call_count == 1 and not coord._snapshot
    finally:
        coord.shutdown()


def test_concurrent_stores_queue_one_job_per_sentence(store):
    from concurrent.futures import ThreadPoolExecutor
    def write(index):
        local = VocabStorage(store.db_path)
        try:
            return local.save_new_vocab("CATALYST", "word", "", [],
                                        "The  catalyst works." if index%2 else "The catalyst works.",
                                        auto_analyze=True)["id"]
        finally:
            local.close()
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert len(set(pool.map(write, range(10)))) == 1
    assert len(store.list_summaries()) == 1
    assert len(store.get_by_term("catalyst")["sentences"]) == 1
    assert learning.job_status(store) == {("auto", "pending"): 1}


def test_manual_scene_can_return_to_automatic(store, app):
    from ui_learning import SceneDialog
    v = store.save_new_vocab("account for", "phrase", "", [], "This could account for the change.")
    sid = v["sentences"][0]["id"]
    learning.set_scene(store, v["id"], sid, "会议", "因果关系")
    dialog = SceneDialog(store, v, None)
    assert not dialog.automatic.isEnabled()
    dialog.lock.setChecked(False)
    assert dialog.automatic.isEnabled()
    dialog.automatic.click()
    job = learning.next_job(store, False)
    assert job["sentence_id"] == sid
    learning.commit_job(store, job, ("学术论文", "机理解释", [_relation()]))
    assert store.list_summaries()[0]["scenes"] == [("学术论文", "机理解释")]
    learning.add_relation(store, _relation())
    assert learning.get_relations(store, v["id"])[0]["card_state"] == "normal"
    dialog.deleteLater()


def test_long_passage_with_supplementary_gap():
    base = _xml().split(b"<p>Figure ")[1].split(b"</p>")[0]
    second = base.replace(b"25%", b"45%")
    xml = _xml().replace(base, base + b" See Supplementary Fig. S3. Figure " + second)
    items = _parsed(xml=xml)
    assert len(items) == 2
    assert all(item["source"]["fragment"] and 80 <= len(item["original"].split()) <= 180
               for item in items)
    assert "25%" in items[0]["original"] and "45%" not in items[0]["original"]
    assert "45%" in items[1]["original"] and "Supplementary" not in items[1]["original"]
    assert _parsed(xml=xml, used=[items[0]["segment_key"]]) == [items[1]]
    end = b" tail " * 8 + b"."
    short = _xml().replace(base, end + b" See Supplementary Fig. S3. Figure " + end)
    assert not _parsed(xml=short)


def test_measurement_and_panel_protection():
    original = "Fig. 3A–C shows 5.1 ± 0.2 mA cm⁻² at 60–80 °C (p < 0.05) and 1.4 × 10⁻⁴ mol L⁻¹."
    _, anchors = training.protect(original)
    assert anchors == ["Fig. 3A–C", "5.1 ± 0.2 mA cm⁻²", "60–80 °C", "< 0.05", "1.4 × 10⁻⁴ mol L⁻¹"]
    correct = "如[[0]]所示，[[2]]时为[[1]]（p [[3]]），浓度为[[4]]。"
    assert training.checked_translation(correct, original, anchors)
    assert not training.checked_translation(correct.replace("[[4]]", "1.4 × 10⁻³ mol L⁻¹"), original, anchors)
    assert not training.checked_translation(correct.replace("[[3]]", "> 0.05"), original, anchors)


def test_skip_restricted_missing_and_bad_images(app):
    with papers.PaperClient() as client:
        client.approved = Mock(return_value={})
        client.search = Mock(return_value=["PMC7788", "PMC7789", "PMC7790"])
        client.papers = Mock(side_effect=lambda *args: iter([_parsed()[0]]))
        client.resource = Mock(side_effect=[papers.SkipPaper(), b"corrupt", sample_image()])
        prepare = Mock(return_value=True)
        task = client.select(papers.options({}), set(), prepare)
        assert task["figures"][0]["thumbnail"][8:12] == b"WEBP"
        assert prepare.call_count == 1
        assert client.resource.call_count == 3
    with pytest.raises(papers.SkipPaper):
        _parsed(md=dict(_metadata(), has_expression_of_concern=True))
    with pytest.raises(papers.SkipPaper):
        _parsed(md=dict(_metadata(), version=2))


def test_do_not_fallback_to_old_paper_version():
    with papers.PaperClient() as client:
        client.get = Mock(side_effect=[
            b"<List><Key>metadata/PMC7788.1.json</Key><Key>metadata/PMC7788.10.json</Key></List>",
            json.dumps(dict(_metadata(), version=10, is_retracted=True)),
        ])
        assert not list(client.papers("PMC7788", {}, papers.options({}), set()))
        assert client.get.call_args.args[0].endswith("/metadata/PMC7788.10.json")


def test_draft_failure_blocks_close_and_migration(app, store, monkeypatch):
    monkeypatch.setattr("ui_training.fetch_images", lambda *args: [sample_image()])
    repo = TrainingStore(store)
    tid = repo.create(sample_task())
    w = ReviewMainWindow(store)
    w.show()
    w.show_training()
    page = w._training
    pump(app, lambda: not page._busy)
    page.editor.setPlainText("Preserve these last words.")
    with monkeypatch.context() as m:
        m.setattr(page.repo, "save_draft", Mock(side_effect=OSError("details")))
        assert not w.close()
        assert w._training is page and page.editor.toPlainText() == "Preserve these last words."
        assert page.saved.text() == "保存失败"
        with pytest.raises(RuntimeError):
            w._before_migrate()
    assert w.close()
    pump(app)
    assert repo.load(tid)["draft"] == "Preserve these last words."


def test_history_date_filter_and_pages(store, app):
    from ui_training_dialogs import HistoryDialog
    repo = TrainingStore(store)
    task = sample_task()
    for i in range(52):
        repo.create(dict(task, segment_key=str(i)))
    dialog = HistoryDialog(repo, None)
    assert dialog.table.rowCount() == dialog.PAGE_SIZE == 50
    dialog.more.click()
    assert dialog.table.rowCount() == 2
    dialog.by_date.click()
    assert dialog.table.rowCount() == 50
    dialog.start.setDate(dialog.end.date().addDays(2))
    assert not dialog.table.rowCount()
    dialog.reset()
    assert dialog.table.rowCount() == 50
    dialog.close()
    dialog.deleteLater()
    pump(app)


def test_backup_while_open_restores_entire_database(store, tmp_path, app):
    from contextlib import closing
    import sqlite3
    term = store.save_new_vocab("increase", "word", "", [], "There was an increase.", auto_analyze=True)
    job = learning.next_job(store, False)
    learning.commit_job(store, job, ("学术论文", "描述趋势", [_relation()]))
    repo = TrainingStore(store)
    task = sample_task()
    tid = repo.create(task)
    repo.save_draft(tid, "This is a test.")
    aid = repo.submit(tid, training.evaluate(
        Mock(model="fake", structured=lambda *args: grade_response()), task, "This is a test."
    ))
    target = tmp_path / "snapshot.db"
    config.backup_library(store.db_path, target)
    repo.save_draft(tid, "A later draft.")
    with pytest.raises(FileExistsError):
        config.backup_library(store.db_path, target)
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    backup = VocabStorage(target)
    try:
        restored = TrainingStore(backup)
        assert restored.load(tid)["draft"] == "This is a test."
        assert restored.attempt(tid, aid)["score"] == 100
        assert len(learning.get_relations(backup, term["id"])) == 1
        assert learning.job_status(backup) == {("auto", "done"): 1}
        assert backup.list_summaries()[0]["scenes"] == [("学术论文", "描述趋势")]
    finally:
        backup.close()


def test_interrupted_update_rolls_back(tmp_path, monkeypatch):
    import updater
    monkeypatch.setattr(updater, "APP_DIR", tmp_path)
    files = ["version.json", "main.py", "new_module.py", "blocked.py"]
    payload = {name: b"ok = True" for name in files}
    payload["version.json"] = b'{"version":"1.2.0"}'
    monkeypatch.setattr(updater, "_download_one", lambda *a: (a[-1], payload[a[-1]]))
    old = {"main.py": b"previous = 1", "blocked.py": b"previous = 2", "version.json": b"1.1"}
    for name, data in old.items():
        (tmp_path/name).write_bytes(data)
    replace = updater.os.replace

    def interrupt(src, dst):
        if dst.name == "blocked.py":
            raise PermissionError()
        replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", interrupt)
    info = updater.UpdateInfo(True, "1.1.0", "1.2.0", files=files)
    ok, error = updater.apply_online_update(info)
    assert not ok and "已恢复" in error
    assert {f.name: f.read_bytes() for f in tmp_path.iterdir()} == old


def test_superseded_translation_notifies_library_only(app):
    from async_tasks import TaskRunner
    runner = TaskRunner()
    gate, displayed, persisted = threading.Event(), [], []
    runner.superseded.connect(persisted.append)
    runner.run_latest(lambda: (gate.wait(1), "old")[1], displayed.append)
    runner.run_latest(lambda: "new", displayed.append)
    gate.set()
    pump(app, lambda: not runner.is_busy())
    assert displayed == ["new"] and persisted == ["old"]


@pytest.mark.parametrize("code", [401, 402, 403, 404, 429])
def test_service_failure_halts_queue_and_retry_resumes(store, app, monkeypatch, code):
    for term in ("catalyst", "surface"):
        store.save_new_vocab(term, "word", "", [])
    response = httpx.Response(code, request=httpx.Request("POST", "https://test.invalid"))
    blocked = httpx.HTTPStatusError("sensitive debug string", request=response.request, response=response)
    ok = dict(domain="", purpose="", relations=[])
    service = Mock(side_effect=[blocked, ok, ok])
    monkeypatch.setattr(LLMService, "structured", service)
    runner = learning.LibraryRunner(store)
    runner.start_batch()
    pump(app, lambda: runner.current is None)
    runner.step()
    assert runner.blocked and not runner.batch and not runner.timer.isActive()
    assert service.call_count == 1 and "sensitive" not in runner.message
    assert learning.job_status(store) == {("batch", "failed"): 1, ("batch", "pending"): 1}
    runner.retry()
    pump(app, lambda: not runner.batch)
    assert service.call_count == 3
    assert not runner.blocked
    assert learning.job_status(store) == {("batch", "done"): 2}
    runner.reset()

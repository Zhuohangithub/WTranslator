from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from unittest.mock import MagicMock, patch

import pytest

from extractor import (
    SelectionContext,
    classify_selection,
    count_words,
    extract_enclosing_sentence,
)
from llm_service import LLMService, process_selection
from storage import VocabStorage


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch):
    import config

    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    monkeypatch.setattr(config, "APP_DIR", app_dir)
    monkeypatch.setattr(config, "CONFIG_PATH", app_dir / "config.json")
    monkeypatch.setattr(config, "_CONFIG_CACHE", None)
    return config


def _pump_until(predicate, timeout: float = 5.0) -> bool:
    """在 Qt 主线程事件循环中等待异步回调完成（测试辅助）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    if app is not None:
        app.processEvents()
    return bool(predicate())


def test_classify_selection():
    assert classify_selection("ubiquitous") == ("word", 1)
    assert classify_selection("take into account") == ("phrase", 3)
    assert classify_selection("make up") == ("phrase", 2)
    assert classify_selection(
        "The quick brown fox jumps over the lazy dog."
    )[0] == "sentence"


def test_invisible_sentence_boundary_extraction():
    paragraph = (
        "First sentence ends here. Dr. Smith argued, e.g. in the U.S. report, "
        "that ephemeral phenomena require careful observation! Next sentence starts."
    )
    target = "ephemeral"
    idx = paragraph.index(target)
    sentence = extract_enclosing_sentence(paragraph, idx, idx + len(target))
    assert sentence == (
        "Dr. Smith argued, e.g. in the U.S. report, "
        "that ephemeral phenomena require careful observation!"
    )


def test_word_flow_and_incremental_update_and_card_states(tmp_path: Path):
    db_file = tmp_path / "test.db"
    storage = VocabStorage(db_path=db_file)
    cfg = {"api_key": "test-key", "base_url": "https://api.example.com/v1", "model": "test"}

    with patch.object(LLMService, "query_word") as mock_q_word, patch.object(
        LLMService, "query_incremental_sentence"
    ) as mock_q_inc:
        mock_q_word.return_value = {
            "phonetic": "/ɪˈfem.ər.əl/",
            "meanings": [
                {"pos": "adj.", "meaning": "短暂的；朝生暮死的"},
                {"pos": "n.", "meaning": "短暂存在的事物"},
            ],
            "context_usage": "此处作表语形容词，修饰网络时代的名气转瞬即逝。",
            "sentence_translation": "网络时代的名气往往是短暂的。",
        }

        # 1. 首次划词：调用 query_word 并入库，卡片应为蓝框 ('blue')
        ctx1 = SelectionContext(
            selected_text="ephemeral",
            selection_type="word",
            word_count=1,
            sentence="Fame in the internet age is often ephemeral.",
            sentence_word_count=8,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res1 = process_selection(ctx1, storage, cfg)
        assert res1.mode == "word"
        assert res1.stored is True
        assert res1.is_incremental is False
        assert mock_q_word.call_count == 1

        cards = storage.list_active_cards()
        assert len(cards) == 1
        card = cards[0]
        assert card["box_color"] == "blue"
        assert len(card["sentences"]) == 1

        # 2. 重复划词（新句子）：走增量更新接口（只发句子，不调 query_word）
        mock_q_inc.return_value = {
            "context_usage": "作定语修饰 fashion trends，指潮流变化极快。",
            "sentence_translation": "她从不追逐短暂的时尚潮流。",
        }
        ctx2 = SelectionContext(
            selected_text="Ephemeral",
            selection_type="word",
            word_count=1,
            sentence="She never chases ephemeral fashion trends.",
            sentence_word_count=6,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res2 = process_selection(ctx2, storage, cfg)
        assert res2.is_incremental is True
        assert mock_q_word.call_count == 1  # 未再次调用完整字典接口
        assert mock_q_inc.call_count == 1

        cards = storage.list_active_cards()
        assert len(cards[0]["sentences"]) == 2

        # 3. 超过 7 天未复习 -> 自动变为红色卡片框 ('red')
        vocab_id = cards[0]["id"]
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with storage._connect() as conn:
            conn.execute(
                "UPDATE vocab SET last_reviewed_at = ? WHERE id = ?",
                (eight_days_ago, vocab_id),
            )
            conn.commit()

        overdue_card = storage.list_active_cards()[0]
        assert overdue_card["box_color"] == "red"

        # 4. 点击卡片打卡复习 -> 复习次数 +1，记录间隔，恢复为蓝色卡片框 ('blue')
        reviewed_card = storage.mark_reviewed(vocab_id)
        assert reviewed_card["review_count"] == 1
        assert reviewed_card["box_color"] == "blue"
        assert reviewed_card["last_interval_sec"] > 7 * 86400

        # 5. 删除卡片（软删除，不删底层存储）
        storage.soft_delete_card(vocab_id)
        assert len(storage.list_active_cards()) == 0
        assert storage.get_by_term("ephemeral") is not None

        # 6. 再次划到被删除的词 -> 重新激活为黄色卡片框 ('yellow' - “又回来啦”)，并累加新句子
        mock_q_inc.return_value = {
            "context_usage": "形容沙漠花朵的花期极短。",
            "sentence_translation": "沙漠中的花朵美丽却短暂。",
        }
        ctx3 = SelectionContext(
            selected_text="ephemeral",
            selection_type="word",
            word_count=1,
            sentence="Desert flowers are beautiful but ephemeral.",
            sentence_word_count=6,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res3 = process_selection(ctx3, storage, cfg)
        assert res3.just_resurrected is True
        active_cards = storage.list_active_cards()
        assert len(active_cards) == 1
        assert active_cards[0]["box_color"] == "yellow"
        assert len(active_cards[0]["sentences"]) == 3

        # 7. 点击黄色卡片打卡复习 -> 恢复蓝框且保留 ever_returned=1
        after_yellow_review = storage.mark_reviewed(vocab_id)
        assert after_yellow_review["box_color"] == "blue"
        assert after_yellow_review["ever_returned"] == 1
        assert after_yellow_review["review_count"] == 2


def test_phrase_judgment_and_sentence_limit(tmp_path: Path):
    db_file = tmp_path / "test_phrase.db"
    storage = VocabStorage(db_path=db_file)
    cfg = {"api_key": "test-key", "base_url": "https://api.example.com/v1", "model": "test"}

    with patch.object(LLMService, "query_phrase") as mock_q_phrase, patch.object(
        LLMService, "translate_text"
    ) as mock_trans:
        # A. 有效短语 (is_phrase=True) 且句子超限 (sentence_over_limit=True)
        mock_q_phrase.return_value = {
            "is_phrase": True,
            "canonical_form": "take into account",
            "phonetic": "/teɪk ˈɪntuː əˈkaʊnt/",
            "meaning": "考虑到；把…计算在内",
            "context_usage": "",
            "sentence_translation": "",
            "direct_translation": "",
        }
        ctx_phrase = SelectionContext(
            selected_text="take into account",
            selection_type="phrase",
            word_count=3,
            sentence="",  # 因超出 50 词上限已被清空
            sentence_word_count=68,
            sentence_over_limit=True,
            sentence_limit=50,
            source_app="word",
        )
        res_p = process_selection(ctx_phrase, storage, cfg)
        assert res_p.mode == "phrase"
        assert res_p.stored is True
        assert res_p.sentence_over_limit is True
        # 验证发送给 AI 的 sentence 为空字符串（不发送超限句子）
        mock_q_phrase.assert_called_once_with("take into account", "")

        # 验证短语入库且无词性 pos
        saved_p = storage.get_by_term("take into account")
        assert saved_p is not None
        assert saved_p["term_type"] == "phrase"
        assert saved_p["meanings"] == [{"pos": "", "meaning": "考虑到；把…计算在内"}]

        # B. 非固定短语 (is_phrase=False) -> 不入库
        mock_q_phrase.reset_mock()
        mock_q_phrase.return_value = {
            "is_phrase": False,
            "canonical_form": "",
            "phonetic": "",
            "meaning": "",
            "context_usage": "",
            "sentence_translation": "这是唯一的办法。",
            "direct_translation": "是唯一的",
        }
        ctx_non_phrase = SelectionContext(
            selected_text="is the only",
            selection_type="phrase",
            word_count=3,
            sentence="This is the only way.",
            sentence_word_count=5,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res_np = process_selection(ctx_non_phrase, storage, cfg)
        assert res_np.mode == "phrase_non_fixed"
        assert res_np.stored is False
        assert storage.get_by_term("is the only") is None

        # C. 句子/段落接口 -> 直接翻译，不入库
        mock_trans.return_value = "人工智能正在深刻改变软件工程的未来。"
        ctx_sent = SelectionContext(
            selected_text="Artificial intelligence is profoundly transforming the future of software engineering.",
            selection_type="sentence",
            word_count=10,
            sentence="",
            sentence_word_count=10,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res_s = process_selection(ctx_sent, storage, cfg)
        assert res_s.mode == "sentence"
        assert res_s.stored is False
        assert res_s.direct_translation == "人工智能正在深刻改变软件工程的未来。"


def test_updater_version_comparison():
    from updater import is_newer_version

    assert is_newer_version("1.0.1", "1.0.0") is True
    assert is_newer_version("v1.2.0", "1.1.9") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("0.9.9", "1.0.0") is False


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (403, "拒绝访问"),
        (404, "找不到 GitHub 更新文件"),
        (429, "请求过于频繁"),
        (None, "无法连接"),
    ],
)
def test_updater_error_uses_update_context_without_details(
    status, expected, isolated_config, monkeypatch
):
    import httpx
    import updater

    app_dir = isolated_config.APP_DIR
    monkeypatch.setattr(updater, "APP_DIR", app_dir)
    installed_file = app_dir / "main.py"
    installed_file.write_bytes(b"installed")

    def respond(request):
        if request.url.path.endswith("/main.py"):
            return httpx.Response(200, content=b"downloaded")
        if request.url.host == "raw.githubusercontent.com" and status:
            return httpx.Response(status, content=b"internal status details")
        raise httpx.ConnectError("getaddrinfo failed", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    checked = updater.check_for_updates()
    assert checked.has_update is False
    assert expected in checked.error
    assert "GitHub" in checked.error
    for detail in ("Base URL", "API Key", "getaddrinfo", "HTTP", "internal status details"):
        assert detail not in checked.error

    info = updater.UpdateInfo(True, "1.1.0", "1.2.0", files=["main.py", "updater.py"])
    assert updater.apply_online_update(info) == (False, checked.error)
    assert installed_file.read_bytes() == b"installed"
    assert not (app_dir / "updater.py").exists()


def test_updater_keeps_local_config_and_hides_unknown_error_details(
    isolated_config, monkeypatch
):
    from updater import UpdateInfo, apply_online_update
    from ui_theme import format_user_error

    import updater

    monkeypatch.setattr(updater, "APP_DIR", isolated_config.APP_DIR)
    isolated_config.save_config({"global_mode": True})
    before = isolated_config.CONFIG_PATH.read_bytes()
    info = UpdateInfo(True, "1.1.0", "1.2.0", files=["CONFIG.JSON"])
    assert apply_online_update(info)[0] is False
    assert isolated_config.CONFIG_PATH.read_bytes() == before
    assert "choices" not in format_user_error(KeyError("choices"))
    assert "internal details" not in format_user_error(RuntimeError("internal details"))


def test_fetch_available_models_and_settings_combo(isolated_config):
    import sys
    from PySide6.QtWidgets import QApplication
    import llm_service
    from ui_review import SettingsDialog

    app = QApplication.instance() or QApplication(sys.argv)

    with patch("llm_service.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"id": "deepseek-reasoner"},
                {"id": "deepseek-chat"},
            ]
        }
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__.return_value = mock_client

        models = llm_service.fetch_available_models("sk-test", "https://api.deepseek.com/v1")
        assert models == ["deepseek-chat", "deepseek-reasoner"]

        dlg = SettingsDialog()
        dlg.api_key_edit.setText("sk-test")
        dlg.base_url_edit.setText("https://api.deepseek.com/v1")
        with patch.object(dlg.model_combo, "showPopup"):
            dlg._on_fetch_models()
            # 拉取模型列表已改为后台任务：等待主线程回调完成后再断言。
            assert _pump_until(lambda: not dlg._fetching, timeout=5.0)
        items = [dlg.model_combo.itemText(i) for i in range(dlg.model_combo.count())]
        assert items == ["deepseek-chat", "deepseek-reasoner"]


def test_custom_data_dir_migration(tmp_path: Path, isolated_config):
    target_dir = tmp_path / "custom"
    store = VocabStorage()
    try:
        store.save_new_vocab(
            term="resilient",
            term_type="word",
            phonetic="/rɪˈzɪl.i.ənt/",
            meanings=[{"pos": "adj.", "meaning": "有韧性的；能迅速恢复的"}],
        )
        assert (isolated_config.APP_DIR / "wtranslator.db").is_file()

        new_db = isolated_config.migrate_data_dir(str(target_dir))
        assert new_db == (target_dir / "wtranslator.db").resolve()
        assert new_db.is_file()
        assert store.get_by_term("resilient") is not None
    finally:
        store.close()


def test_correction_mode_flow_and_ui(tmp_path: Path):
    import sys
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from ui_floating import FloatingTIcon, TranslationPopup

    app = QApplication.instance() or QApplication(sys.argv)
    db_file = tmp_path / "test_corr.db"
    storage = VocabStorage(db_path=db_file)
    cfg = {"api_key": "test-key", "base_url": "https://api.example.com/v1", "model": "test"}

    with patch.object(LLMService, "query_correction") as mock_corr:
        # 场景 1：原词在句中使用不合适 -> 判断不合适 + 给出可替代词 + 不入单词本
        mock_corr.return_value = {
            "is_appropriate": False,
            "verdict": "搭配不当",
            "analysis": "英语中表示『做研究』通常使用 conduct/do research，而不是 make research。",
            "alternatives": [
                {"word": "conduct", "meaning": "开展、进行（正式学术搭配）"},
                {"word": "carry out", "meaning": "执行、开展（常用短语搭配）"},
                {"word": "perform", "meaning": "执行、做（适用于实验或调研）"},
            ],
            "sentence_translation": "我们需要对这个课题开展进一步的研究。",
        }
        ctx_inappropriate = SelectionContext(
            selected_text="make",
            selection_type="word",
            word_count=1,
            sentence="We need to make further research on this topic.",
            sentence_word_count=9,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res_bad = process_selection(ctx_inappropriate, storage, cfg, mode="correction")
        assert res_bad.mode == "correction"
        assert res_bad.is_appropriate is False
        assert res_bad.verdict == "搭配不当"
        assert len(res_bad.alternatives) == 3
        assert res_bad.stored is False
        # 确认未存入单词本
        assert storage.get_by_term("make") is None
        assert len(storage.list_active_cards()) == 0
        mock_corr.assert_called_once_with(
            "make", "We need to make further research on this topic."
        )

        # 场景 2：原词在句中使用合适 -> 判断合适 + 依然给出可替代词 + 不入单词本
        mock_corr.reset_mock()
        mock_corr.return_value = {
            "is_appropriate": True,
            "verdict": "使用合适",
            "analysis": "crucial 在此作表语形容词，准确表达了『至关重要的』，语法和语体均自然得体。",
            "alternatives": [
                {"word": "vital", "meaning": "至关重要的（强调不可或缺）"},
                {"word": "essential", "meaning": "必不可少的、核心的"},
                {"word": "pivotal", "meaning": "关键性的、中枢性的（学术书面语）"},
            ],
            "sentence_translation": "数据质量对于训练出可靠的模型至关重要。",
        }
        ctx_appropriate = SelectionContext(
            selected_text="crucial",
            selection_type="word",
            word_count=1,
            sentence="Data quality is crucial for training a reliable model.",
            sentence_word_count=9,
            sentence_over_limit=False,
            sentence_limit=50,
            source_app="word",
        )
        res_good = process_selection(ctx_appropriate, storage, cfg, mode="correction")
        assert res_good.mode == "correction"
        assert res_good.is_appropriate is True
        assert len(res_good.alternatives) == 3
        assert res_good.stored is False
        assert storage.get_by_term("crucial") is None
        assert len(storage.list_active_cards()) == 0

    # 验证悬浮双框：右侧橙色框在原半透明框右边，且点击分别触发对应信号
    t_icon = FloatingTIcon()
    assert t_icon._right_rect.left() > t_icon._left_rect.right()

    clicked_modes = []
    t_icon.clicked.connect(lambda p: clicked_modes.append("translate"))
    t_icon.correction_clicked.connect(lambda p: clicked_modes.append("correction"))

    t_icon.show_near(QPoint(200, 200), 0.78)
    # 点击左侧原半透明框
    ev_left = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(16, 16),
        QPointF(216, 216),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    t_icon.mousePressEvent(ev_left)
    assert clicked_modes == ["translate"]

    # 点击右侧橙色半透明框
    t_icon.show_near(QPoint(200, 200), 0.78)
    ev_right = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(55, 16),
        QPointF(255, 216),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    t_icon.mousePressEvent(ev_right)
    assert clicked_modes == ["translate", "correction"]

    # 验证弹窗渲染纠错结果
    popup = TranslationPopup()
    vocab_events = []
    popup.vocab_updated.connect(lambda: vocab_events.append(1))
    popup.show_loading(QPoint(220, 220), ctx_inappropriate, mode="correction")
    assert "纠错模式" in popup.badge_lbl.text()
    popup.render_result(res_bad)
    assert "搭配不当" in popup.body_lbl.text()
    assert "conduct" in popup.body_lbl.text()
    assert "可替代词推荐" in popup.body_lbl.text()
    assert len(vocab_events) == 0
    popup.hide()


def test_batch_list_cards_no_n_plus_one_and_clean_search(tmp_path: Path):
    db_file = tmp_path / "batch.db"
    storage = VocabStorage(db_path=db_file)

    storage.save_new_vocab(
        term="resilient",
        term_type="word",
        phonetic="/rɪˈzɪl.i.ənt/",
        meanings=[{"pos": "adj.", "meaning": "有韧性的；能迅速恢复的"}],
        sentence="She remained resilient after the setback.",
        sentence_translation="遭遇挫折后她依然坚韧。",
    )
    storage.incremental_update(
        term="resilient",
        sentence="The resilient material bounced back.",
        sentence_translation="这种有韧性的材料恢复了原状。",
    )
    storage.save_new_vocab(
        term="harbor",
        term_type="word",
        phonetic="/ˈhɑː.bər/",
        meanings=[{"pos": "n.", "meaning": "港口；避风港"}],
        sentence="The ship reached the harbor at dawn.",
        sentence_translation="船在黎明时抵达港口。",
    )
    storage.incremental_update(
        term="harbor",
        sentence="The old harbor was quiet in winter.",
        sentence_translation="冬天的老港口很安静。",
    )
    storage.save_new_vocab(
        term="meticulous",
        term_type="word",
        phonetic="/məˈtɪk.jə.ləs/",
        meanings=[{"pos": "adj.", "meaning": "一丝不苟的；非常仔细的"}],
        sentence="He kept meticulous notes during the experiment.",
        sentence_translation="他在实验中做了非常仔细的记录。",
    )

    with storage._connect() as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            cards = storage.list_active_cards()
        finally:
            conn.set_trace_callback(None)

    # 3 张卡片 + 5 条例句必须一次性完整加载；固定只允许 2 条 SELECT。
    assert len(cards) == 3
    assert sum(len(card["sentences"]) for card in cards) == 5
    assert len(statements) == 2
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)

    by_term = {card["term"]: card for card in cards}
    assert len(by_term["resilient"]["sentences"]) == 2
    assert len(by_term["harbor"]["sentences"]) == 2
    assert len(by_term["meticulous"]["sentences"]) == 1

    blob = by_term["resilient"]["search_blob"]
    assert "resilient" in blob
    assert "有韧性" in blob
    assert "adj." in blob
    # 检索字段只能来自真实词条/音标/释义值，不能把 JSON 键名也拼进去。
    assert "pos" not in blob
    assert "meaning" not in blob
    assert "meanings_json" not in blob
    assert [c["term"] for c in cards if "有韧性" in c["search_blob"]] == ["resilient"]
    assert [c for c in cards if "pos" in c["search_blob"]] == []
    assert [c for c in cards if "meaning" in c["search_blob"]] == []


def test_data_dir_clear_resets_to_app_dir_and_config_sync(
    tmp_path: Path, isolated_config
):
    from PySide6.QtWidgets import QApplication, QDialog
    from ui_review import SettingsDialog

    _app = QApplication.instance() or QApplication([])
    config = isolated_config
    app_dir = config.APP_DIR
    other_dir = tmp_path / "other_dir"
    store = VocabStorage()
    try:
        assert (app_dir / "wtranslator.db").is_file()
        assert store.list_active_cards() == []
        config.migrate_data_dir(str(other_dir), before_migrate=store.close)
        store.save_new_vocab(
            term="resilient",
            term_type="word",
            phonetic="/rɪˈzɪl.i.ənt/",
            meanings=[{"pos": "adj.", "meaning": "有韧性的"}],
            sentence="The team remained resilient.",
        )
        assert json.loads(
            config.CONFIG_PATH.read_text(encoding="utf-8")
        )["data_dir"] == str(other_dir.resolve())

        received = []
        unsubscribe = config.subscribe_config_changed(received.append)
        try:
            dlg = SettingsDialog(before_migrate=store.close)
            assert Path(dlg.data_dir_edit.text()).resolve() == other_dir.resolve()
            dlg.data_dir_edit.clear()
            dlg.global_chk.setChecked(True)
            dlg._on_save()
            assert dlg.result() == QDialog.DialogCode.Accepted

            cfg_data = json.loads(
                config.CONFIG_PATH.read_text(encoding="utf-8")
            )
            assert cfg_data["data_dir"] == ""
            assert cfg_data["global_mode"] is True
            assert store.db_path == app_dir / "wtranslator.db"
            assert received == [cfg_data]

            reopened = VocabStorage()
            try:
                card = reopened.get_by_term("resilient")
                assert card is not None
                assert [row["sentence"] for row in card["sentences"]] == [
                    "The team remained resilient."
                ]
            finally:
                reopened.close()
        finally:
            unsubscribe()
    finally:
        store.close()


def test_switch_to_existing_library_keeps_its_cards_and_resets_widget_pool(
    tmp_path: Path, isolated_config
):
    from PySide6.QtWidgets import QApplication
    from ui_review import ReviewMainWindow

    _app = QApplication.instance() or QApplication([])
    target_dir = tmp_path / "existing"
    target = VocabStorage(db_path=target_dir / "wtranslator.db")
    try:
        replacement = target.save_new_vocab(
            "harbor", "word", "", [], sentence="They reached the harbor."
        )
    finally:
        target.close()

    store = VocabStorage()
    first = store.save_new_vocab(
        "resilient", "word", "", [], sentence="The team remained resilient."
    )
    extra = store.save_new_vocab("meticulous", "word", "", [])
    assert first["id"] == replacement["id"]

    win = ReviewMainWindow(storage=store)
    try:
        old_card = win._card_widgets[first["id"]]
        old_card._toggle_sentences()
        win._search_query = "resilient"
        win.reload_cards(from_db=False)
        assert extra["id"] in win._widget_pool
        assert extra["id"] not in win._card_widgets

        isolated_config.migrate_data_dir(str(target_dir), before_migrate=store.close)
        win._search_query = ""
        win.reload_cards()

        assert [card["term"] for card in store.list_active_cards()] == ["harbor"]
        new_card = win._card_widgets[replacement["id"]]
        assert new_card is not old_card
        assert new_card.data["term"] == "harbor"
        assert new_card._expanded is False
        assert set(win._widget_pool) == {replacement["id"]}
    finally:
        win.close()
        store.close()


def test_lazy_sentence_rendering_and_incremental_card_ops(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from ui_review import ReviewMainWindow

    _app = QApplication.instance() or QApplication([])
    storage = VocabStorage(db_path=tmp_path / "lazy.db")

    first = storage.save_new_vocab(
        term="serendipity",
        term_type="word",
        phonetic="/ˌser.ənˈdɪp.ə.ti/",
        meanings=[{"pos": "n.", "meaning": "机缘巧合"}],
        sentence="Finding that book was pure serendipity.",
        sentence_translation="找到那本书纯属机缘巧合。",
    )
    storage.soft_delete_card(first["id"])
    storage.incremental_update(
        term="serendipity",
        sentence="It was serendipity that we met.",
        sentence_translation="我们相遇真是巧合。",
    )
    second = storage.save_new_vocab(
        term="by leaps and bounds",
        term_type="phrase",
        phonetic="/baɪ liːps ænd baʊndz/",
        meanings=[{"pos": "", "meaning": "突飞猛进"}],
        sentence="Her English improved by leaps and bounds.",
    )
    nine_days_ago = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    with storage._connect() as conn:
        conn.execute(
            "UPDATE vocab SET last_reviewed_at = ? WHERE id = ?",
            (nine_days_ago, second["id"]),
        )
        conn.commit()

    win = ReviewMainWindow(storage=storage)
    first_card = win._card_widgets[first["id"]]
    assert len(win._card_widgets) == 2
    assert first_card.data["box_color"] == "yellow"
    assert win._card_widgets[second["id"]].data["box_color"] == "red"

    # 默认收起态：不创建任何例句 QLabel。
    assert first_card.sentences_layout.count() == 0
    assert first_card._sentences_rendered is False
    assert first_card.sentences_frame.isHidden()

    first_card._toggle_sentences()
    assert first_card._expanded is True
    assert first_card._sentences_rendered is True
    assert first_card.sentences_layout.count() == 2
    assert not first_card.sentences_frame.isHidden()

    first_card._toggle_sentences()
    assert first_card._expanded is False
    assert first_card.sentences_layout.count() == 0
    assert first_card.sentences_frame.isHidden()

    # 打卡与移出列表均为局部增量更新，分类计数同步刷新。
    win._on_card_reviewed(first["id"])
    assert win._card_widgets[first["id"]].data["box_color"] == "blue"
    assert win._card_widgets[first["id"]].data["review_count"] == 1
    assert "(2)" in win.filter_btns["all"].text()

    win._on_card_deleted(first["id"])
    assert first["id"] not in win._card_widgets
    assert "(1)" in win.filter_btns["all"].text()

    win._on_card_deleted(second["id"])
    assert "(0)" in win.filter_btns["all"].text()
    assert not win._empty_lbl.isHidden()


def test_missing_api_key_action_and_viewport_fit(tmp_path: Path):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication
    from llm_service import TranslationResult
    from ui_floating import TranslationPopup
    from ui_review import ReviewMainWindow

    app = QApplication.instance() or QApplication([])
    storage = VocabStorage(db_path=tmp_path / "viewport.db")
    ctx = SelectionContext(
        selected_text="ephemeral",
        selection_type="word",
        word_count=1,
        sentence="",
        sentence_word_count=65,
        sentence_over_limit=True,
        sentence_limit=50,
        source_app="word",
    )

    res = process_selection(
        ctx,
        storage,
        {"api_key": "", "base_url": "https://api.example.com/v1", "model": "test"},
    )
    assert res.missing_api_key is True
    assert res.stored is False
    assert "配置模型服务" in res.error_msg
    assert len(storage.list_active_cards()) == 0

    popup = TranslationPopup()
    popup.render_result(TranslationResult(mode="error", term="unavailable"))
    assert popup.title_lbl.text() == "unavailable"
    popup.render_result(res)
    assert popup.title_lbl.text() == ctx.selected_text

    popup.show_loading(QPoint(240, 240), ctx)
    assert not popup.warning_lbl.isHidden()
    popup.render_result(res)
    app.processEvents()

    assert not popup.settings_btn.isHidden()
    assert "API Key" in popup.badge_lbl.text()
    assert "配置模型服务" in popup.body_lbl.text()

    requested = []
    popup.open_settings_requested.connect(lambda: requested.append(True))
    popup.settings_btn.click()
    assert requested == [True]
    assert popup.isHidden()

    win = ReviewMainWindow(storage=storage)
    try:
        for width, height in ((1000, 640), (1340, 860)):
            win.resize(width, height)
            win.show()
            app.processEvents()
            assert win.centralWidget().minimumSizeHint().width() <= width
            assert (
                win.cards_container.minimumSizeHint().width()
                <= win.scroll.viewport().width()
            )
            assert not win.scroll.horizontalScrollBar().isVisible()
    finally:
        win.close()
        popup.hide()


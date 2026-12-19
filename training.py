"""写作训练的出题、独立评阅和对照。三次模型请求之间不共享会话。"""
import base64
from collections import Counter
import re
import unicodedata

import httpx

from learning import PURPOSES, set_scene
from llm_service import LLMService
from papers import PaperClient, SkipPaper, TrainingError, decode_image, encode_image, options
from storage import normalize_term

RUBRIC = {
    "科学准确性": 30, "科学严谨性": 25, "逻辑与清晰度": 20, "学术表达": 15, "语法与规范": 10,
}
PREPARE = """你是化学、材料、能源和环境研究的中英双语编辑。为英文回译训练翻译一段真实论文和对应图注。
先判断该段是否围绕明确对象包含观察和解释、比较或推论，凭本段和图示可理解。
若依赖缺失图表、论证截断、内容混乱或配图含第三方授权限制，返回 {"usable":false}。
否则自然、准确地翻译成简体中文。完整保留比较基准、实验条件、因果方向、显著性和不确定性。
每个形如 [[0]] 的标记都是原文中的一个受保护的量、图号或化学式片段。
逐字保留每个标记一次，不添加数字，不自行换算、推测或回答。段落和每条图注分别翻译。
返回 {"usable":true,"chinese":"段落中文","captions":["第一幅图的中文图注"]}，图注与输入顺序及数量一致。"""

# 不对化学式、数量级、正负号或面板编号做浮点近似。
_FIG = (r"(?:(?<![A-Za-z])Fig(?:ure)?s?\.?|图)\s*\d+[a-zA-Z]?"
        r"(?:\s*[–-]\s*[a-zA-Z])?(?![A-Za-z])")
_POWER = r"(?:[⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹]+|[−-]\d+|\^[+−-]?\d+)"
_UNIT = (r"(?:(?:wt|at|vol|mol)\.?\s*%|[%‰]|°\s*[CF]|℃|Å|"
         r"[kMGTdcmµμunpf]?(?:mol|min|rpm|ppm|ppb|Da|Pa|bar|Hz|eV|Ah|Wh|atm|cal|torr|"
         r"m|g|L|l|K|M|A|V|W|J|F|s|h|d|Ω|S|N|C|T))"
         rf"(?:{_POWER})?(?![a-zA-Z])")
_NUMBER = (r"[+−-]?\d+(?:[,.]\d+)*(?:[eE][+−-]?\d+)?"
           rf"(?:\s*[×x]\s*10{_POWER})?")
_VALUE = (rf"(?:[<>≤≥≈~∼]\s*)?{_NUMBER}(?:\s*[±–]\s*{_NUMBER})?"
          rf"(?:\s*{_UNIT}(?:[\s/·]+{_UNIT})*)?")
_ANCHORS = re.compile(rf"{_FIG}|{_VALUE}|[⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉]+|°C|℃|%")


def protect(source):
    anchors = []

    def mark(match):
        anchors.append(match[0])
        return "[[" + str(len(anchors)-1) + "]]"

    return _ANCHORS.sub(mark, source), anchors


def _signature(text):
    def norm(value):
        value = re.sub(r"^(Fig(?:ure)?s?\.?|图)", "图", value)
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("−", "-")
    return Counter(norm(m[0]) for m in _ANCHORS.finditer(text))


def checked_translation(text, source, anchors):
    if not isinstance(text, str) or not re.search(r"[\u4e00-\u9fff]", text):
        return ""
    indices = [int(n) for n in re.findall(r"\[\[(\d{1,5})\]\]", text)]
    if sorted(indices) != list(range(len(anchors))):
        return ""
    text = re.sub(r"\[\[(\d{1,5})\]\]", lambda m: anchors[int(m[1])], text.strip())
    if "[[" in text or "]]" in text or _signature(source) != _signature(text):
        return ""
    return text


def prepare(service, task):
    source = [task["original"], *(fig["original"] for fig in task["figures"])]
    masked = [protect(s) for s in source]
    result = service.structured(PREPARE, {
        "passage": masked[0][0], "captions": [v[0] for v in masked[1:]],
        "protected_values": [v[1] for v in masked],
    })
    if result.get("usable") is False:
        return False
    captions = result.get("captions")
    if result.get("usable") is not True or not isinstance(captions, list) or len(captions) != len(source)-1:
        return False
    texts = [result.get("chinese"), *captions]
    translations = [checked_translation(text, src, pair[1])
                    for text, src, pair in zip(texts, source, masked)]
    if not all(translations):
        return False
    task["chinese"] = translations[0]
    task["source"]["translation_model"] = service.model
    for fig, text in zip(task["figures"], translations[1:]):
        fig["chinese"] = text
    return True


def select_task(cfg, used, seen, same_task=None, cancelled=lambda: False):
    settings = options(cfg)
    service = LLMService.from_config(cfg)
    same = ""
    if same_task:
        same = same_task["pmcid"]
        settings.update(journals=[same_task["source"]["issn"]],
                        start=same_task["year"], end=same_task["year"])
    with PaperClient(cancelled) as client:
        return client.select(settings, used, lambda task: not cancelled() and prepare(service, task),
                             same=same, seen=seen)


def fetch_images(task, cancelled=lambda: False):
    with PaperClient(cancelled) as client:
        images = []
        for fig in task["figures"]:
            try:
                blob = client.resource(fig["resource"], task["pmcid"])
                decode_image(blob)
                images.append(blob)
            except SkipPaper as exc:
                raise TrainingError("原图已不可用，保留历史缩略图。") from exc
        return images


def grade_for(score):
    return next(g for cutoff, g in ((90, "A"), (80, "B"), (70, "C"), (60, "D"), (0, "E"))
                if score >= cutoff)


def public_prompt(task):
    return dict(chinese=task["chinese"], figures=[
        dict(label=f["label"], caption=f["chinese"]) for f in task["figures"]
    ])


def _required(data, key):
    if not isinstance(data, dict):
        raise TrainingError("模型应返回结构化反馈，请重试。")
    text = data.get(key)
    if not isinstance(text, str) or not text.strip():
        raise TrainingError("模型反馈缺少必要字段，请重试。")
    return text.strip()


def _image_url(blob):
    image = decode_image(blob, limit=2000)
    raw = encode_image(image, "JPEG", 93)
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


REVIEW = """你是严谨、尊重作者表达自由的科研英文写作教练。只依据题面、图注、实际可见的图和学员作答独立评阅。
英文答案无需匹配任何固定句法、词汇或语序。准确而自然的改述应获高分。不要泄露或臆造论文原文。
按维度给整数分及简短中文理由：
科学准确性 0–30，核查数值、单位、对象、实验条件、比较基准和变化方向；
科学严谨性 0–25，区分观察与机理，警惕相关与因果混同、证据强度和结论边界；
逻辑与清晰度 0–20，检视段内论证、衔接与指代；学术表达 0–15，术语与搭配；
语法与规范 0–10，时态冠词、主谓一致、标点和量纲格式。
同一错误避免重复扣分。不能凭空补充实验或要求中文题面没有提供的事实。
如题面可能有误或无法读图，指出证据不足并避免据此扣分。空洞、无关或照抄指令的回答不能得高分。
返回 {"scores":{"科学准确性":0,"科学严谨性":0,"逻辑与清晰度":0,"学术表达":0,"语法与规范":0},
"reasons":{"科学准确性":"...","科学严谨性":"...","逻辑与清晰度":"...","学术表达":"...","语法与规范":"..."},
"strength":"具体优点或现状","issues":[{"category":"事实错误/推断过强/逻辑衔接/语言规范/可选文风之一",
"quote":"严格逐字摘自作答的连续原句或短语","problem":"问题","reason":"理由","direction":"修改方向，不代写整段"}],
"image_checked":false,"image_notes":"若能看图，具体说明核查了哪些面板和对应关系；否则为空串",
"prompt_issue":"疑似题面错误，没有则留空"}。
逐项反馈使用中文，最多 8 项，确无问题时可为空数组，不生造问题。"""


def evaluate(service, task, body, images=(), vision="auto"):
    prompt = public_prompt(task)
    data = {**prompt, "answer": body}
    urls = []
    if vision != "text" and images and len(images) == len(task["figures"]):
        urls = [_image_url(img) for img in images]
    if urls:
        try:
            result = service.structured(REVIEW + "\n随附原图依图注排序，逐一核查。", data, images=urls)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 413, 415, 422):
                raise
            urls = []
    if not urls:
        result = service.structured(REVIEW + "\n未提供原图。只核对题面和文字图注，image_checked 必须为 false。", data)

    scores, reasons = {}, {}
    if (not isinstance(result, dict) or not isinstance(result.get("scores"), dict)
            or not isinstance(result.get("reasons"), dict) or not isinstance(result.get("issues"), list)):
        raise TrainingError("模型反馈格式有误，请重新提交。")
    for name, maximum in RUBRIC.items():
        score = result["scores"].get(name)
        if type(score) is not int or not 0 <= score <= maximum:
            raise TrainingError("模型返回了无效分项分数，已保留草稿，请重新提交。")
        scores[name] = score
        reasons[name] = _required(result["reasons"], name)
    issues = []
    for entry in result["issues"][:8]:
        issue = {k: _required(entry, k) for k in ("category", "quote", "problem", "reason", "direction")}
        # 不把模型自行改写的句子展示为学员原句。
        if " ".join(issue["quote"].split()) not in " ".join(body.split()):
            issue["quote"] = ""
        issues.append(issue)
    notes = result.get("image_notes")
    checked = bool(urls and result.get("image_checked") is True
                   and isinstance(notes, str) and notes.strip())
    feedback = dict(scores=scores, reasons=reasons, strength=_required(result, "strength"),
                    issues=issues, image_checked=checked,
                    image_notes=notes.strip() if checked else "",
                    prompt_issue=str(result.get("prompt_issue") or ""))
    score = sum(scores.values())
    return dict(body=body, prompt=prompt, feedback=feedback,
                score=score, grade=grade_for(score), model=service.model)


COMPARE = """你是科研论文语言和论证编辑。学员已独立完成写作，现在进行对照教学。
论文原文也可能有过度推断、表述模糊、证据不足或不够简洁的问题。不能用原文措辞相似度评判。
明确指出学员值得保留或优于原文的表达，真实评价论文的优点、局限和优化依据，标出题面误译。
给出一版严谨、清晰、准确且保留事实和图号的独立英文改写，不引入新结论。不得捏造证据。
从学员稿、原文或改写中选取 2 到 5 个值得积累的词或固定搭配。例句须逐字来自所给原段落、作答或你的改写。
返回 {"rewrite":"英文改写","student":"中文评价学员稿","published":"中文评价期刊原文",
"notes":"中文说明改写理由和证据边界","prompt_issue":"题面有错误时给出中文修正建议，正常则留空",
"vocabulary":[{"term":"英文单词或固定短语","pos":"词性","meaning":"中文义","sentence":"完整英文例句",
"translation":"例句中文译文","usage":"中文用法","purpose":"表达功能"}]}。
表达功能必须选用以下类别：""" + "、".join(PURPOSES)


def compare(service, task, attempt):
    data = dict(**attempt["prompt"], answer=attempt["body"], published=task["original"],
                original_captions=[f["original"] for f in task["figures"]])
    response = service.structured(COMPARE, data)
    result = {k: _required(response, k) for k in ("rewrite", "student", "published", "notes")}
    result["prompt_issue"] = str(response.get("prompt_issue") or "")
    result["model"] = service.model
    result["vocabulary"] = []
    texts = [normalize_term(x) for x in (data["answer"], data["published"], result["rewrite"])]
    vocabulary = response.get("vocabulary")
    seen = set()
    for item in (vocabulary[:5] if isinstance(vocabulary, list) else []):
        keys = ("term", "pos", "meaning", "sentence", "translation", "usage", "purpose")
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) for k in keys):
            continue
        clean = {k: item[k].strip() for k in keys}
        term, sentence = normalize_term(clean["term"]), normalize_term(clean["sentence"])
        if (clean["purpose"] in PURPOSES and clean["meaning"] and term and term not in seen
                and re.search(r"[a-z]", term) and re.search(r"(?<![a-z])"+re.escape(term)+r"(?![a-z])", sentence)
                and any(sentence in t for t in texts) and len(term.split()) <= 5):
            result["vocabulary"].append(clean)
            seen.add(term)
    return result


def add_expression(store, item):
    card = store.save_new_vocab(
        item["term"], "phrase" if " " in item["term"] else "word", "",
        [dict(pos=item["pos"], meaning=item["meaning"])],
        item["sentence"], item["translation"], item["usage"], auto_analyze=True,
    )
    sentence = " ".join(item["sentence"].split())
    sid = next(s["id"] for s in card["sentences"] if s["sentence"] == sentence)
    set_scene(store, card["id"], sid, "学术论文", item["purpose"], locked=False, origin="training")
    return card

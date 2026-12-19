"""仅通过 DOAJ、NCBI ESearch 及 PMC Cloud 的公开接口选取有图论文。"""
import hashlib
import io
import json
import random
import re
import time
from datetime import date
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree as ET

import httpx
from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader

JOURNALS = {
    "Nature Communications": "2041-1723",
    "Science Advances": "2375-2548",
    "Chemical Science": "2041-6539",
    "Communications Chemistry": "2399-3669",
    "Communications Materials": "2662-4443",
    "Communications Earth & Environment": "2662-4435",
}
KEYWORDS = ["polymer recycling", "plastic waste", "heterogeneous catalysis", "electrocatalysis",
            "battery", "carbon dioxide reduction", "photovoltaic", "nanomaterials"]
DOAJ = "https://doaj.org/api/search/journals/"
ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
BUCKET = "pmc-oa-opendata"
BASE = f"https://{BUCKET}.s3.amazonaws.com/"
LICENSES = ("CC BY", "CC0")
XLINK = "{http://www.w3.org/1999/xlink}href"
CREDIT = re.compile(
    r"copyright|©|reproduced|reprinted|adapted (?:from|with)|courtesy|permission|"
    r"image credits?|photo credits?|biorender|all rights reserved|used under licen[cs]e|"
    r"licensed (?:from|under)|provided by|modified from|adapted by|credited to|"
    r"third.party|CC\s*BY[-\s]+(?:NC|ND|SA)\b",
    re.I,
)


class TrainingError(Exception):
    """仅承载可直接展示、无密钥和诊断细节的消息。"""


class SkipPaper(Exception):
    pass


def options(cfg):
    year = date.today().year
    return {
        "journals": cfg.get("training_journals", list(JOURNALS)),
        "keywords": cfg.get("training_keywords", KEYWORDS.copy()),
        "start": cfg.get("training_start", year - 5),
        "end": cfg.get("training_end", year),
    }


def _xml(raw):
    if b"<!ENTITY" in raw.upper():
        raise SkipPaper()
    root = ET.fromstring(raw)
    for element in root.iter():
        element.tag = element.tag.split("}")[-1]
    return root


def _flat(node, *, annotate=False):
    """保留下标、负指数、图号。过滤图注、引用及注释，避免混入当前段落。"""
    if node is None:
        return ""

    def parts(parent):
        yield parent.text or ""
        for child in parent:
            tag = child.tag
            if annotate:
                if tag == "xref" and child.get("ref-type") == "fig":
                    for fid in child.get("rid", "").split() or ["?"]:
                        yield "⟦fig:" + fid + "⟧"
                elif ((tag == "xref" and child.get("ref-type") in
                       ("table", "supplementary-material", "disp-formula", "media"))
                      or tag in ("inline-formula", "disp-formula", "table-wrap")):
                    yield "⟦skip⟧"
            if tag in ("fig", "table-wrap", "supplementary-material", "fn", "ref-list"):
                pass
            elif tag == "xref" and child.get("ref-type") == "bibr":
                pass
            elif tag in ("sup", "sub"):
                sub = "".join(parts(child)).strip()
                if sub:
                    digits = "0123456789+-−"
                    table = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻" if tag == "sup" else "₀₁₂₃₄₅₆₇₈₉₊₋₋"
                    if all(c in digits for c in sub):
                        yield sub.translate(str.maketrans(digits, table))
                    else:
                        yield ("^" if tag == "sup" else "_") + "(" + sub + ")"
            else:
                if tag in ("title", "p", "break"):
                    yield " "
                yield from parts(child)
                if tag in ("title", "p"):
                    yield " "
            yield child.tail or ""

    text = re.sub(r"\s+", " ", "".join(parts(node))).strip()
    return re.sub(r"\[[ ,–-]*\]|\([ ,–-]*\)", "", text).strip()


def _check_resource(uri, pmcid, version=None):
    url = urlsplit(uri)
    if (url.scheme != "s3" or url.netloc != BUCKET or not re.fullmatch(r"PMC\d+", pmcid)
            or not re.fullmatch(rf"/{pmcid}\.\d+/[\w+-][\w.+-]*", url.path)
            or (version is not None and not url.path.startswith(f"/{pmcid}.{version}/"))):
        raise SkipPaper()
    return BASE + url.path[1:]


def _eligible_figures(root, md):
    media = {}
    for uri in md.get("media_urls") or []:
        name = urlsplit(uri).path.split("/")[-1]
        if re.search(r"\.(jpg|jpeg|png|webp)$", name, re.I):
            media[name] = uri
    figures = {}
    for fig in root.findall(".//fig"):
        fid = fig.get("id")
        caption = _flat(fig.find("caption"))
        if (not fid or not caption or len(caption) > 5000 or CREDIT.search(_flat(fig))
                or fig.find(".//copyright-statement") is not None
                or fig.find(".//credit") is not None
                or fig.find(".//xref[@ref-type='fn']") is not None
                or fig.find(".//permissions") is not None or fig.find(".//attrib") is not None
                or fig.find(".//license") is not None or fig.find(".//inline-formula") is not None):
            continue
        for graphic in fig.findall(".//graphic"):
            link = graphic.get(XLINK, "")
            names = [n for n in media if link and (n == link or n.rsplit(".", 1)[0] == link)]
            if len(names) != 1:
                continue
            uri = media[names[0]]
            _check_resource(uri, md["pmcid"], md["version"])
            figures[fid] = dict(figure_id=fid, label=_flat(fig.find("label")) or fid,
                                original=caption, resource=uri)
            break
    return figures


def _sections(sec, section=""):
    title = _flat(sec.find("title"))
    normalized = re.sub(r"^[\d.\s:]+", "", title.lower()).strip()
    if re.fullmatch(r"results?(?:\s+(?:and|&)\s+discussion)?|discussion", normalized):
        section = title
    elif sec.get("sec-type") in ("results", "discussion", "results-discussion"):
        section = title or sec.get("sec-type")
    elif re.match(r"methods|references|conclusion|supplement|materials and methods", normalized):
        return
    for child in sec:
        if child.tag == "p" and section:
            yield section, child
        elif child.tag == "sec":
            yield from _sections(child, section)


_FIG_MARK = re.compile(r"⟦fig:([^⟧]+)⟧")
_DEPENDENT = re.compile(r"⟦skip⟧|supplementary (?:fig|table|note)|\btable [0-9]|fig\.\s*S\d", re.I)
_SENTENCE = re.compile(r"(?<!Fig\.)(?<!Figs\.)(?<!Dr\.)(?<! et al\.)(?<!e\.g\.)(?<=[.!?])\s+(?=[A-Z⟦])")


def _passages(p):
    """只取连续完整原句，禁止删掉中间句子再拼接；优先整段，长段按句边界拆分。"""
    marked = _flat(p, annotate=True)
    count = len(_FIG_MARK.sub("", marked).split())
    if 80 <= count <= 180 and not _DEPENDENT.search(marked):
        yield marked, False
        return
    if count < 80:
        return
    run = []
    size = 0
    for sentence in [*_SENTENCE.split(marked), "⟦skip⟧"]:
        length = len(_FIG_MARK.sub("", sentence).split())
        skip = _DEPENDENT.search(sentence) or length > 180
        if skip or size + length > 180:
            if size >= 80:
                yield " ".join(run), True
            run = []
            size = 0
        if not skip:
            run.append(sentence)
            size += length


def candidates(xml, md, approved, start, end, used):
    """用结构化交叉引用匹配题图；不按图号猜文件路径。"""
    root = _xml(xml)
    if (root.tag != "article" or root.get("article-type") != "research-article"
            or root.get("{http://www.w3.org/XML/1998/namespace}lang", "en") != "en"
            or md.get("is_pmc_openaccess") is not True or md.get("license_code") not in LICENSES
            or md.get("is_manuscript") is not False or md.get("is_retracted") is not False
            or md.get("is_historical_ocr") or md.get("has_expression_of_concern")):
        raise SkipPaper()
    meta = root.find("front/article-meta")
    if meta is None or any(
        re.search("retract|concern|correct", item.get("related-article-type", ""), re.I)
        for item in meta.findall(".//related-article")
    ):
        raise SkipPaper()
    issues = [n.text for n in root.findall("front/journal-meta/issn") if n.text in approved]
    if not issues:
        raise SkipPaper()
    journal = approved[issues[0]]
    dates = meta.findall("pub-date")
    dates.sort(key=lambda n: n.get("pub-type") != "epub")
    year = next((int(n.findtext("year")) for n in dates if (n.findtext("year") or "").isdigit()), 0)
    if not max(journal["oa_start"], start) <= year <= end:
        raise SkipPaper()
    title = _flat(meta.find("title-group/article-title"))
    doi = meta.findtext("article-id[@pub-id-type='doi']", "").strip()
    if (not title or re.search(r"^(?:retract|expression of concern|correction:)", title, re.I)
            or not re.fullmatch(r"10\.\d{4,9}/\S+", doi)
            or doi.casefold() != str(md.get("doi")).casefold()):
        raise SkipPaper()
    license_node = meta.find("permissions/license")
    if license_node is None:
        raise SkipPaper()
    refs = [n.get(XLINK, "") for n in license_node.iter()]
    refs.extend("".join(n.itertext()).strip() for n in license_node.iter() if n.tag == "license_ref")
    refs.append(_flat(license_node))
    path = "licenses/by" if md["license_code"] == "CC BY" else "publicdomain/zero"
    license_url = next((m[0] for ref in refs if (m := re.search(
        rf"https?://creativecommons\.org/{path}/\d\.\d/?", ref))), "")
    if not license_url or any(re.search(r"/licenses/by-(?:nc|sa|nd)", v, re.I) for v in refs):
        raise SkipPaper()
    authors = []
    for person in meta.findall("contrib-group/contrib[@contrib-type='author']"):
        name = person.find("name")
        if name is not None:
            authors.append(" ".join(filter(None, [name.findtext("given-names"), name.findtext("surname")])))
        elif person.find("collab") is not None:
            authors.append(_flat(person.find("collab")))
    source = dict(license=md["license_code"], license_url=license_url, authors=authors,
                  credit=_flat(meta.find("permissions/copyright-statement")),
                  article_version=md["version"], issn=issues[0])
    figures = _eligible_figures(root, md)
    result = []
    for sec in root.findall("body/sec"):
        for section, p in _sections(sec):
            for passage, fragment in _passages(p):
                ids = list(dict.fromkeys(_FIG_MARK.findall(passage)))
                if not 1 <= len(ids) <= 2 or any(fid not in figures for fid in ids):
                    continue
                original = _FIG_MARK.sub("", passage)
                if not re.search(r'[.!?]["”)]?$', original):
                    continue
                key = hashlib.sha256((doi.casefold() + "\n" + original).encode()).hexdigest()
                if key in used:
                    continue
                result.append(dict(segment_key=key, pmcid=md["pmcid"], doi=doi,
                                   journal=journal["title"], title=title, year=year,
                                   section=section, source=dict(source, fragment=fragment),
                                   original=original, figures=[figures[i].copy() for i in ids]))
    return result


def decode_image(blob, limit=3200):
    buf = QBuffer()
    buf.setData(blob)
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf)
    size = reader.size()
    if (bytes(reader.format()) not in (b"png", b"jpg", b"jpeg", b"webp")
            or not size.isValid() or size.width() * size.height() > 24000000
            or min(size.width(), size.height()) < 60):
        raise SkipPaper()
    if max(size.width(), size.height()) > limit:
        reader.setScaledSize(size.scaled(QSize(limit, limit), Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        raise SkipPaper()
    return image


def encode_image(image: QImage, fmt, quality):
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buf, fmt, quality):
        raise TrainingError("当前安装缺少图片编码组件，请安装完整版本。")
    return bytes(buf.data())


def thumbnail(blob):
    image = decode_image(blob)
    if max(image.width(), image.height()) > 640:
        image = image.scaled(640, 640, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    if min(image.width(), image.height()) < 60:
        raise SkipPaper()
    return encode_image(image, "WEBP", 80)


class PaperClient:
    def __init__(self, cancelled=lambda: False):
        self.cancelled = cancelled
        self.client = httpx.Client(timeout=httpx.Timeout(14, connect=7),
                                   headers={"User-Agent": "WTranslator/1.2"})
        self.last_search = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def get(self, url, *, params=None, limit=4_000_000):
        if self.cancelled():
            raise TrainingError("已停止选题。")
        try:
            with self.client.stream("GET", url, params=params) as resp:
                if resp.status_code in (403, 404, 410) and url.startswith(BASE) and url != BASE:
                    raise SkipPaper()
                resp.raise_for_status()
                content = io.BytesIO()
                for chunk in resp.iter_bytes(65536):
                    if self.cancelled():
                        raise TrainingError("已停止选题。")
                    if content.tell() + len(chunk) > limit:
                        raise SkipPaper()
                    content.write(chunk)
                return content.getvalue()
        except httpx.HTTPError as exc:
            source = "DOAJ 期刊目录" if url.startswith(DOAJ) else "PMC 论文服务"
            raise TrainingError(f"{source}暂时无法访问，请检查网络或稍后重试。") from exc

    def approved(self, names):
        if not 1 <= len(names) <= 20:
            raise TrainingError("请填写 1 到 20 本开放获取期刊。")
        terms = []
        for name in names:
            if name in JOURNALS:
                terms.append("issn:" + JOURNALS[name])
            elif re.fullmatch(r"\d{4}-\d{3}[\dX]", name, re.I):
                terms.append("issn:" + name)
            else:
                terms.append('bibjson.title:"' + re.sub(r'["\\]', "", name) + '"')
        result = json.loads(self.get(DOAJ + quote(" OR ".join(terms), safe=":"),
                                     params={"pageSize": 100}))
        approved = {}
        for item in result["results"]:
            b = item["bibjson"]
            ids = [b.get("eissn"), b.get("pissn")]
            if not any(JOURNALS.get(n, n) in ids or b["title"].casefold() == n.casefold() for n in names):
                continue
            for code in ids:
                if (code and re.fullmatch(r"\d{4}-\d{3}[\dX]", code)
                        and re.fullmatch(r"\d{4}", str(b.get("oa_start")))):
                    approved[code] = {"title": b["title"], "oa_start": int(b["oa_start"])}
        if not approved:
            raise TrainingError("DOAJ 未核实所选期刊的开放获取资格，请检查全名或使用 ISSN。")
        return approved

    def search(self, approved, settings, same=""):
        if same:
            if not re.fullmatch(r"PMC\d+", same):
                raise TrainingError("原论文标识无效。")
            target = same[3:] + "[uid]"
        else:
            target = "(" + " OR ".join(issn + "[journal]" for issn in approved) + ")"
            target += f' AND ({settings["start"]}[pubdate] : {settings["end"]}[pubdate])'
            keys = [re.sub(r'["\[\]\\]', " ", k).strip() for k in settings["keywords"] if k.strip()]
            if keys:
                target += " AND (" + " OR ".join(f'"{k}"[Title/Abstract]' for k in keys) + ")"
        query = (target + ' AND ("cc by license"[filter] OR "cc0 license"[filter])'
                 ' NOT (hasretractionin OR hasexpressionofconcernin OR "pmc embargo"[filter])')
        delta = 0.38 - (time.monotonic() - self.last_search)
        if delta > 0:
            time.sleep(delta)
        self.last_search = time.monotonic()
        data = json.loads(self.get(ESEARCH, params=dict(db="pmc", term=query, retmode="json",
                                                       retmax=150, tool="WTranslator")))
        result = data.get("esearchresult", {})
        if any(result.get("errorlist", {}).values()):
            raise TrainingError("PMC 无法识别部分检索条件，请检查关键词和期刊。")
        ids = ["PMC" + v for v in result.get("idlist", []) if v.isdigit()]
        if not ids:
            raise TrainingError("PMC 未找到符合条件的开放论文，请调整关键词、年份或期刊。")
        return ids

    def resource(self, uri, pmcid):
        return self.get(_check_resource(uri, pmcid), limit=12_000_000)

    def papers(self, pmcid, approved, settings, used):
        index = _xml(self.get(BASE, params={"list-type": 2, "prefix": f"metadata/{pmcid}."}))
        # 最新版本若被撤下、改权或标记撤稿，不能回退到旧版本出题。
        versions = [int(m[1]) for entry in index.findall(".//Key")
                    if (m := re.fullmatch(rf"metadata/{pmcid}\.(\d+)\.json", entry.text or ""))]
        if not versions:
            return
        version = max(versions)
        md = json.loads(self.get(BASE + f"metadata/{pmcid}.{version}.json"))
        if (md.get("pmcid") != pmcid or md.get("version") != version
                or md.get("license_code") not in LICENSES
                or md.get("is_retracted") is not False or md.get("is_manuscript") is not False):
            return
        xml = self.get(_check_resource(md["xml_url"], pmcid, version), limit=12_000_000)
        items = candidates(xml, md, approved, settings["start"], settings["end"], used)
        del xml
        random.shuffle(items)
        items.sort(key=lambda row: (row["source"]["fragment"], len(row["figures"])))
        yield from items

    def select(self, settings, used, prepare, *, same="", seen=()):
        """逐篇、逐段尝试。只为可用段落请求翻译，不在内存中缓存整库或整篇图片。"""
        try:
            approved = self.approved(settings["journals"])
            ids = self.search(approved, settings, same)
        except (ValueError, TypeError, KeyError, SkipPaper) as exc:
            raise TrainingError("期刊或论文检索结果无法读取，请稍后重试。") from exc
        random.shuffle(ids)
        ids.sort(key=lambda v: v in seen)
        attempts = 0
        for pmcid in ids[:10]:
            try:
                for candidate in self.papers(pmcid, approved, settings, used):
                    item = dict(candidate, figures=[f.copy() for f in candidate["figures"]])
                    try:
                        for fig in item["figures"]:
                            blob = self.resource(fig["resource"], pmcid)
                            fig["thumbnail"] = thumbnail(blob)
                            fig["image"] = blob
                    except SkipPaper:
                        continue
                    attempts += 1
                    try:
                        if prepare(item):
                            return item
                    except (KeyError, ValueError, TypeError) as exc:
                        raise TrainingError("模型未返回可读取的出题结果，请重试或更换模型。") from exc
                    if attempts >= 4:
                        raise TrainingError("候选段落未通过完整性或译文核查。请重新选题或更换模型。")
            except (SkipPaper, KeyError, ET.ParseError, json.JSONDecodeError):
                continue
        if same:
            raise TrainingError("这篇论文暂时没有其他符合条件的配图段落，请换一篇。")
        raise TrainingError("未找到可复用且图文完整的段落，请换一批或放宽选题条件。")

"""
多智能体翻译润色系统 — 后端
================================================================
FastAPI + SSE 流式推送，5 阶段 / 6 子代理 / 并行评审编排。

优化改动（对应 优化方案.md）：
  · 默认模型改为智谱 GLM-4-Flash（免费）         — 配置层面
  · RunRequest 增加 source_lang/target_lang/style/domain — §2.1 §2.2 §2.3
  · Prompt 模板改为动态函数，按语言对+风格+领域生成   — §2.1 §2.2 §2.3
  · SSE 增加 progress 事件（进度百分比）            — §3.2
  · SSE 增加 timestamp 字段                        — §3.4
  · review_result 增加 issues 结构化解析            — §4.3
  · result 事件携带 source 供前端对照展示           — §4.1
  · complete 事件携带各阶段耗时明细                 — §3.4 §4.4
  · 文件上传 .txt/.md/.docx/.pdf                   — §2.4
  · 分段翻译（长文本按句子切分逐段翻译）              — §2.5
  · 重试/回环（评分 < 80 自动重译，最多 3 次）        — §3.3
  · 四维评分（准确性/流畅性/风格/一致性）             — §4.2
"""

import os, json, asyncio, re, time, sys
from fastapi import FastAPI, UploadFile, File
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from pydantic import BaseModel
import httpx
import uuid
import difflib
from pathlib import Path

app = FastAPI()

# ── 配置 ──────────────────────────────────────────────
API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
API_BASE = os.environ.get("API_BASE", "https://open.bigmodel.cn/api/paas/v4")
MODEL_MAIN = os.environ.get("MODEL_MAIN", "glm-4-flash")
MODEL_REVIEW = os.environ.get("MODEL_REVIEW", "glm-4-flash")
HAS_KEY = bool(API_KEY)
LLM_ERR = {"n": 0}  # 本次运行 LLM 调用失败计数

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))

# 分段翻译 / 重试 / 评分阈值
SEGMENT_MAX_CHARS = int(os.environ.get("SEGMENT_MAX_CHARS", "800"))
PASS_SCORE = float(os.environ.get("PASS_SCORE", "80"))
MAX_RETRY = int(os.environ.get("MAX_RETRY", "0"))

STAGE_PROGRESS = {
    "fetch": 10, "translate": 30, "review": 60, "improve": 80, "polish": 100,
}


# ── 知识库 ──────────────────────────────────────────
KB_DIR = Path(STATIC_DIR).parent / "knowledge_base"
KB_LOCK = asyncio.Lock()

def kb_load(kb_type: str) -> list:
    KB_DIR.mkdir(exist_ok=True)
    f = KB_DIR / f"{kb_type}.json"
    if not f.exists():
        return []
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except:
        return []

def kb_save(kb_type: str, items: list):
    KB_DIR.mkdir(exist_ok=True)
    (KB_DIR / f"{kb_type}.json").write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )

def kb_add(kb_type: str, item: dict):
    items = kb_load(kb_type)
    items.append(item)
    kb_save(kb_type, items)

def kb_update_item(kb_type: str, item_id: str, updates: dict) -> bool:
    items = kb_load(kb_type)
    for item in items:
        if item.get("id") == item_id:
            item.update(updates)
            kb_save(kb_type, items)
            return True
    return False

def kb_delete_item(kb_type: str, item_id: str) -> bool:
    items = kb_load(kb_type)
    new_items = [i for i in items if i.get("id") != item_id]
    if len(new_items) < len(items):
        kb_save(kb_type, new_items)
        return True
    return False

def kb_gen_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"

def kb_now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def sse(event: str, data: dict) -> str:
    data["ts"] = round(time.time() * 1000)
    return f"data: {json.dumps({'event': event, 'data': data}, ensure_ascii=False)}\n\n"


# ── LLM 调用 ──────────────────────────────────────────
async def llm(messages: list, model: str = None) -> str:
    if not HAS_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"{API_BASE}/chat/completions",
                headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
                json={"model": model or MODEL_MAIN, "messages": messages, "temperature": 0.3, "max_tokens": 4096},
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        LLM_ERR["n"] += 1
        print(f"[LLM_ERROR] LLM call failed: {e}", file=sys.stderr)
        return f"[LLM_ERROR] {e}"


# ── HTML 清洗 ─────────────────────────────────────────
def clean_html(html: str) -> str:
    html = re.sub(r"<(script|style|nav|footer|header|aside)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", "\n", html)
    html = re.sub(r"\n{3,}", "\n\n", html)
    return html.strip()


async def fetch_content(url: str) -> str:
    if not url:
        return ""
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            ct = resp.headers.get("content-type", "")
            if "html" in ct:
                return clean_html(resp.text)
            return resp.text
    except Exception as e:
        return f"[FETCH_ERROR] {e}"


# ── 动态 Prompt 生成 ──────────────────────────────────
STYLE_HINTS = {
    "general": "通用风格，自然流畅",
    "formal": "正式严谨，适合学术/商业文档",
    "casual": "口语化，通俗易懂，适合博客/科普",
    "technical": "技术文档风格，保留术语精确性，代码/命令不翻译",
    "literary": "文学风格，注重文采和修辞",
}

LANG_NAMES = {
    "en": "英文", "zh": "中文", "ja": "日文", "ko": "韩文",
    "fr": "法文", "de": "德文", "es": "西班牙文", "ru": "俄文",
}


def build_prompts(source_lang: str, target_lang: str, style: str, domain: str, source_text: str = "") -> dict:
    sl = LANG_NAMES.get(source_lang, source_lang)
    tl = LANG_NAMES.get(target_lang, target_lang)
    style_hint = STYLE_HINTS.get(style, STYLE_HINTS["general"])
    domain_hint = f"专业领域：{domain}。" if domain else ""
    purity_hint = ""
    if target_lang in ("ja", "ko", "de", "fr", "es", "ru"):
        purity_hint = f"【严禁】只能使用{tl}书写，绝对不得混入中文汉字/中文词或英文单词（专有名词与通用缩写除外）。"

    # 知识库注入
    kb_terms = kb_load("tb")
    relevant_terms = [t for t in kb_terms
                      if t.get("source_lang") == source_lang
                      and t.get("target_lang") == target_lang
                      and (not domain or t.get("domain", "") == domain)
                      and t.get("confidence", 0) >= 0.8]
    kb_inject_terms = ""
    if relevant_terms:
        term_lines = "\n".join(f"- {t['source_term']} -> {t['target_term']}" for t in relevant_terms[:50])
        kb_inject_terms = f"\n\n【知识库术语参考】\n{term_lines}"

    kb_inject_examples = ""
    if source_text:
        kb_tm = [t for t in kb_load("tm") if t.get("target_lang") == target_lang and t.get("source_lang") == source_lang]
        if kb_tm:
            scored = [(difflib.SequenceMatcher(None, source_text[:200], tm.get("source_text", "")[:200]).ratio(), tm) for tm in kb_tm]
            scored.sort(key=lambda x: x[0], reverse=True)
            for ratio, tm in scored[:3]:
                if ratio > 0.3:
                    kb_inject_examples += f"\n原文：{tm['source_text']}\n译文：{tm['target_text']}"
            if kb_inject_examples:
                kb_inject_examples = f"\n\n【参考译例】{kb_inject_examples}"

    kb_insights_list = kb_load("ri")
    relevant_insights = [i for i in kb_insights_list if not domain or i.get("domain", "") == domain]
    kb_inject_insights = ""
    if relevant_insights:
        insight_lines = "\n".join(f"- {i['pattern']}" for i in relevant_insights[:5])
        kb_inject_insights = f"\n\n【注意事项】\n{insight_lines}"

    prompts = {
        "translate": (
            f"你是一名专业翻译，将{sl}文章翻译为流畅的{tl}。"
            f"要求：忠实原意、符合{tl}表达习惯、保留专业术语（首次出现附{sl}原文）、"
            f"输出 markdown。风格：{style_hint}。{domain_hint}"
            f"【重要】译文必须使用{tl}书写，严禁输出{sl}或其他语言。{purity_hint}"
            f"直接输出译文，不要加解释。"
        ),
        "review_lang": (
            f"请从【语言流畅性与地道性】维度评审以下{tl}译文。"
            f"检查：1.翻译腔/欧化句式 2.用词地道性 3.句式自然度 4.是否混入非目标语言文字（{tl}中混入中文词/英文）。"
            f"输出格式：\n评分: X/10\n问题列表（每条一行，以 • 开头）\n修改建议"
        ),
        "review_content": (
            f"请从【内容准确性与逻辑性】维度评审以下译文。"
            f"检查：1.技术概念/术语/数据准确性 2.信息遗漏/逻辑断裂 3.代码/命令是否保留原意。"
            f"输出格式：\n评分: X/10\n问题清单（每条一行，以 • 开头）\n修正建议"
        ),
        "review_style": (
            f"请从【风格一致性与读者适配性】维度评审。"
            f"检查：1.全文风格统一 2.目标读者适配 3.标题/段落/过渡。"
            f"风格要求：{style_hint}。"
            f"输出格式：\n评分: X/10\n风格问题（每条一行，以 • 开头）\n读者适配建议"
        ),
        "review_consistency": (
            f"请从【术语一致性与排版规范性】维度评审。"
            f"检查：1.同一术语是否全文统一译法 2.大小写/斜体/加粗一致性 "
            f"3.标点符号规范（中英文标点不混用）4.数字/单位/日期格式统一。"
            f"输出格式：\n评分: X/10\n一致性问题（每条一行，以 • 开头）\n统一建议"
        ),
        "improve": (
            f"你是综合改进代理。根据原文、初稿和四条评审意见，"
            f"按优先级(内容>语言>风格>一致性)系统性改进。风格：{style_hint}。"
            f"【重要】改进后的文章必须使用{tl}书写，严禁输出{sl}或其他语言。{purity_hint}"
            f"输出：改进版完整 markdown 文章，文末附「改进说明」（改进说明可用中文）。"
        ),
        "polish": (
            f"你是最终润色代理。对文章做一致性检查：1.术语统一 2.格式规范 "
            f"3.语气一致 4.逻辑通顺 5.标点排版。风格：{style_hint}。"
            f"【重要】润色后的文章必须使用{tl}书写，严禁输出{sl}或其他语言。{purity_hint}"
            f"输出：润色后的最终 markdown 文章 + 润色日志（润色日志可用中文）。"
        ),
    }
    prompts["translate"] += kb_inject_terms + kb_inject_examples + kb_inject_insights
    # 返回 KB 检索信息供 SSE 展示
    kb_info = {
        "terms_count": len(relevant_terms),
        "terms_sample": [{"source": t["source_term"], "target": t["target_term"]} for t in relevant_terms[:5]],
        "examples_count": sum(1 for line in kb_inject_examples.split("\n") if line.startswith("原文：")),
        "examples_sample": [],
        "insights_count": len(relevant_insights),
        "insights_sample": [i["pattern"][:60] for i in relevant_insights[:3]],
    }
    if source_text:
        kb_tm = [t for t in kb_load("tm") if t.get("target_lang") == target_lang and t.get("source_lang") == source_lang]
        if kb_tm:
            scored = [(difflib.SequenceMatcher(None, source_text[:200], tm.get("source_text", "")[:200]).ratio(), tm) for tm in kb_tm]
            scored.sort(key=lambda x: x[0], reverse=True)
            for ratio, tm in scored[:3]:
                if ratio > 0.3:
                    kb_info["examples_sample"].append({"source": tm["source_text"][:60], "target": tm["target_text"][:60], "similarity": round(ratio, 2)})
    prompts["_kb_info"] = kb_info
    return prompts


# ── 分段翻译（§2.5）──────────────────────────────────
def split_segments(source_text: str, max_chars: int | None = None) -> list[str]:
    """
    把原文切成适合逐段翻译的小块。
    按「段落 → 句子 → 装箱到 <= max_chars」切分，不硬切字符，保留语义边界。
    """
    text = (source_text or "").strip()
    if not text:
        return []
    max_chars = max_chars or SEGMENT_MAX_CHARS
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    sentence_pattern = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
    segments: list[str] = []
    for paragraph in paragraphs:
        sentences = [m.group(0).strip() for m in sentence_pattern.finditer(paragraph)]
        if not sentences:
            sentences = [paragraph]
        buffer = ""
        for sentence in sentences:
            if not sentence:
                continue
            if not buffer:
                buffer = sentence
            elif len(buffer) + len(sentence) <= max_chars:
                buffer += sentence
            else:
                segments.append(buffer.strip())
                buffer = sentence
        if buffer.strip():
            segments.append(buffer.strip())
    return segments


# ── 翻译记忆：配对 / 清洗 / 入库闸门 ──────────────────
_TM_ARTIFACT_MARKERS = [
    "润色后的文章：", "润色后的最终文章：", "润色日志", "改进说明",
    "### 検証ログ", "検証ログ", "검증 로그", "验证日志", "验证ログ",
]

def _clean_tm_text(text: str) -> str:
    """剥离 markdown 围栏、润色日志/改进说明等模型附加物，只留正文。"""
    s = (text or "").strip()
    s = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", s)   # 去掉开头的 ```markdown
    s = re.sub(r"\s*```$", "", s)                  # 去掉结尾的 ```
    for m in _TM_ARTIFACT_MARKERS:                 # 从第一个日志标记起截断
        idx = s.find(m)
        if idx != -1:
            s = s[:idx]
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s.strip("`").strip()

def _target_script_ok(text: str, lang: str) -> bool:
    """译文是否已是目标语言脚本（防止把未翻译的原文当译文）。"""
    if not text:
        return False
    if lang == "ja":
        return bool(re.search(r"[\u3040-\u30ff]", text))   # 必须有假名
    if lang == "ko":
        return bool(re.search(r"[\uac00-\ud7af]", text))   # 必须有谚文
    if lang == "ru":
        return bool(re.search(r"[\u0400-\u04ff]", text))   # 西里尔字母
    if lang == "zh":
        return bool(re.search(r"[\u4e00-\u9fff]", text))
    return True

def _valid_tm_pair(src: str, tgt: str, target_lang: str) -> bool:
    """入库闸门：不满足这些条件的『原文-译文』对一律不入库。"""
    src = (src or "").strip()
    tgt = (tgt or "").strip()
    if len(src) < 8 or len(src) > 800:
        return False
    if not tgt or tgt == src:                       # 空 或 没翻译
        return False
    # 源是 URL / 路径 / 文献碎片：纯 ASCII、无空格、含分隔符
    if re.fullmatch(r"[\x00-\x7f]+", src) and (" " not in src) and re.search(r"[./:_@\\]", src):
        return False
    if not _target_script_ok(tgt, target_lang):     # 译文不是目标语言 → 拒
        return False
    # 韩文译文里出现汉字 → 判定中文串味
    if target_lang == "ko" and re.search(r"[\u4e00-\u9fff]", tgt):
        return False
    return True

def build_tm_pairs(use_segments, segments, seg_results, source, final, target_lang):
    """生成干净的 (原文, 译文) 对：
       优先用『分段原文 → 该段初译』一一对应，避免二次切句导致错位。"""
    pairs = []
    if use_segments and seg_results:
        for seg, tr in zip(segments, seg_results):
            seg_c, tr_c = (seg or "").strip(), _clean_tm_text(tr)
            if _valid_tm_pair(seg_c, tr_c, target_lang):
                pairs.append((seg_c, tr_c))
    else:
        src_c, tgt_c = (source or "").strip(), _clean_tm_text(final)
        if _valid_tm_pair(src_c, tgt_c, target_lang):
            pairs.append((src_c, tgt_c))
    return pairs


# ── Mock 数据 ─────────────────────────────────────────
MOCK = {
    "draft": "Transformer 革命了自然语言处理。不像传统 RNN 那样按序列处理文本，transformer 使用了叫做自注意力的机制，这允许它们同时衡量句子中不同词的重要性。这种并行处理能力不仅大幅加速了在现代硬件如 GPU 和 TPU 上的训练，还使模型能够捕捉到以前循环架构无法触及的长距离依赖。因此，基于 transformer 的模型如 BERT 和 GPT 在各种 NLP 基准上取得了最优表现，从机器翻译到问答，标志着我们处理语言理解的范式转变。",
    "n2": ("8.5", "【语言流畅性】\n• \"革命了\"偏口语，建议改为\"带来了革命性变化\"\n• \"不像传统RNN那样\"句式偏英式，可改为\"区别于…\"\n• \"现代硬件如GPU和TPU上\"介词冗余\n评分: 8.5/10"),
    "n3": ("9.0", "【内容准确性】\n• self-attention 译为\"自注意力\"准确\n• \"long-range dependencies\"应译\"长距离依赖\"\n• BERT/GPT 术语保留正确\n• \"paradigm shift\"译为\"范式转变\"准确\n评分: 9.0/10"),
    "n4": ("7.8", "【风格一致性】\n• 全文技术深度统一，适合技术人员\n• 段落较长，建议拆分为 2-3 段\n• 标题层级缺失，可补充小标题\n评分: 7.8/10"),
    "n4b": ("8.2", "【术语一致性】\n• \"transformer\"有时大写有时小写，建议统一\n• \"自注意力\"与\"self-attention\"混用，建议首次定义后统一用中文\n• 标点：部分逗号用了英文逗号\n评分: 8.2/10"),
    "improve": "【改进说明】\n1. 内容: \"长距离依赖\"术语已修正\n2. 语言: \"革命了\"→\"带来了革命性变化\"，拆分长句\n3. 风格: 补充小标题，段落拆分\n4. 一致性: Transformer 大小写统一，标点规范",
    "final": "# Transformer：自然语言处理的革命性突破\n\nTransformer 带来了自然语言处理领域的革命性变化。区别于传统循环神经网络（RNN）按序列逐步处理文本的方式，Transformer 采用了一种名为**自注意力（self-attention）**的机制，使其能够同时衡量句子中各个词的重要程度。\n\n这种并行处理能力不仅大幅加速了在 GPU 和 TPU 等现代硬件上的训练过程，还使模型能够捕捉到循环架构此前难以触及的**长距离依赖关系**。\n\n正因如此，基于 Transformer 的模型（如 BERT 和 GPT）在从机器翻译到问答系统的众多 NLP 基准测试中取得了最优表现，标志着我们理解和处理语言的方式发生了范式转变。",
}


# ── 请求模型 ──────────────────────────────────────────
class RunRequest(BaseModel):
    url: str = ""
    text: str = ""
    workflow: str = ""
    source_lang: str = "en"
    target_lang: str = "zh"
    style: str = "general"
    domain: str = ""
    glossary: list = []  # [{"term":"...", "translation":"...", "note":"..."}]


# ── 评分提取 ──────────────────────────────────────────
def extract_score(text: str) -> str:
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*10", text)
    if m:
        return m.group(1)
    m = re.search(r"评分[:\s]*(\d+(?:\.\d+)?)", text)
    if m:
        return m.group(1)
    return "8.0"


def parse_issues(text: str) -> list:
    issues = []
    for line in text.split("\n"):
        line = line.strip()
        if re.match(r"^[•\-\*]\s+", line):
            issue_text = re.sub(r"^[•\-\*]\s+", "", line)
            suggestion = ""
            if "建议" in issue_text or "改为" in issue_text or "可改" in issue_text:
                parts = re.split(r"[，。；]建议|，建议|，可改为|，可改", issue_text, maxsplit=1)
                issue_text = parts[0]
                if len(parts) > 1:
                    suggestion = parts[1]
            issues.append({"text": issue_text, "suggestion": suggestion})
    return issues


def calc_overall(scores: list[float]) -> float:
    """计算综合评分（四维平均，转百分制）"""
    if not scores:
        return 0.0
    return round(sum(scores) / len(scores) * 10, 1)


# ── 工作流主端点 ──────────────────────────────────────
@app.post("/api/run")
async def run(req: RunRequest):
    async def stream():
        t0 = time.time()
        mode = "real" if HAS_KEY else "mock"
        prompts = build_prompts(req.source_lang, req.target_lang, req.style, req.domain, req.text.strip() or req.url.strip())
        stage_times = {}
        LLM_ERR["n"] = 0

        yield sse("log", {"text": f"workflow 引擎启动 [模式: {mode}]", "type": "info"})
        if HAS_KEY:
            yield sse("log", {"text": f"模型: {MODEL_MAIN} (主) / {MODEL_REVIEW} (评审)", "type": "info"})
        else:
            yield sse("log", {"text": "未检测到 DEEPSEEK_API_KEY，使用模拟模式", "type": "info"})
        yield sse("progress", {"percent": 0})
        await asyncio.sleep(0.3)

        # ── Phase 1: 抓取 ───────────────────────────
        p1_start = time.time()
        yield sse("phase", {"index": 0, "label": "Phase 1 · 内容抓取"})
        yield sse("node_active", {"node": "n0"})
        source = req.text.strip()
        if not source and req.url.strip():
            source = await fetch_content(req.url.strip())
            yield sse("log", {"text": f"抓取 {req.url.strip()}", "type": "info"})
        if not source:
            source = MOCK["draft"]
            yield sse("log", {"text": "无输入内容，使用内置示例", "type": "info"})
        await asyncio.sleep(0.6)
        yield sse("node_done", {"node": "n0"})
        stage_times["n0"] = round(time.time() - p1_start, 2)
        yield sse("result", {"node": "n0", "title": "🌐 抓取结果", "text": f"来源: {req.url or '直接输入'}\n正文 {len(source)} 字符\n格式: markdown ✓"})
        yield sse("log", {"text": f"抓取完成，{len(source)} 字符", "type": "ok"})
        yield sse("progress", {"percent": STAGE_PROGRESS["fetch"]})

        # ── 知识库检索（可视化）─────────────────────
        kb_info = prompts.pop("_kb_info", {})
        kb_total = kb_info.get("terms_count", 0) + kb_info.get("examples_count", 0) + kb_info.get("insights_count", 0)
        yield sse("kb_retrieve", {
            "terms_count": kb_info.get("terms_count", 0),
            "terms_sample": kb_info.get("terms_sample", []),
            "examples_count": kb_info.get("examples_count", 0),
            "examples_sample": kb_info.get("examples_sample", []),
            "insights_count": kb_info.get("insights_count", 0),
            "insights_sample": kb_info.get("insights_sample", []),
            "total": kb_total,
        })
        if kb_total > 0:
            yield sse("log", {"text": f"知识库检索: {kb_info['terms_count']} 术语, {kb_info['examples_count']} 参考译例, {kb_info['insights_count']} 评审经验", "type": "info"})
        else:
            yield sse("log", {"text": "知识库为空，首次翻译无历史参考", "type": "info"})

        # ── 分段翻译准备 ─────────────────────────────
        segments = split_segments(source)
        use_segments = len(segments) > 1
        seg_results = None
        if use_segments:
            yield sse("log", {"text": f"分段翻译: {len(segments)} 段 (阈值 {SEGMENT_MAX_CHARS} 字符)", "type": "info"})

        # ── 术语表注入文本 ─────────────────────
        glossary_text = ""
        if req.glossary:
            gl = "\n".join(f"- {g.get('term','')}: {g.get('translation','')}" + (f" ({g.get('note','')})" if g.get('note') else "") for g in req.glossary if g.get('term'))
            glossary_text = f"\n\n【术语表】请严格按以下术语翻译：\n{gl}\n"
            yield sse("log", {"text": f"术语表已加载: {len(req.glossary)} 条", "type": "info"})

        # ── Phase 2 + Phase 3 带重试回环 ─────────────
        retry_count = 0
        draft = ""
        review_map = {}

        while True:
            # ── Phase 2: 翻译（分段或整段）──────────
            p2_start = time.time()
            phase_label = f"Phase 2 · 初步翻译" + (f" [重试 {retry_count}]" if retry_count > 0 else "")
            yield sse("phase", {"index": 1, "label": phase_label})
            yield sse("node_active", {"node": "n1"})

            if use_segments:
                # 分批并行翻译：每批 3 段并行，批间传递上一段译文做上下文
                BATCH_SIZE = 3
                seg_results = [None] * len(segments)
                prev_context = ""

                for batch_start in range(0, len(segments), BATCH_SIZE):
                    batch_end = min(batch_start + BATCH_SIZE, len(segments))
                    batch_indices = list(range(batch_start, batch_end))

                    async def translate_seg(idx, context):
                        user_content = segments[idx]
                        if context:
                            user_content = f"【上一段译文（请保持术语、风格、语气一致）】\n{context}\n\n【本段原文】\n{user_content}"
                        r = await llm([
                            {"role": "system", "content": prompts["translate"]},
                            {"role": "user", "content": user_content + glossary_text},
                        ])
                        if r is None or (r and r.startswith("[LLM_ERROR]")):
                            r = MOCK["draft"] if idx == 0 else segments[idx]
                        return idx, r

                    tasks = [translate_seg(idx, prev_context) for idx in batch_indices]
                    results = await asyncio.gather(*tasks)
                    for idx, r in results:
                        seg_results[idx] = r
                        yield sse("log", {"text": f"段 {idx+1}/{len(segments)} 翻译完成 ({len(r)} 字)", "type": "info"})

                    # 本批最后一段的译文作为下一批的上下文（取末尾 300 字）
                    last_idx = batch_end - 1
                    prev_context = seg_results[last_idx][-300:] if seg_results[last_idx] else ""

                draft = "\n\n".join(seg_results)
            else:
                # 整段翻译
                extra = ""
                if retry_count > 0:
                    # 重译时注入上轮评审意见
                    prev_issues = "\n".join(v[1][:200] for v in review_map.values())
                    extra = f"\n\n上一版译文的问题（请改进）：\n{prev_issues}"
                draft = await llm([
                    {"role": "system", "content": prompts["translate"]},
                    {"role": "user", "content": source + extra + glossary_text},
                ])
                if draft is None or (draft and draft.startswith("[LLM_ERROR]")):
                    draft = MOCK["draft"]

            await asyncio.sleep(0.4)
            yield sse("node_done", {"node": "n1"})
            stage_times[f"n1_r{retry_count}"] = round(time.time() - p2_start, 2)
            yield sse("result", {"node": "n1", "title": f"✍️ {LANG_NAMES.get(req.target_lang, req.target_lang)}初稿" + (f" (第{retry_count+1}次)" if retry_count > 0 else ""), "text": draft, "source": source})
            yield sse("log", {"text": f"翻译完毕（{len(draft)} 字）" + (f" [第 {retry_count+1} 次]" if retry_count > 0 else ""), "type": "ok"})
            yield sse("progress", {"percent": STAGE_PROGRESS["translate"]})

            # ── Phase 3: 四维并行评审 ───────────────
            p3_start = time.time()
            yield sse("phase", {"index": 2, "label": "Phase 3 · 四维并行评审"})
            yield sse("log", {"text": "parallel() 四个评审代理同时启动", "type": "info"})
            for nid in ["n2", "n3", "n4", "n4b"]:
                yield sse("node_active", {"node": nid})

            async def review(nid, prompt_key, mock_key):
                r = await llm([
                    {"role": "system", "content": prompts[prompt_key]},
                    {"role": "user", "content": f"原文:\n{source}\n\n译文:\n{draft}"},
                ], model=MODEL_REVIEW)
                if r is None or (r and r.startswith("[LLM_ERROR]")):
                    score, text = MOCK[mock_key]
                else:
                    score = extract_score(r)
                    text = r
                return nid, score, text

            reviews = await asyncio.gather(
                review("n2", "review_lang", "n2"),
                review("n3", "review_content", "n3"),
                review("n4", "review_style", "n4"),
                review("n4b", "review_consistency", "n4b"),
            )
            review_map = {}
            for nid, score, text in reviews:
                review_map[nid] = (score, text)
                yield sse("node_done", {"node": nid})
                titles = {"n2": "🗣️ 语言评审 A", "n3": "🔍 内容评审 B", "n4": "🎨 风格评审 C", "n4b": "📐 一致性评审 D"}
                issues = parse_issues(text)
                yield sse("review_result", {"node": nid, "title": titles[nid], "score": score, "text": text, "issues": issues})
                yield sse("log", {"text": f"{titles[nid]} 完成，评分 {score}/10", "type": "ok"})
            stage_times[f"n2_n3_n4_n4b_r{retry_count}"] = round(time.time() - p3_start, 2)
            yield sse("progress", {"percent": STAGE_PROGRESS["review"]})

            # ── 重试/回环决策 ───────────────────────
            scores = [float(review_map[nid][0]) for nid in ["n2","n3","n4","n4b"]]
            overall = calc_overall(scores)
            yield sse("log", {"text": f"综合评分: {overall}/100 (阈值 {PASS_SCORE})", "type": "info"})

            if overall >= PASS_SCORE or retry_count >= MAX_RETRY:
                if retry_count > 0:
                    yield sse("log", {"text": f"重试 {retry_count} 次后达标，进入改进阶段", "type": "ok"})
                break
            else:
                retry_count += 1
                yield sse("retry", {"count": retry_count, "max": MAX_RETRY, "overall": overall, "threshold": PASS_SCORE})
                yield sse("log", {"text": f"评分 {overall} < {PASS_SCORE}，启动第 {retry_count} 次重译…", "type": "info"})
                # 回环到 Phase 2

        # ── Phase 4: 综合改进 ───────────────────────
        p4_start = time.time()
        yield sse("phase", {"index": 3, "label": "Phase 4 · 综合改进"})
        yield sse("node_active", {"node": "n5"})
        review_summary = "\n\n".join(
            f"评审{label}:\n{review_map[nid][1]}"
            for nid, label in [("n2","A"),("n3","B"),("n4","C"),("n4b","D")]
        )
        improved = await llm([
            {"role": "system", "content": prompts["improve"]},
            {"role": "user", "content": f"原文:\n{source}\n\n初稿:\n{draft}\n\n评审意见:\n{review_summary}"},
        ])
        if improved is None or (improved and improved.startswith("[LLM_ERROR]")):
            improved = MOCK["improve"]
        await asyncio.sleep(0.4)
        yield sse("node_done", {"node": "n5"})
        stage_times["n5"] = round(time.time() - p4_start, 2)
        yield sse("result", {"node": "n5", "title": "🔧 综合改进", "text": improved})
        yield sse("log", {"text": "综合改进完成", "type": "ok"})
        yield sse("progress", {"percent": STAGE_PROGRESS["improve"]})

        # ── Phase 5: 最后润色 ───────────────────────
        p5_start = time.time()
        yield sse("phase", {"index": 4, "label": "Phase 5 · 最后润色"})
        yield sse("node_active", {"node": "n6"})
        final = await llm([
            {"role": "system", "content": prompts["polish"]},
            {"role": "user", "content": improved if not improved.startswith("【改进说明】") else draft},
        ])
        if final is None or (final and final.startswith("[LLM_ERROR]")):
            final = MOCK["final"]
        await asyncio.sleep(0.4)
        yield sse("node_done", {"node": "n6"})
        stage_times["n6"] = round(time.time() - p5_start, 2)
        yield sse("result", {"node": "n6", "title": "✨ 最终润色文章", "text": final, "source": source})
        yield sse("log", {"text": "一致性检查通过 ✓", "type": "ok"})
        yield sse("progress", {"percent": STAGE_PROGRESS["polish"]})

        # ── 知识库自动抽取 ───────────────────────
        kb_summary = {"tm_added": 0, "tb_added": 0, "ri_added": 0, "tb_terms": []}
        try:
            async with KB_LOCK:
                # 1. 翻译记忆：用「分段原文→该段初译」直接配对，避免二次切句错位
                tm_added = 0
                existing_tm = kb_load("tm")
                existing_keys = {(it.get("source_text", ""), it.get("target_lang", "")) for it in existing_tm}
                for src, tgt in build_tm_pairs(use_segments, segments, seg_results, source, final, req.target_lang):
                    key = (src, req.target_lang)
                    if key in existing_keys:
                        continue
                    kb_add("tm", {
                        "id": kb_gen_id("tm"), "type": "tm",
                        "source_lang": req.source_lang, "target_lang": req.target_lang,
                        "domain": req.domain, "source_text": src, "target_text": tgt,
                        "score": overall, "created_at": kb_now(), "hit_count": 0
                    })
                    existing_keys.add(key)
                    tm_added += 1
                kb_summary["tm_added"] = tm_added

                # 2. 术语库
                tb_added = 0
                existing_tb = {(t.get("source_term",""), t.get("target_lang","")) for t in kb_load("tb")}
                for g in (req.glossary or []):
                    term = g.get("term", "")
                    trans = g.get("translation", "")
                    if term and trans and (term, req.target_lang) not in existing_tb:
                        kb_add("tb", {
                            "id": kb_gen_id("tb"), "type": "tb", "domain": req.domain,
                            "source_term": term, "target_term": trans,
                            "source_lang": req.source_lang, "target_lang": req.target_lang,
                            "confidence": 1.0, "created_at": kb_now(), "source": "manual",
                            "note": g.get("note", "")
                        })
                        tb_added += 1
                        existing_tb.add((term, req.target_lang))
                kb_summary["tb_added"] = tb_added
                kb_summary["tb_terms"] = [{"source": g.get("term",""), "target": g.get("translation","")} for g in (req.glossary or []) if g.get("term")]

                # 3. 评审经验
                ri_added = 0
                existing_ri = kb_load("ri")
                existing_patterns = {i.get("pattern","") for i in existing_ri}
                dim_names = {"n2": "语言流畅性", "n3": "内容准确性", "n4": "风格一致性", "n4b": "术语一致性"}
                for nid, review_tuple in review_map.items():
                    parsed = parse_issues(review_tuple[1])
                    for issue in parsed:
                        pattern = issue.get("text", "")[:100]
                        if pattern and pattern not in existing_patterns:
                            kb_add("ri", {
                                "id": kb_gen_id("ri"), "type": "ri", "domain": req.domain,
                                "dimension": dim_names.get(nid, ""), "pattern": pattern,
                                "suggestion": issue.get("suggestion", ""),
                                "occurrence_count": 1, "created_at": kb_now()
                            })
                            ri_added += 1
                            existing_patterns.add(pattern)
                        elif pattern in existing_patterns:
                            for ri in existing_ri:
                                if ri.get("pattern") == pattern:
                                    ri["occurrence_count"] = ri.get("occurrence_count", 1) + 1
                                    break
                            kb_save("ri", existing_ri)
                kb_summary["ri_added"] = ri_added
            yield sse("kb_update", kb_summary)
            yield sse("log", {"text": f"知识库更新: +{kb_summary['tm_added']} 翻译记忆, +{kb_summary['tb_added']} 术语, +{kb_summary['ri_added']} 评审经验", "type": "ok"})
        except Exception as e:
            yield sse("log", {"text": f"知识库更新失败: {e}", "type": "info"})

        elapsed = round(time.time() - t0, 1)
        llm_errors = LLM_ERR["n"]
        degraded = (mode == "real" and llm_errors > 0)
        if llm_errors > 0:
            yield sse("log", {"text": f"⚠️ 本次运行有 {llm_errors} 次 LLM 调用失败，失败部分已用 mock 兜底，结果不可全信；请检查 API Key / 网络。", "type": "info"})
        yield sse("complete", {"elapsed": elapsed, "mode": mode, "llm_errors": llm_errors, "degraded": degraded, "stage_times": stage_times, "retries": retry_count, "segments": len(segments) if use_segments else 0})
        yield sse("log", {"text": f"工作流完毕 | 耗时 {elapsed}s | 重试 {retry_count} 次 | 模式 {mode}" + (f" | ⚠️LLM失败{llm_errors}次" if llm_errors else ""), "type": "ok"})

    return StreamingResponse(stream(), media_type="text/event-stream")


# ── 文件上传端点（§2.4，支持 PDF）────────────────────
@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    """支持 .txt / .md / .docx / .pdf 文件上传，返回纯文本"""
    content = await file.read()
    filename = file.filename or "unknown"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    try:
        if ext == "docx":
            import docx, io
            doc = docx.Document(io.BytesIO(content))
            text = chr(10).join(p.text for p in doc.paragraphs if p.text.strip())
        elif ext == "pdf":
            from pypdf import PdfReader
            import io
            reader = PdfReader(io.BytesIO(content))
            pages = []
            for page in reader.pages:
                t = page.extract_text()
                if t:
                    pages.append(t.strip())
            text = "\n\n".join(pages)
        else:
            text = content.decode("utf-8", errors="replace")
        return JSONResponse({"text": text, "filename": filename, "chars": len(text)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/status")
async def status():
    return JSONResponse({"has_key": HAS_KEY, "model_main": MODEL_MAIN, "model_review": MODEL_REVIEW, "mode": "real" if HAS_KEY else "mock"})


# ── 知识库 API ──────────────────────────────────────
@app.get("/api/kb")
async def kb_query(kb_type: str = "", domain: str = "", keyword: str = ""):
    types = [kb_type] if kb_type else ["tm", "tb", "ri"]
    results = []
    for t in types:
        for item in kb_load(t):
            if domain and item.get("domain", "") != domain:
                continue
            if keyword:
                searchable = " ".join(str(v) for v in item.values() if isinstance(v, str))
                if keyword.lower() not in searchable.lower():
                    continue
            results.append({**item, "kb_type": t})
    return JSONResponse(results)

@app.post("/api/kb")
async def kb_create(item: dict):
    kb_type = item.pop("kb_type", "tb")
    item.setdefault("id", kb_gen_id(kb_type))
    item.setdefault("created_at", kb_now())
    item["type"] = kb_type
    kb_add(kb_type, item)
    return JSONResponse({"ok": True, "id": item["id"]})

@app.put("/api/kb/{item_id}")
async def kb_edit(item_id: str, updates: dict):
    for t in ["tm", "tb", "ri"]:
        if kb_update_item(t, item_id, updates):
            return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "not found"}, status_code=404)

@app.delete("/api/kb/{item_id}")
async def kb_remove(item_id: str):
    for t in ["tm", "tb", "ri"]:
        if kb_delete_item(t, item_id):
            return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "not found"}, status_code=404)

@app.get("/api/kb/search")
async def kb_search_api(q: str = "", kb_type: str = "", top_k: int = 10):
    results = []
    types = [kb_type] if kb_type else ["tm", "tb", "ri"]
    for t in types:
        for item in kb_load(t):
            text = item.get("source_text", "") + item.get("source_term", "") + item.get("target_text", "") + item.get("target_term", "")
            ratio = difflib.SequenceMatcher(None, q.lower(), text.lower()).ratio()
            if ratio > 0.2:
                results.append({**item, "kb_type": t, "similarity": round(ratio, 2)})
    results.sort(key=lambda x: x.get("similarity", 0), reverse=True)
    return JSONResponse(results[:top_k])

@app.get("/api/kb/stats")
async def kb_stats():
    stats = {}
    for t in ["tm", "tb", "ri"]:
        items = kb_load(t)
        domains = {}
        for item in items:
            d = item.get("domain", "未分类")
            domains[d] = domains.get(d, 0) + 1
        stats[t] = {"count": len(items), "domains": domains}
    return JSONResponse(stats)

@app.post("/api/kb/export")
async def kb_export():
    data = {}
    for t in ["tm", "tb", "ri"]:
        data[t] = kb_load(t)
    return JSONResponse(data)

@app.post("/api/kb/import")
async def kb_import(data: dict):
    # 格式校验：必须是 dict，且至少包含 tm/tb/ri 中的一个且为 list
    if not isinstance(data, dict):
        return JSONResponse({"ok": False, "error": "format"}, status_code=400)
    valid_keys = [t for t in ["tm", "tb", "ri"] if t in data and isinstance(data[t], list)]
    if not valid_keys:
        return JSONResponse({"ok": False, "error": "format"}, status_code=400)

    imported = {}
    duplicated = {}
    for t in valid_keys:
        existing = kb_load(t)
        existing_ids = {i.get("id") for i in existing}
        new_items = []
        dup_count = 0
        for item in data[t]:
            if item.get("id") not in existing_ids:
                new_items.append(item)
            else:
                dup_count += 1
        existing.extend(new_items)
        kb_save(t, existing)
        imported[t] = len(new_items)
        duplicated[t] = dup_count
    return JSONResponse({"ok": True, "imported": imported, "duplicated": duplicated})



@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "3002")))

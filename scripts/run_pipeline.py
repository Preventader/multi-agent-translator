#!/usr/bin/env python3
"""多智能体翻译润色 CLI —— 自包含实现，仅用标准库。

5 阶段：抓取 -> 初译 -> 四维并行评审 -> 综合改进 -> 最终润色；并读写 knowledge_base。
仅依赖环境变量里的 OpenAI 兼容 API：
  DEEPSEEK_API_KEY  必填（无 key 时用 --mock 演示）
  API_BASE          默认 https://open.bigmodel.cn/api/paas/v4
  MODEL_MAIN        默认 glm-4-flash
  MODEL_REVIEW      默认 glm-4-flash
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path

LANG_NAMES = {
    "en": "英文", "zh": "中文", "ja": "日文", "ko": "韩文",
    "fr": "法文", "de": "德文", "es": "西班牙文", "ru": "俄文",
}
STYLE_HINTS = {
    "general": "通用风格，自然流畅",
    "formal": "正式严谨，适合学术/商业文档",
    "casual": "口语化，通俗易懂，适合博客/科普",
    "technical": "技术文档风格，保留术语精确性，代码/命令不翻译",
    "literary": "文学风格，注重文采和修辞",
}
SCRIPT_LANG = ("ja", "ko", "de", "fr", "es", "ru")


# ── 知识库 ──────────────────────────────────────────────
def load_kb(kb_dir, kind):
    f = Path(kb_dir) / f"{kind}.json"
    if not f.exists():
        return []
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_kb(kb_dir, kind, items):
    Path(kb_dir).mkdir(parents=True, exist_ok=True)
    (Path(kb_dir) / f"{kind}.json").write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ── 抓取 ────────────────────────────────────────────────
def clean_html(html):
    html = re.sub(r"<(script|style|nav|footer|header|aside)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", "\n", html)
    html = re.sub(r"\n{3,}", "\n\n", html)
    return html.strip()


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        ct = resp.headers.get("content-type", "")
        text = resp.read().decode("utf-8", errors="replace")
        return clean_html(text) if "html" in ct else text


# ── LLM ─────────────────────────────────────────────────
def llm(messages, model, api_key, api_base):
    if not api_key:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY")
    body = json.dumps({"model": model, "messages": messages,
                       "temperature": 0.3, "max_tokens": 4096}).encode("utf-8")
    req = urllib.request.Request(
        f"{api_base}/chat/completions", data=body, method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


# ── Prompt ──────────────────────────────────────────────
def build_prompts(src, tgt, style, domain, source_text, kb_dir, glossary):
    sl, tl = LANG_NAMES.get(src, src), LANG_NAMES.get(tgt, tgt)
    style_hint = STYLE_HINTS.get(style, STYLE_HINTS["general"])
    domain_hint = f"专业领域：{domain}。" if domain else ""
    purity = ""
    if tgt in SCRIPT_LANG:
        purity = f"【严禁】只能使用{tl}书写，绝对不得混入中文汉字/中文词或英文单词（专有名词与通用缩写除外）。"

    terms = [t for t in load_kb(kb_dir, "tb")
             if t.get("source_lang") == src and t.get("target_lang") == tgt
             and (not domain or t.get("domain", "") == domain)
             and t.get("confidence", 0) >= 0.8]
    inject = ""
    if terms:
        inject += "\n\n【知识库术语参考】\n" + "\n".join(
            f"- {t['source_term']} -> {t['target_term']}" for t in terms[:50])

    tm_inject = ""
    if source_text:
        tms = [t for t in load_kb(kb_dir, "tm")
               if t.get("source_lang") == src and t.get("target_lang") == tgt]
        scored = sorted(
            ((SequenceMatcher(None, source_text[:200], t.get("source_text", "")[:200]).ratio(), t) for t in tms),
            key=lambda x: x[0], reverse=True)
        for ratio, t in scored[:3]:
            if ratio > 0.3:
                tm_inject += f"\n原文：{t['source_text']}\n译文：{t['target_text']}"
        if tm_inject:
            tm_inject = "\n\n【参考译例】" + tm_inject

    ris = [i for i in load_kb(kb_dir, "ri") if not domain or i.get("domain", "") == domain]
    ri_inject = ""
    if ris:
        ri_inject = "\n\n【注意事项】\n" + "\n".join(f"- {i['pattern']}" for i in ris[:5])

    gl_text = ""
    if glossary:
        gl_text = "\n\n【术语表】请严格按以下术语翻译：\n" + "\n".join(
            f"- {t} -> {tr}" for t, tr in glossary)

    prompts = {
        "translate": (
            f"你是一名专业翻译，将{sl}文章翻译为流畅的{tl}。"
            f"要求：忠实原意、符合{tl}表达习惯、保留专业术语（首次出现附{sl}原文）、输出 markdown。"
            f"风格：{style_hint}。{domain_hint}"
            f"【重要】译文必须使用{tl}书写，严禁输出{sl}或其他语言。{purity}"
            f"直接输出译文，不要加解释。"
        ) + inject + tm_inject + ri_inject,
        "review_lang": (
            f"请从【语言流畅性与地道性】维度评审以下{tl}译文。"
            f"检查：1.翻译腔/欧化句式 2.用词地道性 3.句式自然度 4.是否混入非目标语言文字（{tl}中混入中文词/英文）。"
            "输出格式：\n评分: X/10\n问题列表（每条一行，以 • 开头）\n修改建议"),
        "review_content": (
            "请从【内容准确性与逻辑性】维度评审以下译文。"
            "检查：1.技术概念/术语/数据准确性 2.信息遗漏/逻辑断裂 3.代码/命令是否保留原意。"
            "输出格式：\n评分: X/10\n问题清单（每条一行，以 • 开头）\n修正建议"),
        "review_style": (
            "请从【风格一致性与读者适配性】维度评审。"
            "检查：1.全文风格统一 2.目标读者适配 3.标题/段落/过渡。"
            f"风格要求：{style_hint}。"
            "输出格式：\n评分: X/10\n风格问题（每条一行，以 • 开头）\n读者适配建议"),
        "review_consistency": (
            "请从【术语一致性与排版规范性】维度评审。"
            "检查：1.同一术语是否全文统一译法 2.大小写/斜体/加粗一致性 "
            "3.标点符号规范（中英文标点不混用）4.数字/单位/日期格式统一。"
            "输出格式：\n评分: X/10\n一致性问题（每条一行，以 • 开头）\n统一建议"),
        "improve": (
            "你是综合改进代理。根据原文、初稿和四条评审意见，按优先级(内容>语言>风格>一致性)系统性改进。"
            f"风格：{style_hint}。"
            f"【重要】改进后的文章必须使用{tl}书写，严禁输出{sl}或其他语言。{purity}"
            "输出：改进版完整 markdown 文章，文末附「改进说明」（改进说明可用中文）。"),
        "polish": (
            "你是最终润色代理。对文章做一致性检查：1.术语统一 2.格式规范 3.语气一致 4.逻辑通顺 5.标点排版。"
            f"风格：{style_hint}。"
            f"【重要】润色后的文章必须使用{tl}书写，严禁输出{sl}或其他语言。{purity}"
            "输出：润色后的最终 markdown 文章 + 润色日志（润色日志可用中文）。"),
    }
    kb_info = {
        "terms": len(terms),
        "examples": sum(1 for line in tm_inject.split("\n") if line.startswith("原文：")),
        "insights": len(ris),
    }
    return prompts, gl_text, kb_info


# ── 分段 ────────────────────────────────────────────────
def split_segments(text, max_chars):
    text = (text or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    sent = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
    out = []
    for para in paragraphs:
        sentences = [m.group(0).strip() for m in sent.finditer(para)] or [para]
        buf = ""
        for s in sentences:
            if not s:
                continue
            if not buf:
                buf = s
            elif len(buf) + len(s) <= max_chars:
                buf += s
            else:
                out.append(buf.strip())
                buf = s
        if buf.strip():
            out.append(buf.strip())
    return out


# ── 评分 / 问题 ─────────────────────────────────────────
def extract_score(text):
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*10", text) or re.search(r"评分[:\s]*(\d+(?:\.\d+)?)", text)
    return m.group(1) if m else "8.0"


def parse_issues(text):
    issues = []
    for line in text.split("\n"):
        line = line.strip()
        if re.match(r"^[•\-\*]\s+", line):
            body = re.sub(r"^[•\-\*]\s+", "", line)
            parts = re.split(r"[，。；]建议|，建议|，可改为|，可改", body, maxsplit=1)
            issues.append({"text": parts[0], "suggestion": parts[1] if len(parts) > 1 else ""})
    return issues


def calc_overall(scores):
    return round(sum(scores) / len(scores) * 10, 1) if scores else 0.0


# ── TM 入库闸门 ─────────────────────────────────────────
_ARTIFACTS = ["润色后的文章：", "润色后的最终文章：", "润色日志", "改进说明",
              "### 検証ログ", "検証ログ", "검증 로그", "验证日志", "验证ログ"]


def clean_tm_text(text):
    s = (text or "").strip()
    s = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    for marker in _ARTIFACTS:
        idx = s.find(marker)
        if idx != -1:
            s = s[:idx]
    return re.sub(r"\n{3,}", "\n\n", s).strip().strip("`").strip()


def target_script_ok(text, lang):
    if not text:
        return False
    if lang == "ja":
        return bool(re.search(r"[\u3040-\u30ff]", text))
    if lang == "ko":
        return bool(re.search(r"[\uac00-\ud7af]", text))
    if lang == "ru":
        return bool(re.search(r"[\u0400-\u04ff]", text))
    if lang == "zh":
        return bool(re.search(r"[\u4e00-\u9fff]", text))
    return True


def valid_tm_pair(src, tgt, lang):
    src, tgt = (src or "").strip(), (tgt or "").strip()
    if len(src) < 8 or len(src) > 800 or not tgt or tgt == src:
        return False
    if re.fullmatch(r"[\x00-\x7f]+", src) and " " not in src and re.search(r"[./:_@\\]", src):
        return False
    if not target_script_ok(tgt, lang):
        return False
    if lang == "ko" and re.search(r"[\u4e00-\u9fff]", tgt):
        return False
    return True


# ── 主流程 ──────────────────────────────────────────────
MOCK_DRAFT = "Transformer 已彻底改变了自然语言处理。与按顺序处理文本的传统 RNN 不同，Transformer 使用自注意力机制，可以同时衡量句子中各词的重要性。"


def run(args):
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    api_base = os.environ.get("API_BASE", "https://open.bigmodel.cn/api/paas/v4")
    model_main = os.environ.get("MODEL_MAIN", "glm-4-flash")
    model_review = os.environ.get("MODEL_REVIEW", "glm-4-flash")
    kb_dir = args.kb_dir

    if not api_key and not args.mock:
        sys.exit("❌ 未设置 DEEPSEEK_API_KEY。设置后重试，或加 --mock 用内置示例演示流程。")

    def call(prompt, user, model):
        if args.mock:
            return MOCK_DRAFT if "翻译" in prompt else (
                "评分: 8.5/10\n• 示例问题：个别措辞可更地道，建议润色\n建议：统一术语")
        return llm([{"role": "system", "content": prompt}, {"role": "user", "content": user}],
                   model, api_key, api_base)

    t0 = time.time()
    print(f"▶ 模式: {'mock' if args.mock else 'real'} | 模型: {model_main} / {model_review}")

    # Phase 1
    source = args.text.strip()
    if not source and args.url:
        print(f"▶ Phase 1 抓取 {args.url}")
        source = fetch(args.url)
    if not source:
        sys.exit("❌ 需要 --text 或 --url")
    print(f"✓ Phase 1 抓取完成 {len(source)} 字符")

    prompts, gl_text, kb_info = build_prompts(
        args.source_lang, args.target_lang, args.style, args.domain, source, kb_dir, args.glossary)
    print(f"✓ 知识库检索: 术语 {kb_info['terms']} / 译例 {kb_info['examples']} / 经验 {kb_info['insights']}")

    segments = split_segments(source, args.segment_max_chars)
    use_seg = len(segments) > 1
    seg_results = None
    if use_seg:
        print(f"✓ 分段翻译: {len(segments)} 段（阈值 {args.segment_max_chars}）")

    retry = 0
    draft = ""
    review_map = {}
    while True:
        # Phase 2
        label = "Phase 2 初译" + (f" [重试 {retry}]" if retry else "")
        print(f"▶ {label}")
        if use_seg:
            seg_results = [None] * len(segments)
            prev = ""
            for i, seg in enumerate(segments):
                ctx = f"【上一段译文（请保持术语、风格、语气一致）】\n{prev}\n\n【本段原文】\n{seg}" if prev else seg
                seg_results[i] = call(prompts["translate"], ctx + gl_text, model_main)
                prev = seg_results[i][-300:]
            draft = "\n\n".join(seg_results)
        else:
            extra = ""
            if retry:
                extra = "\n\n上一版译文的问题（请改进）：\n" + "\n".join(v[1][:200] for v in review_map.values())
            draft = call(prompts["translate"], source + extra + gl_text, model_main)
        print(f"✓ Phase 2 完成 {len(draft)} 字符")

        # Phase 3
        print("▶ Phase 3 四维并行评审")
        specs = [("n2", "review_lang", "语言"), ("n3", "review_content", "内容"),
                 ("n4", "review_style", "风格"), ("n4b", "review_consistency", "一致性")]
        review_map = {}
        for nid, key, title in specs:
            r = call(prompts[key], f"原文:\n{source}\n\n译文:\n{draft}", model_review)
            review_map[nid] = (extract_score(r), r)
            print(f"  • {title}评审: {review_map[nid][0]}/10")
        scores = [float(review_map[n][0]) for n in ("n2", "n3", "n4", "n4b")]
        overall = calc_overall(scores)
        print(f"✓ 综合评分 {overall}/100（阈值 {args.pass_score}）")
        if overall >= args.pass_score or retry >= args.max_retry:
            break
        retry += 1

    # Phase 4
    print("▶ Phase 4 综合改进")
    review_summary = "\n\n".join(f"评审{k}:\n{review_map[n][1]}"
                                 for n, k in [("n2", "A"), ("n3", "B"), ("n4", "C"), ("n4b", "D")])
    improved = call(prompts["improve"],
                    f"原文:\n{source}\n\n初稿:\n{draft}\n\n评审意见:\n{review_summary}", model_main)
    print("✓ Phase 4 完成")

    # Phase 5
    print("▶ Phase 5 最终润色")
    final_src = draft if improved.startswith("【改进说明】") else improved
    final = call(prompts["polish"], final_src, model_main)
    print("✓ Phase 5 完成")

    # 知识库入库
    if not args.no_kb and not args.mock:
        _update_kb(kb_dir, args, use_seg, segments, seg_results, source, final, overall, review_map)

    # 输出
    print("\n" + "=" * 60)
    print(f"综合评分: {overall}/100  |  耗时 {round(time.time() - t0, 1)}s  |  重试 {retry} 次")
    print("=" * 60)
    print("\n【最终译文】\n")
    print(final)
    if args.out:
        Path(args.out).write_text(final, encoding="utf-8")
        print(f"\n✓ 已保存到 {args.out}")
    return final


def _update_kb(kb_dir, args, use_seg, segments, seg_results, source, final, overall, review_map):
    tms = load_kb(kb_dir, "tm")
    keys = {(t.get("source_text", ""), t.get("target_lang", "")) for t in tms}
    pairs = []
    if use_seg and seg_results:
        pairs = list(zip(segments, seg_results))
    else:
        pairs = [(source, final)]
    added = 0
    for s, t in pairs:
        sc, tc = (s or "").strip(), clean_tm_text(t)
        if (sc, args.target_lang) in keys or not valid_tm_pair(sc, tc, args.target_lang):
            continue
        tms.append({"id": f"tm_{int(time.time()*1000)}", "type": "tm",
                    "source_lang": args.source_lang, "target_lang": args.target_lang,
                    "domain": args.domain, "source_text": sc, "target_text": tc,
                    "score": overall, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "hit_count": 0})
        keys.add((sc, args.target_lang))
        added += 1
    save_kb(kb_dir, "tm", tms)

    tbs = load_kb(kb_dir, "tb")
    for term, trans in args.glossary or []:
        if term and trans and not any(t.get("source_term") == term and t.get("target_lang") == args.target_lang for t in tbs):
            tbs.append({"id": f"tb_{int(time.time()*1000)}", "type": "tb", "domain": args.domain,
                        "source_term": term, "target_term": trans,
                        "source_lang": args.source_lang, "target_lang": args.target_lang,
                        "confidence": 1.0, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "source": "manual", "note": ""})
    save_kb(kb_dir, "tb", tbs)

    ris = load_kb(kb_dir, "ri")
    patterns = {i.get("pattern", ""): i for i in ris}
    dim = {"n2": "语言流畅性", "n3": "内容准确性", "n4": "风格一致性", "n4b": "术语一致性"}
    for nid, (_, text) in review_map.items():
        for issue in parse_issues(text):
            p = issue.get("text", "")[:100]
            if not p:
                continue
            if p in patterns:
                patterns[p]["occurrence_count"] = patterns[p].get("occurrence_count", 1) + 1
            else:
                item = {"id": f"ri_{int(time.time()*1000)}", "type": "ri", "domain": args.domain,
                        "dimension": dim.get(nid, ""), "pattern": p, "suggestion": issue.get("suggestion", ""),
                        "occurrence_count": 1, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                ris.append(item)
                patterns[p] = item
    save_kb(kb_dir, "ri", ris)
    print(f"✓ 知识库更新: +{added} 翻译记忆")


def parse_glossary(raw):
    pairs = []
    if not raw:
        return pairs
    for item in raw.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            if k.strip() and v.strip():
                pairs.append((k.strip(), v.strip()))
    return pairs


def main():
    default_kb = str(Path(__file__).resolve().parent.parent / "knowledge_base")
    p = argparse.ArgumentParser(description="多智能体翻译润色 CLI")
    p.add_argument("--text", default="", help="直接输入的原文")
    p.add_argument("--url", default="", help="要抓取的网页 URL")
    p.add_argument("--source-lang", default="en")
    p.add_argument("--target-lang", default="zh")
    p.add_argument("--style", default="general", choices=list(STYLE_HINTS))
    p.add_argument("--domain", default="")
    p.add_argument("--glossary", default="", help="术语表，格式: term=译法;term2=译法2")
    p.add_argument("--kb-dir", default=default_kb)
    p.add_argument("--segment-max-chars", type=int, default=800)
    p.add_argument("--pass-score", type=float, default=80)
    p.add_argument("--max-retry", type=int, default=0)
    p.add_argument("--mock", action="store_true", help="无 Key 时用内置示例演示流程")
    p.add_argument("--no-kb", action="store_true", help="不写入知识库")
    p.add_argument("--out", default="", help="终稿保存路径")
    args = p.parse_args()
    args.glossary = parse_glossary(args.glossary)
    run(args)


if __name__ == "__main__":
    main()

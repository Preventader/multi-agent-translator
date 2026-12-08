# 知识库（tb / tm / ri）

三类知识都存在 `knowledge_base/` 下的 JSON 文件（UTF-8，数组）。每次任务**先检索注入、后清洗入库**，实现跨任务积累。

## 1. 术语表 tb.json

```json
{
  "id": "tb_...", "type": "tb", "domain": "人工智能",
  "source_term": "Transformer", "target_term": "Transformer",
  "source_lang": "en", "target_lang": "zh",
  "confidence": 1.0, "created_at": "2026-...", "source": "manual", "note": ""
}
```

**注入规则（翻译前）**：筛选 `source_lang==源语言` 且 `target_lang==目标语言` 且（无领域限制或 `domain==当前领域`）且 `confidence>=0.8`，取前 50 条，拼成：
```
【知识库术语参考】
- Transformer -> Transformer
- self-attention -> 自注意力
```
**入库**：主要来自用户 glossary，`confidence=1.0`，按 `(source_term, target_lang)` 去重。

## 2. 翻译记忆 tm.json

```json
{
  "id": "tm_...", "type": "tm",
  "source_lang": "en", "target_lang": "ja", "domain": "人工智能",
  "source_text": "原文段落…", "target_text": "译文段落…",
  "score": 83.8, "created_at": "2026-...", "hit_count": 0
}
```

**注入规则（翻译前）**：筛选同语向条目，用 `SequenceMatcher(source_text[:200], tm.source_text[:200])` 计算相似度，按相似度降序取 `ratio>0.3` 的前 3 条作参考译例：
```
【参考译例】
原文：…
译文：…
```
**入库——必须过闸门**（不合格一律不入库）：

- **清洗** `clean_tm_text`：去掉开头 ```markdown / 结尾 ``` 围栏；从「润色后的文章：/润色日志/改进说明/### 検証ログ/검증 로그/验证日志」等标记处截断，只留正文；压缩连续空行；去首尾反引号。
- **长度**：`8 <= len(source) <= 800`。
- **有效性**：译文非空且 ≠ 原文（防「没翻译」）。
- **源文过滤**：源文是纯 ASCII、无空格且含 `[./:_@\\]`（URL/路径/文献碎片）→ 拒。
- **目标脚本校验** `target_script_ok`：ja 必须含假名、ko 必须含谚文、ru 必须含西里尔字母、zh 必须含汉字；否则判为「未真正翻译」→ 拒。
- **串味过滤**：韩文译文里出现汉字 → 拒（中文串味）。
- **配对策略**：分段翻译时优先用「分段原文 → 该段初译」一一配对，避免整篇二次切句导致句子错位；整篇翻译时用「全文原文 → 终稿」。
- **去重**：按 `(source_text, target_lang)` 去重。

## 3. 评审经验 ri.json

```json
{
  "id": "ri_...", "type": "ri", "domain": "",
  "dimension": "语言流畅性",
  "pattern": "翻译腔/欧化句式：…（≤100 字）",
  "suggestion": "…", "occurrence_count": 1, "created_at": "2026-..."
}
```
`dimension` ∈ {语言流畅性, 内容准确性, 风格一致性, 术语一致性}。

**注入规则（翻译前）**：筛选（无领域限制或 `domain==当前领域`），取前 5 条 `pattern` 拼成「【注意事项】」。
**入库**：从四维评审的问题清单解析（行首 `•/-/*`），`pattern = 问题文本[:100]`；已存在则 `occurrence_count += 1`，否则新增。

## 文件读写约定
- 读：文件不存在或解析失败返回 `[]`，不抛异常。
- 写：`ensure_ascii=False, indent=2`，整体覆写。
- 并发：写知识库时加锁（Web 版用 `asyncio.Lock`），避免并发任务互相覆盖。

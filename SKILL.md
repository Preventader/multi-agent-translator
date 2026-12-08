---
name: multi-agent-translator
description: |
  多智能体翻译润色 skill。当用户要把一篇文章/一段文本/一个 URL 翻译成另一种语言，或要求
  "翻译并润色""高质量翻译""专业领域翻译""译文评审打分""翻译后审校"时触发。
  内置 5 阶段工作流（内容抓取 → 初步翻译 → 四维并行评审 → 综合改进 → 最终润色）、
  6 个子代理分工、四维评分卡，以及可跨任务累积的知识库（术语表 / 翻译记忆 / 评审经验）。
  既能由 AI 直接按流程执行，也附带可选 CLI 与可视化 Web 脚本。
  触发词：翻译、翻译成、译成、译一下、润色、润色一下、多语言翻译、专业翻译、翻译并审校、
  译文评审、翻译质量、翻译质量打分、translate、translation、translate to、proofread、
  polish translation、multi-agent translation、translation review
tags: [translation, translation-review, multi-agent, workflow, proofreading, knowledge-base]
metadata:
  version: 1
---

# Multi-Agent Translator（多智能体翻译润色）

**一句话：** 把「抓取 → 初译 → 四维并行评审 → 综合改进 → 最终润色」这套 6 代理翻译润色工作流固化下来。
AI 可以**直接按流程执行**（无需任何脚本/Key），也可以调用附带的 CLI 或 Web 脚本跑完整流水线，并把结果沉淀进知识库。

## 何时用

- 用户要把文章 / 段落 / URL 从一种语言翻译成另一种语言，且在意质量（不是随手一句）。
- 用户要求「翻译并润色 / 审校 / 打分 / 多维度检查译文」。
- 用户需要**跨多次任务保持术语与风格一致**（知识库会记得）。
- 支持语言：英 `en` / 中 `zh` / 日 `ja` / 韩 `ko` / 法 `fr` / 德 `de` / 西 `es` / 俄 `ru`。
- 支持风格：`general` 通用 / `formal` 正式 / `casual` 口语 / `technical` 技术 / `literary` 文学。

**不适用：** 单词查询、一次性短句闲聊式翻译（直接翻即可，无需走全流程）。

## 核心工作流（5 阶段 / 6 代理）

```
Phase 1 内容抓取 ──► Phase 2 初步翻译 ──► Phase 3 四维并行评审 ──► Phase 4 综合改进 ──► Phase 5 最终润色
   (URL/文本)          (1 个翻译代理)        (4 个评审代理并行)          (1 个改进代理)        (1 个润色代理)
                                                 │
                                                 └── 综合评分 < 阈值 且 未超重试上限 ──► 回环 Phase 2
```

| 节点 | 代理 | 职责 | 产出 |
|------|------|------|------|
| n0 | 抓取 | URL 抓取正文 / 接收粘贴文本，清洗为 markdown | 源文 source |
| n1 | 翻译 | 按目标语言 + 风格 + 领域 + 知识库初译 | 初稿 draft |
| n2 | 语言评审 A | 语言流畅性、地道性、是否串味 | 评分 + 问题清单 |
| n3 | 内容评审 B | 准确性、术语/数据、有无遗漏/逻辑断裂 | 评分 + 问题清单 |
| n4 | 风格评审 C | 风格一致性、读者适配、结构过渡 | 评分 + 问题清单 |
| n4b| 一致性评审 D | 术语统一、大小写/标点/数字格式规范 | 评分 + 问题清单 |
| n5 | 综合改进 | 按 内容>语言>风格>一致性 优先级融合评审意见 | 改进稿 |
| n6 | 最终润色 | 术语/格式/语气/逻辑/标点终检 | 终稿 + 润色日志 |

> 6 个子代理 = 翻译 / 语言评审 / 内容评审 / 风格评审 / 一致性评审 / 综合改进+润色（评审 4 个并行）。Phase 3 的四个评审互不依赖，**必须并行发起**。

## 三种执行方式（按场景选）

### 方式 A — AI 直接执行（默认，推荐）
无需 API Key，AI 自己扮演上面 6 个角色，按 `references/prompts.md` 的模板逐步产出。
适合单次、中等长度、手头没有可用脚本环境的场景。步骤：
1. 明确 `source_lang / target_lang / style / domain`，向用户确认缺失的关键参数（目标语言通常必须问）。
2. 从 `references/prompts.md` 取「翻译」模板产出初稿。
3. 分别用四个评审模板自评，各给 `评分: X/10` + `•` 开头的问题清单（格式见 `references/review-rubric.md`）。
4. 按优先级融合意见改进，再终检润色。
5. 如需跨任务复用，按 `references/knowledge-base.md` 把术语/译例/评审经验入库。

### 方式 B — CLI 脚本执行
```bash
python scripts/run_pipeline.py \
  --text "原文..."            # 或 --url "https://..."
  --source-lang en --target-lang zh \
  --style technical --domain 人工智能 \
  --glossary "Transformer=Transformer;自注意力=self-attention"
```
自动跑完 5 阶段、打印评分卡与终稿、并读写 `knowledge_base/`。
需要环境变量 `DEEPSEEK_API_KEY`（任意 OpenAI 兼容服务：`API_BASE` / `MODEL_MAIN` / `MODEL_REVIEW`）。

### 方式 C — 可视化 Web（可选演示）
```bash
bash scripts/start.sh        # 默认端口 3002，浏览器访问 http://localhost:3002
```
带画布节点动画、SSE 流式进度、原文/译文对照、结构化评分卡、执行轨迹。配置 `DEEPSEEK_API_KEY` 走真实模型，未配置则自动 mock。

## 四维评分卡（详见 references/review-rubric.md）
- 语言流畅性与地道性、内容准确性与逻辑性、风格一致性与读者适配性、术语一致性与排版规范性。
- 各维 `0-10`；**综合评分 = 四维平均 × 10（百分制）**；默认 `PASS_SCORE=80`。

## 知识库（详见 references/knowledge-base.md）
三类，均存于 `knowledge_base/` 下 JSON，跨任务累积、越用越准：
- `tb` 术语表：高置信术语，翻译前按「源语言+目标语言+领域」注入。
- `tm` 翻译记忆：清洗后的「原文↔译文」对，按相似度取 top3 作参考译例。
- `ri` 评审经验：历次评审问题沉淀，按领域取 top5 作「注意事项」。

## 关键纪律（违反即质量事故）
1. **目标语言纯度**：译文只能用目标语言书写，严禁混入源语言/第三语言（专有名词、通用缩写除外）。日/韩/德/法/西/俄尤其严格。
2. **忠实优先**：不得漏译、增译、臆造；数据、术语、代码/命令保持原意（代码与命令不翻译）。
3. **术语一致**：同一概念全文统一译法；首次出现可附原文，其后统一。
4. **评审要具体**：每条问题必须可执行（指出位置/原词/改法），不要空泛评价。
5. **改进讲优先级**：内容准确 > 语言流畅 > 风格一致 > 排版规范，冲突时以高优先级为准。
6. **密钥不入档**：脚本只在内存读环境变量，绝不把 Key 写入日志/知识库/输出。

## 文件导航
| 文件 | 用途 |
|------|------|
| `references/prompts.md` | 6 个代理的完整 Prompt 模板（可直接套用） |
| `references/review-rubric.md` | 四维评审细则、评分算法、问题清单格式 |
| `references/knowledge-base.md` | tb/tm/ri 结构、注入规则、入库闸门 |
| `references/workflow.md` | 详细工作流：分段翻译、重试回环、进度与事件 |
| `scripts/run_pipeline.py` | 自包含 CLI 流水线（无 Web 依赖） |
| `scripts/server.py` + `index.html` + `start.sh` | 可选可视化 Web 服务 |
| `knowledge_base/{tb,tm,ri}.json` | 持久化知识库 |

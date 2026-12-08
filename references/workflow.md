# 详细工作流

## 阶段与进度

| 阶段 | 节点 | 进度 | 说明 |
|------|------|------|------|
| Phase 1 内容抓取 | n0 | 10% | URL → httpx 抓取 → 清洗 HTML；或直接用粘贴文本 |
| Phase 2 初步翻译 | n1 | 30% | 单段或分段翻译，注入知识库 + 术语表 |
| Phase 3 四维并行评审 | n2/n3/n4/n4b | 60% | 四个评审代理 `asyncio.gather` 并行 |
| Phase 4 综合改进 | n5 | 80% | 融合四维意见，按优先级改进 |
| Phase 5 最终润色 | n6 | 100% | 终检一致性 + 润色日志 |

## Phase 1 — 内容抓取
- 有 `text` 用 `text`；否则若有 `url` 抓取。
- 抓取：带 `User-Agent: Mozilla/5.0`，`follow_redirects=True`，超时 30s。
- HTML 清洗：去 `<script|style|nav|footer|header|aside>` 块，去其余标签转 `\n`，压缩 3+ 空行。
- 都没有则用内置示例（仅演示）。
- 清洗是安全相关动作：只抽取正文，不执行页面脚本。

## Phase 2 — 初步翻译（含分段）
- **是否分段**：`segments = split_segments(source)`，`len(segments) > 1` 才分段。
- **分段算法 `split_segments`**（阈值 `SEGMENT_MAX_CHARS=800`）：
  1. 按空行切段落；
  2. 每段按句读 `[^。！？!?；;\n]+[。！？!?；;]?` 切句；
  3. 把句子**装箱**到 ≤ 阈值，保留语义边界，**不硬切字符**。
- **分段并行**：每批 `BATCH_SIZE=3` 段并行；批间把「上一段译文末尾 300 字」作为下一批的上下文，保证术语/风格/语气连贯。
- **整段翻译**：直接一次翻；重译时把上轮「各维问题摘要」注入 prompt。
- 注入：知识库（术语/译例/注意事项）+ 用户术语表。

## Phase 3 — 四维并行评审
- 四个评审代理**同时启动**（互不依赖），每题输入 `原文 + 初稿`。
- 各输出 `评分: X/10` + `•` 问题清单（详见 `review-rubric.md`）。
- 计算综合评分 `overall = round(mean(四维) * 10, 1)`。

## 重试回环决策
```
while True:
    翻译 → 四维评审 → 计算 overall
    if overall >= PASS_SCORE or retry_count >= MAX_RETRY:
        break
    else:
        retry_count += 1
        带着「上轮问题摘要」回到 Phase 2 重译
```
- 默认 `PASS_SCORE=80`、`MAX_RETRY=0`（即默认只翻一次，靠 Phase 4/5 提质；需要自动重译时把 `MAX_RETRY` 调大）。
- 分段模式下重译整篇（不逐段回环），避免片段间不一致。

## Phase 4 — 综合改进
- 输入：原文 + 初稿 + 四维评审全文。
- 按优先级 **内容 > 语言 > 风格 > 一致性** 系统改进；文末附「改进说明」。

## Phase 5 — 最终润色
- 输入：改进稿（若改进稿以「【改进说明】」开头则退回用初稿）。
- 终检：术语统一、格式规范、语气一致、逻辑通顺、标点排版；输出终稿 + 润色日志。

## 知识库抽取（结束前）
- tm：`build_tm_pairs` 生成干净配对（分段优先后整篇），过闸门后入库。
- tb：来自用户 glossary。
- ri：来自四维问题清单，去重 + `occurrence_count` 累加。
- 整个入库步骤加锁，失败不阻断主流程。

## 阶段耗时与运行元信息
- 记录每阶段耗时 `stage_times`。
- 结束输出：`elapsed` 总耗时、`mode`（real/mock）、`llm_errors` 失败次数、`retries` 重试次数、`segments` 段数。
- 若本次有 LLM 调用失败（已 mock 兜底），须明确提示「结果不可全信，请检查 Key/网络」。

## SSE 事件（仅 Web 版）
`log` / `phase` / `progress` / `node_active` / `node_done` / `result` / `review_result` /
`kb_retrieve` / `kb_update` / `retry` / `complete`。前端据此驱动画布节点动画、进度条、评分卡与轨迹。
事件格式：`data: {"event": "...", "data": {...}}\n\n`。

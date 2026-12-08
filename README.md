# Multi-Agent Translator（多智能体翻译润色 Skill）

把 demo `agent-translator-demo` 封装成的标准 AI Skill：**5 阶段工作流 / 6 个代理 / 四维并行评审 / 跨任务知识库**。

## 工作流

```
内容抓取 → 初步翻译 → 四维并行评审 → 综合改进 → 最终润色
                        （语言 / 内容 / 风格 / 一致性，四代理并行）
```

## 目录

| 路径 | 说明 |
|------|------|
| `SKILL.md` | 技能入口：触发场景、方法论、关键纪律、文件导航 |
| `references/prompts.md` | 6 个代理的完整 Prompt 模板 |
| `references/review-rubric.md` | 四维评审细则、评分卡、问题清单格式 |
| `references/knowledge-base.md` | tb/tm/ri 结构、注入规则、入库闸门 |
| `references/workflow.md` | 详细工作流：分段、重试回环、进度与事件 |
| `scripts/run_pipeline.py` | 自包含 CLI（仅标准库），跑完整 5 阶段并读写知识库 |
| `scripts/server.py` + `index.html` + `start.sh` | 可选可视化 Web 服务 |
| `knowledge_base/{tb,tm,ri}.json` | 持久化知识库（术语表 / 翻译记忆 / 评审经验） |

## 使用

### CLI
```bash
export DEEPSEEK_API_KEY=你的key   # 任意 OpenAI 兼容服务
python scripts/run_pipeline.py --text "原文" --source-lang en --target-lang zh --style technical
# 无 key 时用 --mock 演示流程
```

### 可视化 Web
```bash
cp scripts/.env.example scripts/.env   # 填写 DEEPSEEK_API_KEY
bash scripts/start.sh                  # http://localhost:3002
```

## 特性

- 8 种语言互译（英/中/日/韩/法/德/西/俄）、5 种风格、可选专业领域
- 四维评分卡（各维 0-10，综合 = 平均×10，阈值 80）
- 知识库跨任务累积，越用越准

> 仅用于正向翻译与润色。请勿在源码中硬编码 API Key，使用环境变量或 `.env`。

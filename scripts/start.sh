#!/bin/bash
# 多智能体翻译润色 —— 可视化 Web 一键启动
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "🚀 启动多智能体翻译润色 Web 服务..."

# 1. 依赖
python3 -c "import fastapi, uvicorn, httpx" 2>/dev/null || {
  echo "安装依赖: fastapi uvicorn httpx python-docx pypdf"
  pip install -q fastapi uvicorn httpx python-docx pypdf
}

# 2. 环境变量（从 .env 读取，若有）
if [ -f .env ]; then set -a; . ./.env; set +a; fi
if [ -z "$DEEPSEEK_API_KEY" ]; then
  echo "⚠️  未设置 DEEPSEEK_API_KEY，将以 mock 模式运行（流程真实、LLM 输出用模拟数据）。"
  echo "   配置：cp .env.example .env 后填写，或执行 export DEEPSEEK_API_KEY=你的key"
fi

# 3. 启动
PORT="${PORT:-3002}"
echo "▶ 访问地址: http://localhost:${PORT}"
exec python3 server.py

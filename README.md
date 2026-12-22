# Daily AI Briefing (GitHub Actions 全自动云端简报 Agent)

即使完全不开电脑，GitHub Actions 也会每天按时在云端完成：**抓取指定网址新文章 → 三阶段无状态 AI 蒸馏与汇总（300~450字）→ 生成移动端网页 → StatiCrypt 加密并销毁明文 → 更新极简记忆防 60 天休眠 → 延迟 20 秒推送 Bark 通知到手机**（出错自动发 Bark 告警）。

## 核心架构规范

1. **严格无状态单次会话**：每次 LLM 请求独立发送 `[system, user]`，不累加跨天对话记录；原文仅在单篇蒸馏阶段消耗，历史 HTML 永不进入上下文。
2. **外置极简记忆 (`memory.json`)**：每期摘要强制 `<= 200` 字、仅保留最近 `7` 期（周报可调为 `4`）、读取预算硬上限 `<= 1500` Token；另独立维护 `seen_urls` 做零成本硬去重。
3. **每日独立归档与统一免密切换**：每天生成独立加密页 `archive/YYYY-MM-DD.html`、最新入口页 `index.html` 与带搜索框的往期目录页 `archive.html`。所有页面共享同一派生盐值并启用 30 天记住密码，勾选一次即可自由翻阅所有历史日期。
4. **安全与防休眠闭环**：所有明文产物（`report.html`、`_build/`）在加密后立即删除并被 `.gitignore` 忽略；每次运行仅提交加密网页、`archive_index.json` 与 `memory.json`，自动触发 GitHub Pages 部署并重置 60 天休眠计时器。

## 3 分钟云端部署步骤

### 1. 修改要监控的网址
编辑 `config/sources.json`，填入你想追踪的网站（支持 RSS、自动嗅探网页 RSS、普通文章列表页）。

### 2. 推送到你的 GitHub 仓库
在 GitHub 上新建一个仓库（公开或私有均可；免费账户使用 GitHub Pages 建议公开仓库，由于 `index.html` 已由 StatiCrypt 客户端加密，公开仓库同样需要密码才能查看正文）：

```bash
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

### 3. 配置 GitHub Secrets 与 Variables
进入仓库 `Settings -> Secrets and variables -> Actions`：

**Secrets（必填）：**
- `OPENAI_API_KEY`：大模型 API Key
- `OPENAI_BASE_URL`：自定义兼容接口地址（如 `https://api.deepseek.com/v1`，官方 OpenAI 可留空）
- `PAGE_PASSWORD`：解密查看每日网页的密码
- `BARK_KEY`：Bark App 中的设备 Key（纯 Key 或完整 URL 均可；支持配多个设备，用英文逗号 `,` 或换行分隔）

**Variables（可选）：**
- `OPENAI_MODEL`：主模型名（默认 `gpt-4o-mini`）
- `OPENAI_FAST_MODEL`：蒸馏/选链轻量模型（默认同 `OPENAI_MODEL`）
- `MAX_MEMORY_ENTRIES`：保留历史期数（默认 `7`，改为周报可设 `4`）
- `SITE_URL`：自定义域名（不填自动推断 `https://<owner>.github.io/<repo>/`）

### 4. 开启 GitHub Pages 并手动试跑
1. 进入 `Settings -> Pages`，Source 选 `Deploy from a branch`，Branch 选 `main` / `/ (root)` 并保存。
2. 进入 `Actions -> Daily AI Briefing Agent -> Run workflow` 点击手动触发，几分钟后手机即可收到 Bark 推送。

## 本地调试命令（可选）

```bash
# 仅测试信源抓取（不消耗 LLM Token）
python -m src.main --check-fetch

# 运行单元测试
python -m unittest discover -s tests -v
```

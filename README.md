# Yuketang-2API（雨课堂 AI 学伴 → OpenAI API 反向代理）

![Version](https://img.shields.io/badge/version-v1.2.0-blue)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![OpenAI Compatible](https://img.shields.io/badge/OpenAI-Compatible-412991?logo=openai&logoColor=white)
![Tool Calling](https://img.shields.io/badge/Tool%20Calling-Agent%20Ready-success)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)

**Yuketang-2API** 是一个轻量级本地反向代理与桌面工具，可将 **雨课堂（`https://www.yuketang.cn`）** 网页端的课程 AI 学伴 / 智能体对话接口（底层通常为 DeepSeek 推理/对话模型），无缝封装为**标准 OpenAI 兼容 API**（`/v1/chat/completions` 与 `/v1/models`）。

本项目主打 **零抓包、零命令行、开箱即用**：下载 Windows 安装包双击运行，微信扫码登录首页即可自动发现并导入账号下全部课程的 AI 学伴，并完整支持 **SSE 流式输出、深度思考链（`reasoning_content`）、OpenAI Function/Tool Calling（DSML / `<tool_call>` 双向桥接）以及独立临时会话增量续接**，可直接对接 **dsh、Cursor、Cline、Roo Code、Claude Code、Cherry Studio、NextChat、LobeChat、OneAPI / New API** 等主流客户端与 Coding Agent。

---

## ⚠️ 免责声明（必读）

1. **仅供学习研究**：本项目仅用于个人技术交流、接口协议互操作性研究与本地学习体验，与雨课堂、学堂在线或清华大学无任何官方关联或附属关系。
2. **数据完全本地化**：软件不包含任何云端中转服务，你的登录 `Cookie`、`X-CSRFToken` 及课程/会话参数仅保存在本机 `%APPDATA%\Yuketang2API\config.json` 中，绝不会上传至任何第三方服务器。
3. **内置风控与严禁滥用**：程序默认启用**单并发串行锁**、**最小调用间隔（3.0 秒）**与**单日调用熔断上限（80 次/天）**。严禁将本项目用于商业转售、搭建公共共享池、高频并发刷请求或任何违反平台服务条款与法律法规的用途。
4. **风险自担**：由于涉及非官方网页接口的本地调用，接口结构随时可能随平台更新而变动，使用过程中产生的账号风险或后果由使用者自行承担。

---

## ✨ 核心特性

- **标准 OpenAI API 协议兼容**
  - 完整实现 `/v1/models`、`/v1/chat/completions` 与 `/health`，支持标准 `Authorization: Bearer <API_KEY>` 本地鉴权。
  - 原生支持 **SSE 流式响应**（实时透传深度思考过程 `reasoning_content`、正文增量 `delta.content` 与标准 `finish_reason`）以及非流式 JSON 返回。
- **零抓包 · 微信扫码免点击自动桥接**
  - 告别繁琐的 `F12` 抓包与手动复制 `cURL`；自动复用 Windows 系统自带的 **Microsoft Edge / Google Chrome**（无需额外下载 150MB 浏览器内核）。
  - **微信扫码登录雨课堂首页即可**——无需手动点开课程、无需进入 AI 对话页、无需发消息，后台三步接口链自动导入账号下**全部已开通 AI 学伴的课程**，自动解析或创建会话 ID，随后关闭浏览器并拉起本地服务。
  - 若极少数课程列表未返回 `agent_id`，自动平滑回退至内置抓包监听模式完成绑定。
- **完整 OpenAI Tool-Calling 双向桥接（Coding Agent 满血可用）**
  - 针对上游纯文本接口无原生 `tools` 字段的限制，内置 [`tool_bridge.py`](tool_bridge.py) 转换引擎：
    - 将客户端传入的 OpenAI `tools` Schema 紧凑注入提示词；
    - 流式输出期间动态扣留 `DSML` / `<tool_call>` 开闭标签前缀，杜绝原始标记泄漏到客户端界面；
    - 双向解析 **DeepSeek 原生 `<｜DSML｜>`** 与 **`<tool_call>` XML/JSON** 为标准 OpenAI `delta.tool_calls`（`finish_reason: "tool_calls"`），支持参数类型自动校准（`int`/`float`/`bool`/`array`/`object`）及 `bash → pwsh` 安全别名兜底。
  - 已在包含 **49 个工具**的 Coding Agent 场景中跑通多步并行工具调用闭环。
- **独立临时会话 + 增量续接（防 128K 爆窗 & 零污染）**
  - 自动为 API 调用创建独立临时会话，多步工具回调与追问通过前缀哈希校验仅传输**增量内容**，大幅压低 Prompt Token 消耗（实测首轮与续接场景降低 7 倍以上）。
  - 达到 Token 阈值（默认 `85,000`）自动轮换，停服务或关闭软件时自动清理回收临时会话，**完全不污染网页端原本的课程学习对话记录**。
- **工程化防护与桌面控制台**
  - 自动转义提示词中的 Markdown 图片占位示例（规避上游多模态接口对示例路径报 `1210` 错误）。
  - 上游 HTTP 200 流内 `{"success": false}` 错误显式透传，绝不静默返回空响应。
  - 启动前自动检测端口占用（兼容检测 WSL2 `localhostForwarding` 冲突），内置测试对话按钮自动绕过系统代理。
  - 每门课程自动生成两个模型别名：`ykt-agent-<id>`（深度思考）与 `ykt-agent-<id>-fast`（快速模式）。

---

## 🏗️ 工作原理

```mermaid
flowchart LR
    C["AI 客户端 / Coding Agent<br/>(dsh / Cherry Studio / LobeChat / SDK)"]
    P["Yuketang-2API 本地代理<br/>127.0.0.1:8000<br/>tool_bridge + 增量会话 + 限流熔断"]
    Y1["课程与会话自动发现<br/>courses/list -> capability -> conversation"]
    Y2["上游流式对话接口<br/>send-message-stream"]

    C <-->|"标准 OpenAI API<br/>(SSE / tool_calls)"| P
    P -->|"扫码后自动调用<br/>(仅存本地 %APPDATA%)"| Y1
    P <-->|"文本流 / DSML<br/>(独立临时会话)"| Y2
```

---

## 🚀 快速开始

### 方式一：下载 Windows 一键安装包（推荐 · 普通用户零门槛）

1. 前往本仓库右侧 **[Releases](../../releases)** 页面，下载最新的 **`Yuketang2API-Setup.exe`**。
2. 双击安装（默认安装至当前用户目录 `%LOCALAPPDATA%\Yuketang2API`，**无需管理员权限**，自动创建桌面快捷方式与卸载程序）。
3. 打开桌面图标 **「雨课堂 API 桥接器」**，点击 **「一键扫码登录（免点对话页）」**。
4. 在弹出的 Edge/Chrome 浏览器中**微信扫码登录雨课堂主站**，等待软件自动导入全部课程并提示“登录成功”。
5. 软件会自动启动本地服务（默认 `http://127.0.0.1:8000/v1`）；在 **Model 名称** 下拉框选择对应课程，一键复制 **Base URL / API Key / Model** 填入你的 AI 客户端即可使用。

> 提示：安装包内**不包含任何内置账号或凭证**，每位用户下载后扫码登录自己的雨课堂账号即可使用。目前仅支持雨课堂主站 `https://www.yuketang.cn`。

### 方式二：从源码运行（开发者）

```powershell
git clone https://github.com/<你的用户名>/<你的仓库名>.git
cd yuketang-2api

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 启动桌面 GUI
python gui_app.py
```

如需仅以无界面后端方式调试运行：

```powershell
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

---

## 🔧 客户端接入与调用示例

### 通用连接参数

| 参数 | 默认值 / 说明 |
| --- | --- |
| **Base URL** | `http://127.0.0.1:8000/v1` |
| **API Key** | `sk-ykt-local`（支持在软件界面随机生成或自定义） |
| **Model（深度思考）** | `ykt-agent-10001`（占位示例，请以软件下拉框实际生成的 ID 为准） |
| **Model（快速模式）** | `ykt-agent-10001-fast` |

### 1. Cherry Studio / NextChat / LobeChat / OneAPI

新增「OpenAI 兼容」渠道，依次填入上表的 `Base URL`、`API Key`，点击「获取模型列表」即可自动拉取全部已导入的课程模型及对应名称。

### 2. dsh / Coding Agent 配置示例

```yaml
providers:
  yuketang:
    displayName: 雨课堂
    apiKeyEnv: YUKETANG_API_KEY   # 对应软件中的本地 API Key（默认 sk-ykt-local）
    api: openai-completions
    baseURL: http://127.0.0.1:8000/v1
    models:
      - id: ykt-agent-10001
        name: ykt-agent-10001
      - id: ykt-agent-10001-fast
        name: ykt-agent-10001-fast
```

### 3. cURL 命令行调用

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-ykt-local" \
  -d '{
    "model": "ykt-agent-10001",
    "stream": true,
    "messages": [
      {"role": "user", "content": "用一句话解释拉格朗日中值定理"}
    ]
  }'
```

### 4. Python `openai` 官方 SDK（含思考链流式输出）

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="sk-ykt-local",
)

stream = client.chat.completions.create(
    model="ykt-agent-10001",
    stream=True,
    messages=[{"role": "user", "content": "推导 e^(i*pi) + 1 = 0"}],
)

for chunk in stream:
    delta = chunk.choices[0].delta
    if getattr(delta, "reasoning_content", None):
        print(delta.reasoning_content, end="", flush=True)
    if delta.content:
        print(delta.content, end="", flush=True)
```

---

## 📡 接口列表

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查，返回版本号、登录态、已导入课程数、今日用量与熔断上限 |
| `GET` | `/v1/models` | 列出所有可用课程模型（含 `course_name` 元数据） |
| `POST` | `/v1/chat/completions` | OpenAI 标准对话补全（支持 `stream`、`reasoning_content`、`tools` / `tool_calls`） |

---

## 📂 目录结构

```text
yuketang-2api/
├── README.md            # 项目介绍、使用文档与免责声明
├── LICENSE              # MIT 开源协议
├── .gitignore           # 屏蔽敏感凭证、虚拟环境与构建产物
├── requirements.txt     # Python 依赖清单
├── config.example.json  # 脱敏配置文件模板
├── app_config.py        # 运行时配置与多课程凭证管理（%APPDATA%\Yuketang2API）
├── auto_login.py        # 微信扫码登录、课程智能体自动发现与兜底抓包
├── tool_bridge.py       # OpenAI tools <-> DeepSeek DSML / <tool_call> 双向桥接
├── server.py            # FastAPI OpenAI 兼容代理与增量临时会话管理
├── gui_app.py           # 桌面图形控制面板（tkinter / ttk）
├── installer.nsi        # NSIS Windows 安装包打包脚本
└── build.bat            # PyInstaller + NSIS 一键构建脚本
```

---

## 📦 从源码打包安装包

1. 确保已安装 Python 3.11+ 与 [NSIS](https://nsis.sourceforge.io/)（`makensis.exe`）。
2. 在项目根目录执行：

```powershell
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements.txt
.\build.bat
```

构建完成后，安装包位于 `dist\Yuketang2API-Setup.exe`（约 44 MB，已使用 LZMA 固实压缩）。

---

## ❓ 常见问题

**Q1：Cookie 过期或新选了课程怎么办？**  
直接在软件界面点击 **「重新扫码同步课程」**，微信扫码一次即可刷新登录态并同步最新课程列表，无需卸载或重装。

**Q2：开启 Clash / FlClash 等系统代理后，客户端请求 `127.0.0.1:8000` 报 `502`？**  
请确认代理软件的绕过列表（Bypass / Direct）中包含 `127.0.0.1` 和 `localhost`，否则本地回环请求可能被代理转发导致空 `502`。（软件自带的「测试对话」按钮已默认绕过系统代理。）

**Q3：软件提示 `127.0.0.1:8000` 端口被占用（例如 WSL 旧进程）？**  
若此前在 WSL 里后台运行过 `uvicorn`，可先执行 `wsl pkill -f "uvicorn ykt_api:app"` 释放端口，或在软件界面上将端口改为 `8001` 等空闲端口（客户端 `Base URL` 同步修改即可）。

**Q4：打包后运行时会弹出黑框或找不到浏览器吗？**  
不会。安装包采用 PyInstaller `--windowed` + `uvicorn` `log_config=None` 静音启动，并优先复用 Windows 自带的 Microsoft Edge（其次 Chrome），无需用户手动安装浏览器内核。

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。

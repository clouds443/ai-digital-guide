# 灵山胜境 AI 数字人导游系统

<img width="1848" height="908" alt="灵山胜境 AI 数字人导游界面" src="https://github.com/user-attachments/assets/448305bc-c077-4da8-9ec8-48e67a3ce269" />

面向灵山胜境游客的 AI 数字人导游系统，支持景点问答、语音讲解和路线推荐。后端使用 Python、Flask 和 MySQL，前端使用 Live2D 展示数字人与语音联动效果。

## 功能范围

- 游客端支持文本和语音问答、兴趣标签、路线推荐、语音播报、口型同步和情绪表情联动。
- 管理端支持 Word/PDF 资料上传、知识库管理、问答评测、数字人配置和运营数据查看。
- 语音服务支持 FunASR 实时识别、Edge-TTS 合成和可选的 GSV-TTS-Lite 克隆音色。

## RAG 向量检索与重排

**BGE Embedding → Qdrant Top 10 召回 → BGE Reranker Top 3 → DeepSeek**

- Word 正文和景点表格分别解析。景点表按行关联字段，长行切分后保留景点 ID、名称和资料来源。
- BGE Small 中文模型在本地 CPU 生成文本向量，Qdrant 本地持久化保存向量与来源信息，并按余弦相似度召回最多 10 个切片。
- BGE Reranker v2 M3 INT8 对候选切片重排，取前 3 个交给 DeepSeek。`/api/chat` 的 `sources` 对应生成使用的切片，`retrieval_mode` 和 `answer_provider` 分别标记检索和回答路径。
- 后台新增或删除资料后，向量索引按切片增量同步。重排不可用时采用向量排序，向量检索不可用时采用关键词排序。缺少生成凭据时使用高置信规则或提示资料不足。

### 在 Windows 独立运行 RAG

在项目根目录执行。首次准备下载约 680 MB 的 RAG 模型，之后从 `.cache/rag/models` 加载。默认可使用仓库里的后台知识条目试跑。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements-rag.txt
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe scripts\rag_cli.py prepare
.\.venv\Scripts\python.exe scripts\rag_cli.py query '九龙灌浴平日下午最后一场几点开始？'
```

`query` 展示召回候选和重排结果。加 `--answer` 可观察应用的回答路径。在线生成使用本地环境变量或 `backend/.env` 中的 `DEEPSEEK_API_KEY`。

### 复现检索评测

将 `灵山胜境 景点结构化数据集.docx` 和 `灵山胜境：历史、文化、景点特色与个性化游览指南.docx` 放到本地 `scenic-docs` 目录。两份资料原件需自行准备。也可以直接将 `RAG_DOCS_DIR` 指向已有资料目录。

```powershell
$env:RAG_DOCS_DIR = (Resolve-Path '.\scenic-docs').Path
.\.venv\Scripts\python.exe scripts\rag_cli.py prepare
.\.venv\Scripts\python.exe scripts\rag_cli.py evaluate --output .cache\rag\evaluation.json
```

使用两份景区 Word 资料及仓库附带的后台知识，共建立 278 个切片。评测集包含 [20 道有标注证据的题和 5 道资料未覆盖题](tests/fixtures/lingshan_retrieval_25.jsonl)，以下命中率按 20 道证据题统计。

| 检索方法 | Hit@10 | Hit@3 | MRR@3 |
| --- | ---: | ---: | ---: |
| 关键词检索 | 85% | 70% | 0.5833 |
| Qdrant 向量召回 | 95% | 80% | 0.6333 |
| BGE 重排后 | — | 95% | 0.9250 |

本机 CPU 热态向量召回与重排的 P95 为 2.93 秒。DeepSeek 的生成请求和来源一致性使用模拟响应联调，在线生成延迟单独测量。

## 启动 Flask 应用

在同一个 Python 环境安装后端依赖。

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

按实际环境创建 `backend/.env`。如需导入本地 Word 资料，填写 `RAG_DOCS_DIR`。指定下方相对路径时，从项目根目录启动应用。

```dotenv
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=your_mysql_password
MYSQL_DATABASE=aidigitalhuman
RAG_RETRIEVAL=vector
RAG_DOCS_DIR=./scenic-docs
DEEPSEEK_API_KEY=
```

准备完 RAG 模型后启动服务。

```powershell
.\.venv\Scripts\python.exe backend\main.py
```

游客端和管理端入口为 [localhost:8000](http://localhost:8000/)。登录功能依赖 MySQL，默认数据库为 `aidigitalhuman`。可用以下请求验证文本问答入口。

```powershell
Invoke-RestMethod -Method Post -Uri 'http://localhost:8000/api/chat' `
  -ContentType 'application/json; charset=utf-8' `
  -Body (@{query='九龙灌浴什么时候演出？'} | ConvertTo-Json)
```

本地 Qdrant 默认存储于 `.cache/rag/qdrant`，同一目录由一个进程打开。Flask 运行期间，可以给命令行评测单独设置 `RAG_INDEX_DIR`。手动编辑资料目录中的 Word 文件后，重启 Flask 会读取新内容。

## 可选语音服务

实时语音和 GSV-TTS-Lite 可在管理端的服务管理中启动。实时语音依赖通过 `python -m pip install -r backend\requirements-realtime.txt` 安装。GSV-TTS-Lite 克隆音色需要独立的 Python 环境。使用现有 Windows 安装脚本时，先将脚本中的 `$Root` 设置为实际项目目录。本地 PyTorch 安装包可以放到项目的 `wheelhouse` 目录。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_gsv_tts_lite_env.ps1 -Device CPU
```

CUDA 12.6 环境可将 `-Device` 改为 `CU126`。安装完成后，可在管理端服务管理中重新读取环境状态。

## 演示账号

- 普通游客使用 `user` / `user123456`。
- 管理员使用 `admin` / `admin123456`。

## 主要接口

| 用途 | 接口 |
| --- | --- |
| 文本和语音问答 | `POST /api/chat`、`POST /api/voice`、`POST /api/voice/realtime` |
| 景点与路线 | `GET /api/scenics`、`GET /api/scenic/<id>`、`GET /api/routes` |
| 登录 | `POST /api/auth/login`、`GET /api/auth/me` |
| 知识库管理 | `GET /api/admin/knowledge`、`POST /api/admin/knowledge/upload`、`DELETE /api/admin/knowledge/<id>` |
| 配置与反馈 | `GET /api/config`、`POST /api/feedback`、`GET/POST /api/admin/config` |
| 运营与服务管理 | `GET /api/analytics`、`GET/POST /api/admin/voice-clones`、`GET/POST /api/admin/services/*` |

## 验证命令

安装后端和 RAG 依赖后运行。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_vector_rag.py -v
.\.venv\Scripts\python.exe scripts\evaluate_lingshan_qa.py --mode local --output .cache\rag\qa-100-local.json
```

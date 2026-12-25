# GeoDetective · 单图定位 Agent

一张照片 → 视觉模型 + 本地线索 → 3 个候选地点 + 置信度 + 地图打点。

> <span style="font-size: 18px;">**使用边界（！！！）**</span>：仅供学习、教学与研究，输出的候选地点不得作为取证依据。
> 
> #### 不得用于对未授权个人进行定位、追踪或骚扰！
> ### 不得用于对未授权个人进行定位、追踪或骚扰！
> ## 不得用于对未授权个人进行定位、追踪或骚扰！违者后果自负。

---

## 1. 如何配置

依赖只有 `requests` 和 `Pillow`：

```bash
pip install -r requirements.txt
# 打开 config.json，把 api_key 换成自己的
python -u app.py
```

然后浏览器打开 <http://127.0.0.1:7860>（启动后会自动弹出）。

### Windows 双击 `run.bat`

`run.bat` 会自动找 python 并启动 `app.py`，找不到时打印 `Python not found` 并停住。它按这个顺序找，**第一个存在的就用**：

1. 脚本顶部的 `PY_HINT`（想写固定解释器就填这里，带引号，如 `set "PY_HINT=D:\Anaconda3\python.exe"`）
2. `PATH` 上的 `python`
3. 几个常见安装位置（Python.org 的 `%LOCALAPPDATA%\Programs\Python\Python3xx`、`C:\Anaconda3`、`%USERPROFILE%\anaconda3` 等）
4. `py` 启动器

要能双击跑起来，包里**需要你自己补两样**：

- **Python 3.9+**，并装上依赖：`pip install -r requirements.txt`
- 如果 python 不在 PATH 上也不在常见位置（比如装在 `D:\Software\Anaconda` 这种自定义目录），在 `run.bat` 第 9 行的 `PY_HINT` 填上你的 `python.exe` 全路径

> 第一次启动会显示 `MOCK` 橙色标签，说明还没配 API Key，返回的是内置示例数据；界面、地图、卡片都能正常渲染。

### 填自己的端点

没有预置厂商，`config.json` 里三样都是必填：

| 键 | 填什么 |
|---|---|
| `base_url` | 任何 OpenAI 兼容端点，如 `https://api.openai.com/v1` |
| `model` | 该端点上的视觉模型名 |
| `api_key` | 你的 key（也可用环境变量 `API_KEY`） |

`base_url` 不填时服务能启动，但发请求会报错——**必须自己写**，包里没有默认地址。

### OCR（可选）

OCR 只有云端 PaddleOCR 一条路，默认关。开启后：

| 键 | 填什么 |
|---|---|
| `ocr` | `true` 才跑 OCR |
| `ocr_api_key` | PaddleOCR 的 access token（或环境变量 `PADDLEOCR_ACCESS_TOKEN`） |
| `ocr_base_url` | OCR 端点，默认 `https://paddleocr.aistudio-app.com/api/v2/ocr/jobs` |
| `ocr_model` | 默认 `PP-OCRv5` |
| `ocr_timeout` | 秒，默认 8 |

`ocr_model` 只是提交给服务端的模型名，服务端认不认由它决定；换端点时确认该端点有这个模型。失败会降级成空，不影响主流程。

---

## 2. 如何使用

1. 把照片拖进左边虚线框（或点击选择）
2. 顶部流程图会逐个点亮：预处理 → EXIF → OCR → 观察 → 检索 → 推断 → 判定门 → 检索证伪 → 证伪结论 → 汇总
3. 「流程」页签看全量执行图，右上角可全屏
4. 点候选卡片，地图会飞过去
5. 图上带绿框的，是模型指出"我看到了什么"
6. 每个候选卡片下面有「若…则此结论错误」与「最像的对手地点」
7. 左侧「图片元数据」「OCR 文字」面板会显示 EXIF 与云端 OCR 结果

---

## 3. 命令行参数

```bash
python app.py --port 8000     # 换端口
python app.py --mock          # 强制 mock，演示时不怕断网
python app.py --host 0.0.0.0  # 允许局域网访问
python app.py --no-browser    # 启动后不自动打开浏览器
python app.py --no-cache      # 关闭单图缓存
```

同一张图第二次分析会直接命中缓存（结果落在 `cache/`，已 gitignore）。

### 调参开关（写在 `config.json`）

| 键 | 默认 | 作用 |
|---|---|---|
| `infer_image` | `true` | 推断段也带上原图 |
| `stage_chain` | `false` | 三段走一条会话（更慢） |
| `recheck` | `false` | 检索后带来源再看一遍画面 |
| `infer_search` | `true` | 推断段也能自己搜 |
| `think` | `false` | 三段都开思考 |
| `image_search` | `false` | 检索段同时挂图搜 |
| `search_model` | 空 | 图搜开启时检索段使用的模型，空则用主模型 |

### 图搜（`image_search`）的适用情形

`image_search` 默认关，它**不是**随便开就有用：

- 需要模型端点支持 `image_search` 工具（OpenAI 兼容接口的 `tools` 里能带 `{"type": "image_search"}`）。实测**只有阿里云的部分千问（qwen）视觉模型**可用；其他端点多数直接 400。
- 端点不支持时会自动降级：去掉 `image_search` 工具重发，网页检索照常跑，只是没有图搜。
- 开了图搜时，检索段会改用 `search_model`（填支持图搜的模型名）；推断段与证伪轮仍用主模型，所以主模型不必能图搜。
- 图搜适合画面里有显眼建筑、地标、牌匾、雕像等需要辨认的对象；纯文字/室内细节类照片开了收益有限。

`config.json` 改动会被热重载，不用重启。右上角「主模型」「检索」「超时(s)」可以临时改本次请求。

---

## 4. 目录结构

```
├── app.py                  HTTP 服务 + 路由（标准库，无框架）
├── run.bat                 Windows 双击启动
├── requirements.txt        只依赖 requests + Pillow
├── config.json             配置（把 api_key 换成自己的）
├── core/                   流水线、模型调用、提示词、证伪循环、EXIF、OCR、缓存
└── static/                 前端：上传、卡片、地图、SSE 进度、流程执行图
```

---

## 5. 常见问题

**Q：启动就报 `ModuleNotFoundError: No module named 'PIL'`**
先 `pip install -r requirements.txt`，或用装了依赖的解释器。

**Q：一直显示 MOCK**
没读到 key。检查 `config.json` 是否存在、`api_key` 是否为空、`base_url` 是否填了。

**Q：提示 `7860 已被占用`**
已经开着一个了，直接访问 <http://127.0.0.1:7860>；或者 `--port 8000` 起新的。

**Q：报 401 / 403**
key 无效或没开通对应模型的权限。

**Q：地图是黑的**
地图瓦片没加载出来（断网或被墙），不影响结果。

**Q：分析很慢**
图片会先缩到长边 1600 再上传；改 `config.json` 的 `max_image_side` 调小，代价是招牌小字看不清。

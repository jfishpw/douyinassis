# douyinassis

在直播间帮你迎客、点赞、搞气氛、复读。

通过 Chrome DevTools Protocol 控制本机 Chrome，对抖音**网页版**直播间做四种自动化互动，并提供本地控制面板随时暂停、调参、看状态。

> **直接下载**：不想用 git 的话，到 [Releases](https://github.com/jfishpw/douyinassis/releases/latest) 下载 `douyin-live-interact.zip`，解压后按「快速开始」三步即可。

- 纯本机运行，不接入任何第三方服务，数据不出本机
- 参数集中在 `config.json`，面板里改了立即生效，不用重启
- 适配多台电脑：浏览器安装路径自动探测；配置目录默认取 Chrome 默认配置（登录态自动带上）

## 功能

| 循环 | 做什么 | 关键点 |
|------|--------|--------|
| **促销话术** | 按间隔发送互动文案 | 支持多行，每行一条，可选「顺序轮流」或「随机（不与上一条重复）」；发送失败不跳过 |
| **欢迎新用户** | 检测进入直播间的人，自动 `@用户名` 欢迎 | 每人只欢迎一次，可设最小间隔防刷屏 |
| **点赞** | 空闲时**按住** Z 键持续点赞 | 与发评论互斥，不抢输入框 |
| **编码复读** | 读字幕/语音识别里的编码，听到主播报商品编码就发到公屏 | 字幕来源独立可选（默认 Windows 字幕，可选 sherpa 或跟随 AI）；中文数字归一化、可选「二次听到确认」防错码 |
| **AI 互动**（默认关） | 调大模型结合主播语音转写、弹幕和画面截图生成短回复 | 主功能「接主播的话 / 评商品」，**回复其他观众提问有独立开关且默认关**；提示词可自定义并一键恢复默认；防自循环、防重复、本账号昵称过滤 |

所有间隔都支持**随机浮动**（默认 ±10%），并各有**最快限制**（下限），避免机械节奏，也不会快过安全值。

## 环境要求

- Windows 10/11 + Chrome（Edge 亦可，脚本会自动回退；两者都用各自的默认配置目录，登录态不串）
- **浏览器版本**：不限。Chrome 136 起用默认配置目录会忽略调试端口，脚本已统一显式传 `--user-data-dir`，新旧版本都适用。
- **浏览器路径**：脚本会自动探测（注册表 App Paths → `Program Files` / `Program Files (x86)` / `%LOCALAPPDATA%`），**绝大多数情况不用配**。但如果你的 Chrome 是**绿色版 / 便携版 / 装在非 C 盘 / 自定义安装目录**，探测不到时需要在 `config.json` 里按**你自己电脑的实际路径**填写：

  ```json
  "browser": {
    "chrome_path": "D:\\ChromePortable\\chrome.exe",
    "user_data_dir": ""
  }
  ```

  不知道路径怎么查：Chrome 地址栏输入 `chrome://version`，「可执行文件」那一行就是。`user_data_dir` 一般留空——留空时脚本会按浏览器取默认配置目录并**显式传给浏览器**（注意：Chrome M136 起，不显式传这个参数会**静默忽略调试端口**，表现为"浏览器起来了但连不上"）。
- Python 3.8+（建议 3.10+），依赖：

```
pip install requests websocket-client
pip install uiautomation        # 仅「编码复读」需要
```

- **Python 选择**：脚本会自动挑选**装好依赖**的解释器，候选顺序为 `runtime.python_path` → PATH 里的 `python` / `python3` → `py -3` 启动器。以下情况会被自动跳过或处理：
  - PATH 里的 python 没装 `requests` → 跳过，继续试下一个
  - **Microsoft Store 的 python 别名占位符**（`...\WindowsApps\python.exe`，运行只会弹商店）→ 跳过
  - 只有 `py` 启动器、没有 `python` 命令 → 用 `py -3`
  - 全都不合格 → 明确报错并给出 `pip install` 命令，不静默失败
- 编码复读还依赖 **Windows 实时辅助字幕**（设置 → 辅助功能 → 字幕，或 `Win+Ctrl+L`）。用不了时其余三个循环照常工作。
- 抖音网页版需已登录（脚本用浏览器默认配置目录启动，登录态自然带上）

## 快速开始

1. 把本仓库文件放到同一个目录（例如 `D:\douyin`），或直接 `git clone`
2. 复制配置模板并填写直播间地址：

```
copy config.example.json config.json
```

3. 双击 `start.ps1`

   > `.ps1` 双击无反应是 PowerShell 执行策略限制：右键 →「使用 PowerShell 运行」，或先执行
   > `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`。

启动后会自动：带调试端口启动 Chrome → 打开直播间 → 拉起主程序 → 打开控制面板 `http://127.0.0.1:8765`。

停止：双击 `stop.ps1`（协作式退出，不扫描进程、不强杀）。

## 控制面板

打开 `http://127.0.0.1:8765`：

![控制面板](docs/panel.png)

面板按用途分成 **5 个分类标签卡片**（底部「保存并生效」固定悬浮，在哪个标签改完都能直接保存）：

- **总览与开关**：五个功能独立开关（1~3 秒生效）、运行状态统计、最近 30 条实时日志
- **基础与话术**：直播间地址、促销话术（多行每行一条）、欢迎语、点赞与间隔
- **编码复读**：字幕来源、复读模板、频率闸门、「二次听到确认」防幻听错码
- **AI 互动**：AI 参数（API Key 按**密码框**隐藏显示，可点「显示」临时核对；内置 **「测试 API 连接」** 按钮一键验证接口连通性）+ AI 提示词（自定义与恢复默认）
- **语音与节奏**：语音转写方案（Windows 字幕 / sherpa）与运行状态预览、间隔随机化比例、面板端口

面板只监听 `127.0.0.1`，仅本机可访问；`panel.enabled=false` 可整体关闭。

## 配置

完整字段见 `config.example.json`，几个要点：

- `promo.message`：多行文本，**每行一条**话术；`promo.mode` 为 `sequential` 或 `random`
- `welcome.message`：仅单行（要与 `@用户名` 拼在一行）
- `jitter`：`enabled` 开关 + `ratio` 浮动比例（0~0.5）
- `code_echo`：`template` 必须含 `{code}`；`cooldown` / `per_minute` / `per_code` 为三重闸门
- `browser`：`chrome_path` 留空即自动探测；`user_data_dir` 留空则用 Chrome 默认配置目录，一般都不用填
- `runtime.python_path`：指定运行用的 Python（需已装 `requests`、`websocket-client`）；留空则由脚本按依赖自动挑选

## 编码复读是怎么做的

1. 数据来源可选（`code_echo.source`）：默认 `windows` 读 Windows 实时辅助字幕；也可选 `sherpa` 读 sherpa 语音识别结果（不用开系统字幕窗），或 `follow` 跟随 AI 的转写来源
2. 字幕文本是**累积**的，所以启用或切换来源时先取当前长度作基线，只处理之后新增的部分（不补发历史）
3. 只在「编码 / 款号 / 编号 / 货号 / 链接 / 小黄车 / 号」附近取 2~6 位数字，支持中文逐位读法（幺零六 → 106）和数值读法（一百零六 → 106），跳过价格数字
4. 可选「同一编码先后听到两次才发」（`code_echo.confirm_repeat`）：防语音识别偶发把单数字 5 听成 55；开启后主播只报一遍的编码可能不发
5. 通过冷却/次数/每分钟三重闸门 + 随机延迟后，从右下角输入框发公屏；与 AI 发言共用发送锁，AI 会自动给刚发出的编码让路 5 秒

## AI 互动与语音上下文（默认关闭）

### 架构（双机版）

- **B 机（推理服务器，如 RX 9060 XT 16G）**：只跑 `llama-server` 提供 OpenAI 兼容 HTTP 接口，不装浏览器/OBS。
- **A 机（直播机）**：跑本程序 + 浏览器，负责采弹幕、转写主播声音、按需截画面 → 调 B 机接口 → **默认用已登录账号把回复发到直播间公屏**（也可选写 `reply.txt` 给 OBS 文本源，或用内置 OBS 浏览器源气泡页 `http://127.0.0.1:8765/overlay`）。

### 启用步骤

1. **B 机起模型服务**（模型必须成对带 `mmproj` 视觉投影文件，漏了退化成纯文本）：

   ```
   llama-server.exe -m Qwen3-VL-8B-Instruct-Q4_K_M.gguf --mmproj mmproj.gguf -ngl 99 -c 8192 --cache-type-k q4_0 --cache-type-v q4_0 --flash-attn on --host 0.0.0.0 --port 8080
   ```

   防火墙只放行 A 机内网 IP 访问 8080，**不要对公网开放**。纯文本模型也能用（接口报不支持图片时会自动改纯文本重试）。

2. **A 机**：控制面板「AI 互动」标签页打开开关并配置（也可点「测试 API 连接」先测通接口，不发任何公屏）：
   - 大模型 API 地址：`http://<B机IP>:8080/v1`；API Key 在密码框中填写（本地 llama-server 可留空）
   - 互动方式：默认「接主播的话 / 评论商品」（`talk_streamer=true`，按 `streamer_interval` 秒数 ±15% 触发，不带 @）；**「允许回复观众提问」（`reply_viewers`）是独立开关、默认关闭**，怕答错就保持关闭
   - 反馈通道：`chat` 发公屏（用本账号发弹幕）/ `file` 只写 `reply.txt` 与 OBS 卡片（不发公屏，适合先测试）/ `both`
   - 思考模式与生成配额：「思考模式（thinking）」默认 `off`（关闭思考，`thinking` 参数下发 `{"type":"disabled"}`），公屏几秒直接出正文；**不要把思考模式开到直播高频互动里**（推理过程耗时几十秒且容易把 token 配额吃光、正文为空）。`max_tokens` 关思考建议 160~256
   - 提示词自定义：「AI 提示词」卡片里可直接编辑主播互动 / 回复观众两套提示词，点「恢复默认」一键还原
   - 冷却（默认 20 秒）、每分钟上限（默认 2 条）与频率上限对所有 AI 发言同时生效，公屏建议保持保守频率

3. **每次发给大模型什么**：System 提示词 + 自动拼装的文字（主播刚说的语音转写、最近已发弹幕避重清单、其他观众弹幕参考、商品信息）+ 画面截图（勾选携带截图时）。AI 会自动从页面读取你的**本账号昵称**，公屏里你自己（含手动打字）和程序发过的弹幕都会过滤掉，避免自说自话；AI 回复若与最近发过的弹幕相似度超阈值，会自动换角度重写一次，仍相似则拦截不发。

4. **日志与记录文件**（都在脚本目录下）：
   - `ai_history.log`：**AI 历史记录**（带日期时间追加写入，记录触发依据、AI 回复、发送结果与相似拦截/跳过，超 3MB 自动轮转 `.1`）
   - `reply.txt`：仅写**最新一条**回复（UTF-8 带 BOM），主要给 OBS 文本源用
   - `loop.log`：完整运行日志

3. 平台规则提醒：文档原本推荐 OBS 卡片而非公屏是为了规避自动发言风控。公屏通道请务必把冷却/每分钟上限设保守（建议冷却 ≥20 秒、每分钟 ≤2 条）。

### 语音上下文：Windows 字幕 vs sherpa-onnx（可切换）

面板「语音与节奏」标签页的「转写方案」下拉选择（`asr.provider`）。**编码复读默认独立使用 Windows 字幕**（`code_echo.source=windows`），两者互不绑死；想让编码复读也用 sherpa 可单独切换：

| 方案 | 优点 | 缺点 |
|------|------|------|
| **windows**（默认） | 零部署、零依赖，沿用系统实时辅助字幕 | 高负载下偶发丢字、商品名易听错（实测"手工编织"被听成"南荣西木屑"） |
| **sherpa** | 本地 CPU 流式推理、**支持热词**、不吃系统字幕层资源；配合 FP32 解码器后数字转写干净 | 需装依赖、下载模型（约 490MB）、电脑扬声器须开启播放声音（WASAPI 回环采集） |

切到 `sherpa` 的步骤：

```
pip install sherpa-onnx pyaudiowpatch numpy
python tools/download_sherpa_model.py models
```

然后在面板里选 `sherpa-onnx`，模型目录填 `models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20`。选 sherpa 并保存后**即使不开「AI 互动」开关也会自动启动转写**，面板「转写状态 / 最近听到」框会实时显示结果，方便单独测试。
热词文件（`asr.hotwords_file`）一行一个词，中文建议字间加空格（如 `手 工 挂 件`），存 UTF-8 无 BOM。

> **防叠字必读（重要）**：官方压缩包里同时带 `int8`（量化）和非量化（FP32）两套模型文件。**int8 的解码器（decoder）和连接器（joiner）在直播人声上会产生大量重复字**（如「珍珍珍珍」「五五」），本程序会自动选「int8 编码器 + FP32 解码器/连接器」（实测同一段直播录音叠字从 18~21 个降到 0，且 CPU 速度足够）。**请不要为了省硬盘空间手动删掉不带 `int8` 字样的 decoder/joiner `.onnx` 文件！**

## 目录结构

```
run_loop.py            主程序：四个基础循环 + AI 互动线程 + 控制面板服务
ai_interaction.py      AI 互动模块（与主程序同目录）
cdp_client.py          CDP 客户端（与主程序同目录）
panel.html             控制面板页面（与主程序同目录）
start.ps1 / stop.ps1   一键启动 / 停止
config.example.json    配置模板（含 ai_assistant / asr 两节）
diag_welcome.py        欢迎失效时的诊断脚本
skill/                 WorkBuddy 技能包源（SKILL.md + 参考文档；图标在 docs/icon.png）
tools/build_skill.py   从仓库文件组装技能包 zip
tools/download_sherpa_model.py   下载并解压 sherpa-onnx 流式模型
```

## 常见问题

- **浏览器没打开 / 提示 CDP 失败**：多数是已有 Chrome 在跑但没开调试端口，脚本会给出提示与手动命令；也可在 `config.json` 的 `browser.chrome_path` 指定路径。
- **提示找不到 Chrome，或自动探测到的不是你常用那个**：按自己电脑的实际安装路径填 `browser.chrome_path`（`chrome://version` 里能查到），这是最容易因为「每台机器装的位置不一样」而出错的地方。
- **点赞没反应**：抖音网页版必须「按住」Z 才连续点赞，单击无效；脚本已处理播放器激活与按键参数。
- **编码复读不工作**：先确认实时辅助字幕已开启且在滚动，详见 troubleshooting 第 9 节。
- **用了公共 API / 思考型大模型，AI 一直显示「无需接话」或不发言**：多半是模型开了思考模式，token 配额全被 `reasoning_content`（内部推理）吃掉、正文 `content` 为 0（`finish_reason=length`）。请把面板「AI 互动」里的「思考模式」设为 **关闭（off）**、`max_tokens` 设 256 后保存即可（v1.6.1 起默认就是关闭，且程序内置了思考耗尽自动关思考重试机制；日志与 `ai_history.log` 也会区分「模型明确回 [NONE]」和「空返回」）。

更多排障见 [`skill/references/troubleshooting.md`](skill/references/troubleshooting.md)。

## 说明

- 本项目仅做常规人工互动的自动化（发话术、欢迎、点赞、复读编码），请遵守抖音平台规则并合理设置频率；因使用产生的账号风险由使用者自行承担。
- 不做任何数据上传；`config.json`、日志、锁文件等本地文件已被 `.gitignore` 排除。
- 页面 DOM 选择器随抖音改版可能失效，排障方法见 troubleshooting 文档。

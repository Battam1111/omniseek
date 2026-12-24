# 安装说明

<sub>[OmniSeek](i18n/README_zh.md)&nbsp;·&nbsp;**安装**&nbsp;·&nbsp;[配置（英文）](configuration.md)&nbsp;·&nbsp;[工具（英文）](TOOLS.md)&nbsp;·&nbsp;[常见问题（英文）](faq.md)&nbsp;·&nbsp;[English](install.md)</sub>

OmniSeek 跑在你自己的电脑上。你的 AI 应用（Claude Code、Codex、Cursor 等）要用时会自己启动它，直接跟它通信：
不开端口，不要 token，不用 Docker。第一节以外的内容都是可选的。

**目录：** [快速安装](#快速安装) · [接到你的应用](#接到你的应用) · [别的装法](#别的装法) ·
[可选组件](#可选组件) · [播客与视频转文字](#播客与视频转文字) · [代理](#代理) ·
[进阶：HTTP 服务](#进阶http-服务) · [进阶：Docker](#进阶docker) · [出问题时](#出问题时)

---

## 快速安装

```bash
uv tool install omniseek
omniseek setup
```

第一条命令要先有 [uv](https://docs.astral.sh/uv/getting-started/installation/)；电脑上的 Python 比 3.11 旧也没关系，
uv 会自己带一个。第二条命令找出这台电脑上的 Claude Code、Codex 和 Cursor，逐个接好，再真启动一次确认能用。
然后重启应用，问它点什么。

**还没有 uv？** macOS 和 Linux：`curl -LsSf https://astral.sh/uv/install.sh | sh`。Windows：
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`。也可以 `brew install uv`。

**终端说找不到 `omniseek`？** uv 把它放在 `~/.local/bin`（Windows 是 `%USERPROFILE%\.local\bin`），这个目录不在
`PATH` 里时 uv 会提醒。运行 `uv tool update-shell`，开一个新终端，从第二条命令接着做。

**别的地方不对劲？** `omniseek doctor` 把每一部分都真试一遍：安装、数据目录、代理、可选组件，还有每个应用的连接
（真读一个网页、真搜一次）。哪一项不行，后面就写着该怎么办。`omniseek doctor --sources` 把所有源逐个问一遍，看从你的
网络里能不能取到，约半分钟。

## 接到你的应用

`omniseek setup` 会接好 Claude Code、Codex（命令行、桌面应用和 IDE 插件）和 Cursor。只想接一个就写上名字，例如
`omniseek setup cursor`；加 `--dry-run` 只看它会写什么。应用里别的设置原样不动。

**别的应用**（Claude 桌面应用、VS Code、Windsurf、Cline 等）：`omniseek setup other` 会打印一段配置，贴到那个应用放
MCP 服务的地方。Claude 桌面应用在 Settings > Developer > Edit Config；VS Code 和终端里的 Copilot 是
`~/.copilot/mcp-config.json`。有的文件最外层的键叫 `servers`（例如 `.vscode/mcp.json`），就只贴里面那一层。

**给几个工具。** 新接的连接默认给七个日常工具，免得另外十一个在每次对话里占地方。`omniseek setup --toolset research`
再加论文图谱、人物和机构那几个；`--toolset full` 十八个全给。不写 `--toolset` 时，已经接好的连接保持原样。全部工具见
[README](i18n/README_zh.md)。

**自己动手接。** `setup` 写的东西你都能自己写。命令要写完整路径（用 `which omniseek` 查，Windows 用
`where.exe omniseek`），因为从程序坞或开始菜单打开的应用不一定认得终端里的 `PATH`：

```bash
claude mcp add --scope user omniseek -- /完整路径/omniseek
codex mcp add omniseek -- /完整路径/omniseek
```

Cursor 从 `~/.cursor/mcp.json`（所有项目）或 `.cursor/mcp.json`（单个项目）读 `omniseek setup other` 打印的那段。

## 别的装法

**pipx**（要 Python 3.11 以上；macOS 自带的更旧，要另指定一个）：

```bash
pipx install --python python3.12 omniseek
omniseek setup
```

**在虚拟环境里用 pip。** 这样装，命令只在那个环境里有，所以按路径运行它。`setup` 会把完整路径交给应用，之后不用激活环境：

```bash
python3.12 -m venv ~/.omniseek-venv
~/.omniseek-venv/bin/pip install omniseek
~/.omniseek-venv/bin/omniseek setup
```

（Windows 是 `~\.omniseek-venv\Scripts\pip.exe` 和 `~\.omniseek-venv\Scripts\omniseek.exe`。）

**从源码装**（想改代码时）：`git clone https://github.com/Battam1111/omniseek && cd omniseek`，然后
`uv tool install --editable .`，再 `omniseek setup`。

## 可选组件

只装本体就有 200 多个源。可选组件加的是另外几种能力，要用的库体积大，或者许可证不同。名字写在方括号里：

```bash
uv tool install "omniseek[pdf]"
uv tool install --python 3.12 "omniseek[pdf,ocr]"
```

| 名字 | 加了什么 | 要知道的 |
|---|---|---|
| `pdf` | 完整读 PDF 文件和论文 | 用 PyMuPDF（AGPL-3.0 许可），装了就表示你接受它的许可 |
| `asr` | 把播客和视频里说的话转成文字 | 还要装 PyTorch，见下一节 |
| `ocr` | 读图片和扫描页里的文字 | 会带上 onnxruntime |
| `recall` | 按意思、跨语言，找回你的 Agent 看过的内容 | 会带上 PyTorch；还要自己下载一个模型，见[配置（英文）](configuration.md#advanced) |
| `walled` | 经你自己的 Chrome 读要登录的网站 | 你打开之前一直是关的，见[要登录的网站（英文）](walled-sources.md) |

- **每次都把想要的组件写全。** 再跑一次 `uv tool install` 会换掉上一次装的，组件也一起换掉。
  `uv tool upgrade omniseek` 会保留它们。
- **`asr`、`ocr`、`recall` 要加 `--python 3.12`**，照上面第二行写。不写的话 uv 会挑最新的 Python，而这几个组件要用的
  编译好的库，要过一阵才跟得上新版本。
- 装完重启应用。`omniseek doctor` 会列出装了哪些组件，没装的各给一条命令。

**API key 也是可选的。** 默认打开的源几乎都不用 key。有几个免费的值得加：有了 OpenAlex 的，每天能搜的论文次数是原来的
十倍；有了 Semantic Scholar 的，它在忙的时候不再拒绝你；Bluesky 和 CORE 要等你加了 key 才会去问。
`omniseek key` 列出所有的 key，各写着去哪领；`omniseek key openalex` 把一个存好并当场试一次。详见
[需要 API key 的源（英文）](configuration.md#sources-that-need-an-api-key)。

## 播客与视频转文字

转文字在你自己的电脑上做，用的是 FunASR，底下是 PyTorch。`asr` 不替你装 PyTorch，因为每台机器该装的不一样：Linux 上常见的
那个带着 NVIDIA 的 CUDA 库，要下载 1.5 GB 以上，只用 CPU 的那个约 200 MB。按你的机器选一行：

| 机器 | 命令 |
|---|---|
| macOS、Windows | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio` |
| Linux，没有 NVIDIA 显卡 | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio --torch-backend cpu` |
| Linux，有 NVIDIA 显卡 | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio --torch-backend auto` |

在虚拟环境里用 pip 时，先装 PyTorch 再装 `asr`。没有显卡的 Linux：
`pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu`，然后
`pip install "omniseek[asr]"`。macOS 和 Windows 直接 `pip install torch torchaudio` 就行。

**占多少地方、要多久。** 在 Apple 芯片的 Mac 上，装好的工具从约 170 MB 涨到 1.2 GB，第一次转写还要下载 0.9 GB 的语音模型，
总共按 2.5 GB 左右准备。我们实测，第一次转一段 45 秒的音频用了一分一刻钟，含下载模型。转好的文字都会存下来，同一段再问不用等。

## 代理

如果你要经代理上网，OmniSeek 用你现成的那个。应用把 `HTTPS_PROXY`、`HTTP_PROXY`、`ALL_PROXY`、`NO_PROXY` 传给它时照这些走，
没有就用 Windows 或 macOS 系统设置里的代理。`omniseek doctor` 会说正在用哪一个。

从开始菜单或程序坞打开的应用，看不到你在终端里设的变量。所以终端里设了代理时，`omniseek setup` 会把它写进连接里（带用户名和密码的
不写）。用脚本自动选的代理（PAC 文件）它读不了，请改设上面那几个变量。

## 进阶：HTTP 服务

几个应用、或者几台电脑，可以共用一个 OmniSeek：

```bash
omniseek serve
```

它在 `127.0.0.1:8765` 上等着，按 Ctrl+C 停。第一次启动会生成一个 token，存在
`~/.omniseek/credentials/omniseek_http.json`，没有这个 token 谁也进不来。它会打印接 Claude Code 的那条命令：

```bash
claude mcp add --scope user --transport http omniseek http://127.0.0.1:8765/mcp --header "Authorization: Bearer <token>"
```

`--port 9000` 换一个端口。它开着的时候还会做三件事：按各自的时间重跑你存下的搜索；每六小时把它跟踪的信息源读进本地索引；每天四次
问一遍每个源还答不答。

要让别的电脑也能连，把 `OMNISEEK_HTTP_HOST` 设成它该监听的地址，再在前面放防火墙或反向代理，token 不要给别人：拿到它的人，
能经 OmniSeek 用你的登录。

## 进阶：Docker

现成的镜像 `ghcr.io/battam1111/omniseek` 支持 amd64 和 arm64（解开约 390 MB），在 8765 端口跑 HTTP 服务。镜像里没有浏览器，
要读登录后的网站，请用普通装法。

```bash
docker run -d --name omniseek -p 127.0.0.1:8765:8765 -v "$HOME/.omniseek-docker:/root/.omniseek" ghcr.io/battam1111/omniseek
```

第一次启动时它会生成 token，打印在 `docker logs omniseek` 里，并存到你电脑上的
`~/.omniseek-docker/credentials/omniseek_http.json`。设置、缓存和你的 Agent 找到的东西也在这个目录里，`docker rm` 之后还在；
要 OmniSeek 读的文件放进 `~/.omniseek-docker/inbox`。连接用上面那条 `claude mcp add`。用
`curl http://127.0.0.1:8765/healthz` 看它起来没有。

**docker compose。** 仓里的 `docker-compose.yml` 跑的是同一个镜像，状态存在文件旁边的 `./.omniseek`（token 在
`./.omniseek/credentials/omniseek_http.json`）：

```bash
git clone https://github.com/Battam1111/omniseek && cd omniseek
docker compose up -d
```

想自己构建镜像（例如把可选组件装进去），用 `build` 这个 profile：

```bash
EXTRAS="[pdf]" docker compose --profile build up -d --build omniseek-build
```

两个服务同时只跑一个，它们都用 8765 端口。

**不走 HTTP 的 Docker。** `Dockerfile.stdio` 构建的版本经标准输入输出通信，给自己启动容器的应用用。

## 出问题时

先跑 `omniseek doctor`。它把每一部分都试一遍，哪一项不行就写着该怎么办。

| 看到的 | 原因与解决 |
|---|---|
| `ERROR: Could not find a version that satisfies the requirement omniseek` | 你的 `pip` 属于 Python 3.10 或更旧的版本。改用 `uv tool install omniseek`，或者 Python 3.11 以上的虚拟环境。 |
| 应用说启动不了 OmniSeek，或 `claude mcp list` 显示 `✘ Failed to connect` | 再跑一次 `omniseek setup`：它会写上命令的完整路径并试一次。然后重启应用。 |
| 应用里看不到这些工具 | 应用只在启动时读连接。把应用完全退出再打开。 |
| `this feature needs the optional 'asr' dependencies` | 照[播客与视频转文字](#播客与视频转文字)装 `asr` 和 PyTorch。 |
| 装了 `ocr` 或 `recall`，`omniseek doctor` 还说没装；或者装 `asr` 时要编译东西、停在那里 | 你的 Python 比它们要用的库新。照[可选组件](#可选组件)加上 `--python 3.12`；`omniseek doctor` 会打印整条命令。 |
| Windows 上 `uv tool upgrade` 最后报 `Failed to install entrypoint` 和 `being used by another process` | 升级时有应用正开着 OmniSeek。新版本已经装好（`uv tool list` 看得到），重启应用就用上了。 |
| `refusing to start: cannot stat token file` | HTTP 服务启动时没有 token。用 `omniseek serve` 启动，它会生成。 |
| 搜索说某个源没有回答 | 结果里写着是哪个源、什么原因：没有 key、要登录、被限流。`omniseek doctor --sources` 会把所有源逐个问一遍。 |

更多回答见[常见问题（英文）](faq.md)。

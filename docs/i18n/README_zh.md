<p align="center">
  <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/logo-lockup.png?v=2026-10-11b" width="320" alt="OmniSeek">
</p>

**给你的 AI Agent 接上网页搜索够不到的那部分互联网。**

OmniSeek 是给 Claude Code、Cursor、Codex 这类 AI 编程助手和 Agent 装的一个扩展，让它们能接着搜网页搜索停下的地方。

- B 站视频和评论区、贴吧里真人的经验，每条附原帖链接。
- 用中文问，也能拿到 YouTube、Hacker News 和英文论文里的答案。
- 一个研究方向的奠基论文，和最近在它们之上做的新论文，一次给全。

```bash
uv tool install omniseek
omniseek setup
```

第一行把它装上（还没有 `uv`？[一行命令装好](../install.zh.md#快速安装)）。第二行把它接到 Claude Code、Codex、Cursor，你有哪个就接哪个，再经接好的连接真读一个网页，确认能用。然后重启应用，问它，例如：

- 中文论坛上大家怎么评价 Steam Deck？附帖子链接。
- 找一个讲达芬奇调色的 YouTube 教程，照视频里说的把步骤写出来。
- 帮我盯着 Hacker News 上讲本地大模型的帖子。我下次再问时，只告诉我新的。

在你自己的电脑上运行，Windows、macOS、Linux 都可以。它通过 MCP 接进去（MCP 是 AI 应用加装工具的通用接口），[别的支持 MCP 的应用](../install.zh.md#接到你的应用)也能用。

[![CI](https://github.com/Battam1111/omniseek/actions/workflows/ci.yml/badge.svg)](https://github.com/Battam1111/omniseek/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/omniseek?color=3B82F6&style=flat-square)](https://pypi.org/project/omniseek/) [![License](https://img.shields.io/badge/License-Apache_2.0-3B82F6?style=flat-square)](../../LICENSE) ![Python](https://img.shields.io/badge/Python_3.11+-3B82F6?style=flat-square) ![Built for MCP](https://img.shields.io/badge/built_for-MCP-3B82F6?style=flat-square)
**Languages:** [English](../../README.md) · 中文 · [日本語](README_ja.md)

---

## 看看差别

一个真实的问题：李沐在 B 站 87 分钟的 Transformer 论文精读里，怎么评价这篇论文的写作？原话是什么，在第几分钟？

<p align="center">
  <a href="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-light.gif?v=2026-11-12#gh-light-mode-only"><picture>
    <source media="(max-width: 480px)" srcset="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-light-narrow.gif?v=2026-11-12#gh-light-mode-only">
    <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-light.gif?v=2026-11-12#gh-light-mode-only" width="720" alt="把 87 分钟的视频画成一条时间线。网页搜索的两个回答都指在开头：第 1 到 8 分钟，再问一次是 1 分 50 秒到 2 分 30 秒。OmniSeek 把 87 分钟整段转写，找到原话在 1:21:51。">
  </picture></a>
  <a href="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-dark.gif?v=2026-11-12#gh-dark-mode-only"><picture>
    <source media="(max-width: 480px)" srcset="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-dark-narrow.gif?v=2026-11-12#gh-dark-mode-only">
    <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-zh-dark.gif?v=2026-11-12#gh-dark-mode-only" width="720" alt="把 87 分钟的视频画成一条时间线。网页搜索的两个回答都指在开头：第 1 到 8 分钟，再问一次是 1 分 50 秒到 2 分 30 秒。OmniSeek 把 87 分钟整段转写，找到原话在 1:21:51。">
  </picture></a>
</p>

- **只有网页搜索**：照网友整理的笔记回答「大约在开头第1~8分钟」，再问一次变成「约在1分50秒-2分30秒之间」；拿他的原话去搜，什么也没搜到。
- **装了 OmniSeek**：Agent 在本机把 87 分钟整段转成文字，找到 [1:21:51](https://www.bilibili.com/video/BV1pu411o7BE?t=4911) 这一句：「这篇文章的写作是非常简洁的，因为就是说他每一句话就基本上在讲一件事情。」再问一次，从缓存 0.1 秒给出同一句。

[三个问题的完整对照](../compare.zh.md)，附出处、日期和一段短视频。

---

## 你的 Agent 能去哪

- **中文社区**：B 站视频和评论区、贴吧、V2EX 近期帖子，加一把搜索 key 还能搜知乎，附原帖链接。详见 [B 站](https://battam1111.github.io/omniseek/bilibili-mcp.html)、[知乎](https://battam1111.github.io/omniseek/zhihu-mcp.html)（英文页）
- **跨语言**：用中文问，它去搜英文的；反过来也行，再用你的语言回答。[详见](https://battam1111.github.io/omniseek/cross-lingual-search-mcp.html)
- **播客和视频**：在你自己的电脑上把说的话转成文字，引原话时带上第几分钟（需装一个可选组件）。[详见](https://battam1111.github.io/omniseek/podcast-transcription-mcp.html)
- **论文**：一个方向立在哪几篇论文上，最近又有哪些新论文引了它们。[详见](https://battam1111.github.io/omniseek/citation-graph-mcp.html)
- **只看新的**：一个搜索存一次，以后每次只给你上回没有的。[详见](https://battam1111.github.io/omniseek/research-monitoring-mcp.html)
- **你登录的网站**：你打开后，Agent 用你自己浏览器里的登录态去读。默认关。[详见（英文）](../walled-sources.md)

它还会把找到的东西存进你电脑上的本地索引，下次搜索从已经知道的地方接着找。

---

## 安装

上面两条命令就够了，需要 Python 3.11 以上（没有的话 [uv](https://docs.astral.sh/uv/) 会自己下载）。你的 AI 应用要用时会自己启动 OmniSeek，不用一直开着，也不用开端口。

哪里不对劲？`omniseek doctor` 把这次安装的每一部分都真跑一遍（包括每个应用的连接），哪一项不行，就告诉你该怎么办。

别的装法、Docker，以及几个可选组件（读 PDF、把播客说的话转成文字、读要登录的网站），都在 **[安装说明](../install.zh.md)**。

---

## 你的数据，你的账号

OmniSeek 在你自己的电脑上跑。没有 OmniSeek 云端，不用注册，不回传任何使用数据：Agent 的搜索直接发给你打开的那些网站。公开网站默认开；要登录的网站默认关，你打开后用的是你自己浏览器里已有的登录，OmniSeek 碰不到你的密码。用久了积累下来的东西，都是你本地的文件。

OmniSeek 自己不带 AI 模型，也不往我们的服务器发任何东西。思考是你的 Agent 的事，OmniSeek 负责去把东西找回来。设置见[配置（英文）](../configuration.md)。

---

## 工具

`omniseek setup` 只给你的应用装日常用的七个工具：搜索、读网页和文档、看图、转写音视频、列来源、几件事一次办、存一个搜索以后只看新的。另外十一个不占每次对话的地方。做研究的加上 `omniseek setup --toolset research`，多出画论文地图、找合作者、找相似论文等七个；`--toolset full` 是全部十八个。每个工具的用法见 **[TOOLS.md（英文）](../TOOLS.md)**。

---

## 更多

[真实例子、真实输出（英文）](../examples.md) · [一次完整调查（英文）](../case-study.md) · [常见问题（英文）](../faq.md)，含「和 Exa、Tavily 有什么不同」 · [全部来源（英文）](../sources.md) · [各来源可用情况，每周更新](https://github.com/Battam1111/omniseek/blob/health-data/README.md)

**[这些说法是怎么测的（英文）](../../bench/DESIGN.md)**：一道题要先确认普通网页搜索第一页找不到答案，才算数（[最新结果](https://github.com/Battam1111/omniseek/blob/health-data/bench/RESULTS.md)）。在用 Claude Code？[`skills/omniseek-investigate`](../../skills/omniseek-investigate/SKILL.md) 是一套现成的调研方法：先广搜，再收窄，再理结构。

---

## 参与

见 [CONTRIBUTING.md](../../.github/CONTRIBUTING.md)：新来源得能找到普通网页搜索找不到的东西。某个来源失效了，欢迎来修。

参与即同意[行为准则](../../.github/CODE_OF_CONDUCT.md)。

<div align="center">

---

**给你的 AI Agent 接上网页搜索够不到的那部分互联网。**

[Apache-2.0](../../LICENSE) · [NOTICE](../../NOTICE) · [Security](../../.github/SECURITY.md) · [引用本项目](../../CITATION.cff)

</div>

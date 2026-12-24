<p align="center">
  <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/logo-lockup.png?v=2026-10-11b" width="320" alt="OmniSeek">
</p>

**ウェブ検索が届かないインターネットを、あなたの AI エージェントに。**

OmniSeek は、Claude Code、Cursor、Codex のような AI アシスタントやエージェントに追加する拡張機能です。ウェブ検索が止まるところから先を、エージェントが探せるようになります。

- 日本語で聞くだけで、Bilibili や Tieba（百度貼吧）などの中国語フォーラムで実際に語られていることを、元の投稿へのリンクつきで。
- ある研究分野の土台になった論文と、それを踏まえた最近の論文を、ひとつの答えで。
- テーマを見張らせておけば、前回から新しく出たものだけを知らせます。

```bash
uv tool install omniseek
omniseek setup
```

1 行目でインストールします（`uv` がまだなければ、[こちらの 1 行](../install.md#quick-install)で入ります）。2 行目は、Claude Code、Codex、Cursor のうちお使いのものに接続し、その接続で実際にウェブページを 1 つ読んで、動くことを確かめます。アプリを再起動したら、たとえばこう聞いてみてください。

- 中国語のフォーラムで Steam Deck はどう言われている？投稿へのリンクもつけて。
- DaVinci Resolve のカラーグレーディングを教える YouTube 動画を探して、話している内容から手順を書き出して。
- Hacker News でローカル LLM の投稿を見張って。次に聞いたときは、新しいものだけ教えて。

あなた自身のコンピューターで動きます（Windows、macOS、Linux）。接続には MCP を使います（MCP は AI アプリがツールを追加するための共通の仕組みです）。[MCP に対応するほかのアプリ（英語）](../install.md#connect-your-app)でも使えます。

[![CI](https://github.com/Battam1111/omniseek/actions/workflows/ci.yml/badge.svg)](https://github.com/Battam1111/omniseek/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/omniseek?color=3B82F6&style=flat-square)](https://pypi.org/project/omniseek/) [![License](https://img.shields.io/badge/License-Apache_2.0-3B82F6?style=flat-square)](../../LICENSE) ![Python](https://img.shields.io/badge/Python_3.11+-3B82F6?style=flat-square) ![Built for MCP](https://img.shields.io/badge/built_for-MCP-3B82F6?style=flat-square)
**Languages:** [English](../../README.md) · [中文](README_zh.md) · 日本語

---

## 違いを見る

実際の質問をひとつ（中国語で質問）：李沐（Mu Li）は Bilibili の 87 分の Transformer 論文解説で、論文の書き方をどう評したか。原文は何で、何分目か。

<p align="center">
  <a href="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-light.gif?v=2026-11-12#gh-light-mode-only"><picture>
    <source media="(max-width: 480px)" srcset="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-light-narrow.gif?v=2026-11-12#gh-light-mode-only">
    <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-light.gif?v=2026-11-12#gh-light-mode-only" width="720" alt="87 分の動画を 1 本のタイムラインにしたもの。ウェブ検索の 2 つの答えはどちらも冒頭を指す（1〜8 分、もう一度聞くと 1 分 50 秒から 2 分 30 秒）。OmniSeek は 87 分をまるごと文字起こしし、その発言を 1:21:51 に見つける。">
  </picture></a>
  <a href="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-dark.gif?v=2026-11-12#gh-dark-mode-only"><picture>
    <source media="(max-width: 480px)" srcset="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-dark-narrow.gif?v=2026-11-12#gh-dark-mode-only">
    <img src="https://raw.githubusercontent.com/Battam1111/omniseek/main/assets/demo/seek-ja-dark.gif?v=2026-11-12#gh-dark-mode-only" width="720" alt="87 分の動画を 1 本のタイムラインにしたもの。ウェブ検索の 2 つの答えはどちらも冒頭を指す（1〜8 分、もう一度聞くと 1 分 50 秒から 2 分 30 秒）。OmniSeek は 87 分をまるごと文字起こしし、その発言を 1:21:51 に見つける。">
  </picture></a>
</p>

- **ウェブ検索だけ**：ネット上のまとめをもとに「最初の 1〜8 分ごろ」、もう一度聞くと「1 分 50 秒から 2 分 30 秒のあいだ」。本人の言葉そのままで検索しても、何も見つからなかった。
- **OmniSeek あり**：エージェントが 87 分をまるごと手元で文字起こしし、[1:21:51](https://www.bilibili.com/video/BV1pu411o7BE?t=4911) の一文を見つけた：「这篇文章的写作是非常简洁的，因为就是说他每一句话就基本上在讲一件事情。」（この論文の書き方はとても簡潔です。基本的に、一文ごとにひとつのことを言っています。）もう一度聞くと、キャッシュから 0.1 秒で同じ一文。

[3 つの質問の完全な比較（英語）](../compare.md)：出典、日付、短い動画つき。

---

## エージェントが届く場所

- **中国語コミュニティ**：Bilibili の動画とコメント、Tieba（百度貼吧）、V2EX の最近のスレッド。検索用の API キーを足せば Zhihu の回答も。どれも元の投稿へのリンクつき。詳しく：[Bilibili](https://battam1111.github.io/omniseek/bilibili-mcp.html)、[Zhihu](https://battam1111.github.io/omniseek/zhihu-mcp.html)（英語）
- **言語をまたいで**：日本語や英語で聞けば、中国語で検索して、あなたの言語で答えます。その逆も。[詳しく](https://battam1111.github.io/omniseek/cross-lingual-search-mcp.html)
- **ポッドキャストと動画**：話された言葉をあなたのコンピューター上で文字にし、何分目の発言かを添えて引用します（オプションの追加機能）。[詳しく](https://battam1111.github.io/omniseek/podcast-transcription-mcp.html)
- **研究論文**：ある分野がどの論文の上に立っていて、最近どの論文がそれを引用しているか。[詳しく](https://battam1111.github.io/omniseek/citation-graph-mcp.html)
- **前回からの新着**：検索を一度保存すれば、次からは新しいものだけを返します。[詳しく](https://battam1111.github.io/omniseek/research-monitoring-mcp.html)
- **ログインして使うサイト**：オンにすると、エージェントはあなたのブラウザーのログインを使って読みます。デフォルトはオフ。[詳しく（英語）](../walled-sources.md)

見つけたものはあなたのコンピューター上のローカルな検索インデックスに残るので、次の検索はすでに知っていることから始まります。

---

## インストール

必要なのは上の 2 つのコマンドだけです。Python 3.11 以上が必要ですが、なければ [uv](https://docs.astral.sh/uv/) が入れてくれます。OmniSeek は AI アプリが必要なときに自分で起動するので、常に動かしておく必要も、ポートを開ける必要もありません。

うまく動かないときは `omniseek doctor` を実行してください。各アプリの接続も含めて、すべての部分を実際に動かして確かめ、だめだったところの直し方を教えます。

ほかの導入方法、Docker、オプションの追加機能（PDF の読み取り、ポッドキャストの書き起こし、ログインして使うサイト）は **[インストール（英語）](../install.md)** にあります。

---

## あなたのデータ、あなたのログイン

OmniSeek はあなたのコンピューターで動きます。OmniSeek のクラウドはなく、アカウント登録も、利用データの送信もありません。エージェントの検索は、あなたがオンにしたサイトへ直接届きます。公開サイトはデフォルトでオン。ログインが必要なサイトはオンにするまでオフで、オンにするとあなたのブラウザーにすでにあるログインを使います。OmniSeek があなたのパスワードを目にすることはありません。使ううちに積み上がるものは、すべてあなたのローカルファイルです。

OmniSeek は自前の AI モデルを持たず、私たちのサーバーに何かを送ることもありません。考えるのはあなたのエージェント、取ってくるのが OmniSeek です。設定：[Configuration（英語）](../configuration.md)。

---

## ツール

`omniseek setup` がアプリに渡すのは、ふだん使う 7 つのツールだけです（検索、ページや文書の読み取り、画像、書き起こし、ソース一覧、まとめて実行、保存した検索の新着）。残りの 11 個は会話ごとの場所をとりません。研究用には `omniseek setup --toolset research` で論文の地図づくりや共著者探しなど 7 つが加わり、`--toolset full` で 18 個すべてになります。使い方は **[TOOLS.md（英語）](../TOOLS.md)** にあります。

---

## もっと知る

[実例と実際の出力（英語）](../examples.md) · [ひとつの調査の全記録（英語）](../case-study.md) · [FAQ（英語）](../faq.md)、Exa や Tavily との違いも · [全ソース（英語）](../sources.md) · [ソースの稼働状況、毎週更新](https://github.com/Battam1111/omniseek/blob/health-data/README.md)

**[これらの主張をどう確かめているか（英語）](../../bench/DESIGN.md)**：テストは、通常のウェブ検索の 1 ページ目で答えが見つからないことを先に確かめたものだけを数えます（[最新結果](https://github.com/Battam1111/omniseek/blob/health-data/bench/RESULTS.md)）。Claude Code を使っているなら、[`skills/omniseek-investigate`](../../skills/omniseek-investigate/SKILL.md) がすぐ使える調査の手順です：広く探し、絞り込み、構造を足す。

---

## コントリビュート

[CONTRIBUTING.md](../../.github/CONTRIBUTING.md) を参照してください。新しいソースは、通常のウェブ検索では見つからないものを見つけられる必要があります。動かなくなったソースの修正はいつでも歓迎です。

参加により[行動規範](../../.github/CODE_OF_CONDUCT.md)に同意したものとみなされます。

<div align="center">

---

**ウェブ検索が届かないインターネットを、あなたの AI エージェントに。**

[Apache-2.0](../../LICENSE) · [NOTICE](../../NOTICE) · [Security](../../.github/SECURITY.md) · [Cite](../../CITATION.cff)

</div>

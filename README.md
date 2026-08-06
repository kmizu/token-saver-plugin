# token-saver-plugin

Claude Code のトークン消費を可能な限り削るハーネス。プラグイン **token-saver** を提供する。

## 設計思想

トークンが漏れる場所は決まっている：

| 漏れの発生源 | 対策 | 仕組み |
|---|---|---|
| 巨大なツール結果（lockfile の cat、全文 Read、無制限 grep） | 事前ブロック＋代替案の提示 | PreToolUse フック（`guard.py`） |
| 長いコマンド出力（ビルド/テストログ） | 文脈到達**前**に切り詰め、全文はファイルへ | PostToolUse フックの `updatedToolOutput`（`post_tool.py`） |
| 変更のないファイルの再 Read | mtime 追跡で deny-once | PreToolUse＋PostToolUse の連携 |
| Write による全文再出力（出力トークンは入力の約5倍単価） | Edit への誘導 | PreToolUse フック |
| 探索作業による文脈汚染 | 使い捨てコンテキストの安価なサブエージェントに委譲 | `scout` / `digest` エージェント（haiku） |
| コンテキスト肥大の放置 | 閾値（100k/140k/170k）を跨いだ時だけ 1 回警告 | UserPromptSubmit フック（`context_probe.py`） |
| モデルの非協力 | 極小の行動規範（150トークン弱）を注入 | SessionStart フック |

原則：

- **フックは LLM の外で動く。** allow は 0 トークン。deny の理由文だけが文脈に入るので、短く・必ず次の一手つき。
- **ソフトガードは deny-once。** 本当に必要なら同じ呼び出しをもう一度繰り返すだけで通る。モデルとの喧嘩はしない。
- **fail-open。** ハーネスの不具合でセッションを壊さない。state が保存できない環境ではソフトガードを自動放棄し、無限 deny ループを構造的に排除。
- **ハーネス自身が軽い。** スキルは `disable-model-invocation: true` でモデルの文脈に載らない。常駐コストは規範注入＋エージェント2件の説明文のみ。

## インストール

```bash
# このリポジトリをマーケットプレイスとして追加
claude plugin marketplace add /home/mizushima/repo/token-saver-plugin

# プラグインをインストール
claude plugin install token-saver@token-saver-plugin
```

または対話中に `/plugin marketplace add` → `/plugin install`。

## 使い方

| コマンド | 動作 |
|---|---|
| `/token-saver:token-audit` | このセッションのトークン消費内訳（重いツール結果 Top10、再読ファイル、キャッシュ効率）＋改善提案 |
| `/token-saver:token-diet` | 節約プレイブックをその場で適用 |
| `/token-saver:token-diet off` / `on` / `status` | ガード一括無効化／再有効化／状態確認 |

普段は何もしなくていい。ガードと切り詰めは自動で効く。切り詰められた出力には全文ログのパスが表示され、必要なら grep で掘れる。

## 開発

```bash
pytest tests/ -q               # 全テスト
pytest tests/test_tslib.py -q  # 単一ファイル
claude plugin validate ./plugins/token-saver   # プラグイン検証
```

ガードの判定ロジックはすべて `plugins/token-saver/scripts/tslib.py` の純関数。
ルールを足すときは `tests/test_tslib.py` にテストを先に書くこと。

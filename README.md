# freehand-sandbox

macOS 上で FreeHand のモデルが呼ぶ bash を Seatbelt 内で動かす。uv tool でインストールした freehand-ai 0.1.4 と Python 3.11 以降を使用する。通常の FreeHand のログインとユーザー設定を使う。

- `bin/fhs` は CLI の入口。
- `fhs/` は FreeHand との連携、Seatbelt プロファイル、通信プロキシの実装とテスト。
- `config.toml` は設定ファイルの既定値。
- `macos/` は Web UI を表示する macOS アプリ。

[FreeHandSandbox と Codex Desktop の実装コスト比較](docs/harness-comparison.md) に、7件の実測結果と使い分けの目安をまとめた。

## インストール

リポジトリのルートで実行する。設定を変更する場合は `config.toml` を `~/.config/fhs/config.toml` にコピーして編集する。

```sh
uv tool install 'freehand-ai==0.1.4'
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/fhs" "$HOME/.local/bin/fhs"
```

ユーザー設定があれば、そのファイルだけを読み込む。シンボリックリンクも利用できる。

### macOS アプリ

macOS 12 以降と Xcode Command Line Tools が必要。上の `uv tool install` を済ませてから実行する。

```sh
make install
```

`/Applications/FreeHandSandbox.app` を Finder、Raycast、Dock から開く。ユーザーの Applications フォルダに入れる場合は `make install APPLICATIONS_DIR="$HOME/Applications"` を使う。以前 `~/Applications` にランチャーへのリンクを作った場合は、同じ場所にインストールするか、旧リンクを外して Raycast から `/Applications` のアプリを開く。

開き直すと既存のウィンドウが前面に戻る。`⌘W` はウィンドウを閉じ、`⌘Q` はアプリを終了する。応答はバックグラウンドで続き、作業や接続がない状態が約10分続くとデーモンは終了する。`⌘R` で Web UI を再読み込みし、必要ならデーモンを起動し直す。

## 使い方

```sh
cd ~/src/github.com/owner/repo
fhs
fhs -p 'このリポジトリの構成を説明して'
fhs -c
fhs web
fhs --allow-read ~/src/github.com/owner/library --git-write -p '変更内容を確認して'
fhs --dry-run-profile
```

`--allow DIR` は追加の読取・書込、`--allow-read DIR` は読取、`--git-write` は Git の更新を許可する。これらは FreeHand の引数より前に指定する。設定は `~/.config/fhs/config.toml` に書く。

## セッションの権限

作成時の作業ディレクトリ、Git の管理ディレクトリ、設定と追加許可を会話フォルダの `.fhs/permissions.json` に保存する。一時ファイルも会話フォルダに置き、ゴミ箱からの復元・完全削除は会話と一緒に処理する。`-c` や `--resume` は保存済みの権限を使う。許可を変更する場合は新規セッションを開く。作業ディレクトリの中でも `.env`・`.env.*` は読取・書込ともに禁止する。モデルの HOME は実際のホームを指す。TMPDIR、XDG のキャッシュと状態はセッション専用。会話の圧縮では `transcript.json` の内容を直接更新できる。ファイルの置き換えによる更新は拒否する。

サブディレクトリから起動すると、コマンドはその場所で動き、同じ Git 作業ツリー全体を読み書きできる。Git 管理外では起動ディレクトリが作業範囲になる。

通常の checkout と標準の linked worktree では、既定で `git add` や `git commit` が使える。Git 管理領域を読み取り専用にしたいリポジトリは、プロジェクト設定に `git_write = false` を指定する。linked worktree は元リポジトリの設定を引き継ぐ。Git の更新は他の worktree と共有する objects・refs にも及ぶ。`switch`、`checkout`、`reset`、`stash`、`rebase`、ブランチ削除に対応する。Git 設定、hooks、別の worktree の管理ファイルは書き込みから保護する。

## ローカル開発

`127.0.0.1` と `::1` へは既定で接続できる。作業ツリーと TMPDIR 内の Unix ソケットも使える。ローカルの常駐サービスにも接続できるため、接続・待受を禁止するポートを `deny_localhost_ports` に指定する。初期値は `[]`。プロジェクト設定で追加した番号は共通設定と合算する。`loopback = false` でホストへの接続、IP の待受、Unix ソケットの許可を無効にできる。

TCP/UDP の待受は既定で有効。`listen = false` で待受だけを無効にできる。その場合も `fhs --listen` で新規セッションに限って許可できる。macOS の Seatbelt は待受アドレスをループバックだけに限定できない。開発サーバーをこの Mac だけで使うときは、アプリの待受アドレスに `127.0.0.1` または `::1` を指定する。`0.0.0.0` や `::` を選ぶと LAN からも接続できる場合がある。

追加ツールの実行ファイルやリンク先は、必要に応じて `[filesystem].allow_read` に指定する。配布設定の追加許可は空。

## 外部通信と依存キャッシュ

| コマンド | モデルの bash から利用できる通信 |
| --- | --- |
| `fhs` | 配布設定は `network = "allowlist"`。許可ドメインの 443 番に HTTPS プロキシ経由で接続する。 |
| `fhs --offline` | `none`。外部への直接通信と fhs プロキシを停止する。ローカル接続・待受は従来の設定に従う。 |
| `fhs --net` | 新規会話に `full` を指定し、外向き TCP/UDP を許可する。ローカルの禁止ポートは引き続き保護する。 |

`[defaults]` またはプロジェクトテーブルの `network` でモードを選ぶ。プロジェクトの `allowed_domains` は `[network].allowed_domains` に追加される。たとえば CDN が不足すると、bash の結果に拒否したホスト名が出る。必要なホストを追加して新規会話を開く。

```toml
[projects."~/src/github.com/owner/app"]
allowed_domains = ["packages.example.org"]
```

許可単位は接続先で、許可したホストへの送信も可能。fhs は TLS を復号しない。会話ごとに認証付きプロキシを用意し、同じ会話の bash とバックグラウンド処理で共有する。ポートと認証情報はメモリに保持し、会話の再開時に発行する。HTTP(S) プロキシ対応のツールと Node の組み込み `fetch` が利用できる。localhost と IPv4・IPv6 のループバックは直接接続する。SSH 等が必要な場合は `--net` で新規会話を開く。

新規会話は全モードで `~/.local/state/fhs/packages` を Cargo・uv・npm・Go の依存キャッシュとして共有する。最初に通常の `fhs` で依存を取得すると、別の `--offline` 会話でも再利用できる。従来の会話は保存済みの権限とキャッシュを使う。旧設定の `false` は `none`、`true` は `full` として読み込む。

## 旧 `fns` からの移行

旧 CLI と Web デーモンを終了し、`~/.local/state/fhs` がまだ存在しないことを確認して、次を一度実行する。

```sh
mv ~/.local/state/fns ~/.local/state/fhs
ln -s fhs ~/.local/state/fns
```

旧パスのリンクは、会話や Git worktree に保存された絶対パスを引き続き使うために必要。既存の `.fns/permissions.json` とキャッシュはそのまま再利用する。旧ユーザー設定は `~/.config/fhs/config.toml` に移す。

## Web

`[web].browser` に前面の Web UI を開く macOS アプリ名を指定できる。`BROWSER` 環境変数を設定している場合はそれを優先し、どちらも省略するとシステムの既定ブラウザを使う。`fhs web --app` は `[web].app_browser` で選んだ Chromium 系ブラウザを専用プロファイルで開く。省略時は Google Chrome、Brave Browser の順に探す。macOS アプリは WKWebView で Web UI を表示し、外部リンクはシステムの既定ブラウザで開く。

`fhs web` は前面で起動する。Ctrl-C で終了する。`fhs web --background` は専用デーモンを起動・再利用して、アクセス用 URL を含む JSON を返す。会話・作業領域・worktree・ゴミ箱は fhs 専用で、ログイン・ユーザー設定・個人スキル・コマンドは通常版と共有する。

Copilot のログインも共有する。モデル一覧のキャッシュ、CLI の入力履歴、MCP のソケットは fhs 専用。旧版の fhs ですでにゴミ箱へ移した会話は、通常版のゴミ箱に残る。

CLI の `/new` は起動したディレクトリの追加フラグを引き継ぐ。Web ではプロジェクトを選んで会話を作るたびに権限を確定する。起動時の追加フラグは、起動ディレクトリで作った最初のセッションだけが引き継ぐ。既存のバックグラウンドデーモンを再利用しても、使用済みの一時許可は再発行されない。`--offline` で起動したプロセスでは、再開した会話を含むすべてのモデルの bash に `none` を適用する。同じ設定を毎回使うには TOML のプロジェクト設定を使用する。人間用の内蔵ターミナル、Git ボタン、親側のスナップショット・個人スキル読込はユーザー権限で動く。

## 確認

```sh
fhs --fhs-help
fhs --version
~/.local/share/uv/tools/freehand-ai/bin/python -B fhs/test_fhs.py
```

テストは一時ホーム、テスト用の Git リポジトリ、ループバック上の模擬 LLM を使用する。Seatbelt の適用を許可する macOS のターミナルで実行する。

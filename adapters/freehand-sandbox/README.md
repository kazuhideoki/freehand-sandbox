# Agent Baton 連携

FreeHandSandbox が管理する FreeHand 0.1.4 の会話を読み取り専用で Agent Baton に公開する。Agent Baton の外部 Adapter 契約 v1 に対応した版が必要。リポジトリのルートから次のように登録して Baton を再起動する。

```sh
root="$HOME/Library/Application Support/Agent Baton/adapters"
mkdir -p "$root"
mkdir "$root/freehand-sandbox" && cp adapters/freehand-sandbox/manifest.json adapters/freehand-sandbox/adapter.py "$root/freehand-sandbox/"
```

Baton は利用者の権限で起動する。変更可能な作業ツリーへのリンクは避け、確認した版をコピーする。解除は追加したディレクトリを外し、Baton を再起動する。

Responses 形式に対応する。Chat、Copilot、Anthropic 形式は内部指示が利用者の発言として保存され得るため、一覧と会話情報だけを提供し、発言取得には unsupported を返す。初回の環境情報と本文の境界が曖昧な場合はその発言を省き、部分履歴とする。

Baton の CLI で転送元と宛先を選び、本文を手動で貼り付けて投稿する。会話一覧、ID による照会、発言取得に対応する。画面操作や投稿は行わない。読み取り先は `~/.local/state/fhs/freehand/sessions/`。旧保存先へのリンクも利用できる。

ユーザーと回答の本文を会話順に返し、FreeHand が先頭に付けた環境・指示、ツール呼び出し前の進捗、ツール入出力、内部指示を除く。発言時刻は不明。圧縮マーカー、画像、未知の項目を含む場合は部分履歴として扱う。手動編集や巻き戻しで消えた発言は復元できない。抽出規則を変更するときは revision の接頭辞も更新する。

# Agent Baton 連携

FreeHandSandbox が管理する FreeHand 0.1.4 の会話を読み取り専用で Agent Baton に公開する。Agent Baton の外部 Adapter 契約 v1 に対応した版が必要。リポジトリのルートから次のように登録して Baton を再起動する。

```sh
root="$HOME/Library/Application Support/Agent Baton/adapters"
mkdir -p "$root"
ln -s "$PWD/adapters/freehand-sandbox" "$root/freehand-sandbox"
```

リンク先のコードを Baton が利用者の権限で起動する。固定したい場合はディレクトリをコピーする。解除は追加したリンクを外し、Baton を再起動する。

Baton の CLI で転送元と宛先を選び、本文を手動で貼り付けて投稿する。会話一覧、ID による照会、発言取得に対応する。画面操作や投稿は行わない。読み取り先は `~/.local/state/fhs/freehand/sessions/`。旧保存先へのリンクも利用できる。

ユーザーと回答の本文を会話順に返し、FreeHand が先頭に付けた環境・指示、ツール呼び出し前の進捗、ツール入出力、内部指示を除く。発言時刻は不明。圧縮マーカー、画像、未知の項目を含む場合は部分履歴として扱う。手動編集や巻き戻しで消えた発言は復元できない。抽出規則を変更するときは revision の接頭辞も更新する。

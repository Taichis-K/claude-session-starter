# Changelog

## v0.4.1 (2026-12-24)

- `restart-all` が制御用セッションを先に止めたまま、ほかのセッションの作業が終わるのを（最大 30 分）待っていたのを修正。
  制御用セッションは最後に止め、最初に起動する。待っている間は、何を待っているかをログに出す
- `restart-all` の途中で 1 件が失敗しても、記録して残りのセッションを起動するように
- Windows: 仮想デスクトップへ移したあと、本当に移ったかを確かめるように。移せなかったときの結果を
  `started` ではなく `started-desktop-failed` に変更。失敗の理由やデスクトップ名の文字化けも修正

## v0.4.0 (2026-12-22)

- `/clear` のあと css を一度も動かさずに PC を再起動すると、復元で `/clear` 前の古い会話が開いてしまうのを修正。
  css が開くセッションに SessionStart フックを付け、会話が切り替わった時点で台帳の sessionId を書き換える。
  **すでに動いているセッションは、更新後に一度再起動すると有効になる**
- `history <名前>`（これまでの会話の一覧）と `back <名前> [<sessionId>]`（以前の会話に戻す）を追加
- 台帳の書き換えを 1 プロセスずつにし、同時に動いたときに片方の変更が消えることがないように
- `stop` が作業の終わりを待っている間に `/clear` されると、止めずに `not-running` を返していたのを修正

## v0.3.1 (2026-12-14)

- 制御用セッションが `ensure` / `stop` を頼まれたときに「止まっているが起動してよいか」「繰り返してよいか」と
  人に確認することがあったのを修正。台帳にあるセッションの `ensure` と `stop` は、別のセッションからの依頼でも、
  何度繰り返されても、確認せずにすぐ実行するよう CONTROLLER.md に明記（台帳の変更は対象外）

## v0.3.0 (2026-12-08)

- グループ: 台帳の各セッションに groups を持たせ（`add --group` / `set --group` / `set --ungroup` / `set --clear-groups`。
  1 つのセッションが複数のグループに入れる）、`list --group` / `start --group` / `stop --group` でグループ単位に扱えるように
- `ensure <名前>|--group G`: 動いていればすぐ `running`、止まっていれば `start` と同じく稼働一覧に出るまで待って `started` を返す。
  必要なときだけ起動する運用向け
- mac のスクリプト（`mac/install-launchagent.sh`・`install-shortcut.sh`・`launch-session.py`）に実行権限が付くように
  （v0.2.1 までは公開物で実行権限が落ちていた。`bash mac/...` で呼ぶ手順には影響なし）

## v0.2.1 (2026-11-26)

- セッションの中で `/clear` すると sessionId が変わり、css が「停止」と誤表示していた（再起動すると `/clear` 前の会話が
  もう 1 つ起動してしまう）のを修正。台帳の sessionId が動いていないとき、同じ名前・同じフォルダで動いている
  セッションが 1 つだけあれば、台帳を新しい sessionId に書き換えて追従する

## v0.2.0 (2026-11-24)

- Windows: セッションごとに起動先の仮想デスクトップを名前か番号で指定できるように（`add --desktop` / `set --desktop` / `set --clear-desktop`、
  一覧は `desktops`）。Windows の非公開の仕組みを使うため、動かないときは今のデスクトップに開いて結果に理由を出す

## v0.1.0 (2026-11-24)

初版。

- 台帳によるセッション管理: `list` / `add` / `adopt` / `start` / `stop` / `restart` / `set` / `remove` / `restore` / `restart-all`
- 1 セッション = 1 ウィンドウで起動（Windows: Windows Terminal、mac: Terminal.app）。
  `--remote-control <名前>` 付きで起動し、停止・再起動しても `--resume` で会話を引き継ぐ
- `restart-all`: 全セッションを idle まで待って閉じ、`claude update` のあと全部復活（制御用セッション自身も対象）
- `adopt --move`: 今使っているセッション（VS Code など）を台帳に取り込み、すぐ独立ウィンドウへ移す
- `restart --detach --notify`: 制御用セッションが自分を再起動し、完了を依頼元へ知らせる
- 制御用セッション（`session-starter <マシン名>`）の役割 `CONTROLLER.md` と、`css` の実行だけを許可する `.claude/settings.json`
- Claude 向け導入手順 `SETUP.md`（「このリポジトリを導入して」で導入できる）
- PC 再起動後の復元（オプション）: デスクトップの「Claude セッション復元」ショートカット、
  またはログイン時の自動復元（Windows はタスクスケジューラ、mac は LaunchAgent）

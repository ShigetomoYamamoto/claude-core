# ADR-037: フックの `python3` は、PATH を前置きして pyenv の shim を通さずに起動する

**ステータス**: accepted

**日付**: 2026-12-25

**関連**: [ADR-006](./006-hook-error-policy.md)（フックのエラー方針）、[ADR-009](./009-symlink-and-settings-merge.md)（設定のマージ）、[ADR-031](./031-hook-merge-by-ownership.md)（所有で判定するフックのマージ）

## コンテキスト

- `settings-fragment.json` は、フックを `python3 __TARGET__/hooks/x.py` の形で登録していた。
- pyenv を入れたマシンでは、この `python3` が pyenv の shim になる。shim はシェルスクリプトで、本物の Python を起動する前にいくつものプロセスを作る。
- macOS（Apple Silicon・Homebrew）で測ると、フック 1 個の起動が 34 プロセス・約 180 ms だった。本物の Python を直接起動すると、1 プロセス・約 30 ms で済む。
- Bash を 1 回呼ぶたびに、この repo と claude-engineering のフックを合わせて 7 個が動く。合計で 238 プロセス・約 215 ms になる。
- PreToolUse のフックが操作を止めるのは、終了コードが 2 のときだけである。`python3` が見つからないと終了コードは 127 になり、**操作は止まらずに通る**。起動のしかたを変えるときは、速さよりも「Python が見つからない状態を作らない」ことを優先する。

## 検討した選択肢

- **A. pyenv の実体を絶対パスで書く** — 却下。そのバージョンを消すと 127 になり、フックが黙って効かなくなる。個人のパスも設定に入る。
- **B. `/usr/bin/python3` を絶対パスで書く** — 却下。控えがない。macOS ではコマンドラインツールに含まれるもので、入っていないと動かない。
- **C. `PATH=/usr/bin:/opt/homebrew/bin:$PATH python3 ...`** — 却下。`brew upgrade` でバージョンが変わらない利点はある。一方、macOS では 1 個あたり約 8 ms 遅く、最初に使う Python がコマンドラインツールの状態に左右される。
- **D. `PATH=/opt/homebrew/bin:/usr/bin:$PATH python3 ...`（採用）** — Homebrew、OS 標準、元の PATH の順に探す。どれか 1 つがあれば動く。個人のパスは入らない。

## 決定

- `settings-fragment.json` のフックのコマンドを、すべて次の形にする。claude-engineering も同じ形にする。

  ```
  PATH=/opt/homebrew/bin:/usr/bin:$PATH python3 __TARGET__/hooks/x.py
  ```

- フックの判定ロジック、matcher、フックの数は変えない。
- 手書きのフックを足すときも同じ形にする。`exec` を使う場合は `PATH=... exec python3 ...` の順に書く（`exec PATH=... python3` は起動に失敗する）。

## 結果

### Positive

- 同じマシンで、Bash 1 回あたり 238 → 7 プロセス、約 215 → 約 75 ms になった。
- 止めるべき入力と通すべき入力の結果は、変更の前後で同じだった。新しく起動した Claude Code でも、止めるべき操作が止まることを確かめた。

### Negative

- フックを動かす Python が、pyenv で選んだバージョンではなくなる。フックは標準ライブラリだけで書き、古めの Python でも動くように保つ必要がある。変更時に、フックのテストが Python 3.9 と 3.15 の両方で通ることを確かめた。
- `brew upgrade` で、フックを動かす Python のバージョンが変わることがある。
- フックから起動するコマンド（`git` など）にも、並べ替えた PATH が引き継がれる。

### 運用上の影響

- Linux では `/opt/homebrew` がないので、`/usr/bin/python3` が使われる見込みである。Linux の実機では未確認なので、そのマシンの `/usr/bin/python3` でフックのテストが通ることを確かめてから `install.py update` を実行する。
- 導入済みのマシンには、`install.py update` を実行するまで反映されない。

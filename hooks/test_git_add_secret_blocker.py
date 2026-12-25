#!/usr/bin/env python3
"""git-add-secret-blocker.py の契約テスト(stdlib unittest・依存追加なし)。

実行: python3 -m unittest hooks/test_git_add_secret_blocker.py
      (または python3 hooks/test_git_add_secret_blocker.py)

hook は PreToolUse(Bash) で stdin から JSON を受け取り、秘匿ファイルをステージする git add を
exit 2 で止め、理由を stderr に書く(Claude に届くのは stderr だけ)。それ以外は無反応で通す。
git add そのものは実行しない。毎回、使い捨てのリポジトリに対して hook だけを起動する。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "git-add-secret-blocker.py")


def run_hook(command, cwd, extra_env=None):
    return subprocess.run(
        [sys.executable, HOOK],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}),
        capture_output=True, text=True, cwd=cwd, env={**os.environ, **(extra_env or {})},
    )


class GitAddSecretBlockerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="git-add-secret-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "sub"))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        for path in (".env", ".env.example", "a.py", "sub/id_rsa", "sub/b.py"):
            self.write(path)

    def write(self, path, text="x\n"):
        with open(os.path.join(self.repo, path), "w", encoding="utf-8") as f:
            f.write(text)

    def lock(self):
        self.write(".git/index.lock", "")

    def assert_blocked(self, command, cwd=None, extra_env=None):
        r = run_hook(command, cwd or self.repo, extra_env)
        self.assertEqual(r.returncode, 2, f"止まるべき: {command!r} / {r.stderr}")
        return r

    def assert_passed(self, command, cwd=None, extra_env=None):
        r = run_hook(command, cwd or self.repo, extra_env)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), f"通るべき: {command!r}")

    # --- 基本 ---
    def test_blocks_secret_by_name_all_and_directory(self):
        for c in ("git add .env", "git add -A", "git add .", "git add sub", "git add -- .env", "git add a.py .env",
                  "git add '.env'", "git -C sub add id_rsa", "git -c core.x=y add .env", "git stage .env"):
            with self.subTest(c):
                self.assert_blocked(c)

    def test_passes_harmless_files(self):
        for c in ("git add a.py", "git add .env.example", "git add sub/b.py", "git add -A -- . ':!.env' ':!sub/id_rsa'"):
            with self.subTest(c):
                self.assert_passed(c)

    # --- 理由は stderr(exit 2 のとき Claude に見えるのは stderr だけ) ---
    def test_reason_goes_to_stderr(self):
        r = self.assert_blocked("git add .env")
        self.assertIn("🔴", r.stderr)
        self.assertIn(".env", r.stderr)
        self.assertEqual(r.stdout, "")

    # --- リダイレクト・パイプ・かっこ等が付いても止まる(dry-run に余計な語を渡さない) ---
    def test_blocks_regardless_of_surrounding_shell_syntax(self):
        for form in ("{} 2>&1", "{} 2>/dev/null", "{} >/dev/null 2>&1", "{} &>/dev/null", "{} > out.txt", "{} | cat",
                     "{} |& cat", "{} &", "({})", "$({})", "{{ {}; }}", "if true; then {}; fi", "X=1 {}", "env X=1 {}",
                     "{} # メモ", "cd . && {}", "git status\n{} 2>&1", "{}&& git status", "git status;{}"):
            for add in ("git add .env", "git add -A"):
                c = form.format(add)
                with self.subTest(c):
                    self.assert_blocked(c)

    def test_blocks_line_continuation(self):
        self.assert_blocked("git add \\\n  a.py \\\n  .env")

    def test_passes_harmless_files_with_shell_syntax(self):
        for c in ("git add a.py 2>&1", "git add a.py | cat", "(git add a.py)", "git add a.py  # .env は入れない",
                  "git add a.py 2>&1 && git status", "git add a.py > .env.log"):
            with self.subTest(c):
                self.assert_passed(c)

    # --- index.lock があっても判定できる ---
    def test_blocks_while_index_is_locked(self):
        self.lock()
        for c in ("git add .env", "git add -A", "git add . 2>&1", "git -C sub add id_rsa"):
            with self.subTest(c):
                self.assert_blocked(c)
        self.assertTrue(os.path.exists(os.path.join(self.repo, ".git/index.lock")), "他の git のロックを消してはいけない")

    def test_passes_harmless_file_while_index_is_locked(self):
        self.lock()
        self.assert_passed("git add a.py")

    def test_dry_run_cannot_be_cancelled_by_the_command(self):
        for c in ("git add --no-dry-run .env", "git add --no-dry-run -- .env", "git add .env --no-dry", "git add -A --no-dry-run"):
            with self.subTest(c):
                self.assert_blocked(c)
        self.assert_passed("git add --no-dry-run a.py")
        staged = subprocess.run(["git", "ls-files"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        self.assertEqual(staged, "", "hook 自身がステージしてはいけない")

    def test_does_not_change_the_index(self):
        subprocess.run(["git", "add", "a.py"], cwd=self.repo, check=True)
        index = os.path.join(self.repo, ".git/index")
        with open(index, "rb") as f:
            before = f.read(), os.stat(index).st_mtime_ns
        self.assert_blocked("git add -A")
        with open(index, "rb") as f:
            self.assertEqual((f.read(), os.stat(index).st_mtime_ns), before)

    # --- cd 先のリポジトリ ---
    def test_blocks_after_cd_from_outside_the_repository(self):
        for c in (f"cd {self.repo} && git add .env", f"cd {self.repo} && git add -A 2>&1", "cd repo; cd sub; git add id_rsa"):
            with self.subTest(c):
                self.assert_blocked(c, cwd=self.tmp)
        self.assert_passed(f"cd {self.repo} && git add a.py", cwd=self.tmp)

    def test_cd_also_checks_the_original_directory(self):
        # cd の効く範囲を追わないので、元の場所でも調べる。(cd clean && make); git add . を見逃さないため
        os.makedirs(os.path.join(self.repo, "clean"))
        self.write("clean/c.py")
        self.assert_blocked("(cd clean && ls); git add .")
        self.assert_blocked("cd clean && git add .")          # 止めすぎは承知
        self.assert_passed("cd clean && git add c.py")

    # --- dry-run が使えない形は、名指しされた実在ファイルで判定する ---
    def test_falls_back_to_named_files(self):
        self.assert_blocked("git add -p .env")
        self.assert_blocked("git add .env $OTHER")
        self.assert_passed("git add -p a.py")
        self.assert_passed("git add -p missing.env")

    # --- .gitignore 済みは git が弾くので止めない。-f なら止める ---
    def test_ignored_secret(self):
        self.write(".gitignore", ".env\nid_rsa\n")
        self.assert_passed("git add -A")
        self.assert_passed("git add .env")
        self.assert_blocked("git add -f .env")

    # --- git add ではないもの ---
    def test_passes_other_commands(self):
        for c in ("git remote add origin https://example.invalid/secrets.git", "git worktree add ../secrets.d",
                  "echo git add .env", 'git commit -m "docs: git add .env の説明"', "git status", "ls"):
            with self.subTest(c):
                self.assert_passed(c)

    def test_passes_prose_that_mentions_git_add(self):
        for c in ('git commit -m "docs: a; git add .env; b"',
                  'git commit -m "docs: 説明\n\ngit add .env\nは止まる"',
                  "git commit -m \"$(cat <<'EOF'\nfix: 説明\n\n- git add .env 2>&1 を止める\nEOF\n)\"",
                  "cat <<'EOF' > note.md\n- git add .env を止める\n必要なら git add .env する\nEOF"):
            with self.subTest(c):
                self.assert_passed(c)

    # hook は許可の確認より先に動く。コマンドに書かれたプログラムや設定を、確認前に動かしてはいけない
    def test_never_runs_programs_other_than_git(self):
        bindir, marker = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "ran")
        os.makedirs(bindir)
        for name in ("pnpm", "git-lookalike"):
            fake = os.path.join(bindir, name)
            with open(fake, "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\ntouch '{marker}'\n")
            os.chmod(fake, 0o755)
        os.makedirs(os.path.join(self.repo, "tools"))
        shutil.copy2(os.path.join(bindir, "pnpm"), os.path.join(self.repo, "tools", "git"))
        env = {"PATH": bindir + os.pathsep + os.environ["PATH"]}
        for c in ("git status && pnpm add lodash", "./tools/git add a.py", f"git -c core.fsmonitor={bindir}/git-lookalike add a.py"):
            with self.subTest(c):
                self.assert_passed(c, extra_env=env)
                self.assertFalse(os.path.exists(marker), "許可前のプログラムを hook が実行してはいけない")

    # --- sh -c の中身 ---
    def test_blocks_inside_shell_dash_c(self):
        for c in ("bash -c 'git add .env'", 'bash -lc "ls; git add .env; ls"', "/bin/sh -c 'cd . && git add -A 2>&1'"):
            with self.subTest(c):
                self.assert_blocked(c)
        self.assert_passed("bash -c 'git add a.py'")

    def test_heredoc_given_to_a_shell_is_read_as_commands(self):
        self.assert_blocked("bash <<'EOF'\nls\ngit add .env\nEOF")
        self.assert_blocked("cat <<EOF | sh\ngit add .env\nEOF")

    # 区切りの語を引用符で囲まないヒアドキュメントは、本文の $( ) が実行される
    def test_substitution_in_heredoc_body(self):
        self.assert_blocked("cat <<EOF\nit's \"x\n$(git add .env)\nEOF")
        self.assert_blocked("cat <<EOF\n`git add .env`\nEOF")
        self.assert_blocked("bash <<EOF\necho '$(git add .env)'\nEOF")
        self.assert_passed("cat <<'EOF'\n$(git add .env)\nEOF")
        self.assert_passed("cat <<EOF\n\\$(git add .env)\ngit add .env\nEOF")

    # --- コメント・引用符・ヒアドキュメントの中の記号に惑わされて、後ろのコマンドを見落とさない ---
    def test_quotes_and_comments_do_not_hide_later_commands(self):
        for before in ("# don't", "# it's \"half", "echo '#1'", 'echo "#2 it\'s"', "grep -c '#TODO' a.py", "echo a\\'b", "echo $'it\\'s'",
                       "echo $((1<<2))", "echo ';' '>' '('", "echo `echo \"it's\"`", "cat <<'EOF' > n.md\ndon't \"stop\n# x\nEOF",
                       "cat <<-E > n.md\n\tcan't\n\tE", "echo \"$(cat <<'EOF'\nfix \"x\" don't (a\nEOF\n)\""):
            for after in ("", "\n# can't", "\ncat <<EOF > m.md\ncan't\nEOF"):
                c = f"{before}\ngit add .env{after}"
                with self.subTest(c):
                    self.assert_blocked(c)
                    self.assert_passed(c.replace(".env", "a.py"))
        self.assert_blocked('echo "#1" && git add .env')
        self.assert_blocked("grep -c '#TODO' a.py; git add -A")

    # --- 読み切れない(引用符が閉じない)ときも、読める行は見る ---
    def test_blocks_when_whole_command_cannot_be_parsed(self):
        self.assert_blocked("echo \"unclosed\ngit add .env 2>&1")

    # --- 解決できない引数が混ざっても、残りで判定する ---
    def test_unresolvable_argument_does_not_hide_broad_paths(self):
        for c in ("git add . $UNSET_NAME", "git add -A $UNSET_NAME", "git add sub $UNSET_NAME", "git add . {a,b}.py", "git add :/ $UNSET_NAME",
                  "git add -- :/ $UNSET_NAME", "git add -- . $UNSET_NAME"):
            with self.subTest(c):
                self.assert_blocked(c)
        self.assert_passed("git add a.py $UNSET_NAME")

    def test_expands_home_and_environment_variables(self):
        env = {"HOME": self.tmp, "TARGET_REPO": self.repo}
        for c in ("git -C ~/repo add .env", 'git -C "$HOME/repo" add .', "git add ~/repo/.env", 'cd "$TARGET_REPO" && git add .env',
                  "git --git-dir=$HOME/repo/.git --work-tree=$HOME/repo add ~/repo/.env"):
            with self.subTest(c):
                self.assert_blocked(c, extra_env=env)
        self.assert_passed("git -C ~/repo add a.py", extra_env=env)

    # --- 判定先のリポジトリの設定にあるプログラムも、許可前に動かさない ---
    def test_never_runs_filters_configured_in_the_repository(self):
        marker = os.path.join(self.tmp, "ran")
        for key, value in (("filter.x.clean", f"touch '{marker}'; cat"), ("filter.y.process", f"touch '{marker}'"), ("filter.y.required", "true"),
                           ("filter.a=b.c.clean", f"touch '{marker}'; cat")):
            subprocess.run(["git", "config", key, value], cwd=self.repo, check=True)
        self.write(".gitattributes", "*.py filter=x\n.env filter=y\n*.txt filter=y\n*.md filter=a=b.c\n")
        for path in ("n.txt", "n.md"):
            self.write(path)
        for c in ("git add a.py", "git add n.txt", "git add n.md"):
            self.assert_passed(c)
        self.assert_blocked("git add .env")
        self.assertFalse(os.path.exists(marker), "許可前のプログラムを hook が実行してはいけない")

    # --- 判定不能は通す(ADR-006) ---
    def test_invalid_input_passes(self):
        r = subprocess.run([sys.executable, HOOK], input="not json", capture_output=True, text=True, cwd=self.repo)
        self.assertEqual(r.returncode, 0)

    def test_hook_source_compiles_without_warnings(self):
        with open(HOOK, encoding="utf-8") as f:
            source = f.read()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(source, HOOK, "exec")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""PreToolUse(Bash): git add による秘匿ファイル(.env/鍵/認証情報)のステージングをブロックする。

`git add --dry-run` で「実際にステージされるファイル」を git 自身に解決させ、秘匿パターンと
照合する。これにより git -C / ディレクトリ指定 / -A / . もまとめてカバーする。

dry-run が失敗すると何も分からず、止めるべきものまで通してしまう。失敗を減らすため、
  - コマンドをシェルの構文(引用符・コメント・リダイレクト・ヒアドキュメント)で読んでから git に渡す
  - index の一時コピーに対して実行し、.git/index.lock と競合しないようにする
  - 失敗したら、解決できない引数(未定義の変数など)を除いてもう一度実行する
それでも調べられないときは、引数で名指しされた実在の秘匿ファイルだけを止める(ADR-006 追記)。

この hook は許可の確認より先に動く。実行するのは git だけとし、コマンド中の -c 等の設定は渡さず、
リポジトリの設定にあるプログラム(clean フィルタ・fsmonitor・git hook)も動かさない。

`cd X && git add` は、元の場所と X の両方で調べる。cd が効く範囲(サブシェル等)は追わないため、
X が無害でも元の場所に未 ignore の秘匿ファイルがあれば止まる(止めすぎは承知)。

既知の限界(多層防御の他層で補う):
  - git commit -a / -am(add を経ないステージ)は対象外
  - git stash 経由の退避、シンボリックリンクのリンク先は対象外
  - $(...)・コマンド内で代入した変数・ブレース展開で作られるファイル名は解決しない
  - eval・xargs・他言語のスクリプト越しの git add は見えない
  - git -c core.excludesFile=... のように、設定を変えて ignore を外す形は見えない
  - ファイル名が無害で内容が秘匿のケースは PostToolUse の secret-detection.py が担当
  - 検査不能な例外時は exit 0(開発を止めない方針。ADR-006)
"""
import json, sys, re, subprocess, fnmatch, os

SECRET_GLOBS = (
    '.env', '.env.*', '*.env',
    '*.key', '*.pem', '*.secret', '*.p12', '*.pfx', '*.pkcs12',
    '*.keystore', '*.jks', '*.bks', '*.ppk',
    'credentials.*', 'secrets.*', 'secret.*',
    '*service-account*.json', '*-key.json',
    'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519',
    '.npmrc', '.pypirc', '.netrc', '.git-credentials', '.dockercfg',
    'kubeconfig', '*.kubeconfig', '*.tfvars',
    'terraform.tfstate', 'terraform.tfstate.*',
)
# プレースホルダ/サンプル系は誤検知を避けるため明示的に許可する
ALLOW_GLOBS = ('.env.example', '.env.sample', '.env.template', '*.example', '*.sample', '*.dist')

_SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
# 値を次の語に取る git のグローバルオプション。dry-run に渡すのは、場所を決める前半の 3 つだけ
_GIT_PLACE_OPTS = ('-C', '--git-dir', '--work-tree')
_GIT_VALUE_OPTS = _GIT_PLACE_OPTS + ('-c', '--namespace', '--config-env', '--super-prefix')
_GIT_SAFE = ['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-c', 'safe.bareRepository=explicit']

_PLAIN = re.compile(r'''[^ \t\r\n\\'"`$#<>;&|()]+''')
_DQ_PLAIN = re.compile(r'[^"\\`$]*')
_ANSI_C = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.S)
_BACKTICK = re.compile(r'`((?:\\.|[^`\\])*)`', re.S)
_REDIRECT = re.compile(r'&?[<>]+[&|]?')
_HEREDOC = re.compile(r'''<<(-?)[ \t]*((?:\\.|'[^']*'|"[^"]*"|[^\s\\'"<>;&|()])+)''')


def is_secret(path):
    base = path.rsplit('/', 1)[-1].strip().strip('"').strip("'").lower()
    if not base or any(fnmatch.fnmatch(base, g) for g in ALLOW_GLOBS):
        return False
    if '.env' in base:                       # foo.env / config.env.local 等も秘匿扱い
        return True
    return any(fnmatch.fnmatch(base, g) for g in SECRET_GLOBS)


def parse(s, i=0, nested=False):
    """s[i:] をシェルの構文で読み、(コマンドごとの語のリスト, 終わりの位置) を返す。

    コメントとリダイレクトは除く。nested は $( ) の中で、対応する ) まで読む。
    引用符が閉じないなど、読み切れないときは ValueError。
    """
    cmds, words, word, skip, depth, heredocs, line = [], [], None, False, 0, [], 0

    def end_word():
        nonlocal word, skip
        if word is not None:
            if not skip:                     # skip 中の語はリダイレクト先
                words.append(word)
            word, skip = None, False

    def end_command():
        nonlocal words, skip
        end_word()
        if words:
            cmds.append(words)
        words, skip = [], False

    while i < len(s):
        c = s[i]
        if c == '\\':
            if s[i + 1:i + 2] != '\n':       # \ + 改行は行の継続
                word = (word or '') + s[i + 1:i + 2]
            i += 2
        elif c == "'":
            j = s.index("'", i + 1)
            word, i = (word or '') + s[i + 1:j], j + 1
        elif c == '"':
            text, inner, i = parse_double_quote(s, i + 1)
            word = (word or '') + text
            cmds += inner
        elif c == '`' or s.startswith('$(', i):
            inner, j = parse_substitution(s, i)
            word, i = (word or '') + s[i:j], j
            cmds += inner
        elif _ANSI_C.match(s, i):
            m = _ANSI_C.match(s, i)
            word, i = (word or '') + m[1], m.end()
        elif c == '$' or (c == '#' and word is not None):
            word, i = (word or '') + c, i + 1
        elif c == '#':
            j = s.find('\n', i)
            i = len(s) if j < 0 else j
        elif c in '<>' or s.startswith('&>', i):
            if word is not None and word.isdigit():
                word = None                  # 2>&1 の 2
            end_word()
            m = _HEREDOC.match(s, i)
            if m:
                heredocs.append(m)
            else:
                m, skip = _REDIRECT.match(s, i), True
            i = m.end()
        elif c == '\n':
            end_command()
            # ヒアドキュメントの本文は文章とみなし、展開される $( ) の中だけ見る(<<'EOF' は展開されない)。
            # シェルに渡すもの(bash <<EOF)は命令として読む
            to_shell = any(w.rsplit('/', 1)[-1] in _SHELLS for cmd in cmds[line:] for w in cmd)
            i += 1
            for h in heredocs:
                delim = re.escape(re.sub(r'''[\\'"]''', '', h[2]))
                m = re.compile('^' + ('\t*' if h[1] else '') + delim + '$', re.M).search(s, i)
                if not m:                    # 終わりが無ければ飛ばさない($((1<<2)) など、読み違いの保険)
                    break
                if to_shell:
                    cmds += all_commands(s[i:m.start()])
                elif not re.search(r'''[\\'"]''', h[2]):
                    cmds += parse_double_quote(s[i:m.start()], 0, closed=False)[1]
                i = m.end()
            heredocs, line = [], len(cmds)
        elif c in ' \t\r':
            end_word()
            i += 1
        elif c in ';&|()':
            if nested and c == ')' and depth == 0:
                end_command()
                return cmds, i + 1
            depth += (c == '(') - (c == ')')
            end_command()
            i += 1
        else:
            m = _PLAIN.match(s, i)
            word, i = (word or '') + m[0], m.end()
    if nested:
        raise ValueError('unclosed $(')
    end_command()
    return cmds, i


def parse_double_quote(s, i, closed=True):
    """開きの " の次から閉じの " までを読み、(中身, 中の $( ) のコマンド, 終わりの位置) を返す。

    closed=False はヒアドキュメントの本文用。" をただの文字とみなし、最後まで読む。
    """
    text, cmds = '', []
    while True:
        m = _DQ_PLAIN.match(s, i)
        text, i = text + m[0], m.end()
        if i >= len(s):
            if closed:
                raise ValueError('unclosed "')
            return text, cmds, i
        if s[i] == '"' and closed:
            return text, cmds, i + 1
        if s[i] == '\\':
            text += re.sub(r'^\\([$`"\\])$|^\\\n$', r'\1', s[i:i + 2])
            i += 2
        elif s[i] == '`' or s.startswith('$(', i):
            inner, j = parse_substitution(s, i)
            text, i = text + s[i:j], j
            cmds += inner
        else:
            text, i = text + s[i], i + 1


def parse_substitution(s, i):
    """$( ) か ` ` の中を読み、(コマンド, 終わりの位置) を返す。"""
    if s[i] == '$':
        return parse(s, i + 2, nested=True)
    m = _BACKTICK.match(s, i)
    if not m:
        raise ValueError('unclosed `')
    return parse(re.sub(r'\\([`$\\])', r'\1', m[1]))[0], m.end()


def all_commands(text):
    """text に含まれるコマンドを、語のリストにして返す。sh -c の中身も開く。"""
    try:
        out = parse(text)[0]
    except Exception:
        # 読み切れない。区切り文字で切り、読める断片だけ見る(止めすぎる側に倒す)
        out = []
        for seg in re.split(r'&&|\|\||;|\n', text):
            try:
                out += parse(seg)[0]
            except Exception:
                continue
    for words in list(out):
        for i, w in enumerate(words):
            if w.rsplit('/', 1)[-1] in _SHELLS:
                k = next((k for k in range(i + 1, len(words) - 1) if re.fullmatch(r'-\w*c', words[k])), None)
                if k:
                    out += all_commands(words[k + 1])
    return out


def expand(word):
    """~ と環境変数を展開する(未定義の変数はそのまま残る)。"""
    return os.path.expanduser(os.path.expandvars(word))


def git_add(words):
    """words が git add なら (場所を決めるグローバルオプション, add の引数) を返す。"""
    if words[0] in ('echo', 'printf'):
        return None
    for i, w in enumerate(words):            # env・X=1・then などの前置きは問わない
        if w.rsplit('/', 1)[-1] != 'git':
            continue
        place, j = [], i + 1
        while j < len(words) and words[j].startswith('-'):
            n = 2 if words[j] in _GIT_VALUE_OPTS else 1
            if words[j].split('=', 1)[0] in _GIT_PLACE_OPTS:
                place += map(expand, words[j:j + n])
            j += n
        if words[j:j + 1] in (['add'], ['stage']):
            return place, [expand(a) for a in words[j + 1:]]
    return None


def run_git(args, cwd, env=None):
    return subprocess.run(_GIT_SAFE + args, cwd=cwd, env=env, capture_output=True, text=True, timeout=5,
                          stdin=subprocess.DEVNULL)


def existing(path, place, cwd):
    """add の引数 path が指す、実在するファイルを返す。"""
    for opt, value in zip(place, place[1:]):
        if opt == '-C':
            cwd = os.path.join(cwd, value)
    path = os.path.join(cwd, path)
    return [path] if os.path.lexists(path) else glob.glob(path)


def staged_files(place, args, cwd):
    """git add を --dry-run で実行し、ステージ対象のファイル名を返す。調べられなければ None。"""
    end = args.index('--') if '--' in args else len(args)
    # 解決できない引数を除いたもの。- はオプション、: は git のパス指定(:/ など)なので残す
    known = [a for k, a in enumerate(args)
             if (k <= end and a.startswith('-')) or a.startswith(':') or existing(a, place, cwd)]
    env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            r = run_git(place + ['rev-parse', '--path-format=absolute', '--git-path', 'index'], cwd)
            if r.returncode == 0:
                index = r.stdout.rstrip('\n')
                env['GIT_INDEX_FILE'] = os.path.join(tmp, 'index')
                if os.path.exists(index):
                    # 更新時刻も写す。変わると、直前に編集されたファイルを git が見落としうる
                    shutil.copy2(index, env['GIT_INDEX_FILE'])
            # リポジトリの設定にある clean フィルタを動かさない。名前に = がありうるので、-c でなく環境変数で上書きする
            r = run_git(place + ['config', '-z', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process)$'], cwd)
            if r.returncode not in (0, 1):   # 1 は「該当なし」
                return None
            n = int(env.get('GIT_CONFIG_COUNT') or 0)
            for name in {key.rsplit('.', 1)[0] for key in r.stdout.split('\0') if key}:
                for key, value in (('clean', ''), ('process', ''), ('required', 'false')):
                    env[f'GIT_CONFIG_KEY_{n}'], env[f'GIT_CONFIG_VALUE_{n}'] = f'{name}.{key}', value
                    n += 1
            env['GIT_CONFIG_COUNT'] = str(n)
            for a in (args, known):
                # 後ろにも付ける。git は後の指定を優先するので、引数の --no-dry-run で打ち消されない
                end = a.index('--') if '--' in a else len(a)
                r = run_git(place + ['add', '--dry-run'] + a[:end] + ['--dry-run'] + a[end:], cwd, env)
                if r.returncode in (0, 1):   # 1 は「一部が .gitignore 対象」等。一覧は正しい
                    return re.findall(r"^add '(.+)'$", r.stdout, re.M)
    except Exception:
        pass
    return None


try:
    data = json.load(sys.stdin)
    cmd = data.get('tool_input', {}).get('command', '')
    if not cmd or 'git' not in cmd or not re.search(r'\b(?:add|stage)\b', cmd):
        sys.exit(0)
    import glob, shutil, tempfile            # 大半の Bash 呼び出しは上で抜けるので、ここで読む

    hits, dirs = set(), [os.getcwd()]
    for words in all_commands(cmd):
        if words[0] in ('cd', 'pushd') and len(words) > 1:
            d = os.path.join(dirs[-1], expand(words[-1]))
            if os.path.isdir(d) and d not in dirs:
                dirs.append(d)
        found = git_add(words)
        for d in dirs if found else ():
            files = staged_files(*found, d)
            if files is None:
                files = [f for a in found[1] if not a.startswith('-') for f in existing(a, found[0], d)]
            hits.update(filter(is_secret, files))

    if hits:
        print('🔴 秘匿ファイルをステージしようとしました:', file=sys.stderr)
        for h in sorted(hits):
            print(f'  - {h}', file=sys.stderr)
        print('これらは .gitignore に追加し、環境変数や秘密管理ツールで管理してください。', file=sys.stderr)
        print('ステージが必要な場合は、作業を止めて本人に確認してください。', file=sys.stderr)
        sys.exit(2)

except SystemExit:
    raise
except Exception:
    sys.exit(0)

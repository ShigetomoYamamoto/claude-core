#!/usr/bin/env python3
"""PreToolUse(Bash): git add による秘匿ファイル(.env/鍵/認証情報)のステージングをブロックする。

`git add --dry-run` で「実際にステージされるファイル」を git 自身に解決させ、秘匿パターンと
照合する。これにより git -C / ディレクトリ指定 / -A / . もまとめてカバーする。

dry-run が失敗すると何も分からず、止めるべきものまで通してしまう。失敗を減らすため、
  - リダイレクト(2>&1 等)・パイプ・かっこ・コメントを除いてから git に渡す
  - index の一時コピーに対して実行し、.git/index.lock と競合しないようにする
それでも調べられないときは、引数で名指しされた実在の秘匿ファイルだけを止める(ADR-006 追記)。
この hook は許可の確認より先に動くので、実行するのは git だけ。コマンド中の -c 等の設定は渡さない。

`cd X && git add` は、元の場所と X の両方で調べる。cd が効く範囲(サブシェル等)は追わないため、
X が無害でも元の場所に未 ignore の秘匿ファイルがあれば止まる(止めすぎは承知)。

既知の限界(多層防御の他層で補う):
  - git commit -a / -am(add を経ないステージ)は対象外
  - git stash 経由の退避、シンボリックリンクのリンク先は対象外
  - $(...) や変数で動的生成されるファイル名、xargs 越しの git add は解決しない
  - git -c core.excludesFile=... のように、設定を変えて ignore を外す形は見えない
  - ヒアドキュメントの本文は命令と区別しない(行頭が git add .env なら止まりうる)
  - ファイル名が無害で内容が秘匿のケースは PostToolUse の secret-detection.py が担当
  - 検査不能な例外時は exit 0(開発を止めない方針。ADR-006)
"""
import json, sys, re, subprocess, shlex, fnmatch, os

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

_PUNCT = '();<>|&`\n'
_SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
# git の前に来てよい、実行ファイルではない語(予約語・組み込み)
_PREFIXES = {'then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', '{', 'time', 'exec', 'command', 'builtin'}
# 値を次の語に取る git のグローバルオプション。dry-run に渡すのは、場所を決める前半の 3 つだけ
_GIT_PLACE_OPTS = ('-C', '--git-dir', '--work-tree')
_GIT_VALUE_OPTS = _GIT_PLACE_OPTS + ('-c', '--namespace', '--config-env', '--super-prefix')


def is_secret(path):
    base = path.rsplit('/', 1)[-1].strip().strip('"').strip("'").lower()
    if not base or any(fnmatch.fnmatch(base, g) for g in ALLOW_GLOBS):
        return False
    if '.env' in base:                       # foo.env / config.env.local 等も秘匿扱い
        return True
    return any(fnmatch.fnmatch(base, g) for g in SECRET_GLOBS)


def split_commands(text):
    """シェルの区切りで分け、リダイレクトとコメントを除いた語のリストを返す(クォート不整合は ValueError)。"""
    lex = shlex.shlex(text.replace('\\\n', ' '), posix=True, punctuation_chars=_PUNCT)
    lex.whitespace, lex.whitespace_split, lex.commenters = ' \t\r', True, ''
    out, cur, skip, comment = [], [], False, False
    for t in lex:
        if t and set(t) <= set(_PUNCT):
            skip = False
            if set(t) & set('<>') and not set(t) & set('();`\n'):
                if cur and cur[-1].isdigit():
                    cur.pop()                # 2>&1 の 2
                skip = True                  # 次の語はリダイレクト先
                continue
            out.append(cur)
            cur, comment = [], comment and '\n' not in t
        elif skip:
            skip = False
        elif comment or t.startswith('#'):
            comment = True
        else:
            cur.append(t)
    return [c for c in out + [cur] if c]


def all_commands(cmd):
    """cmd に含まれるコマンドを、語のリストにして返す。sh -c の中身も開く。"""
    try:
        out = split_commands(cmd)
    except ValueError:
        # クォートが閉じない(ヒアドキュメント中の don't 等)。区切り文字で切り、読める断片だけ見る
        out = []
        for seg in re.split(r'&&|\|\||;|\n', cmd):
            try:
                out += split_commands(seg)
            except ValueError:
                continue
    for words in list(out):
        for i, w in enumerate(words[:-2]):
            if w.rsplit('/', 1)[-1] in _SHELLS and re.fullmatch(r'-\w*c', words[i + 1]):
                out += all_commands(words[i + 2])
    return out


def git_add(words):
    """words が git add なら (場所を決めるグローバルオプション, add の引数) を返す。"""
    if words[0] in ('echo', 'printf'):
        return None
    for i, w in enumerate(words):
        if w.rsplit('/', 1)[-1] != 'git':
            continue
        # 前置き(then・X=1・env 等)がコマンドとして成り立たないものは、文章とみなす
        if i and not (words[0] in _PREFIXES or re.match(r'\w+=', words[0]) or shutil.which(words[0])):
            return None
        place, j = [], i + 1
        while j < len(words) and words[j].startswith('-'):
            n = 2 if words[j] in _GIT_VALUE_OPTS else 1
            if words[j].split('=', 1)[0] in _GIT_PLACE_OPTS:
                place += words[j:j + n]
            j += n
        if words[j:j + 1] in (['add'], ['stage']):
            return place, words[j + 1:]
    return None


def run_git(args, cwd, env=None):
    return subprocess.run(['git', '-c', 'core.fsmonitor=false'] + args, cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=5, stdin=subprocess.DEVNULL)


def staged_files(place, args, cwd):
    """git add を --dry-run で実行し、ステージ対象のファイル名を返す。調べられなければ None。"""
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
            # 後ろにも付ける。git は後の指定を優先するので、引数の --no-dry-run で打ち消されない
            end = args.index('--') if '--' in args else len(args)
            r = run_git(place + ['add', '--dry-run'] + args[:end] + ['--dry-run'] + args[end:], cwd, env)
    except Exception:
        return None
    if r.returncode not in (0, 1):           # 1 は「一部が .gitignore 対象」等。一覧は正しい
        return None
    return re.findall(r"^add '(.+)'$", r.stdout, re.M)


def named_files(place, args, cwd):
    """add の引数で名指しされ、実在するファイルを返す。"""
    for opt, value in zip(place, place[1:]):
        if opt == '-C':
            cwd = os.path.join(cwd, value)
    paths = [a for k, a in enumerate(args) if '--' in args[:k] or not a.startswith(('-', ':'))]
    return [f for p in paths for f in glob.glob(os.path.join(cwd, p))]


try:
    data = json.load(sys.stdin)
    cmd = data.get('tool_input', {}).get('command', '')
    if not cmd or 'git' not in cmd or not re.search(r'\b(?:add|stage)\b', cmd):
        sys.exit(0)
    import glob, shutil, tempfile            # 大半の Bash 呼び出しは上で抜けるので、ここで読む

    hits, dirs = set(), [os.getcwd()]
    for words in all_commands(cmd):
        if words[0] in ('cd', 'pushd') and len(words) > 1:
            d = os.path.join(dirs[-1], os.path.expanduser(os.path.expandvars(words[-1])))
            if os.path.isdir(d) and d not in dirs:
                dirs.append(d)
        found = git_add(words)
        for d in dirs if found else ():
            files = staged_files(*found, d)
            hits.update(filter(is_secret, named_files(*found, d) if files is None else files))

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

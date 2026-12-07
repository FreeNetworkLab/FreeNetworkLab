"""FNL のノード（RADIUS・サーバーなど）に共通の、Cisco 風 CLI の部品（2026-12-01〜）。

  - コマンドの木（`build_tree`）と解釈（`walk`）：略語（`conf t`）、`?` のヘルプ、Tab の補完、`do`（設定モードから特権コマンド）
  - 質問（`ask`・`pick`）：正しい値が入るまで聞き直す。空の入力でやめる（`required` のときは聞き直す）
  - 番号のメニュー（`run_menu`）と、初期設定（`run_setup`）
  - 入力のループ（`run`）：モードごとのプロンプト、Ctrl-C・Ctrl-D の扱い

使い方：`CliBase` を継承し、`ARG_CHECK`・`ARG_HELP`・`PROMPT_SUFFIX` と、`build_grammar()`・`hostname()` を書く。
コマンドの中身（設定の読み書き、設定ファイルの生成）は、ノードごとに持つ。スイッチ（swcli）は、規模が違うので、この部品を使わない。
表示は、画面の文字化けを避けるため、英語にする。
"""
import signal
import sys


class Node:
    def __init__(self):
        self.children = {}
        self.func = None
        self.help = ''


class ParseError(Exception):
    def __init__(self, message, pos=None):
        super().__init__(message)
        self.pos = pos


def build_tree(entries):
    root = Node()
    for pattern, func, help_ in entries:
        node = root
        for elem in pattern:
            node = node.children.setdefault(elem, Node())
        node.func = func
        node.help = help_
    return root


def match_children(node, tok, arg_check):
    low = tok.lower()
    keywords = [k for k in node.children if not k.startswith('<')]
    if low in keywords:
        return [(low, node.children[low])]
    prefixed = [k for k in keywords if k.startswith(low)]
    if prefixed:
        return [(k, node.children[k]) for k in prefixed]
    return [(k, c) for k, c in node.children.items() if k.startswith('<') and arg_check[k](tok)]


def walk(root, tokens, arg_check):
    node, args = root, []
    for i, tok in enumerate(tokens):
        found = match_children(node, tok, arg_check)
        if not found:
            raise ParseError("% Invalid input detected at '^' marker.", i)
        if len(found) > 1:
            raise ParseError(f'% Ambiguous command:  "{" ".join(tokens[: i + 1])}"')
        key, node = found[0]
        if key.startswith('<'):
            args.append(tok)
    return node, args


class CliBase:
    ARG_CHECK = {}     # '<name>': 検査する関数
    ARG_HELP = {}      # '<name>': (表示, 説明)
    PROMPT_SUFFIX = {'user': '>', 'exec': '#', 'config': '(config)#', 'interface': '(config-if)#'}
    CONFIG_MODES = ('config', 'interface')   # 設定モード（Ctrl-C で exec に戻る。`do` が使える）
    BANNER = ''

    # 入力は self.read（テストでは差し替える）
    read = staticmethod(input)

    def __init__(self):
        self.mode = 'user'
        self.trees = {m: build_tree(e) for m, e in self.build_grammar().items()}

    # ---- ノードごとに書くもの ----
    def build_grammar(self):
        raise NotImplementedError

    def hostname(self):
        raise NotImplementedError

    def on_start(self):
        """コンソールを開いた直後（バナーのあと）に、対話の端末のときだけ呼ばれる。初期設定やメニューを出す"""

    # ---- モード・プロンプト ----
    def go(self, mode, message=None):
        self.mode = mode
        if message:
            print(message)

    def prompt(self):
        return self.hostname() + self.PROMPT_SUFFIX[self.mode]

    # ---- 解釈 ----
    def parse(self, tokens):
        return walk(self.trees[self.mode], tokens, self.ARG_CHECK)

    def execute(self, line):
        if '|' in line:
            return self.execute_piped(line)
        tokens = line.split()
        if not tokens:
            return
        if tokens[0] == 'do' and self.mode in self.CONFIG_MODES:
            saved = self.mode
            self.mode = 'exec'
            try:
                self.execute(' '.join(tokens[1:]))
            finally:
                self.mode = saved
            return
        try:
            node, args = self.parse(tokens)
        except ParseError as e:
            if e.pos is not None:
                print(' ' * (len(self.prompt()) + len(' '.join(tokens[: e.pos])) + (1 if e.pos else 0)) + '^')
            print(e)
            return
        if node.func is None:
            print('% Incomplete command.')
            return
        node.func(args)

    def execute_piped(self, line):
        """`show … | include|exclude|begin 文字列`：出力の行を絞る（Cisco と同じ。文字列は正規表現、大文字小文字は区別する）"""
        import contextlib
        import io
        import re
        cmd, _, flt = line.partition('|')
        parts = flt.split(None, 1)
        if len(parts) != 2 or parts[0].lower() not in ('include', 'exclude', 'begin'):
            print('% Invalid input detected at \'^\' marker.  (use:  | include|exclude|begin <regex>)')
            return
        how, pattern = parts[0].lower(), parts[1].strip()
        try:
            rx = re.compile(pattern)
        except re.error:
            print('% Invalid regular expression.')
            return
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.execute(cmd)
        lines = buf.getvalue().splitlines()
        if how == 'include':
            lines = [x for x in lines if rx.search(x)]
        elif how == 'exclude':
            lines = [x for x in lines if not rx.search(x)]
        else:
            idx = next((i for i, x in enumerate(lines) if rx.search(x)), None)
            lines = [] if idx is None else lines[idx:]
        for x in lines:
            print(x)

    def help(self, line):
        tokens = line.split()
        partial = bool(tokens) and not line.endswith(' ')
        prefix = tokens[:-1] if partial else tokens
        try:
            node, _ = self.parse(prefix)
        except ParseError as e:
            print(e)
            return
        rows = []
        for key, child in node.children.items():
            if partial:
                tok = tokens[-1]
                if key.startswith('<'):
                    if not self.ARG_CHECK[key](tok):
                        continue
                elif not key.startswith(tok.lower()):
                    continue
            rows.append(self.ARG_HELP[key] if key.startswith('<') else (key, child.help))
        if partial:
            print('  '.join(label for label, _ in rows) or '% Unrecognized command')
            return
        if node.func is not None and node is not self.trees[self.mode]:
            rows.append(('<cr>', ''))
        if not rows:
            print('% Unrecognized command')
        width = max([18] + [len(label) + 2 for label, _ in rows])
        for label, desc in sorted(rows, key=lambda r: (r[0].startswith('<') and r[0] != '<cr>', r[0] == '<cr>', r[0])):
            print(f'  {label:<{width}}{desc}')

    def complete(self, text, state):
        import readline
        if state == 0:
            line = readline.get_line_buffer()[: readline.get_begidx()]
            self._matches = []
            try:
                node, _ = self.parse(line.split())
            except ParseError:
                return None
            self._matches = sorted(k for k in node.children if not k.startswith('<') and k.startswith(text.lower()))
        if state < len(self._matches):
            m = self._matches[state]
            return m + ' ' if len(self._matches) == 1 else m
        return None

    # ---- 質問 ----
    def ask(self, label, check=None, hint='', default=None, required=False):
        """1項目を尋ねる。正しい値が入るまで聞き直す。空の入力（default が無いとき）は None（やめる）。
        required のときは、空の入力でも聞き直す（初期設定。やめるのは Ctrl-C）"""
        suffix = f' [{default}]' if default else ''
        while True:
            text = self.read(f'  {label}{suffix}: ').strip()
            if not text:
                if default:
                    return default
                if required:
                    print('  This setting is required. (Ctrl-C skips the initial setup.)')
                    continue
                return None
            if check is None or check(text):
                return text
            print(f'  % Invalid input. {hint}')

    def pick(self, title, items, required=False):
        """一覧から番号で選ぶ。選んだ項目、やめたら None"""
        if not items:
            print('  % Nothing is registered.')
            return None
        for i, it in enumerate(items, 1):
            print(f'   {i}) {it}')
        n = self.ask(title, lambda x: x.isdigit() and 1 <= int(x) <= len(items), f'Enter a number from 1 to {len(items)}.', required=required)
        return None if n is None else items[int(n) - 1]

    def same_as(self, command):
        print(f'  -> Done. Same as the command:  {command}')

    # ---- メニューと初期設定 ----
    def run_menu(self, title, items, exit_label='Go to the command line'):
        """番号のメニュー。items は [(番号の文字, 表示, 関数)]。0 か、選ぶ所での Ctrl-C・Ctrl-D で閉じる。質問の途中の Ctrl-C は、その質問だけやめてメニューに戻る"""
        actions = {key: fn for key, _, fn in items}
        lines = [f'==== {title} ===='] + [f'  {key}) {label}' for key, label, _ in items] + [f'  0) {exit_label}']
        top = max((int(k) for k in actions), default=0)
        show = True
        while True:
            if show:
                print('\n' + '\n'.join(lines))
            show = True
            try:
                ch = self.read('Select> ').strip()
            except (KeyboardInterrupt, EOFError):   # 選ぶ所での Ctrl-C・Ctrl-D は、メニューを閉じる
                print()
                return
            if not ch:   # 空の Enter は、メニューをもう一度出さず、聞き直すだけ
                show = False
                continue
            if ch in ('0', 'q', 'exit'):
                return
            if ch not in actions:
                print(f'  % Enter a number from 0 to {top}.')
                continue
            print()
            try:
                actions[ch]()
            except (KeyboardInterrupt, EOFError):   # 質問の途中での Ctrl-C は、その質問をやめて、メニューに戻る
                print('\n  (cancelled)')

    def run_setup(self, steps, done=None):
        """初期設定。steps は [(題, 関数(required=True))]（足りない項目の分だけ）。空では進めない。Ctrl-C で飛ばせる。
        終わったら、保存するか尋ねる（done は、保存する関数）"""
        if not steps:
            return
        print('==== Initial setup ====')
        print('Required settings are not done yet. Answer the questions below.')
        print('(Ctrl-C skips this; the menu opens afterwards.)')
        try:
            for i, (title, fn) in enumerate(steps, 1):
                print(f'\n[{i}/{len(steps)}] {title}')
                fn(required=True)
            if done is not None and self.ask('Save the settings now? (write memory)', default='y').lower().startswith('y'):
                done()
            print('\nInitial setup is done. You can change everything in the menu.')
        except (KeyboardInterrupt, EOFError):
            print('\nInitial setup skipped.')

    # ---- 入力のループ ----
    def run(self):
        import readline
        readline.set_completer(self.complete)
        readline.set_completer_delims(' ')
        readline.parse_and_bind('tab: complete')
        readline.parse_and_bind('set show-all-if-ambiguous on')
        readline.parse_and_bind('"?": "\\C-v?\\n"')
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        print(self.BANNER)
        if '--cli' not in sys.argv and sys.stdin.isatty():  # パイプ入力（試験・スクリプト）では、初期設定・メニューを出さない
            self.on_start()
        while True:
            try:
                line = input(self.prompt())
            except KeyboardInterrupt:
                print()
                if self.mode in self.CONFIG_MODES:
                    self.mode = 'exec'
                continue
            except EOFError:
                print()
                if self.mode in ('user', 'exec'):
                    return
                self.mode = 'exec'
                continue
            if line.endswith('?'):
                self.help(line[:-1])
                continue
            self.execute(line)

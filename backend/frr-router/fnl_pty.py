"""fnl-vtysh の対話の部分（2026-12-08〜）。本物の vtysh を疑似端末の中で動かし、利用者との間に立つ。

  ・行の編集・履歴・? ・Tab は、本物（readline）がする。こちらは、本物が画面に出した文字から「いまの行」を追う（LineModel）
  ・Enter：いまの行がこちらのコマンドなら、こちらで実行する。本物にも Enter を渡し（履歴に残すため）、その答え（% Unknown command）は捨てて、
    こちらの答えを出す。show running-config は、本物の出力を捨てて、こちらの行を足したものを出す
  ・? ：こちらのコマンドの途中なら、こちらのヘルプを出す。ip ? のように本物と重なる所では、本物の一覧に、こちらの語を足す
  ・Tab：こちらのコマンドの途中なら、こちらで補う（足りない文字を、打ったものとして本物に渡す）
  ・ip dhcp pool のモード（本物には無い）：本物は (config) のまま。画面のプロンプトだけ (dhcp-config) に書き換える
こちらが分からない時（行が折り返した等）は、本物にそのまま任せる。最悪でも、本物の % Unknown command が出るだけ。
"""
import codecs
import fcntl
import os
import pty
import re
import select
import signal
import struct
import sys
import termios
import tty

import rtext

PROMPT_RE = re.compile(r'^([^\s#>()]+)(?:\(([a-z0-9-]+)\))?([#>]) ')
SWALLOW_TIMEOUT = 15.0
OWN_PROMPT = rtext.OWN_PROMPT


class LineModel:
    """本物が出した文字から、画面のいまの行（カーソルのある行）を再現する。行の編集でよく使う制御文字だけを扱う。
    画面の幅で折り返す所も、端末と同じに追う（折り返した行は、1 つの行として扱う。readline は折り返しの所に ' \\r' を出す）"""

    MAX_ROWS = 200

    def __init__(self, width=80):
        self.width = max(20, width)
        self.rows = [[]]       # 画面の行（最近のもの）
        self.wrapped = [False]  # その行が、前の行からの折り返しの続きか
        self.r = 0
        self.c = 0              # 列。width は「行末まで書いて、折り返しを待っている」状態
        self.dec = codecs.getincrementaldecoder('utf-8')('replace')
        self.esc = None

    def _clear_all(self):
        self.rows, self.wrapped, self.r, self.c = [[]], [False], 0, 0

    def _down(self, wrap=False):
        self.r += 1
        if self.r >= len(self.rows):
            self.rows.append([])
            self.wrapped.append(wrap)
            if len(self.rows) > self.MAX_ROWS:
                drop = self.MAX_ROWS // 2
                del self.rows[:drop], self.wrapped[:drop]
                self.r -= drop
        elif wrap:
            self.wrapped[self.r] = True

    def feed(self, data):
        w = self.width
        for ch in self.dec.decode(data):
            if self.esc is not None:
                self.esc += ch
                self._escape()
                continue
            if ch == '\x1b':
                self.esc = ''
            elif ch == '\r':
                self.c = 0
            elif ch == '\n':
                self._down()
            elif ch == '\b':
                self.c = max(0, min(self.c, w - 1) - 1)
            elif ch in '\x07\x00':
                pass
            elif ch >= ' ':
                if self.c >= w:
                    self._down(wrap=True)
                    self.c = 0
                row = self.rows[self.r]
                if self.c < len(row):
                    row[self.c] = ch
                else:
                    row += [' '] * (self.c - len(row)) + [ch]
                self.c += 1

    def _escape(self):
        e = self.esc
        if not e:
            return
        if e[0] != '[':
            if e[0] == ']':   # OSC：BEL か ESC \ まで
                if e.endswith('\x07') or e.endswith('\x1b\\'):
                    self.esc = None
                return
            self.esc = None   # ESC = など、2文字のもの
            return
        if len(e) < 2 or not ('@' <= e[-1] <= '~'):
            return
        self.esc = None
        params, final = e[1:-1], e[-1]
        if params.startswith('?'):
            return
        n = int(params) if params.isdigit() else None
        w = self.width
        row = self.rows[self.r]
        c = min(self.c, w - 1)
        if final == 'K':
            if n in (None, 0):
                del row[self.c:]
            elif n == 1:
                row[:c + 1] = [' '] * min(c + 1, len(row))
            else:
                del row[:]
        elif final == 'C':
            self.c = min(c + (n or 1), w - 1)
        elif final == 'D':
            self.c = max(0, c - (n or 1))
        elif final == 'G':
            self.c = min(max(0, (n or 1) - 1), w - 1)
        elif final == 'A':
            self.r = max(0, self.r - (n or 1))
            self.c = c
        elif final == 'B':
            for _ in range(n or 1):
                self._down()
            self.c = c
        elif final == 'P':
            del row[self.c:self.c + (n or 1)]
        elif final == '@':
            row[self.c:self.c] = [' '] * (n or 1)
            del row[w:]
        elif final in 'HJ':
            self._clear_all()

    def _logical(self):
        """カーソルのある行（折り返しはつなげる）。(文字列, カーソルの位置)"""
        s = self.r
        while s > 0 and self.wrapped[s]:
            s -= 1
        e = self.r
        while e + 1 < len(self.rows) and self.wrapped[e + 1]:
            e += 1
        while e > self.r and not self.rows[e]:
            e -= 1   # 消したあとの、空の続き
        parts = [''.join(self.rows[i]).ljust(self.width) if i < e else ''.join(self.rows[i]) for i in range(s, e + 1)]
        return ''.join(parts), (self.r - s) * self.width + self.c

    def text(self):
        return self._logical()[0]

    def prompt_and_input(self):
        """(プロンプト, いまの入力, カーソルが行末か)。プロンプトが見えなければ None"""
        t, cur = self._logical()
        m = PROMPT_RE.match(t)
        if not m:
            return None
        return m.group(0), t[m.end():], cur >= len(t)


def mode_of(prompt):
    m = PROMPT_RE.match(prompt)
    if not m:
        return None
    return m.group(2) or ('exec' if m.group(3) == '#' else 'view')


def crlf(text):
    return text.replace('\r\n', '\n').replace('\n', '\r\n')


class Proxy:
    def __init__(self, real, args):
        self.real = real
        self.args = args
        self.model = LineModel()
        self.ext = rtext.Ext()
        self.ctx = {'mode': 'exec', 'iface': None, 'pool': None}
        self.own = None             # 本物に無いモード（'dhcp'）の時の状況
        self.submitted = None       # 最後に本物に渡した行（interface の名前を知るため）
        self.swallow = None         # 本物の答えを捨てている間：{'out': 出す文字, 'buf': bytes}
        self.augment = None         # ? の時、本物の一覧に足す行
        self.queue = b''            # 答えを待つ間に打たれたキー（貼り付けなど）。待ち終わってから順に扱う
        self.burst = False          # 貼り付け（一度に複数のキーが届いた）の最中
        self.waiting = False        # 貼り付けの最中に、本物のコマンドを渡した：本物のプロンプトが戻るまで、次の行を扱わない
        self.left_own = None        # プールのモードで本物に渡した行：(元の状況, 本物の答え)。打ち間違いなら、プールに戻す

    # ---- 起動と入出力 ----
    def run(self):
        pid, fd = pty.fork()
        if pid == 0:
            os.execv(self.real, [self.real] + self.args)
        self.fd = fd
        stdin = sys.stdin.fileno()
        old = termios.tcgetattr(stdin)
        self._resize()
        signal.signal(signal.SIGWINCH, lambda *_: self._resize())
        tty.setraw(stdin)
        try:
            self._loop(stdin)
        finally:
            termios.tcsetattr(stdin, termios.TCSAFLUSH, old)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status)

    def _resize(self):
        try:
            size = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b'\0' * 8)
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, size)
            cols = struct.unpack('HHHH', size)[1]
            if cols:
                self.model.width = max(20, cols)
        except OSError:
            pass

    def _loop(self, stdin):
        import time
        while True:
            timeout = None
            if self.swallow or self.augment is not None or self.waiting:
                timeout = max(0.0, self.deadline - time.monotonic())
            try:
                r, _, _ = select.select([stdin, self.fd], [], [], timeout)
            except InterruptedError:
                continue
            if not r:
                self._give_up()
                continue
            if self.fd in r:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    data = b''
                if not data:
                    if self.swallow:
                        self._out(self.swallow['buf'])
                    return
                self._from_real(data)
            if stdin in r:
                data = os.read(stdin, 4096)
                if not data:
                    return
                if len(data) > 1:
                    self.burst = True
                for i in range(len(data)):
                    self._key(data[i:i + 1])
                if not self._busy() and not self.queue:
                    self.burst = False

    def _out(self, data):
        if isinstance(data, str):
            data = data.encode()
        if self.own is not None:
            data = re.sub(rb'\((?:config|config-if)\)# ', f'({OWN_PROMPT[self.own["mode"]]})# '.encode(), data)
        os.write(sys.stdout.fileno(), data)

    def _to_real(self, data):
        os.write(self.fd, data)

    def _arm(self, timeout=SWALLOW_TIMEOUT):
        import time
        self.deadline = time.monotonic() + timeout

    def _give_up(self):
        """待っても本物のプロンプトが来ない：ためていたものを、そのまま出す"""
        if self.swallow:
            buf, out = self.swallow['buf'], self.swallow['out']
            self.swallow = None
            self._out(crlf('\n' + out + '\n') if out else b'')
            self._out(buf)
        if self.augment is not None:
            buf = self.augment['buf']
            self.augment = None
            self._out(buf)
        self.waiting = False
        self._flush_queue()

    # ---- 本物の出力 ----
    def _from_real(self, data):
        self.model.feed(data)
        pi = self.model.prompt_and_input()
        bare = pi is not None and pi[1] == ''
        released = bare and self.waiting
        if released:
            self.waiting = False
        if self.left_own is not None:
            self.left_own[1] += data
        if bare:
            self._at_prompt(pi[0])
            if self.left_own is not None:
                saved, answer = self.left_own
                self.left_own = None
                if b'% Unknown command' in answer and mode_of(pi[0]) in ('config', 'config-if'):
                    self.own = saved   # 本物も知らない行（打ち間違い）：Cisco と同じく、プールのモードに留まる
                    data = re.sub(rb'\((?:config|config-if)\)# $', f'({OWN_PROMPT[saved["mode"]]})# '.encode(), data)
        if self.swallow is not None:
            self.swallow['buf'] += data
            if bare:
                out = self.swallow['out']
                self.swallow = None
                self._out(crlf('\n' + (out + '\n' if out else '')) + pi[0])
                self._flush_queue()
            return
        if self.augment is not None:
            self.augment['buf'] += data
            if pi is not None and pi[1] == self.augment['line']:
                self._finish_augment()
                self._flush_queue()
            return
        self._out(data)
        if released:
            self._flush_queue()

    def _at_prompt(self, prompt):
        """新しいプロンプトが出た：モードを追う"""
        mode = mode_of(prompt)
        if mode == 'config-if':
            m = re.match(r'^\s*in(?:t(?:e(?:r(?:f(?:a(?:c(?:e)?)?)?)?)?)?)?\s+(\S+)', self.submitted or '', re.I)
            if m:
                self.ctx = {'mode': 'config-if', 'iface': m.group(1), 'pool': None}
            else:
                self.ctx = dict(self.ctx, mode='config-if')
        else:
            self.ctx = {'mode': mode, 'iface': None, 'pool': None}
        if mode not in ('config', 'config-if'):
            self.own = None   # end・Ctrl-Z などで、設定モードを抜けた

    def _finish_augment(self):
        a = self.augment
        self.augment = None
        text = a['buf'].decode('utf-8', 'replace')
        if a['rows']:
            text = re.sub(r'% There is no matched command\.\r?\n', '', text)
        idx = text.rfind('\n')
        width = max([10] + [len(w) + 2 for w, _ in a['rows']])
        shown = set(re.findall(r'^\s{2}(\S+)', text.replace('\r', ''), re.M))   # 本物の一覧にもう出ている語は足さない
        add = ''.join(f'  {w:<{width}}{h}\r\n' for w, h in a['rows'] if w not in shown)
        if idx < 0:
            text = '\r\n' + add + text
        else:
            text = text[:idx + 1] + add + text[idx + 1:]
        self._out(text)

    # ---- 利用者の入力 ----
    def cur_ctx(self):
        return self.own if self.own is not None else self.ctx

    def _busy(self):
        return self.swallow is not None or self.augment is not None or self.waiting

    def _drain(self, wait=0.05):
        """本物の出力が止まるまで読む（打ったキーの表示が、まだ届いていないことがある）"""
        while not self._busy():
            r, _, _ = select.select([self.fd], [], [], wait)
            if not r:
                return
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if not data:
                return
            self._from_real(data)

    def _flush_queue(self):
        while self.queue and not self._busy():
            b, self.queue = self.queue[:1], self.queue[1:]
            self._key(b, flushing=True)

    def _key(self, b, flushing=False):
        # flushing：ためていたキーを順に流している最中。まだ待つ必要があれば、先頭に戻す（順序を保つ）
        if self._busy() or (self.queue and not flushing):
            self.queue = b + self.queue if flushing else self.queue + b
            return
        if b in (b'\r', b'\n', b'?', b'\t'):
            self._drain()
            if self._busy():
                self.queue = b + self.queue if flushing else self.queue + b
                return
        pi = self.model.prompt_and_input()
        if b in (b'\r', b'\n'):
            self._enter(pi, b)
        elif b == b'?' and pi is not None and pi[2]:
            self._help(pi)
        elif b == b'\t' and pi is not None and pi[2]:
            self._tab(pi)
        else:
            self._to_real(b)

    def _enter(self, pi, b):
        if pi is None:
            self.submitted = None
            self._to_real(b)
            return
        line = pi[1]
        ctx = self.cur_ctx()
        kind = rtext.classify(ctx, line.strip())
        if kind is None:
            if self.own is not None and line.strip():
                # プールのモードで、本物のコマンド：プールを抜けて、本物へ（Cisco と同じ）
                self.left_own = [self.own, b'']
                self.own = None
            exists = lambda n: os.path.exists(f'/sys/class/net/{n}')
            rej = rtext.interface_reject(line, exists)
            if rej is not None:
                # interface t1 など、実在しない名前：FRR が黙って作ってしまう前に、行を消してエラーを出す
                self.submitted = None
                self.swallow = {'out': rej, 'buf': b''}
                self._arm()
                self._to_real(b'\x05\x15' + b)
                return
            fixed = rtext.alias_line(line, exists)
            if fixed is not None:
                # interface e1 → interface eth1（FRR は、無い名前の interface も黙って作り、そこへ打った ip address は、どこにも付かない）
                self.submitted = line = fixed
                b = b'\x05\x15' + fixed.encode() + b
            else:
                self.submitted = line
            if self.burst and line.strip():
                # 貼り付けの最中：本物のプロンプトが戻る前に次の行を扱うと、モードの追跡が古いまま、
                # 次の行（crypto・ip nat など、こちらのコマンド）を本物に渡してしまう
                self.waiting = True
                self._arm(5.0)
            self._to_real(b)
            return
        if kind == 'show-run':
            out, _ = self.ext.execute(ctx, line.strip())
            self.swallow = {'out': out, 'buf': b''}
            self._arm()
            self._to_real(b)
            return
        out, new = self.ext.execute(ctx, line.strip())
        leaving = self.own is not None and new['mode'] not in OWN_PROMPT
        self.own = new if new['mode'] in OWN_PROMPT else None
        self.swallow = {'out': out, 'buf': b''}
        self._arm()
        first = line.split()[0].lower() if line.split() else ''
        if leaving or first in ('exit', 'end', 'quit'):   # 本物にも渡ると、設定モードごと抜けてしまうものは、行を消してから Enter
            # プールのモードの exit：本物に exit を渡すと設定モードを抜けてしまうので、行を消して空の Enter にする
            self._to_real(b'\x05\x15' + b)
        else:
            self._to_real(b)

    def _help(self, pi):
        prompt, line, _ = pi
        got = rtext.help_rows(self.cur_ctx(), line)
        if got is None:
            if self.own is not None:
                self._out(crlf('\n% Unrecognized command\n') + prompt + line)
                return
            self._to_real(b'?')
            return
        rows, anchored = got
        if anchored:
            width = max([18] + [len(w) + 2 for w, _ in rows])
            text = '\n' + ''.join(f'  {w:<{width}}{h}\n' for w, h in rows)
            self._out(crlf(text) + prompt + line)
            return
        self.augment = {'rows': rows, 'line': line, 'buf': b''}
        self._arm()
        self._to_real(b'?')

    def _tab(self, pi):
        prompt, line, _ = pi
        got = rtext.completion(self.cur_ctx(), line)
        if got is None:
            if self.own is not None:
                self._out(b'\x07')
                return
            self._to_real(b'\t')
            return
        add, cands = got
        if add:
            self._to_real(add.encode())
        elif len(cands) > 1:
            self._out(crlf('\n' + '  '.join(cands) + '\n') + prompt + line)
        else:
            self._out(b'\x07')

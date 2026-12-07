"""clikit（ノードに共通の CLI の部品）のテスト。小さな CLI を作って、解釈・ヘルプ・質問・メニュー・初期設定を確かめる。"""
import io
import unittest
from contextlib import redirect_stdout

import clikit


class Toy(clikit.CliBase):
    ARG_CHECK = {'<n>': lambda s: s.isdigit()}
    ARG_HELP = {'<n>': ('<0-9>', 'A number')}

    def __init__(self):
        self.log = []
        super().__init__()

    def hostname(self):
        return 'toy'

    def build_grammar(self):
        show = [(['show', 'thing'], lambda a: self.log.append('show'), 'Show the thing')]
        return {
            'user': show + [(['enable'], lambda a: self.go('exec'), 'Privileged')],
            'exec': show + [(['configure', 'terminal'], lambda a: self.go('config'), 'Configure'),
                            (['set', '<n>'], lambda a: self.log.append('set' + a[0]), 'Set a number')],
            'config': [(['end'], lambda a: self.go('exec'), 'End'), (['do'], None, 'Run exec commands')] + [(['do'] + p[0], p[1], p[2]) for p in show],
            'interface': [],
        }


def feed(cli, *answers):
    it = iter(answers)

    def fake(prompt=''):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    cli.read = fake


def run(cli, fn, *args, **kw):
    out = io.StringIO()
    with redirect_stdout(out):
        fn(*args, **kw)
    return out.getvalue()


class ParseTest(unittest.TestCase):
    def test_prompt_and_modes(self):
        c = Toy()
        self.assertEqual(c.prompt(), 'toy>')
        run(c, c.execute, 'enable')
        self.assertEqual(c.prompt(), 'toy#')
        run(c, c.execute, 'conf t')
        self.assertEqual(c.prompt(), 'toy(config)#')

    def test_abbreviation_argument_and_errors(self):
        c = Toy()
        c.mode = 'exec'
        run(c, c.execute, 'sh th')
        run(c, c.execute, 'set 7')
        self.assertEqual(c.log, ['show', 'set7'])
        self.assertIn('Invalid input', run(c, c.execute, 'set x'))
        self.assertIn('Incomplete', run(c, c.execute, 'set'))
        self.assertIn('Ambiguous', run(c, c.execute, 's th'))

    def test_do_in_config_mode(self):
        c = Toy()
        c.mode = 'config'
        run(c, c.execute, 'do show thing')
        self.assertEqual(c.log, ['show'])
        self.assertEqual(c.mode, 'config')

    def test_pipe_filters(self):
        class Lines(Toy):
            def build_grammar(self):
                g = super().build_grammar()
                g['exec'] = g['exec'] + [(['show', 'lines'], lambda a: print('alpha 1\nbeta 2\ngamma 3'), 'Lines')]
                return g
        c = Lines()
        c.mode = 'exec'
        self.assertEqual(run(c, c.execute, 'show lines | include a 1|ta').split(), ['alpha', '1', 'beta', '2'])
        self.assertEqual(run(c, c.execute, 'show lines | exclude a').strip(), '')
        self.assertEqual(run(c, c.execute, 'show lines | exclude beta').split(), ['alpha', '1', 'gamma', '3'])
        self.assertEqual(run(c, c.execute, 'show lines | begin beta').split(), ['beta', '2', 'gamma', '3'])
        self.assertEqual(run(c, c.execute, 'show lines | begin ZZZ').strip(), '')
        self.assertIn('Invalid', run(c, c.execute, 'show lines | wrong x'))
        self.assertIn('regular', run(c, c.execute, 'show lines | include ['))

    def test_help(self):
        c = Toy()
        c.mode = 'exec'
        out = run(c, c.help, '')
        self.assertIn('show', out)
        self.assertEqual(run(c, c.help, 'se').strip(), 'set')   # 書きかけは、候補の語だけ
        out = run(c, c.help, 'set ')
        self.assertIn('<0-9>', out)
        self.assertIn('A number', out)


class AskTest(unittest.TestCase):
    def test_ask_retries_then_accepts(self):
        c = Toy()
        feed(c, 'x', '5')
        out = run(c, lambda: setattr(c, 'got', c.ask('n', str.isdigit, 'digits')))
        self.assertEqual(c.got, '5')
        self.assertIn('Invalid input. digits', out)

    def test_ask_empty_cancels_default_and_required(self):
        c = Toy()
        feed(c, '')
        self.assertIsNone(c.ask('n'))
        feed(c, '')
        self.assertEqual(c.ask('n', default='y'), 'y')
        feed(c, '', '3')
        out = run(c, lambda: setattr(c, 'got', c.ask('n', required=True)))
        self.assertEqual(c.got, '3')
        self.assertIn('required', out)

    def test_pick(self):
        c = Toy()
        feed(c, '2')
        run(c, lambda: setattr(c, 'got', c.pick('n', ['a', 'b'])))
        self.assertEqual(c.got, 'b')
        self.assertIn('Nothing is registered', run(c, c.pick, 'n', []))


class MenuTest(unittest.TestCase):
    def test_menu_runs_and_validates(self):
        c = Toy()
        hit = []
        feed(c, '9', '1', '0')
        out = run(c, c.run_menu, 'Toy menu', [('1', 'Do it', lambda: hit.append(1))])
        self.assertEqual(hit, [1])
        self.assertIn('==== Toy menu ====', out)
        self.assertIn('Enter a number from 0 to 1', out)

    def test_menu_ctrl_c_in_a_question_returns_to_the_menu(self):
        c = Toy()
        seen = []

        def action():
            seen.append('ask')
            raise KeyboardInterrupt
        answers = iter(['1', '1', '0'])
        c.read = lambda prompt='': next(answers)
        items = [('1', 'Do', action)]
        out = run(c, c.run_menu, 'T', items)
        self.assertEqual(seen, ['ask', 'ask'])     # 質問で Ctrl-C しても、メニューが続き、もう一度選べる
        self.assertIn('(cancelled)', out)
        self.assertEqual(out.count('==== T ===='), 3)

    def test_menu_empty_enter_does_not_redraw(self):
        c = Toy()
        answers = iter(['', '', 'x', '0'])
        c.read = lambda prompt='': next(answers)
        out = run(c, c.run_menu, 'T', [('1', 'Do', lambda: None)])
        self.assertEqual(out.count('==== T ===='), 2)   # 空の Enter では出し直さない。間違いの入力のあとは出し直す
        self.assertEqual(out.count('% Enter a number'), 1)

    def test_menu_closes_on_eof(self):
        c = Toy()
        feed(c)
        run(c, c.run_menu, 'm', [('1', 'x', lambda: None)])

    def test_setup_steps_and_save(self):
        c = Toy()
        got, saved = [], []
        feed(c, 'y')
        out = run(c, c.run_setup, [('Step A', lambda required: got.append(required))], lambda: saved.append(1))
        self.assertEqual((got, saved), ([True], [1]))
        self.assertIn('[1/1] Step A', out)
        self.assertIn('Initial setup is done', out)

    def test_setup_nothing_missing_and_skip(self):
        c = Toy()
        self.assertEqual(run(c, c.run_setup, []), '')

        def boom(required):
            raise KeyboardInterrupt
        self.assertIn('skipped', run(c, c.run_setup, [('S', boom)]))


if __name__ == '__main__':
    unittest.main()

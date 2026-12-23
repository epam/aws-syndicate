import unittest
from unittest.mock import patch

import click

from syndicate.core.handlers import syndicate
from syndicate.core.helper import (
    DeepDictParamType,
    DictParamType,
    MultiWordOption,
    ValidRegionParamType,
)


def _iter_commands(command, name, parent=None):
    """Yields the context of a command and of all its nested subcommands"""
    ctx = click.Context(command, info_name=name, parent=parent)
    yield ctx
    for sub_name, sub_command in getattr(command, 'commands', {}).items():
        yield from _iter_commands(sub_command, sub_name, ctx)


class TestCliHelp(unittest.TestCase):
    def test_help_of_every_command(self):
        contexts = list(_iter_commands(syndicate, 'syndicate'))
        # Guards against a walk that silently finds nothing
        self.assertGreater(len(contexts), 100)
        for ctx in contexts:
            with self.subTest(command=ctx.command_path):
                self.assertIn('--help', ctx.command.get_help(ctx))


class TestClick82Compatibility(unittest.TestCase):
    """Click 8.2 passes ctx to make_metavar and get_metavar. These tests call
    them the same way, so they work with any installed version of Click."""

    def setUp(self):
        self.option = MultiWordOption(['--bundle-name', '-b'])
        self.ctx = click.Context(click.Command('probe', params=[self.option]))

    def test_make_metavar_with_required_ctx(self):
        def make_metavar(ctx):
            self.assertIs(ctx, self.ctx)
            return 'WITH_CTX'

        with patch.object(self.option, 'make_metavar', make_metavar):
            self.assertEqual(self.option._make_metavar(self.ctx), 'WITH_CTX')

    def test_make_metavar_without_ctx(self):
        with patch.object(self.option, 'make_metavar', lambda: 'NO_CTX'):
            self.assertEqual(self.option._make_metavar(self.ctx), 'NO_CTX')

    def test_custom_types_accept_ctx(self):
        for param_type in (
            ValidRegionParamType(),
            DictParamType(),
            DeepDictParamType(),
        ):
            with self.subTest(type=param_type.name):
                metavar = param_type.get_metavar(self.option, ctx=self.ctx)
                self.assertTrue(metavar)
                self.assertEqual(metavar, param_type.get_metavar(self.option))


class TestMultiWordOptionHelp(unittest.TestCase):
    def test_aliases_keep_declared_order(self):
        names = ['--first-name', '--second-name', '--third-name', '-f']
        option = MultiWordOption(names)
        ctx = click.Context(click.Command('probe', params=[option]))

        aliases, _ = option.get_help_record(ctx)

        self.assertEqual(aliases, ', '.join(names) + ' TEXT')


if __name__ == '__main__':
    unittest.main()

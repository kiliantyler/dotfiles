"""The agent `op` wrapper sends each command to Connect or the service account, and agent shells find it first."""
from pathlib import Path
import json
import os
import re
import runpy
import shutil
import subprocess
import tempfile
import tomllib
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'dotfiles'
WRAPPER = SOURCE / 'private_dot_local/agent-bin/executable_op'
BASHRC = SOURCE / 'dot_bashrc'
AGENT_PATH = SOURCE / 'private_dot_config/agent-path.sh'
CLAUDE_SETTINGS = SOURCE / 'dot_claude/private_settings.json.tmpl'
CODEX_SCRIPT = SOURCE / '.chezmoiscripts/run_onchange_after_codex-agent-path.py.tmpl'
TOKENS = ('OP_CONNECT_HOST', 'OP_CONNECT_TOKEN', 'OP_SERVICE_ACCOUNT_TOKEN')


class AgentOpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        # Stands in for the real `op`: prints which credentials it was handed.
        fake = bin_dir / 'op'
        fake.write_text('#!/bin/sh\n' + ''.join(f'echo {t}=${{{t}:-}}\n' for t in TOKENS))
        fake.chmod(0o755)
        self.path = f'{bin_dir}:/usr/bin:/bin'

    def write_config(self):
        config = self.home / '.config/op/agent.env'
        config.parent.mkdir(parents=True)
        config.write_text('OP_AGENT_CONNECT_HOST=https://connect.test\n'
                          'OP_AGENT_CONNECT_TOKEN=connect-token\n'
                          'OP_AGENT_SA_TOKEN=sa-token\n')

    def op(self, *args, **env):
        out = subprocess.run(['bash', str(WRAPPER), *args], capture_output=True, text=True, check=True,
                             env={'HOME': str(self.home), 'PATH': self.path, **env}).stdout
        return dict(line.split('=', 1) for line in out.splitlines())

    def test_reads_use_connect(self):
        self.write_config()
        for args in (['read', 'op://v/i/f'], ['inject', '-i', 'x'], ['run', '--', 'true'],
                     ['item', 'get', 'x', '--format', 'json'], ['item', 'get', 'x', '--format=json']):
            with self.subTest(args=args):
                self.assertEqual(self.op(*args), {'OP_CONNECT_HOST': 'https://connect.test',
                                                  'OP_CONNECT_TOKEN': 'connect-token',
                                                  'OP_SERVICE_ACCOUNT_TOKEN': ''})

    def test_other_commands_use_the_service_account(self):
        self.write_config()
        for args in (['item', 'create'], ['item', 'list'], ['vault', 'list'], ['document', 'get', 'x'],
                     ['item', 'get', 'x']):
            with self.subTest(args=args):
                self.assertEqual(self.op(*args), {'OP_CONNECT_HOST': '', 'OP_CONNECT_TOKEN': '',
                                                  'OP_SERVICE_ACCOUNT_TOKEN': 'sa-token'})

    def test_a_write_inside_op_run_drops_the_connect_credentials_it_inherited(self):
        self.write_config()
        inherited = {'OP_CONNECT_HOST': 'https://connect.test', 'OP_CONNECT_TOKEN': 'connect-token'}
        self.assertEqual(self.op('item', 'edit', 'x', **inherited),
                         {'OP_CONNECT_HOST': '', 'OP_CONNECT_TOKEN': '', 'OP_SERVICE_ACCOUNT_TOKEN': 'sa-token'})

    def test_without_config_the_real_op_runs_untouched(self):
        self.assertEqual(self.op('vault', 'list'), dict.fromkeys(TOKENS, ''))


class AgentShellTests(unittest.TestCase):
    """The wrapper's folder is first on PATH in an agent's shell, and nowhere in a person's."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / '.config').mkdir()
        shutil.copy(AGENT_PATH, self.home / '.config/agent-path.sh')

    def path(self, script=':', **env):
        """PATH inside a bash that starts without the profile, as a tool shell does, once it has run `script`."""
        out = subprocess.run(['bash', '--noprofile', '--norc', '-c', f'{script}; echo "$PATH"'],
                             env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', **env},
                             capture_output=True, text=True, check=True)
        return out.stdout.strip().replace(str(self.home), '~').split(':')

    def test_each_agent_marker_puts_the_wrapper_first(self):
        for marker in ('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CODEX_THREAD_ID', 'ANTIGRAVITY_AGENT'):
            with self.subTest(marker=marker):
                self.assertEqual(self.path(f'. "{BASHRC}"', **{marker: '1'})[0], '~/.local/agent-bin')

    def test_a_shell_with_no_marker_keeps_the_real_op(self):
        self.assertNotIn('~/.local/agent-bin', self.path(f'. "{BASHRC}"'))

    def test_a_claude_tool_shell_gets_the_wrapper_from_the_session_hook(self):
        # Claude Code gives its tool shells its own PATH, not the profile's, then runs the file its SessionStart
        # hook wrote.
        hook = json.loads(re.search(r'"command": (".*CLAUDE_ENV_FILE.*")$', CLAUDE_SETTINGS.read_text(), re.M)[1])
        env_file = self.home / 'session-env.sh'
        subprocess.run(['bash', '-c', hook], check=True,
                       env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'CLAUDE_ENV_FILE': str(env_file)})
        self.assertEqual(self.path(f'. "{env_file}"')[0], '~/.local/agent-bin')

    def test_mise_keeps_its_real_folders_when_a_child_changes_home(self):
        # Tests run tools under a throwaway HOME. The child sources agent-path.sh again through BASH_ENV.
        agent_path = self.home / '.config/agent-path.sh'
        out = subprocess.run(['bash', '--noprofile', '--norc', '-c',
                              f'. "{agent_path}"; HOME=/throwaway bash -c \'printenv | grep ^MISE_ | sort\''],
                             env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'}, capture_output=True, text=True)
        self.assertEqual(out.stdout.replace(str(self.home), '~').split(), [
            'MISE_CACHE_DIR=~/Library/Caches/mise', 'MISE_CONFIG_DIR=~/.config/mise',
            'MISE_DATA_DIR=~/.local/share/mise', 'MISE_STATE_DIR=~/.local/state/mise'])

    def test_a_codex_tool_shell_gets_the_wrapper_from_bash_env(self):
        # Codex reads the profile before CODEX_THREAD_ID is set, then starts each command in a `bash -c` that
        # reads only BASH_ENV. Its config is Codex's own file, so the script adds one key and keeps the rest.
        configure = runpy.run_path(str(CODEX_SCRIPT))['configure']
        config = self.home / '.codex/config.toml'
        config.parent.mkdir()
        for existing in ('model = "kept"\n',
                         '[shell_environment_policy.set]\nKEPT = "kept"\n\n[tui]\ntheme = "kept"\n'):
            with self.subTest(existing=existing):
                config.write_text(existing)
                configure(self.home)
                configure(self.home)
                written = tomllib.loads(config.read_text())
                bash_env = written['shell_environment_policy']['set'].pop('BASH_ENV')
                self.assertEqual(self.path(BASH_ENV=bash_env)[0], '~/.local/agent-bin')
                kept = tomllib.loads(existing)
                kept.setdefault('shell_environment_policy', {}).setdefault('set', {})
                self.assertEqual(written, kept)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""Run fixture tests with an isolated HOME, config, stores and Native stub."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
# Real tools a test must never reach; each stub prints nothing and exits 97.
STUBBED_TOOLS = ['herdr', 'claude', 'claude-native', 'claude-pool', 'launchctl', 'systemctl', 'loginctl',
                 'gh', 'avd', 'preview', 'tailscale', 'cua']
ALLOWED_TOOLS = ['node']  # the only tools taken from the caller's PATH (the Cockpit host-command test needs Node)
# A test that reaches os.exec* replaced the unittest process: the suite ended there without a summary and with the
# stub's exit code, so on 30.10.2026 two thirds of the gateway tests silently stopped running. Make that a failing test.
# A forked child (pty.fork) still execs normally.
RUNNER = """import os, unittest
RUNNER = os.getpid()
def guard(real):
    def call(*args, **kwargs):
        if os.getpid() == RUNNER: raise AssertionError('test tried to replace the test process with ' + str(args[0]))
        return real(*args, **kwargs)
    return call
for name in ('execv', 'execve', 'execvp', 'execvpe', 'execl', 'execle', 'execlp', 'execlpe'): setattr(os, name, guard(getattr(os, name)))
unittest.main(module=None)
"""


def fake_bin(home):
    """A directory of stubs that shadow real tools for the whole run."""
    folder = home / 'fake-bin'
    folder.mkdir()
    for name in STUBBED_TOOLS:
        stub = folder / name
        stub.write_text('#!/bin/sh\nexit 97\n'); stub.chmod(0o755)
    return folder


def allowed_bin(home, path):
    """Links to the allowed tools as found on the caller's PATH, placed after the stubs."""
    folder = home / 'allowed-bin'
    folder.mkdir()
    for name in ALLOWED_TOOLS:
        found = shutil.which(name, path=path)
        if found: (folder / name).symlink_to(os.path.realpath(found))
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-k', dest='patterns', action='append', default=[],
                        help='Only run tests matching this unittest -k pattern (repeatable)')
    patterns = [arg for pattern in parser.parse_args().patterns for arg in ('-k', pattern)]
    with tempfile.TemporaryDirectory(prefix='claude-pool-tests-') as folder:
        home = Path(folder)
        native = home / 'native-claude'
        native.write_text('#!/bin/sh\nexit 0\n'); native.chmod(0o755)
        config = home / 'config.json'
        config.write_text(json.dumps({'native_claude': str(native), 'state_dir': str(home / 'state'),
                                     'credential_dir': str(home / 'credentials')}))
        env = dict(os.environ, HOME=str(home), CLAUDE_POOL_CONFIG=str(config), PYTHONDONTWRITEBYTECODE='1',
                   PATH=f'{fake_bin(home)}:{allowed_bin(home, os.environ.get("PATH", ""))}:/usr/bin:/bin')
        ran = False
        for suite in ['gateway', 'tests']:
            code = subprocess.run([sys.executable, '-c', RUNNER, 'discover', '-s', suite, '-p', 'test_*.py', *patterns],
                                  cwd=ROOT, env=env).returncode
            # unittest exits 5 when a -k pattern selects nothing in this suite; that is fine for one suite.
            if code == 5 and patterns: continue
            if code: sys.exit(code)
            ran = True
        if not ran: sys.exit('No tests matched ' + ' '.join(patterns[1::2]))


if __name__ == '__main__': main()

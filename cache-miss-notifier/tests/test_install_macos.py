import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == 'darwin', 'macOS installer')
class MacInstallerTests(unittest.TestCase):
    def test_shell_python_does_not_become_service_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / 'bin'
            commands.mkdir()
            for name, body in [('python3', 'exit 91'), ('launchctl', 'exit 0')]:
                command = commands / name
                command.write_text('#!/bin/sh\n' + body + '\n')
                command.chmod(0o755)
            environment = dict(os.environ, HOME=str(root), PATH=f'{commands}:/usr/bin:/bin')
            installer = Path(__file__).resolve().parents[1] / 'install.sh'
            subprocess.run(['/bin/bash', str(installer)], env=environment, check=True,
                           capture_output=True, text=True)
            config = plistlib.loads((root / 'Library/LaunchAgents/codex-cache-miss-notifier.plist').read_bytes())
            self.assertEqual(config['ProgramArguments'][0], '/usr/bin/python3')
            subprocess.run([*config['ProgramArguments'], '--help'], check=True,
                           capture_output=True, text=True)

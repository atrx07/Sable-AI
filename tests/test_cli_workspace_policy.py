import unittest
from unittest.mock import Mock

from sable.cli_workspace import WorkspaceCommandsMixin


class WorkspacePolicyTests(unittest.TestCase):
    def test_plan_mode_only_dispatches_inspection_and_undo_preview(self):
        shell = WorkspaceCommandsMixin()
        shell.mode = "plan"
        shell.executor = Mock()
        shell.renderer = Mock()

        shell._cmd_git("status")
        shell._cmd_undo("--dry-run")
        shell.executor.git_status.assert_called_once_with()
        shell.executor.undo_transaction.assert_called_once_with(None, dry_run=True)
        shell.executor.reset_mock()

        for command in ("add", "branch feature", "stash", "init", "commit sample"):
            shell._cmd_git(command)
        shell._cmd_undo("")
        shell._handle_file_command("mkdir", "fixture")
        self.assertEqual(shell.executor.mock_calls, [])

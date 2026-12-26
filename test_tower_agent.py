import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tower_agent


class ClaimTest(unittest.TestCase):
    def test_waiting_poll_reuses_task_claimed_by_another_run(self):
        with tempfile.TemporaryDirectory() as home:
            tower = Mock(HOME=Path(home))
            tower.claim.return_value = ({}, None)
            with patch.object(tower_agent, "T", tower):
                self.assertIsNone(tower_agent.in_hand())
                current = {"id": "review-1", "kind": "review"}
                tower_agent.save_current(current)
                self.assertEqual(tower_agent.claim_agent()["task"], current)
                tower.claim.assert_not_called()

    def test_resuming_a_task_restarts_heartbeat(self):
        current = {"id": "review-1", "kind": "review", "dir": "/unused", "repo": None}
        with patch.object(tower_agent, "T", Mock()), patch.object(tower_agent, "agent_current", return_value=current), \
                patch.object(tower_agent, "start_beat") as beat, patch("builtins.print"):
            self.assertEqual(tower_agent.in_hand(), 0)
            beat.assert_called_once_with()

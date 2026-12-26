import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tower_agent
import tower_security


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

    def test_code_artifact_glob_keeps_non_png_changes_in_diff(self):
        with tempfile.TemporaryDirectory() as home:
            repo = Path(home)
            (repo / "screen.png").write_bytes(b"screenshot fixture")
            (repo / "notes.txt").write_text("project change")
            current = {"id": "code-1", "kind": "code", "lease": "lease", "attempt": 1,
                       "dir": home, "repo": home, "artifacts": ["*"], "claimed_at": 0}
            diff = b"diff --git a/notes.txt b/notes.txt\n"
            tower = Mock(security=tower_security, MAX_BUILD_CONTENT=65536, MAX_PAYLOAD=65536)
            tower.git.return_value.stdout = diff
            with patch.object(tower_agent, "T", tower), patch.object(tower_agent, "agent_current", return_value=current), \
                    patch.object(tower_agent, "finish_agent", return_value=0), patch("builtins.print"):
                self.assertEqual(tower_agent.agent_done([]), 0)
            tower.git.assert_any_call(repo, "reset", "-q", "tower-head", "--", ":(literal)screen.png")
            header, payload = tower.seal.call_args.args
            self.assertEqual([item["path"] for item in header["artifacts"]], ["screen.png"])
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
                self.assertEqual(archive.getnames(), ["build.log", "artifacts/screen.png"])
                self.assertEqual(archive.extractfile("build.log").read(), diff)

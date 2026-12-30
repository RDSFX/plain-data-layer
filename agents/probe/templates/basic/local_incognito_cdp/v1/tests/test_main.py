import unittest
from main import build_local_incognito_instructions


class TestLocalIncognitoCdp(unittest.TestCase):
    def test_instructions_contain_incognito_flag(self):
        info = build_local_incognito_instructions("https://apply.careers.dji.com/social-recruitment/dji/170070#/")
        self.assertTrue(info["incognito_required"])
        self.assertIn("--incognito", info["commands"]["windows_powershell"])
        self.assertIn("--incognito", info["commands"]["macos"])
        self.assertIn("--incognito", info["commands"]["linux"])
        self.assertIn("ssh -N -R", info["commands"]["ssh_reverse_tunnel"])

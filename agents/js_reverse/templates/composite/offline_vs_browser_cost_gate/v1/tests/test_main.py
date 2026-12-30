import unittest
from main import decide_decryption_strategy


class TestCostGate(unittest.TestCase):
    def test_gate_levels(self):
        r0 = decide_decryption_strategy(offline_roundtrip_verified=True, l2_headless_ok=False, l3_headed_ok=True, js_inject_decrypt_ok=True)
        self.assertEqual(r0["selected_level"], "L0_offline_decrypt")
        r2 = decide_decryption_strategy(offline_roundtrip_verified=False, l2_headless_ok=True, l3_headed_ok=True, js_inject_decrypt_ok=True)
        self.assertEqual(r2["selected_level"], "L2_headless_chrome_js_inject")
        r3 = decide_decryption_strategy(offline_roundtrip_verified=False, l2_headless_ok=False, l3_headed_ok=True, js_inject_decrypt_ok=True)
        self.assertEqual(r3["selected_level"], "L3_headed_chrome_js_inject")


if __name__ == "__main__":
    unittest.main()

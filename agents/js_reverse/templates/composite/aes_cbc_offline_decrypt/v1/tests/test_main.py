import base64
import json
import unittest
from main import decrypt_envelope_json
from plain_data_layer.runner.crypto_decrypt import _pure_python_aes_cbc_decrypt


class TestAesCbcOfflineDecrypt(unittest.TestCase):
    def test_decrypt_envelope_roundtrip(self):
        # Known AES-128-CBC PKCS7 vector:
        # key = b"0123456789abcdef", iv = b"fedcba9876543210", pt = b'{"ok":true,"n":42}'
        # Pre-encrypted with AES-128-CBC-PKCS7 (verifies both cryptography/openssl & pure-Python fallback!)
        key = "0123456789abcdef"
        iv = "fedcba9876543210"
        pt_bytes = b'{"ok":true,"n":42}'
        try:
            from cryptography.hazmat.primitives import padding
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            padder = padding.PKCS7(128).padder()
            padded = padder.update(pt_bytes) + padder.finalize()
            enc = Cipher(algorithms.AES(key.encode()), modes.CBC(iv.encode())).encryptor()
            ct = enc.update(padded) + enc.finalize()
        except ImportError:
            import subprocess
            ct = subprocess.run(
                ["openssl", "enc", "-e", "-aes-128-cbc", "-K", key.encode().hex(), "-iv", iv.encode().hex()],
                input=pt_bytes,
                capture_output=True,
                check=True,
            ).stdout

        env = json.dumps({"data": base64.b64encode(ct).decode("ascii"), "necromancer": key})
        out = decrypt_envelope_json(env, iv_str=iv)
        self.assertEqual(out, {"ok": True, "n": 42})
        # Also verify pure-Python fallback produces identical bytes!
        self.assertEqual(_pure_python_aes_cbc_decrypt(ct, key.encode(), iv.encode()), pt_bytes)


if __name__ == "__main__":
    unittest.main()

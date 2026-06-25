import unittest

from duomanager.security import (
    TokenVault, mask_command, mask_token,
)


class TestMasking(unittest.TestCase):
    def test_mask_short_token(self):
        self.assertEqual(mask_token("abc"), "********")
        self.assertEqual(mask_token("12345678"), "********")

    def test_mask_long_token_redacts_middle(self):
        token = "glpat-ABCDEFGHIJKLMNOP"
        masked = mask_token(token)
        self.assertNotIn("ABCDEFGHIJKLMNOP", masked)
        self.assertTrue(masked.startswith("glp"))
        self.assertTrue(masked.endswith("OP"))
        self.assertIn("********", masked)

    def test_mask_empty(self):
        self.assertEqual(mask_token(""), "")
        self.assertEqual(mask_token(None), "")

    def test_mask_command_list_hides_token(self):
        cmd = ["tool", "--token", "glpat-SECRETVALUE123", "request"]
        masked = mask_command(cmd)
        self.assertNotIn("glpat-SECRETVALUE123", masked)
        self.assertIn("********", masked)

    def test_mask_command_string_form(self):
        s = 'tool --token "glpat-MYSECRET12345" request'
        masked = mask_command(s)
        self.assertNotIn("glpat-MYSECRET12345", masked)

    def test_mask_gitlab_auth_token_flag(self):
        cmd = ["tool", "--gitlab-auth-token", "glpat-DUOSECRET999",
               "request"]
        masked = mask_command(cmd)
        self.assertNotIn("glpat-DUOSECRET999", masked)
        self.assertIn("--gitlab-auth-token", masked)
        self.assertIn("********", masked)


class TestVault(unittest.TestCase):
    def test_roundtrip(self):
        vault = TokenVault(allow_dev_fallback=True)
        token = "glpat-RoundTripValue-XYZ"
        enc = vault.encrypt(token)
        self.assertNotIn(token, enc)  # ciphertext must not contain plaintext
        self.assertEqual(vault.decrypt(enc), token)

    def test_encrypted_form_is_prefixed(self):
        vault = TokenVault(allow_dev_fallback=True)
        enc = vault.encrypt("some-token-value")
        self.assertTrue(enc.startswith("dpapi:") or enc.startswith("dev:"))


if __name__ == "__main__":
    unittest.main()

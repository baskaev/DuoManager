import unittest

from duomanager.runner import (
    extract_duo_session_id,
)


class TestWorkflowParsing(unittest.TestCase):
    def test_extract_duo_session_id_from_logs(self):
        text = '[debug]: [SessionManager] Created session: 4367569'
        self.assertEqual(extract_duo_session_id(text), "4367569")
        text = '[debug]: [GitLabBackend] Created new workflow: 4369409'
        self.assertEqual(extract_duo_session_id(text), "4369409")


if __name__ == "__main__":
    unittest.main()

import unittest

from duomanager.context_manager import (
    NoAvailableContext, select_first, select_next,
)


def ctx(id, account_id, group, project, available=1, account_available=1,
        username="u"):
    return {"id": id, "account_id": account_id, "group_path": group,
            "project_slug": project, "available": available,
            "account_available": account_available, "username": username}


class TestSelection(unittest.TestCase):
    def test_select_first_skips_unavailable(self):
        contexts = [
            ctx(1, 1, "g1", "p1", available=0),
            ctx(2, 2, "g1", "p1"),
        ]
        self.assertEqual(select_first(contexts)["id"], 2)

    def test_select_first_none_when_all_unavailable(self):
        contexts = [ctx(1, 1, "g1", "p1", available=0)]
        self.assertIsNone(select_first(contexts))

    def test_prefers_other_user_same_group_project(self):
        current = ctx(1, 1, "g1", "p1")
        contexts = [
            current,
            ctx(2, 2, "g1", "p1"),         # other user, same g/p -> preferred
            ctx(3, 3, "g2", "p2"),
        ]
        nxt = select_next(contexts, current)
        self.assertEqual(nxt["id"], 2)

    def test_falls_back_to_next_group_project(self):
        current = ctx(1, 1, "g1", "p1")
        contexts = [
            current,                        # only user in g1/p1
            ctx(3, 3, "g2", "p2"),
        ]
        nxt = select_next(contexts, current)
        self.assertEqual(nxt["id"], 3)

    def test_account_unavailable_excluded(self):
        current = ctx(1, 1, "g1", "p1")
        contexts = [
            current,
            ctx(2, 2, "g1", "p1", account_available=0),  # excluded
            ctx(3, 3, "g3", "p3"),
        ]
        nxt = select_next(contexts, current)
        self.assertEqual(nxt["id"], 3)

    def test_raises_when_none_available(self):
        current = ctx(1, 1, "g1", "p1")
        contexts = [current, ctx(2, 2, "g2", "p2", available=0)]
        with self.assertRaises(NoAvailableContext):
            select_next(contexts, current)


if __name__ == "__main__":
    unittest.main()

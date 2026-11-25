import unittest
from datetime import datetime, timedelta, timezone

from company import scheduler
from company.agents import load_agents

TR = timezone(timedelta(hours=3))


class AgentCoverageTests(unittest.TestCase):
    def test_every_role_runs_at_least_once_a_week(self):
        monday = datetime(2026, 11, 16, 8, 0, tzinfo=TR)
        seen = set()
        for offset in range(7):
            for _, playbook in scheduler.due_playbooks(monday + timedelta(days=offset)):
                seen |= set(scheduler.agents_for_playbook(playbook))
        self.assertEqual({a.id for a in load_agents()} - seen, set())

    def test_daily_tasks_stay_small_to_protect_free_quota(self):
        for playbook in scheduler.PLAYBOOKS:
            if playbook.slug in scheduler.FULL_ROSTER_PLAYBOOKS or playbook.slug == "digital-product-factory":
                continue
            self.assertEqual(len(scheduler.agents_for_playbook(playbook)), 3, playbook.slug)

    def test_only_one_full_roster_task_per_week(self):
        monday = datetime(2026, 11, 16, 8, 0, tzinfo=TR)
        slugs = [pb.slug for o in range(7) for _, pb in scheduler.due_playbooks(monday + timedelta(days=o))]
        self.assertEqual(sum(1 for s in slugs if s in scheduler.FULL_ROSTER_PLAYBOOKS), 1)


if __name__ == "__main__":
    unittest.main()

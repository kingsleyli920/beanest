"""Long file lists in a call's CONTEXT DATA.

Catches: a room whose tasks list hundreds of files sending every list whole in
every call, until the prompt passes what a partner's CLI accepts (Codex refuses
input over 1,048,576 characters) and every call of that partner ends at once.
"""
import json
import unittest

from local_agent_coordinator import room_prompts


def files(folder, count):
    return [{"path": f"{folder}/unit-{number:03d}/sheet.png", "sha256": f"{number:064x}"} for number in range(count)]


def context(count):
    task = {"id": "T2", "write_paths": [item["path"] for item in files("art/own", count)], "result_files": files("art/own", count)}
    other = {"id": "T1", "write_paths": [item["path"] for item in files("art/other", count)],
             "result_files": files("art/other", count)}
    return {"task": task, "team": {"tasks": [other, task]},
            "previous_deliveries": [{"run_id": "r1", "tasks": [{"id": "T1", "result_files": files("art/before", count)}]}],
            "objective": {"baseline": {"files": [{**item, "run_id": "r1", "task_id": "T1", "review_kind": "independent"}
                                                 for item in files("art/base", count)]}},
            "native_executions": [{"job_id": "j1", "binding": {"files": files("art/other", count)}}]}


class PromptFileLists(unittest.TestCase):
    def test_long_lists_outside_the_calls_own_task_become_a_count_and_folders(self):
        sent = json.loads(room_prompts._context_json(context(300)))
        other = sent["team"]["tasks"][0]
        self.assertEqual(other["result_files"]["count"], 300)
        self.assertEqual(other["result_files"]["shortened"], True)
        self.assertEqual(len(other["result_files"]["first"]), 40)
        self.assertEqual(other["result_files"]["first"][0], "art/other/unit-000/sheet.png")
        self.assertEqual(other["result_files"]["folders"], [{"folder": "art/other", "files": 300}])
        self.assertEqual(other["write_paths"]["count"], 300)
        self.assertEqual(sent["previous_deliveries"][0]["tasks"][0]["result_files"]["count"], 300)
        self.assertEqual(sent["objective"]["baseline"]["files"]["count"], 300)
        self.assertEqual(sent["native_executions"][0]["binding"]["files"]["count"], 300)
        self.assertIn("context.task keeps its own lists whole", sent["file_lists_shortened"])

    def test_the_calls_own_task_keeps_its_lists_whole(self):
        sent = json.loads(room_prompts._context_json(context(300)))
        self.assertEqual(len(sent["task"]["result_files"]), 300)
        self.assertEqual(sent["task"]["result_files"][299], {"path": "art/own/unit-299/sheet.png", "sha256": f"{299:064x}"})
        self.assertEqual(len(sent["task"]["write_paths"]), 300)

    def test_three_hundred_files_per_list_stay_far_under_what_codex_accepts(self):
        whole = len(json.dumps(context(300), ensure_ascii=False))
        sent = len(room_prompts._context_json(context(300)))
        self.assertGreater(whole, 250_000)
        self.assertLess(sent, 100_000)

    def test_short_lists_go_out_unchanged_with_no_note(self):
        original = context(40)
        self.assertEqual(json.loads(room_prompts._context_json(original)), original)

    def test_files_that_carry_content_are_never_shortened(self):
        project = {"project": {"files": [{"path": f"src/m{number}.py", "sha256": "0" * 64, "content": "x = 1\n"}
                                         for number in range(120)]}}
        self.assertEqual(json.loads(room_prompts._context_json(project)), project)

    def test_a_context_still_too_large_keeps_counts_only_and_cuts_the_own_lists(self):
        huge = context(4000)
        sent = json.loads(room_prompts._context_json(huge))
        other = sent["team"]["tasks"][0]
        self.assertEqual(other["result_files"]["count"], 4000)
        self.assertEqual(other["result_files"]["first"], [])
        self.assertEqual(sent["task"]["result_files"]["count"], 4000)
        self.assertEqual(len(sent["task"]["result_files"]["first"]), 1500)

    def test_a_follow_ups_baseline_of_ten_thousand_files_stays_under_what_codex_accepts(self):
        # Catches the real stop: a follow-up's baseline entries carry more fields than a task's, were
        # not taken for a file list, and the first call of every follow-up in that room was refused.
        baseline = {"files": [{**item, "run_id": "r1", "task_id": "T1", "review_kind": "independent", "revision": 2,
                               "digest": "d" * 64, "verified": True} for item in files("art/base", 9683)],
                    "changed_since_delivery": [{"path": item["path"], "expected_sha256": item["sha256"], "reason": "changed"}
                                               for item in files("art/changed", 5000)]}
        whole = {"objective": {"baseline": baseline}}
        self.assertGreater(len(json.dumps(whole)), 1_048_576)
        text = room_prompts._context_json(whole)
        self.assertLess(len(text), 20_000)
        sent = json.loads(text)["objective"]["baseline"]
        self.assertEqual((sent["files"]["count"], sent["changed_since_delivery"]["count"]), (9683, 5000))


if __name__ == "__main__":
    unittest.main()

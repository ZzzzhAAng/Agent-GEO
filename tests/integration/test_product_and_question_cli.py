"""从真实命令行验证本地接入、问集预演和新旧审核命令。"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

from agentgeo.orchestration import ProductIntake
from agentgeo.projects import ProjectTaskStore
from agentgeo.question_bank.contracts import QuestionSetCandidate
from agentgeo.question_bank.generator import generate_question_set, save_question_set_candidate
from agentgeo.question_bank.review import create_review_queue, require_reviewed_questions, write_review_queue

from tests.fixtures.entities import NOW, profile
from tests.fixtures.projects import ProductFixture


ROOT = Path(__file__).resolve().parents[2]


def cli(*args):
    result = subprocess.run([sys.executable, *args], cwd=ROOT, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout


class CommandLineTests(ProductFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.service.store.root
        self.data = profile()
        self.profile_file = self.root / "profile.json"
        self.profile_file.write_text(self.data.model_dump_json(), encoding="utf-8")

    def test_offline_tool_study_from_documented_input(self):
        report = json.loads(cli("scripts/evaluate_tools.py", "--input", "docs/examples/tool-study.json"))
        self.assertEqual(report["method"], "offline-extractive-v1")
        self.assertEqual(report["arms"]["fact_correction"]["verification"], "pass")
        self.assertIn("tools", json.loads(cli("scripts/evaluate_tools.py", "--schema"))["properties"])

    def test_product_schema_validation_and_local_draft(self):
        script = "scripts/create_product_task.py"
        self.assertEqual(json.loads(cli(script, "--schema")), ProductIntake.model_json_schema())
        intake = self.intake()
        path = self.root / "product.json"
        path.write_text(intake.model_dump_json(round_trip=True), encoding="utf-8")
        store = self.root / "tasks"
        self.assertEqual(json.loads(cli(script, "--input", path))["state"], "validated")
        self.assertFalse(store.exists())
        report = json.loads(cli(script, "--input", path, "--store", store, "--actor", "项目负责人"))
        self.assertEqual(report["state"], "draft")
        doc = ProjectTaskStore(store).load(intake.task_id)
        self.assertEqual(doc.task.state, "draft")
        self.assertEqual(doc.task.usage.model_calls, 0)
        self.assertFalse(doc.task.channel_verified)

    def test_question_generation_dry_run_requires_no_credential_or_output(self):
        out = self.root / "reports"
        result = cli(
            "scripts/generate_question_set.py", "--profile", self.profile_file,
            "--industry", "制造", "--category", "ERP", "--out", out / "candidate.json",
            "--raw", out / "raw.json", "--manifest", out / "manifest.json",
            "--api-key-file", self.root / "absent.key",
        )
        self.assertIn("dry-run", result)
        self.assertFalse(out.exists())

    def test_legacy_and_current_review_commands_produce_identical_approved_files(self):
        draft = generate_question_set(self.data, industry="制造", category="ERP")
        candidate = save_question_set_candidate(draft, self.root / "candidate.json")
        queue = create_review_queue(draft)
        self.assertIn("python -m agentgeo.question_bank.review", queue["instructions"])
        queue.update(reviewer="审核", reviewed_at=NOW.isoformat())
        for item in queue["items"]:
            item["review_decision"] = "approve"
        decisions = write_review_queue(queue, self.root / "queue.json")
        outputs = []
        for module in ("agentgeo.question_bank.review", "agentgeo.entity_factory.question_review"):
            dest = self.root / (module + ".json")
            status = json.loads(cli("-m", module, "--candidate", candidate, "--queue", decisions,
                                    "--profile", self.profile_file, "--out", dest))
            self.assertEqual(status["status"], "approved_by_human_review")
            outputs.append(dest.read_bytes())
            require_reviewed_questions(QuestionSetCandidate.model_validate_json(outputs[-1]), self.data)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(QuestionSetCandidate.model_validate_json(candidate.read_bytes()), draft)

import sys
from pathlib import Path

root = Path(sys.argv[1])
(root / "task_runner.py").write_text(
    """def run_task(task: str, model: str) -> dict:\n    return {\"status\": \"ok\", \"model\": model, \"task\": task}\n""",
    encoding="utf-8",
)
(root / "cli.py").write_text(
    """import argparse\nimport json\nfrom task_runner import run_task\n\ndef main(argv=None):\n    parser = argparse.ArgumentParser()\n    parser.add_argument(\"task\")\n    parser.add_argument(\"--model\", default=\"default\")\n    args = parser.parse_args(argv)\n    result = run_task(args.task, args.model)\n    print(f\"{result['status']}: {result['task']} ({result['model']})\")\n\nif __name__ == \"__main__\":\n    main()\n""",
    encoding="utf-8",
)
(root / "test_benchmark_target.py").write_text(
    """import json\nimport subprocess\nimport sys\n\ndef test_default_output_is_preserved():\n    result = subprocess.run(\n        [sys.executable, \"cli.py\", \"task-x\", \"--model\", \"m\"],\n        check=True, capture_output=True, text=True,\n    )\n    assert result.stdout.strip() == \"ok: task-x (m)\"\n\ndef test_json_output_has_status_model_and_task():\n    result = subprocess.run(\n        [sys.executable, \"cli.py\", \"task-x\", \"--model\", \"m\", \"--json\"],\n        check=True, capture_output=True, text=True,\n    )\n    assert json.loads(result.stdout) == {\"status\": \"ok\", \"model\": \"m\", \"task\": \"task-x\"}\n""",
    encoding="utf-8",
)

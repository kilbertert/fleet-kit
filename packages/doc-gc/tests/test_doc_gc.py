"""Run the public lifecycle commands against a disposable tracked document."""

import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fleet_doc_gc.cli import main


class LifecycleTest(unittest.TestCase):
    def test_document_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            _document_lifecycle(Path(tmp))


def _document_lifecycle(tmp_path):

    def git(*args):
        subprocess.run(["git", *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.org")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "doc-lifecycle.json").write_text('{"schema":"fleet.doc_lifecycle/v1"}')
    git("add", "docs")
    git("commit", "-qm", "policy")
    old = docs / "old.md"
    content = "---\nstatus: temporary\n---\n# Old\n"
    old.write_text(content)
    git("add", "docs")
    git("commit", "-qm", "document")
    assert main(["check-pr", "--base", "HEAD^", "--fail-on-error"]) == 1
    assert main(["audit"]) == 0
    args = ["archive", "--path", "docs/old.md", "--reason", "obsolete"]
    assert main(args) == 0 and old.exists()
    assert main([*args, "--apply"]) == 0 and not old.exists()
    (archived,) = (docs / "_archive").rglob("old.md")
    assert archived.read_text() == content


if __name__ == "__main__":
    unittest.main()

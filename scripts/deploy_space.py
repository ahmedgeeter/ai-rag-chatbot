"""Publish the backend to its Hugging Face Space and set its model settings.

Needs HF_TOKEN with write access to the Space.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

from huggingface_hub import HfApi
from huggingface_hub.errors import HfHubHTTPError

ROOT = Path(__file__).resolve().parent.parent
SPACE_ID = os.getenv("SPACE_ID", "ahmedgaiter303/ai-rag-chatbot-backend")
VARIABLES = {
    "GROQ_MODEL": "openai/gpt-oss-120b",
    "EMBEDDING_MODEL_NAME": "intfloat/multilingual-e5-small",
}
SPACE_README = """---
title: AI RAG Chatbot Backend
emoji: 🤖
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
license: mit
---

API behind https://ai-helpdesk-rag.vercel.app/

Published from https://github.com/ahmedgeeter/ai-rag-chatbot. Edit the code there, not here.
"""


def stage(target: Path) -> None:
    """Copy only what the Space needs to build."""
    shutil.copy(ROOT / "Dockerfile", target / "Dockerfile")
    (target / "backend").mkdir()
    for name in ("main.py", "requirements.txt"):
        shutil.copy(ROOT / "backend" / name, target / "backend" / name)
    (target / "README.md").write_text(SPACE_README, encoding="utf-8")


def main() -> None:
    token = os.getenv("HF_TOKEN")
    if not token:
        sys.exit("HF_TOKEN is not set.")

    api = HfApi(token=token)
    for key, value in VARIABLES.items():
        try:
            api.add_space_variable(SPACE_ID, key, value)
        except HfHubHTTPError as error:
            # Happens when the same name already exists as a secret.
            print(f"::warning::Could not set {key}: {error}")

    with tempfile.TemporaryDirectory() as folder:
        stage(Path(folder))
        # Files that are no longer staged are removed; the Space keeps its git history.
        commit = api.upload_folder(
            repo_id=SPACE_ID,
            repo_type="space",
            folder_path=folder,
            delete_patterns="*",
            commit_message=f"Deploy {os.getenv('GITHUB_SHA', 'local')[:7]}",
        )
    print(f"Published {commit.commit_url}")


if __name__ == "__main__":
    main()

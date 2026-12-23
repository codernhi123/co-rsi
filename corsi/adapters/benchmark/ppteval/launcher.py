"""Forward environment-only model credentials to the isolated verifier process."""

import os
import runpy
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    if sys.argv[2]:
        os.environ["OPENAI_API_KEY"] = os.environ[sys.argv[2]]
    if sys.argv[3]:
        os.environ["OPENAI_BASE_URL"] = os.environ[sys.argv[3]]
    tempfile.tempdir = str(Path(sys.argv[1]).parent)
    runner = runpy.run_path(str(Path(__file__).with_name("runner.py")))
    runner["main"](sys.argv[1])

"""Grader entrypoint: copies the repo's PREDICTED.json bind file to /output/.

The actual trading bot does not run inside the grader sandbox (no network,
no secrets per the bounty's env_secrets: false rule) -- it runs continuously
as a separate scheduled process on the submitter's own machine, placing live
orders on predicted.gg throughout the race window. See strategy.py and
README.md for that process.
"""
import shutil
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
OUT = pathlib.Path("/output")
OUT.mkdir(parents=True, exist_ok=True)
shutil.copy(HERE / "PREDICTED.json", OUT / "PREDICTED.json")
print("Copied PREDICTED.json to /output/PREDICTED.json")

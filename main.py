"""Deliver this repo's signed PREDICTED.json into /output for the make.fun grader sandbox.

That is the only job of this entrypoint: the sandbox has no network and no secrets,
so it cannot run the real bot. The real bot (strategy.py) is a separate, long-lived
process outside the sandbox that keeps placing live race orders on predicted.gg.
"""
from pathlib import Path
from shutil import copyfile


def deliver_predicted_json() -> Path:
    source = Path(__file__).with_name("PREDICTED.json")
    destination_dir = Path("/output")
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / source.name
    copyfile(source, destination)
    return destination


if __name__ == "__main__":
    delivered_to = deliver_predicted_json()
    print(f"delivered {delivered_to}")

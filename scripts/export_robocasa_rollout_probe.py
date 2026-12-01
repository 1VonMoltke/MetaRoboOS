#!/usr/bin/env python3
"""Convert the two trained RoboCasa GRU ensembles to safe NumPy weights."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import torch

MODELS = ("commands_feedback", "actprobe_pretrained")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="Output of the RoboCasa probe training experiment")
    parser.add_argument("output", type=Path, help="Destination checkpoint directory")
    args = parser.parse_args()
    training = json.loads((args.results / "training.json").read_text())
    metrics = json.loads((args.results / "metrics.json").read_text())["results"]
    args.output.mkdir(parents=True, exist_ok=True)
    for name in MODELS:
        states = []
        for run in training["runs"]:
            if run["name"] != name:
                continue
            path = args.results / run["checkpoint"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != run["sha256"]:
                raise ValueError(f"Checkpoint digest differs: {path.name}")
            states.append(torch.load(path, weights_only=True, map_location="cpu")["state_dict"])
        if len(states) != 3:
            raise ValueError(f"Expected three trained members for {name}")
        arrays = {key: np.stack([state[key].numpy() for state in states]) for key in states[0]}
        arrays["threshold"] = np.array([metrics[name]["threshold_logit"]], dtype=np.float64)
        np.savez_compressed(args.output / (name + ".npz"), **arrays)


if __name__ == "__main__":
    main()

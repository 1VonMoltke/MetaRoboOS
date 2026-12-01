"""A selectable CPU failure predictor evaluated between RoboCasa tool calls."""
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
from io import BytesIO
import math

import numpy as np

from .features import (COMMAND_WIDTH, FEEDBACK_WIDTH, MOTION_WIDTH, QUERIES,
                       command_features, feedback_features, motion_features, state_from_observation)

CONTRACT = "metaos.robocasa.rollout-probe/v1"
MODELS = ("commands_feedback", "actprobe_pretrained")
HIDDEN = 24
CONFIG_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "mode": {"enum": ["observe", "early-stop"]},
        "model": {"enum": list(MODELS)},
        "threshold_logit": {"type": "number"},
    },
}


def weights_bytes(name):
    return files(__package__).joinpath("checkpoints", name + ".npz").read_bytes()


def sigmoid(value):
    return 1. / (1. + np.exp(-np.clip(value, -80., 80.)))


@dataclass(frozen=True)
class GRU:
    input_weight: np.ndarray
    hidden_weight: np.ndarray
    input_bias: np.ndarray
    hidden_bias: np.ndarray

    def __call__(self, value, hidden):
        reset_x, update_x, new_x = np.split(self.input_weight @ value + self.input_bias[..., None], 3, axis=1)
        reset_h, update_h, new_h = np.split(self.hidden_weight @ hidden + self.hidden_bias[..., None], 3, axis=1)
        reset, update = sigmoid(reset_x + reset_h), sigmoid(update_x + update_h)
        return (1. - update) * np.tanh(new_x + reset * new_h) + update * hidden


class Ensemble:
    def __init__(self, blob):
        def require(array, shape):
            if array.shape != shape or array.dtype != np.float32 or not np.isfinite(array).all():
                raise ValueError("Invalid RoboCasa rollout probe weights")
            return array

        with np.load(BytesIO(blob), allow_pickle=False) as data:
            self.threshold = float(data["threshold"].item())
            if not np.isfinite(self.threshold):
                raise ValueError("Invalid RoboCasa rollout probe threshold")
            self.tool = self._gru(data, "tool", COMMAND_WIDTH + FEEDBACK_WIDTH, require)
            self.motion = self._gru(data, "motion", MOTION_WIDTH, require)
            self.dense = require(data["head.0.weight"], (3, HIDDEN, 2 * HIDDEN))
            self.dense_bias = require(data["head.0.bias"], (3, HIDDEN))
            self.output = require(data["head.3.weight"], (3, 1, HIDDEN))
            self.output_bias = require(data["head.3.bias"], (3, 1))

    @staticmethod
    def _gru(data, name, width, require):
        return GRU(*(require(data[f"{name}.{key}_l0"], shape) for key, shape in (
            ("weight_ih", (3, 3 * HIDDEN, width)), ("weight_hh", (3, 3 * HIDDEN, HIDDEN)),
            ("bias_ih", (3, 3 * HIDDEN)), ("bias_hh", (3, 3 * HIDDEN)),
        )))

    def score(self, commands, feedback, motion, tool_hidden, motion_hidden):
        tool_input = np.asarray([*commands, *feedback], dtype=np.float32)[None, :, None]
        tool_hidden = self.tool(tool_input, tool_hidden)
        if motion is not None:
            motion_hidden = self.motion(np.asarray(motion, dtype=np.float32)[None, :, None], motion_hidden)
        latent = np.concatenate((tool_hidden, motion_hidden), axis=1)
        dense = self.dense @ latent + self.dense_bias[..., None]
        output = self.output @ (dense * sigmoid(dense)) + self.output_bias[..., None]
        return float(output.astype(float).mean()), tool_hidden, motion_hidden


class Probe:
    def __init__(self, model, *, name, mode, threshold, model_sha256):
        self.model, self.name, self.mode = model, name, mode
        self.threshold, self.model_sha256 = threshold, model_sha256
        self.reset({})

    def reset(self, observation):
        self.initial = self.previous = state_from_observation(observation)
        self.tool_hidden = np.zeros((3, HIDDEN, 1), dtype=np.float32)
        self.motion_hidden = np.zeros_like(self.tool_hidden)
        self.last_tool, self.repeat = None, 0

    def step(self, action, result, *, step, elapsed_s):
        primitive = action["primitive"]
        self.repeat = self.repeat + 1 if self.last_tool == primitive else 1
        self.last_tool = primitive
        commands = command_features(action, self.repeat, step)
        state = state_from_observation(result) if primitive not in QUERIES else None
        motion = None
        if self.initial is None:
            return None
        if state is not None:
            motion = motion_features(state, self.initial, self.previous)
        feedback = feedback_features(result, elapsed_s, state, self.previous)
        logit, self.tool_hidden, self.motion_hidden = self.model.score(
            commands, feedback, motion, self.tool_hidden, self.motion_hidden)
        if state is not None:
            self.previous = state
        return {
            "model": self.name, "weights_sha256": self.model_sha256, "mode": self.mode,
            "step": step, "failure_logit": logit, "threshold_logit": self.threshold,
            # Avoid crossing the calibrated boundary from float32 backend rounding.
            "would_stop": step >= 2 and logit > self.threshold + 1e-6,
        }


def provider():
    from metaos_harness import Descriptor, Provider

    class RolloutProbeProvider(Provider):
        def plan(self, config):
            config = {"mode": "observe", "model": "commands_feedback", **config}
            plan = super().plan(config)
            if "threshold_logit" in config and not math.isfinite(config["threshold_logit"]):
                raise ValueError("Threshold must be finite")
            plan["weights_sha256"] = sha256(weights_bytes(config["model"])).hexdigest()
            return plan

    def open_probe(config, bindings, runtime):
        blob = weights_bytes(config["model"])
        model = Ensemble(blob)
        return Probe(model, name=config["model"], mode=config["mode"],
                     threshold=config.get("threshold_logit", model.threshold),
                     model_sha256=sha256(blob).hexdigest())

    return RolloutProbeProvider(Descriptor(
        "rollout_probe.robocasa_gru", "0.1.0", CONTRACT, config_schema=CONFIG_SCHEMA,
        semantics={"benchmark": "robocasa365", "features": "tool-execution/v1"},
        implementation_distributions=("numpy",),
    ), open_probe)

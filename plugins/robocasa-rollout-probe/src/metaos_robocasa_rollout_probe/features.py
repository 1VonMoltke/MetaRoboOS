"""Causal RoboCasa tool and motion features used by the trained ensembles."""
import math

import numpy as np

TOOLS = (
    "view_env_state", "back_project_batch", "query_world_map", "move_to",
    "move_delta", "move_base", "navigate_to", "rldx_skill", "rldx_arm",
    "rotate_pitch", "set_gripper", "scripted_grasp", "release", "other",
)
QUERIES = frozenset(TOOLS[:3])
SCALARS = (
    "gripper", "step_clip", "tol", "max_steps", "steps", "n", "target_pitch",
    "lateral", "forward", "turn", "approach_z", "grasp_z_offset", "base_clip",
    "n_action_steps", "force_reset",
)
VECTORS = {"xyz": 3, "dxyz": 3, "xy": 2, "face_xy": 2}
COMMAND_WIDTH = len(TOOLS) + 3 + sum(VECTORS.values()) + len(VECTORS) + 2 * len(SCALARS)
FEEDBACK_WIDTH = 7
MOTION_WIDTH = 4


def is_number(value):
    return type(value) in (int, float, bool) and math.isfinite(value)


def fixed_vector(value, width):
    if isinstance(value, list) and len(value) == width and all(map(is_number, value)):
        return value
    return [0] * width


def command_features(action, repeat, step):
    primitive = action["primitive"]
    tool = primitive if primitive in TOOLS else "other"
    pixels = action.get("pixels")
    vectors = [fixed_vector(action.get(key), width) for key, width in VECTORS.items()]
    scalars = [action.get(key) for key in SCALARS]
    return [
        *[int(tool == candidate) for candidate in TOOLS],
        math.asinh(repeat), math.asinh(step), math.asinh(len(pixels) if isinstance(pixels, list) else 0),
        *[math.asinh(value) for vector in vectors for value in vector],
        *[int(isinstance(action.get(key), list)) for key in VECTORS],
        *[math.asinh(value) if is_number(value) else 0 for value in scalars],
        *[int(is_number(value)) for value in scalars],
    ]


def state_from_observation(observation):
    state = observation.get("state")
    if not isinstance(state, dict):
        return None
    fields = {"robot0_eef_pos": 3, "robot0_gripper_qpos": 2, "robot0_eef_quat": 4}
    arrays = []
    for key, width in fields.items():
        value = state.get(key)
        if not isinstance(value, list) or len(value) != width or not all(map(is_number, value)):
            return None
        arrays.append(np.asarray(value, dtype=float))
    return arrays


def motion_features(state, initial, previous):
    z, grip = state[0][2], state[1].mean()
    return np.arcsinh([
        (z - previous[0][2]) / .02, (z - initial[0][2]) / .02,
        (grip - previous[1].mean()) / .01, (grip - initial[1].mean()) / .01,
    ])


def feedback_features(result, elapsed_s, state, previous):
    log = result.get("log")
    detail = log.get("result") if isinstance(log, dict) else None
    detail = detail if isinstance(detail, dict) else {}
    displacement = grip = angle = 0.
    if state is not None:
        displacement = np.linalg.norm(state[0] - previous[0])
        grip = np.linalg.norm(state[1] - previous[1])
        norm = np.linalg.norm(state[2]) * np.linalg.norm(previous[2])
        if norm > 0:
            angle = 2 * np.arccos(np.clip(abs(state[2] @ previous[2]) / norm, 0, 1))
    return [
        int(state is not None), int(bool(result.get("error"))),
        int(result.get("ok") is False or detail.get("ok") is False),
        math.asinh(max(0., elapsed_s)), math.asinh(displacement / .02),
        math.asinh(grip / .01), math.asinh(angle / .25),
    ]

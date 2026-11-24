"""Run with the separately patched RoboRSI wheel; no model/GPU requests."""

import unittest
from pathlib import Path

from pydantic_ai import Tool, UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from roborsi.runtime.config import RuntimeConfig, SubAgentConfig
from roborsi.runtime.factory import build_runtime_agent


@unittest.skipUnless("tool_retries" in RuntimeConfig.__dataclass_fields__,
                     "Requires the wheel built by scripts/patch_roborsi_tool_retries.py")
class ToolRetryTests(unittest.TestCase):
    def make_agent(self, retries, bad_calls):
        self.calls, self.executions, self.feedback = 0, [], []

        def roborsi_action(primitive: str) -> str:
            """Execute one explicitly validated action."""
            self.executions.append(primitive)
            return "done"

        def model(messages, info):
            self.calls += 1
            self.feedback.extend(part.content for msg in messages for part in msg.parts
                                 if isinstance(part, (RetryPromptPart, ToolReturnPart)))
            if self.calls <= bad_calls:
                return ModelResponse([ToolCallPart("robosi_action", {"primitive": "view_env_state"})])
            if not self.executions:
                return ModelResponse([ToolCallPart("roborsi_action", {"primitive": "view_env_state"})])
            return ModelResponse([TextPart("finished")])

        return build_runtime_agent(model=FunctionModel(model), system_prompt="Use the registered tools.",
            tools=[Tool(roborsi_action)], max_tokens=100, capabilities=[],
            runtime=RuntimeConfig(tool_retries=retries))

    def test_unknown_names_are_returned_to_model_then_corrected(self):
        agent = self.make_agent(3, 2)
        result = agent.run_sync("inspect")
        self.assertEqual(result.output, "finished")
        self.assertEqual(self.executions, ["view_env_state"])
        self.assertTrue(any("roborsi_action" in str(x) for x in self.feedback))

    def test_repeated_unknown_names_stop_without_executing_any_action(self):
        agent = self.make_agent(3, 10)
        with self.assertRaises(UnexpectedModelBehavior):
            agent.run_sync("inspect")
        self.assertEqual(self.calls, 4)
        self.assertEqual(self.executions, [])

    def test_original_default_remains_one(self):
        self.assertEqual(RuntimeConfig().tool_retries, 1)
        self.assertEqual(SubAgentConfig(instructions="test").tool_retries, 1)
        agent = self.make_agent(1, 2)
        with self.assertRaises(UnexpectedModelBehavior):
            agent.run_sync("inspect")
        self.assertEqual(self.executions, [])

    def test_configuration_loader_and_validation(self):
        config = RuntimeConfig.from_dict({"tool_retries": 3}, base_dir=Path.cwd())
        self.assertEqual(config.tool_retries, 3)
        for invalid in (-1, True, 1.5, "3"):
            with self.assertRaises(ValueError):
                RuntimeConfig(tool_retries=invalid)


if __name__ == "__main__":
    unittest.main()

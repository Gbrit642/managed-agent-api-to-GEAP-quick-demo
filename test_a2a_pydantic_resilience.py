import unittest
from pydantic import BaseModel
from typing import Union, List, Optional, Dict, Any, Literal

class TextPart(BaseModel):
    text: str
    type: Optional[str] = "text"

class A2AMessage(BaseModel):
    messageId: str
    role: Literal["agent", "user"]
    parts: List[TextPart]
    contextId: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

class TaskStatus(BaseModel):
    state: str
    message: Optional[str] = None

class A2ATask(BaseModel):
    id: str
    contextId: str
    status: TaskStatus
    result: Optional[A2AMessage] = None

class SendMessageSuccessResponse(BaseModel):
    jsonrpc: str = "2.0"
    id: Union[str, int]
    result: Union[A2AMessage, A2ATask]


class TestA2APydanticResilience(unittest.TestCase):
    def test_standard_message_result_payload(self):
        """Verifies that the standard A2A Message payload passes Pydantic SendMessageSuccessResponse validation."""
        payload = {
            "jsonrpc": "2.0",
            "id": "req-101",
            "result": {
                "messageId": "msg-turn-12345",
                "role": "agent",
                "parts": [
                    {
                        "type": "text",
                        "text": "Hello! I am ready to translate."
                    }
                ],
                "contextId": "default-session",
                "metadata": {
                    "interaction_id": "turn-12345",
                    "agent": "projects/123456789012/locations/global/agents/english-to-spanish-translator",
                    "session_id": "default-session"
                }
            }
        }
        validated = SendMessageSuccessResponse.model_validate(payload)
        self.assertEqual(validated.id, "req-101")
        self.assertEqual(validated.result.role, "agent")
        self.assertEqual(len(validated.result.parts), 1)
        self.assertEqual(validated.result.parts[0].text, "Hello! I am ready to translate.")

    def test_fallback_empty_output_payload(self):
        """Verifies that even if turn output is fallback text, it passes Pydantic validation."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "messageId": "msg-fallback-uuid",
                "role": "agent",
                "parts": [
                    {
                        "type": "text",
                        "text": "Task processing completed in stateful /workspace."
                    }
                ],
                "contextId": "session-xyz",
                "metadata": {
                    "interaction_id": "fallback-uuid"
                }
            }
        }
        validated = SendMessageSuccessResponse.model_validate(payload)
        self.assertEqual(validated.result.messageId, "msg-fallback-uuid")
        self.assertEqual(validated.result.parts[0].type, "text")

    def test_extract_user_prompt_from_parts(self):
        """Verifies that user prompts are correctly extracted from message['parts'][0]['text'] in A2A v0.3.0 requests."""
        data = {
            "jsonrpc": "2.0",
            "id": "1",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [
                        {
                            "type": "text",
                            "text": "here is the text to translate ' Hi I'm a grown man'"
                        }
                    ]
                }
            }
        }
        params = data.get("params", data)
        message = params.get("message", data.get("message", {}))
        user_prompt = ""
        parts = message.get("parts", []) if isinstance(message, dict) else []
        if isinstance(parts, list):
            for p in parts:
                if isinstance(p, dict):
                    user_prompt += str(p.get("text", "") or p.get("content", ""))
                elif isinstance(p, str):
                    user_prompt += p
        if not user_prompt and isinstance(message, dict):
            user_prompt = message.get("text") or message.get("content", "")
        if not user_prompt and isinstance(message, str):
            user_prompt = message
        if not user_prompt:
            user_prompt = "Hello"

        self.assertEqual(user_prompt, "here is the text to translate ' Hi I'm a grown man'")


if __name__ == "__main__":
    unittest.main()

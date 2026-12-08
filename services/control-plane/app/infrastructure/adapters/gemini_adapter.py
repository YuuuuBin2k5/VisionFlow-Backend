from __future__ import annotations

import json
from typing import Tuple

from app.application.ports.creative_planning_provider import CreativePlanningProvider


class GeminiCreativePlanningAdapter(CreativePlanningProvider):
    def __init__(self, request_timeout_seconds: int = 30) -> None:
        if isinstance(request_timeout_seconds, bool) or not 1 <= request_timeout_seconds <= 30:
            raise ValueError('Creative provider timeout must be 1..30 seconds')
        self._timeout = request_timeout_seconds

    def generate_proposal(self, *, prompt: str, history: list[dict[str, str]], creation_spec: dict,
                          planner_prompt_template: str, director_prompt_template: str,
                          provider_credential_secret: str, model_name: str | None = None) -> Tuple[str, dict]:
        from production.provider_routing import gemini_model
        return self._try_model(model=model_name or gemini_model('creative_planning'), prompt=prompt,
            history=history, creation_spec=creation_spec, planner_prompt_template=planner_prompt_template,
            director_prompt_template=director_prompt_template, provider_credential_secret=provider_credential_secret)

    def _try_model(
        self,
        *,
        model: str,
        prompt: str,
        history: list[dict[str, str]],
        creation_spec: dict,
        planner_prompt_template: str,
        director_prompt_template: str,
        provider_credential_secret: str,
    ) -> Tuple[str, dict]:
        """Try a single model - raises on any error"""
        # Build System Instruction
        expected_dur = int(creation_spec.get('duration_seconds') or 45)
        target_words = int(expected_dur * 2.4)
        max_words = int(expected_dur * 2.7)
        min_words = max(20, int(expected_dur * 1.8))
        system_instruction = (
            f"You are VisionFlow Creative AI. Your task is to act as a Video Scene Planner and a Visual Art Director "
            f"to generate vertical short-form video script proposals.\n\n"
            f"--- Planner Rules ---\n{planner_prompt_template}\n\n"
            f"--- Visual Art Director Rules ---\n{director_prompt_template}\n\n"
            f"--- Video Specifications (Canonical Creation Spec) ---\n"
            f"Title: {creation_spec.get('title')}\n"
            f"Brief/Premise: {creation_spec.get('brief')}\n"
            f"Format Profile: {creation_spec.get('format_profile')}\n"
            f"Language: {creation_spec.get('language')}\n"
            f"Voice Actor Preset: {creation_spec.get('voice')}\n"
            f"Caption Subtitle Preset: {creation_spec.get('caption_preset')}\n"
            f"Visual Preset Theme: {creation_spec.get('visual_preset')}\n"
            f"Expected Duration: {expected_dur} seconds\n"
            f"CRITICAL PACING RULE: The total narrator script word count MUST be approximately {target_words} words (strictly between {min_words} and {max_words} words) "
            f"to speak naturally within the requested {expected_dur} seconds. DO NOT write an excessively long script exceeding {max_words} words!\n"
        )

        # Map history to Gemini content parts
        contents = []
        for turn in history:
            role = "user" if turn["actor"] == "user" else "model"
            contents.append({
                "role": role,
                "parts": [{"text": turn["content"]}]
            })

        # Append new user prompt
        contents.append({
            "role": "user",
            "parts": [{"text": prompt}]
        })

        # Structured Output JSON Schema Definition
        json_schema = {
            "type": "OBJECT",
            "properties": {
                "assistant_message": {
                    "type": "STRING",
                    "description": "Conversation message to display to the user explaining the creative plan or choices."
                },
                "title": {
                    "type": "STRING",
                    "description": "Title of the short video proposal."
                },
                "brief": {
                    "type": "STRING",
                    "description": "A summarized premise of the short video."
                },
                "script": {
                    "type": "STRING",
                    "description": "The complete full narrator reading text script of the short video."
                },
                "scenes": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "narration": {
                                "type": "STRING",
                                "description": "The exact voiceover text or background music description for this scene."
                            },
                            "visual_prompt": {
                                "type": "STRING",
                                "description": "Detailed visual art director details, description of characters, actions, camera angles, lighting, and preset theme."
                            },
                            "duration_seconds": {
                                "type": "INTEGER",
                                "description": "Length of this scene in seconds (minimum 3, maximum 20)."
                            },
                            "transition": {
                                "type": "STRING",
                                "description": "Transition effect: cut, fade, dissolve, zoom_in, zoom_out."
                            },
                            "caption": {
                                "type": "STRING",
                                "description": "On-screen subtitle text overlay caption for this scene."
                            }
                        },
                        "required": ["narration", "visual_prompt", "duration_seconds", "transition", "caption"]
                    }
                }
            },
            "required": ["assistant_message", "title", "brief", "script", "scenes"]
        }

        # The SDK countTokens Developer API cannot account for steering config.
        # Put the full instructions/schema/history in the same counted contents;
        # strict business validation remains in the owning session service.
        request_text = 'Return exactly one JSON object matching the required schema.\n' + json.dumps({
            'instructions': system_instruction, 'history_and_request': contents,
            'required_output_schema': json_schema}, ensure_ascii=False)
        from production.provider_routing import create_gemini_client, gemini_generation_config
        from production.spend_policy import BudgetGateError
        client = create_gemini_client(provider_credential_secret, timeout_ms=self._timeout * 1000)
        try:
            response = client.models.generate_content(model=model, contents=request_text,
                config=gemini_generation_config('creative_planning', model))
            structured = json.loads(response.text)
            if not isinstance(structured, dict) or not isinstance(structured.get('scenes'), list):
                raise GeminiResponseError('Creative provider returned an invalid proposal shape')
            return structured.get('assistant_message', ''), {key: structured.get(key, '' if key != 'scenes' else [])
                for key in ('title', 'brief', 'script', 'scenes')}
        except BudgetGateError:
            raise
        except GeminiResponseError:
            raise
        except (json.JSONDecodeError, TypeError, AttributeError):
            raise GeminiResponseError('Creative provider returned invalid JSON') from None
        except Exception as error:
            code = getattr(error, 'code', None)
            if code == 429:
                raise GeminiRateLimitError('Creative provider rate limited; reconcile before retry') from None
            if code in (401, 403):
                raise GeminiAuthError('Creative provider credential was rejected') from None
            if code in (400, 404):
                raise GeminiBadRequestError('Creative provider model or request unsupported') from None
            raise GeminiServerError('Creative provider outcome unavailable; reconcile before retry') from None
        finally:
            client.close()

class GeminiRateLimitError(Exception):
    pass

class GeminiBadRequestError(Exception):
    pass

class GeminiAuthError(Exception):
    pass

class GeminiServerError(Exception):
    pass

class GeminiTimeoutError(Exception):
    pass

class GeminiConnectionError(Exception):
    pass

class GeminiResponseError(Exception):
    pass

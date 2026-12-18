import json
from dataclasses import dataclass
from os import environ
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pydantic import Field

from eduweave.agent_contracts import Contract


class ModelUnavailable(RuntimeError):
    pass


class ModelRateLimited(ModelUnavailable):
    pass


class ModelRefused(RuntimeError):
    pass


class ModelTimeout(TimeoutError):
    pass


class TokenUsage(Contract):
    prompt_tokens: int = Field(ge=0, strict=True)
    completion_tokens: int = Field(ge=0, strict=True)


@dataclass(frozen=True)
class ModelReply:
    content: str
    model: str
    usage: TokenUsage | None = None


class Model(Protocol):
    mode: str

    def complete(self, task: str, messages: list[dict], timeout: float) -> ModelReply: ...


@dataclass(frozen=True)
class ChatModel:
    url: str
    model: str
    api_key: str = ""
    mode = "live"

    def complete(self, task, messages, timeout):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = Request(
            self.url,
            headers=headers,
            data=json.dumps(
                {
                    "model": self.model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                }
            ).encode(),
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read(256 * 1024))
            choice = payload["choices"][0]
            message = choice["message"]
            if message.get("refusal") or choice.get("finish_reason") == "content_filter":
                raise ModelRefused("Provider refused the request")
            content = message.get("content")
            if not isinstance(content, str):
                content = ""
            usage = payload.get("usage") or {}
            metrics = None
            if all(
                type(usage.get(key)) is int and usage[key] >= 0
                for key in ("prompt_tokens", "completion_tokens")
            ):
                metrics = TokenUsage(
                    prompt_tokens=usage["prompt_tokens"],
                    completion_tokens=usage["completion_tokens"],
                )
            return ModelReply(content, payload.get("model") or self.model, metrics)
        except TimeoutError as error:
            raise ModelTimeout("Model call timed out") from error
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            if isinstance(error, HTTPError) and error.code == 429:
                error.close()
                raise ModelRateLimited("Model rate limit reached") from None
            if isinstance(getattr(error, "reason", None), TimeoutError):
                raise ModelTimeout("Model call timed out") from error
            raise ModelUnavailable("Model response unavailable") from error


class FakeModel:
    mode = "fake"

    def complete(self, task, messages, timeout):
        inputs = json.loads(messages[1]["content"])["input"]
        if task == "evaluation.practice":
            payload = {
                "result": {
                    "explanation": inputs["rubric"],
                    "suggestion": (
                        "试着用另一个例子说明这条规则。"
                        if inputs["correct"]
                        else "重读题目出处，并说明所选答案与正确选项的差异。"
                    ),
                    "chunk_ids": inputs["chunk_ids"],
                }
            }
            return ModelReply(json.dumps(payload), "edu-fake-v1")
        if len(messages) == 2:
            query = inputs.get("question") or inputs["objective"]
            if task == "learning.answer" and inputs.get("history"):
                query = query[:700] + " " + inputs["history"][-1]["question"][:299]
            payload = {"tool_calls": [{"name": "search", "arguments": {"query": query[:1000]}}]}
        else:
            data = json.loads(messages[-1]["content"])
            hits = data.get("tool_results", [{}])[0].get("data", [])
            result = self.result(task, inputs, hits)
            payload = {"result": result}
        return ModelReply(json.dumps(payload), "edu-fake-v1")

    def result(self, task, inputs, hits):
        if task == "learning.answer":
            best = max(hits, key=lambda hit: hit["keyword_matches"], default=None)
            if not best or best["keyword_matches"] < 3:
                return {"status": "insufficient", "answer": "", "chunk_ids": []}
            return {"status": "answered", "answer": best["text"], "chunk_ids": [best["chunk_id"]]}
        if task == "evaluation.review":
            draft = inputs["draft"]
            if draft["status"] == "insufficient" or not hits:
                return {"verdict": "insufficient", "issues": []}
            issues = [
                {
                    "dimension": "evidence",
                    "severity": "required",
                    "section_id": section["id"],
                    "issue": "The section has no source reference.",
                    "requested_change": "Attach a supporting excerpt.",
                    "chunk_ids": [],
                }
                for section in draft["sections"]
                if not section["chunk_ids"]
            ]
            return {"verdict": "revise" if issues else "pass", "issues": issues}
        if not hits:
            return {"status": "insufficient", "sections": [], "concepts": []}
        if task == "teaching.revise":
            targets = set(inputs["target_section_ids"])
            draft = inputs["draft"]
            case = inputs.get("case")
            for section in draft["sections"]:
                if section["id"] in targets:
                    if case:
                        question = case["question"]
                        right = question["options"][question["correct_index"]][:300]
                        wrong = question["options"][case["distractor_index"]][:300]
                        section["example"] = (
                            f"对比例题。{question['question'][:500]}\n"
                            f"比较「{right}」与「{wrong}」。{question['explanation'][:1200]}"
                        )
                        continue
                    section.update(example=hits[0]["text"], chunk_ids=[hits[0]["chunk_id"]])
            return draft
        refs = [hits[0]["chunk_id"]]
        return {
            "status": "draft",
            "sections": [
                {
                    "id": "section-1",
                    "title": "Source walkthrough",
                    "objectives": [inputs["objective"]],
                    "outline": "Identify the rule in the excerpt, then apply it to the example.",
                    "example": hits[0]["text"],
                    "chunk_ids": refs,
                    "practices": [
                        {
                            "question": "Which statement is provided by the source excerpt?",
                            "options": [
                                hits[0]["text"],
                                "The source supplies no teaching example.",
                            ],
                            "correct_index": 0,
                            "explanation": "The first option quotes the source.",
                            "chunk_ids": refs,
                        }
                    ],
                }
            ],
            "concepts": [{"name": "Source rule", "section_id": "section-1", "chunk_ids": refs}],
        }


def configured_model() -> Model:
    model, url = environ.get("AGENT_MODEL"), environ.get("AGENT_URL")
    if model and url:
        return ChatModel(url, model, environ.get("AGENT_API_KEY", ""))
    if model or url:
        raise ModelUnavailable("Set both AGENT_MODEL and AGENT_URL for a live call")
    return FakeModel()

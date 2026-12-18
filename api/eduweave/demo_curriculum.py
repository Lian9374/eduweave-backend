import json

from eduweave.agent_models import FakeModel, ModelReply

DEPLOYMENT = "deployment"
TRANSACTIONS = "transactions"
CONSISTENCY = "consistency"

LESSONS = (
    (
        DEPLOYMENT,
        "部署与数据边界",
        "独立部署",
        "deployment physical database data ownership",
        "独立部署是否必须使用独立的物理数据库？",
        ["部署边界和数据所有权分别判断", "独立部署必然要求独立物理数据库"],
        "两个服务可以独立发布并暂时共享数据库。拆分数据库需要另外明确数据所有权和写入边界。",
    ),
    (
        TRANSACTIONS,
        "本地事务与回滚",
        "本地事务",
        "atomic local database transaction commit rollback",
        "同一事务中第二次写入失败，如何处理第一次写入？",
        ["回滚第一次写入", "无条件保留第一次写入"],
        "本地事务把两次写入作为原子单元。第二次失败时，两次写入可一起回滚。",
    ),
    (
        CONSISTENCY,
        "跨服务一致性案例",
        "数据一致性",
        "coordination service boundaries compensation consistency",
        "订单服务已提交，库存服务写入失败，接下来可以怎么做？",
        ["按业务规则重试或补偿", "一个本地事务会自动回滚两个服务"],
        "服务分别提交时，需要显式的失败处理。例如重试库存写入或补偿已完成的订单步骤。",
    ),
)


class ArchitectureFixture(FakeModel):
    """An authored demo lesson with evidence resolved by the normal search tool."""

    def complete(self, task, messages, timeout):
        if task != "teaching.generate":
            return super().complete(task, messages, timeout)
        if len(messages) == 2:
            return self.reply(
                tool_calls=[
                    {"name": "search", "arguments": {"query": lesson[3]}} for lesson in LESSONS
                ]
            )
        searches = json.loads(messages[-1]["content"]).get("tool_results", [])
        if len(searches) != len(LESSONS):
            return self.reply(result={"status": "insufficient", "sections": [], "concepts": []})
        sections, concepts = [], []
        for lesson, result in zip(LESSONS, searches, strict=True):
            key, title, concept, _, question, options, explanation = lesson
            hits = result.get("data", [])
            if not hits or hits[0]["keyword_matches"] < 2:
                return self.reply(result={"status": "insufficient", "sections": [], "concepts": []})
            chunk_ids = [hits[0]["chunk_id"]]
            sections.append(
                {
                    "id": key,
                    "title": title,
                    "objectives": [f"能解释{concept}的适用边界。"],
                    "outline": f"结合教材出处，讨论{concept}的判断依据。",
                    "example": explanation,
                    "chunk_ids": chunk_ids,
                    "practices": [
                        {
                            "question": question,
                            "options": options,
                            "correct_index": 0,
                            "explanation": explanation,
                            "chunk_ids": chunk_ids,
                        }
                    ],
                }
            )
            concepts.append({"name": concept, "section_id": key, "chunk_ids": chunk_ids})
        return self.reply(result={"status": "draft", "sections": sections, "concepts": concepts})

    @staticmethod
    def reply(**payload):
        return ModelReply(json.dumps(payload), "edu-fake-v1")

from collections import defaultdict

from sqlalchemy import select

from eduweave.agent_contracts import CourseQualityReport, QualityItem
from eduweave.practice_models import learning_events, submissions, tasks
from eduweave.practice_service import question_in

MIN_SAMPLE = 3
MIN_DISTRACTOR = 2


def evaluate(conn, publication, snapshot):
    """Select repeated distractor choices using the frozen question and observed counts."""
    candidates = []
    for question in snapshot.facts.questions:
        source = question_in(publication, question.section_id, question.question_index)
        if question.submitted < MIN_SAMPLE:
            continue
        wrong_options = [
            index for index in range(len(source["options"])) if index != source["correct_index"]
        ]
        distractor = max(wrong_options, key=lambda index: question.option_counts[index])
        if question.option_counts[distractor] >= MIN_DISTRACTOR:
            candidates.append((question, source, distractor))
    candidates.sort(key=lambda item: -item[0].option_counts[item[2]])
    candidates = candidates[:10]
    citations = {source["chunk_id"]: source for source in publication["evidence"]}

    event_ids = {event_id for question, _, _ in candidates for event_id in question.evidence_ids}
    samples = {}
    if event_ids:
        rows = conn.execute(
            select(
                learning_events.c.id.label("event_id"),
                submissions.c.selected_index,
                submissions.c.correct,
                submissions.c.submitted_at,
            )
            .join(submissions, learning_events.c.submission_id == submissions.c.id)
            .join(tasks, tasks.c.id == submissions.c.task_id)
            .where(
                tasks.c.course_id == snapshot.course_id,
                tasks.c.version_number == snapshot.course_version_number,
                learning_events.c.id.in_(event_ids),
            )
        ).mappings()
        samples = {row.event_id: dict(row) for row in rows}

    concepts = defaultdict(list)
    for concept in publication["draft"]["concepts"]:
        concepts[concept["section_id"]].append(concept)
    items = []
    for question, source, distractor in candidates:
        ids = source["chunk_ids"]
        related = [
            item["name"]
            for item in concepts[question.section_id]
            if set(ids).intersection(item["chunk_ids"])
        ]
        wrong = question.options[distractor]
        right = question.options[source["correct_index"]]
        count = question.option_counts[distractor]
        items.append(
            QualityItem(
                number=len(items) + 1,
                question=question,
                correct_index=source["correct_index"],
                distractor_index=distractor,
                concepts=related,
                observation=f"{question.submitted} 人作答，{count} 人选择「{wrong[:300]}」。",
                requested_change=(
                    f"在该章节增加一个对比例题，说明「{right[:300]}」成立的条件，"
                    f"并解释「{wrong[:300]}」为什么不成立。"
                ),
                sources=[citations[key] for key in ids],
                samples=[samples[event_id] for event_id in question.evidence_ids],
            )
        )

    enough = any(question.submitted >= MIN_SAMPLE for question in snapshot.facts.questions)
    return CourseQualityReport(
        snapshot=snapshot,
        status="ready" if enough else "insufficient",
        limitation=(
            "统计范围限于所选课版和时间窗。每生每题取窗内最后一次有效提交。"
            "单题至少 3 人提交且至少 2 人选择同一错误选项才形成建议。观察结果限于本样本。"
            if enough
            else "观察不足。所选课版与时间窗内，没有一道题达到 3 名有效作答者。"
        ),
        items=items,
    )

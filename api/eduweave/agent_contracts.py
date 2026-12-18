from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
ChunkId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[1-9][0-9]{0,9}:[1-9][0-9]{0,9}$",
        max_length=80,
    ),
]


class Evidence(Contract):
    chunk_ids: list[ChunkId] = Field(max_length=5)


class Practice(Evidence):
    question: Text
    options: list[Text] = Field(min_length=2, max_length=5)
    correct_index: int = Field(ge=0, strict=True)
    explanation: Text

    @model_validator(mode="after")
    def valid_answer(self):
        if self.correct_index >= len(self.options) or len(set(self.options)) != len(self.options):
            raise ValueError("Choose an existing, unique answer option")
        return self


class Section(Evidence):
    id: Key
    title: Text
    objectives: list[Text] = Field(min_length=1, max_length=5)
    outline: Text
    example: Text
    practices: list[Practice] = Field(max_length=4)


class ConceptCandidate(Evidence):
    name: Text
    section_id: Key


class CourseDraft(Contract):
    status: Literal["draft", "insufficient"]
    sections: list[Section] = Field(max_length=8)
    concepts: list[ConceptCandidate] = Field(max_length=24)

    @model_validator(mode="after")
    def consistent_draft(self):
        ids = {section.id for section in self.sections}
        if self.status == "insufficient":
            if self.sections or self.concepts:
                raise ValueError("Insufficient drafts must be empty")
        elif not self.sections or len(ids) != len(self.sections):
            raise ValueError("Draft sections must exist and have unique IDs")
        if any(concept.section_id not in ids for concept in self.concepts):
            raise ValueError("Concept must belong to a draft section")
        return self


class TeachingTask(Contract):
    objective: Text


class ReviewIssue(Evidence):
    dimension: Literal["objective", "evidence", "sequence"]
    severity: Literal["required", "suggestion"]
    section_id: Key
    issue: Text
    requested_change: Text


class ContentReview(Contract):
    verdict: Literal["pass", "revise", "insufficient"]
    issues: list[ReviewIssue] = Field(max_length=20)

    @model_validator(mode="after")
    def consistent_verdict(self):
        required = any(issue.severity == "required" for issue in self.issues)
        if self.verdict == "pass" and required or self.verdict == "revise" and not required:
            raise ValueError("Verdict must agree with required issues")
        return self


class ReviewTask(TeachingTask):
    draft: CourseDraft
    focus: ReviewIssue | None = None


class RevisionCase(Contract):
    question: Practice
    distractor_index: int = Field(ge=0)


class RevisionTask(ReviewTask):
    target_section_ids: list[Key] = Field(min_length=1, max_length=8)
    review: ContentReview
    case: RevisionCase | None = None

    @model_validator(mode="after")
    def valid_revision_scope(self):
        ids = {s.id for s in self.draft.sections}
        if len(set(self.target_section_ids)) != len(self.target_section_ids):
            raise ValueError("Revision targets must be unique")
        if not set(self.target_section_ids) <= ids:
            raise ValueError("Revision targets must be existing sections")
        if not {issue.section_id for issue in self.review.issues} <= ids:
            raise ValueError("Review issues must refer to existing sections")
        return self


TutorQuestion = Annotated[Text, StringConstraints(max_length=1000)]


class TutorExchange(Contract):
    question: str = Field(max_length=1000)
    answer: str = Field(max_length=1200)


class TutorTask(Contract):
    question: TutorQuestion
    history: list[TutorExchange] = Field(default_factory=list, max_length=4)


class TutorDraft(Evidence):
    status: Literal["answered", "insufficient"]
    answer: str = Field(max_length=6000)


class Citation(Contract):
    chunk_id: ChunkId
    version_id: UUID
    version: int = Field(ge=1)
    filename: str
    page: int = Field(ge=1)
    quote: str
    url: str


class TutorAnswer(Contract):
    status: Literal["answered", "insufficient"]
    answer: str
    sources: list[Citation] = Field(max_length=5)


class ProgressTask(Contract):
    window_start: datetime
    window_end: datetime
    course_version_number: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def valid_window(self):
        if (
            self.window_start.utcoffset() is None
            or self.window_end.utcoffset() is None
            or self.window_start >= self.window_end
        ):
            raise ValueError("Provide a nonempty half-open window with explicit timezone")
        return self


class QuestionProgress(Contract):
    section_id: str
    question_index: int
    question: str
    options: list[str]
    option_counts: list[int]
    assigned: int
    submitted: int
    incorrect: int
    evidence_ids: list[UUID]


class ConceptProgress(Contract):
    section_id: str
    name: str
    submitted: int
    incorrect: int
    evidence_ids: list[UUID]


class ProgressFacts(Contract):
    assigned: int = Field(ge=0)
    submitted: int = Field(ge=0)
    incorrect: int = Field(ge=0)
    attempt_rule: Literal["last_valid_in_window"]
    evidence_ids: list[UUID]
    completed: int = Field(default=0, ge=0)
    incomplete: int = Field(default=0, ge=0)
    questions: list[QuestionProgress] = Field(default_factory=list)
    weak_concepts: list[ConceptProgress] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_counts(self):
        if not self.incorrect <= self.submitted <= self.assigned:
            raise ValueError("Counts must satisfy incorrect <= submitted <= assigned")
        return self


class ProgressSnapshot(ProgressTask):
    course_id: UUID
    course_version_id: UUID | None
    status: Literal["ready", "pending_integration"]
    facts: ProgressFacts | None

    @model_validator(mode="after")
    def consistent_snapshot(self):
        if self.status == "ready" and (self.facts is None or self.course_version_id is None):
            raise ValueError("Ready snapshots require facts and a course version")
        if self.status == "pending_integration" and self.facts is not None:
            raise ValueError("Pending statistics cannot contain facts")
        return self


class LearningAttempt(Contract):
    task_id: UUID
    section_id: str
    question_index: int
    selected_index: int
    correct: bool
    submitted_at: datetime
    event_id: UUID


class LearningAssignment(Contract):
    task_id: UUID
    section_id: str
    question_index: int


class LearningContext(ProgressTask):
    course_id: UUID
    course_version_id: UUID
    student_id: UUID
    graph_revision: int | None
    material_version_ids: list[UUID]
    attempts: list[LearningAttempt]
    pending_tasks: list[LearningAssignment] = Field(default_factory=list)


class NextLearningAction(Evidence):
    recommendation: Text
    rationale: Text
    graph_revision: int | None = Field(ge=1)


class PracticeFeedback(Evidence):
    explanation: Text
    suggestion: Text


class PracticeEvaluationTask(Evidence):
    question: Text
    selected_option: Text
    correct_option: Text
    correct: bool
    rubric: Text


class QualitySample(Contract):
    event_id: UUID
    selected_index: int
    correct: bool
    submitted_at: datetime


class QualityItem(Contract):
    number: int = Field(ge=1)
    question: QuestionProgress
    correct_index: int = Field(ge=0)
    distractor_index: int = Field(ge=0)
    concepts: list[str]
    observation: Text
    requested_change: Text
    sources: list[Citation] = Field(min_length=1, max_length=5)
    samples: list[QualitySample]


class CourseQualityReport(Contract):
    snapshot: ProgressSnapshot
    status: Literal["ready", "insufficient"]
    limitation: Text
    policy_version: Literal["evaluation.quality/v1"] = "evaluation.quality/v1"
    items: list[QualityItem] = Field(max_length=10)


class ChapterPatch(Contract):
    report_id: UUID
    item_number: int
    base_version: int
    base_version_id: UUID
    question_index: int
    concepts: list[str]
    before: Section
    after: Section
    sources: list[Citation]

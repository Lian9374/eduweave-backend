from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from eduweave.auth import CurrentUser, get_current_user, same_origin_write
from eduweave.course_models import course_changes, course_members, courses
from eduweave.course_permissions import (
    lock_managed_course,
    require_course_access,
    visible_courses,
)
from eduweave.identity import users

router = APIRouter(prefix="/api/v1/courses", tags=["courses"])
Actor = Annotated[CurrentUser, Depends(get_current_user)]
CourseRole = Literal["teacher", "student"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class CourseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title
    description: Description = ""


class CourseEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title | None = None
    description: Description | None = None

    @model_validator(mode="after")
    def require_non_null_changes(self):
        if not self.model_fields_set or any(
            getattr(self, key) is None for key in self.model_fields_set
        ):
            raise ValueError("Provide at least one course field and omit unchanged fields")
        return self


class CourseView(BaseModel):
    id: UUID
    title: str
    description: str
    membership_role: CourseRole


class MemberInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=3)] = (
        Field(max_length=254)
    )


class MemberView(BaseModel):
    user_id: UUID
    email: str
    role: CourseRole


def record_change(
    connection: Connection,
    course_id: UUID,
    actor_id: UUID,
    action: str,
    target_user_id: UUID | None = None,
) -> None:
    connection.execute(
        insert(course_changes).values(
            course_id=course_id,
            actor_id=actor_id,
            action=action,
            target_user_id=target_user_id,
        )
    )


@router.get("")
def list_courses(request: Request, actor: Actor) -> list[CourseView]:
    with request.app.state.db.connect() as connection:
        rows = connection.execute(visible_courses(actor.id).order_by(courses.c.title, courses.c.id))
        return [CourseView.model_validate(row) for row in rows.mappings()]


@router.post("", status_code=201, dependencies=[Depends(same_origin_write)])
def create_course(data: CourseCreate, request: Request, actor: Actor) -> CourseView:
    if actor.role != "teacher":
        raise HTTPException(403, "A platform teacher is required to create a course")
    with request.app.state.db.begin() as connection:
        course_id = connection.scalar(
            insert(courses).values(**data.model_dump()).returning(courses.c.id)
        )
        connection.execute(
            insert(course_members).values(
                course_id=course_id,
                user_id=actor.id,
                role="teacher",
            )
        )
        record_change(connection, course_id, actor.id, "created")
    return CourseView(id=course_id, **data.model_dump(), membership_role="teacher")


@router.get("/{course_id}")
def get_course(course_id: UUID, request: Request, actor: Actor) -> CourseView:
    with request.app.state.db.connect() as connection:
        return CourseView.model_validate(require_course_access(connection, actor.id, course_id))


@router.patch("/{course_id}", dependencies=[Depends(same_origin_write)])
def edit_course(course_id: UUID, data: CourseEdit, request: Request, actor: Actor) -> CourseView:
    with request.app.state.db.begin() as connection:
        course = lock_managed_course(connection, actor.id, course_id)
        changes = {
            key: value
            for key, value in data.model_dump(exclude_unset=True).items()
            if course[key] != value
        }
        if changes:
            connection.execute(update(courses).where(courses.c.id == course_id).values(**changes))
            record_change(connection, course_id, actor.id, "updated")
    return CourseView.model_validate({**course, **changes})


@router.get("/{course_id}/members")
def list_members(course_id: UUID, request: Request, actor: Actor) -> list[MemberView]:
    with request.app.state.db.connect() as connection:
        require_course_access(connection, actor.id, course_id, manage=True)
        rows = connection.execute(
            select(course_members.c.user_id, users.c.email, course_members.c.role)
            .join(users, users.c.id == course_members.c.user_id)
            .where(course_members.c.course_id == course_id, course_members.c.removed_at.is_(None))
            .order_by(users.c.email)
        )
        return [MemberView.model_validate(row) for row in rows.mappings()]


@router.post("/{course_id}/members", status_code=201, dependencies=[Depends(same_origin_write)])
def add_member(
    course_id: UUID,
    data: MemberInput,
    request: Request,
    response: Response,
    actor: Actor,
) -> MemberView:
    with request.app.state.db.begin() as connection:
        lock_managed_course(connection, actor.id, course_id)
        target = (
            connection.execute(
                select(users.c.id, users.c.email, users.c.role).where(users.c.email == data.email)
            )
            .mappings()
            .one_or_none()
        )
        if target is None:
            raise HTTPException(404, "Account not found")
        if target["role"] not in ("student", "teacher"):
            raise HTTPException(403, "Only student and teacher accounts can join courses")

        insert_member = pg_insert(course_members).values(
            course_id=course_id,
            user_id=target["id"],
            role=target["role"],
        )
        result = connection.execute(
            insert_member.on_conflict_do_update(
                index_elements=[course_members.c.course_id, course_members.c.user_id],
                set_={"removed_at": None, "role": target["role"]},
                where=or_(
                    course_members.c.removed_at.is_not(None),
                    course_members.c.role != target["role"],
                ),
            ).returning(course_members.c.role)
        ).scalar_one_or_none()
        if result is not None:
            record_change(connection, course_id, actor.id, "member_added", target["id"])
        else:
            response.status_code = 200
            result = connection.scalar(
                select(course_members.c.role).where(
                    course_members.c.course_id == course_id,
                    course_members.c.user_id == target["id"],
                )
            )
        return MemberView(user_id=target["id"], email=target["email"], role=result)


@router.delete(
    "/{course_id}/members/{user_id}", status_code=204, dependencies=[Depends(same_origin_write)]
)
def remove_member(course_id: UUID, user_id: UUID, request: Request, actor: Actor) -> None:
    with request.app.state.db.begin() as connection:
        lock_managed_course(connection, actor.id, course_id)
        active_target = (
            course_members.c.course_id == course_id,
            course_members.c.user_id == user_id,
            course_members.c.removed_at.is_(None),
        )
        role = connection.scalar(select(course_members.c.role).where(*active_target))
        if role == "teacher":
            other_teacher = connection.scalar(
                select(course_members.c.user_id)
                .join(users, users.c.id == course_members.c.user_id)
                .where(
                    course_members.c.course_id == course_id,
                    course_members.c.removed_at.is_(None),
                    course_members.c.role == "teacher",
                    users.c.role == "teacher",
                    course_members.c.user_id != user_id,
                )
                .limit(1)
            )
            if other_teacher is None:
                raise HTTPException(409, "A course must retain at least one teacher")
        if role is not None:
            connection.execute(
                update(course_members).where(*active_target).values(removed_at=func.now())
            )
            record_change(connection, course_id, actor.id, "member_removed", user_id)

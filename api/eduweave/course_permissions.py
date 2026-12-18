from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import Connection, RowMapping

from eduweave.course_models import course_members, courses
from eduweave.identity import users


class CourseNotFound(LookupError):
    """The course is absent or outside the actor's current membership."""


class CourseManagementDenied(PermissionError):
    """The actor may read this course but cannot manage it."""


def visible_courses(actor_id: UUID):
    return (
        select(courses, course_members.c.role.label("membership_role"))
        .join(course_members, course_members.c.course_id == courses.c.id)
        .join(users, users.c.id == course_members.c.user_id)
        .where(
            course_members.c.user_id == actor_id,
            course_members.c.removed_at.is_(None),
            course_members.c.role == users.c.role,
        )
    )


def require_course_access(
    connection: Connection,
    actor_id: UUID,
    course_id: UUID,
    *,
    manage: bool = False,
) -> RowMapping:
    """Pass the trusted actor ID and the course ID from the resource's stored ownership."""
    query = visible_courses(actor_id).where(courses.c.id == course_id)
    course = connection.execute(query).mappings().one_or_none()
    if course is None:
        raise CourseNotFound
    if manage and course["membership_role"] != "teacher":
        raise CourseManagementDenied
    return course


def lock_managed_course(connection: Connection, actor_id: UUID, course_id: UUID) -> RowMapping:
    """Serialize course writes and recheck authority after waiting for the course lock."""
    require_course_access(connection, actor_id, course_id, manage=True)
    connection.execute(select(courses.c.id).where(courses.c.id == course_id).with_for_update())
    return require_course_access(connection, actor_id, course_id, manage=True)

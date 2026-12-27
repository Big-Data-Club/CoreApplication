from typing import Literal, Optional
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.services.lakehouse import lakehouse_service
from app.api.dashboard_html import DASHBOARD_HTML
from app.api.notebook_models import NotebookSaveRequest

settings = get_settings()
router = APIRouter()


@router.get("/dashboard", response_class=HTMLResponse)
async def serve_dashboard():
    return HTMLResponse(content=DASHBOARD_HTML, status_code=200)


@router.get("/personalize-dashboard", response_class=HTMLResponse)
async def serve_personalize_dashboard():
    return HTMLResponse(content=DASHBOARD_HTML, status_code=200)



class OnboardingProfileRequest(BaseModel):
    user_id: int
    interested_categories: list[str] = Field(default_factory=list, max_length=20)
    target_career: Optional[str] = Field(default=None, max_length=120)
    experience_level: Optional[Literal["BEGINNER", "INTERMEDIATE", "ADVANCED"]] = None


def verify_secret(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    """Ensure internal calls are securely authenticated."""
    if not x_ai_secret or x_ai_secret != settings.ai_service_secret:
        raise HTTPException(status_code=401, detail="Unauthorized - invalid X-AI-Secret")


# ── Personalization Profile Endpoint ────────────────────────────────────────

@router.get("/personalize/student/{user_id}/course/{course_id}")
def get_student_profile(user_id: int, course_id: int, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    profile = lakehouse_service.get_student_profile(user_id, course_id)
    return profile


@router.get("/personalize/teaching/course/{course_id}")
def get_teaching_signals(
    course_id: int, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    # The calling service verifies the teacher's course membership before requesting aggregates.
    verify_secret(x_ai_secret)
    return {"concepts": lakehouse_service.get_teaching_signals(course_id)}


@router.get("/personalize/student/{user_id}/onboarding")
def get_onboarding_profile(user_id: int, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_user_onboarding(user_id)


@router.get("/personalize/student/{user_id}/recommendation-profile")
def get_recommendation_profile(user_id: int, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_student_profile(user_id, 0)


@router.post("/personalize/onboarding")
async def save_onboarding_profile(body: OnboardingProfileRequest, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    lakehouse_service.ingest_user_onboarding({
        "user_id": body.user_id,
        "interested_categories": ",".join(value.strip() for value in body.interested_categories if value.strip()),
        "target_career": body.target_career or "",
        "experience_level": body.experience_level or "",
    })
    return lakehouse_service.get_user_onboarding(body.user_id)


# ── Notebook CRUD Endpoints ───────────────────────────────────────────

@router.get("/personalize/notebook")
async def list_notebook(
    user_id: int = Query(..., description="The user ID to load notes for"),
    course_id: Optional[int] = Query(None, description="Optional course filter"),
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    return lakehouse_service.list_notebook_entries(user_id, course_id)


@router.post("/personalize/notebook")
async def save_notebook(
    body: NotebookSaveRequest,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    if body.annotation is not None and body.course_id is None:
        raise HTTPException(status_code=400, detail="Highlights require a course")
    try:
        entry = lakehouse_service.save_notebook_entry(
            user_id=body.user_id,
            title=body.title,
            content=body.content,
            course_id=body.course_id,
            node_id=body.node_id,
            annotation=body.annotation.model_dump() if body.annotation else None,
        )
        return entry
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/personalize/notebook/{entry_id}")
async def update_notebook(
    entry_id: str,
    body: NotebookSaveRequest,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    """Update title/content of an existing note owned by the user."""
    verify_secret(x_ai_secret)
    try:
        updated = lakehouse_service.update_notebook_entry(
            entry_id=entry_id,
            user_id=body.user_id,
            title=body.title,
            content=body.content,
            annotation=body.annotation.model_dump() if body.annotation else None,
            annotation_provided="annotation" in body.model_fields_set,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=404, detail="Notebook entry not found")
    return updated


@router.delete("/personalize/notebook/{entry_id}")
async def delete_notebook(
    entry_id: str,
    user_id: int = Query(..., description="The user ID who owns the note"),
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    try:
        lakehouse_service.delete_notebook_entry(entry_id, user_id)
        return {"status": "success", "message": "Notebook entry deleted successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Gold Medallion Analytics Endpoints ────────────────────────────────────

@router.get("/personalize/analytics/gold/student-metrics")
async def get_gold_student_metrics(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_student_metrics()


@router.get("/personalize/analytics/gold/concept-struggles")
async def get_gold_concept_struggles(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_concept_struggles()


@router.get("/personalize/analytics/gold/interaction-matrix")
async def get_gold_user_item_matrix(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_user_item_matrix()


@router.get("/personalize/analytics/gold/struggle-alerts")
async def get_gold_struggle_alerts(
    user_id: Optional[int] = Query(None, description="Filter alerts by user ID"),
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_struggle_alerts(user_id)


@router.get("/personalize/analytics/gold/study-recommendations")
async def get_gold_study_recommendations(
    user_id: Optional[int] = Query(None, description="Filter recommendations by user ID"),
    course_id: Optional[int] = Query(None, description="Filter recommendations by course ID"),
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_study_recommendations(user_id, course_id)


@router.get("/personalize/analytics/gold/daily-logins")
async def get_gold_daily_user_logins(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_daily_user_logins()


@router.get("/personalize/analytics/gold/discovery-recommendations")
async def get_gold_course_discovery_recommendations(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_course_discovery_recommendations()


@router.get("/personalize/analytics/gold/user-vectors")
async def get_gold_user_profile_vectors(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_user_profile_vectors()


@router.get("/personalize/analytics/gold/item-vectors")
async def get_gold_item_profile_vectors(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_item_profile_vectors()


@router.get("/personalize/analytics/gold/vector-recommendations")
async def get_gold_vector_recommender_scores(
    user_id: Optional[int] = Query(None, description="Filter vector recommendations by user ID"),
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")
):
    verify_secret(x_ai_secret)
    return lakehouse_service.get_gold_vector_recommender_scores(user_id)


@router.post("/personalize/analytics/ingest/login")
async def ingest_login(event: dict, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    lakehouse_service.ingest_login_event(event)
    return {"status": "success", "message": "Login event ingested successfully"}


@router.post("/personalize/analytics/ingest/clickstream")
async def ingest_clickstream(event: dict, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    lakehouse_service.ingest_clickstream_event(event)
    return {"status": "success", "message": "Clickstream event ingested successfully"}


@router.post("/personalize/analytics/ingest/course-interaction")
async def ingest_course_interaction(event: dict, x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    lakehouse_service.ingest_course_interaction(event)
    return {"status": "success", "message": "Course interaction ingested successfully"}


@router.post("/personalize/analytics/sync-existing-users")
async def sync_existing_users(users: list[dict], x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    count = lakehouse_service.seed_existing_users(users)
    return {"status": "success", "message": f"Successfully seeded {count} existing users into DuckDB Lakehouse", "count": count}


@router.post("/personalize/analytics/gold/export")
async def export_gold_tables(x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    verify_secret(x_ai_secret)
    try:
        exported_files = lakehouse_service.export_gold_tables()
        return {"status": "success", "message": "Gold views successfully exported to Parquet", "files": exported_files}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

"""
AI Router — Odyssey AI Tutor
─────────────────────────────────────────────
Endpoints for interactive AI features:
 • POST /api/ai/tutor — AI contextual tutor / mentor (adapts per course)
 • POST /api/ai/flashcards — generate study flashcards from notes or a PDF
"""

import logging
import json
from typing import Optional, List, Dict
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.middleware.rate_limiter import limiter
from app.middleware.sanitize import clean
from app.services.auth import get_current_user, get_optional_user
from app.services.ai_tutor import ask_pengu_ai
from app.services.supabase_client import get_admin_client

logger = logging.getLogger("odyssey.ai")

router = APIRouter()


class ChatHistoryItem(BaseModel):
    role: str = Field(..., description="'user' or 'model'")
    text: str = Field(..., description="Message text")


class PenguPromptRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000, description="Student's question or prompt")
    mode: Optional[str] = Field("general", description="explain | eli5 | analogy | code | hint | general | navigate | freeform")
    page_context: Optional[str] = Field("", max_length=1000, description="Title/URL of the current page/module")
    selected_text: Optional[str] = Field("", max_length=3000, description="Text highlighted by the student")
    content_snippet: Optional[str] = Field("", max_length=4000, description="Snippet of visible lesson/sim content")
    history: Optional[List[ChatHistoryItem]] = Field(default_factory=list, description="Prior conversation turns")
    classroom_id: Optional[str] = Field(None, description="Classroom UUID for course-specific AI context")
    classroom_subject: Optional[str] = Field(None, max_length=100, description="Current classroom subject hint")
    classroom_persona: Optional[str] = Field(None, max_length=100, description="Current classroom persona hint")


class PdfQuizRequest(BaseModel):
    title: str = Field("Study quiz", max_length=200)
    topic: str = Field("", max_length=200)
    content: str = Field(..., min_length=50, max_length=15000)
    num_questions: int = Field(10, ge=4, le=20)


async def _read_study_request(request: Request, max_file_bytes: int, max_content_chars: int, default_count: int, min_count: int, max_count: int):
    """Parse either a raw application/pdf body or an application/json study payload."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/pdf":
        pdf_bytes = bytearray()
        async for chunk in request.stream():
            pdf_bytes.extend(chunk)
            if len(pdf_bytes) > max_file_bytes:
                raise HTTPException(status_code=400, detail="PDF is too large (max 10MB).")
        safe_title = clean(request.query_params.get("title", ""))[:200]
        safe_topic = clean(request.query_params.get("topic", ""))[:200]
        return {"mode": "pdf", "pdf_bytes": bytes(pdf_bytes), "title": safe_title, "topic": safe_topic, "count": default_count}

    if content_type == "application/json":
        raw_body = bytearray()
        async for chunk in request.stream():
            raw_body.extend(chunk)
            if len(raw_body) > 256 * 1024:
                raise HTTPException(status_code=413, detail="Source text is too large.")
        try:
            payload = json.loads(raw_body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="Could not read the request body.")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Could not read the request body.")
        safe_title = clean(str(payload.get("title") or ""))[:200]
        safe_topic = clean(str(payload.get("topic") or ""))[:200]
        safe_content = str(payload.get("content") or "").strip()[:max_content_chars]
        raw_count = payload.get("num_cards") if "num_cards" in payload else payload.get("num_questions")
        try:
            count = min(max(int(raw_count or default_count), min_count), max_count)
        except (TypeError, ValueError):
            count = default_count
        if len(safe_content) < 50:
            raise HTTPException(status_code=400, detail="Please provide at least 50 characters of study material or attach a readable PDF.")
        return {"mode": "json", "content": safe_content, "title": safe_title, "topic": safe_topic, "count": count}

    raise HTTPException(status_code=415, detail="Send text as JSON or upload a PDF body.")


@router.post("/quiz", status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
async def generate_pdf_quiz(
    request: Request,
    user=Depends(get_optional_user),
):
    """Generate an interactive multiple-choice quiz from text JSON or a raw PDF body."""
    from app.services.ai_quiz import generate_quiz_from_content, generate_quiz_from_file_bytes

    try:
        default_count = int(request.query_params.get("num_questions", "10"))
    except (TypeError, ValueError):
        default_count = 10
    default_count = min(max(default_count, 4), 20)

    try:
        parsed = await _read_study_request(request, 10 * 1024 * 1024, 15000, default_count, 4, 20)
        safe_title = parsed["title"]
        safe_topic = parsed["topic"]
        module_title = (safe_title or "Study quiz") + (f" — focus: {safe_topic}" if safe_topic else "")

        if parsed["mode"] == "pdf":
            questions = await generate_quiz_from_file_bytes(
                file_bytes=parsed["pdf_bytes"],
                file_name=f"{safe_title or 'study-notes'}.pdf",
                num_questions=parsed["count"],
                module_title=module_title,
            )
        else:
            questions = await generate_quiz_from_content(
                content=parsed["content"],
                num_questions=parsed["count"],
                module_title=module_title,
            )
        return {
            "status": "success",
            "title": safe_title or safe_topic or "Study quiz",
            "questions": questions,
            "count": len(questions),
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("PDF quiz generation failed for user %s", (user or {}).get("id", "guest"))
        raise HTTPException(status_code=500, detail="Could not generate a quiz. Please try again.") from exc


@router.post("/tutor", status_code=status.HTTP_200_OK)
@limiter.limit("30/minute")
async def chat_with_tutor(
    request: Request,
    body: PenguPromptRequest,
    user=Depends(get_optional_user),
):
    """
    Chat with the Odyssey AI tutor.
    Dynamically adapts persona and expertise based on the classroom's subject and AI context.
    """
    try:
        # Build course context if classroom_id is provided
        course_context = None
        if body.classroom_id:
            try:
                admin_client = get_admin_client()
                classroom = (
                    admin_client.table("classrooms")
                    .select("name, subject, ai_persona, ai_subject_context")
                    .eq("id", body.classroom_id)
                    .single()
                    .execute()
                )
                if classroom.data:
                    course_context = {
                        "classroom_name": classroom.data.get("name", ""),
                        "subject": classroom.data.get("subject", "General"),
                        "ai_persona": classroom.data.get("ai_persona", "Odyssey Mentor"),
                        "ai_subject_context": classroom.data.get("ai_subject_context", ""),
                    }
            except Exception as ctx_err:
                logger.warning("Could not fetch classroom context for AI: %s", ctx_err)

        history_dicts = [item.model_dump() for item in body.history] if body.history else []
        result = await ask_pengu_ai(
            query=body.query,
            mode=body.mode or "general",
            page_context=body.page_context or "",
            selected_text=body.selected_text or "",
            content_snippet=body.content_snippet or "",
            history=history_dicts,
            course_context=course_context,
        )
        return {
            "status": "success",
            "reply": result["reply"],
            "mode": result["mode"],
            "model": result.get("model", ""),
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except RuntimeError as re:
        logger.error("AI tutor service error: %s", re)
        raise HTTPException(status_code=503, detail=str(re))
    except Exception as exc:
        logger.exception("Unexpected error in AI tutor: %s", exc)
        raise HTTPException(status_code=500, detail="AI tutor encountered an unexpected error.")


@router.post("/flashcards", status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
async def generate_flashcards(request: Request, user=Depends(get_optional_user)):
    """Generate cards from JSON text or a raw PDF body, without multipart parsing."""
    from app.services.ai_flashcards import (
        MAX_CONTENT_CHARS,
        MAX_FILE_BYTES,
        generate_flashcards_from_content,
        generate_flashcards_from_file_bytes,
    )

    try:
        count = int(request.query_params.get("num_cards", "12"))
    except (TypeError, ValueError):
        count = 12
    count = min(max(count, 6), 20)

    try:
        parsed = await _read_study_request(request, MAX_FILE_BYTES, MAX_CONTENT_CHARS, count, 6, 20)
        safe_title = parsed["title"]
        safe_topic = parsed["topic"]

        if parsed["mode"] == "pdf":
            cards = await generate_flashcards_from_file_bytes(
                file_bytes=parsed["pdf_bytes"],
                file_name=f"{safe_title or 'study-notes'}.pdf",
                num_cards=parsed["count"],
                title=safe_title,
                topic=safe_topic,
            )
        else:
            cards = await generate_flashcards_from_content(
                content=parsed["content"],
                num_cards=parsed["count"],
                title=safe_title,
                topic=safe_topic,
            )

        deck_title = safe_title or safe_topic or "Study deck"
        logger.info(
            "User %s generated %d flashcards for '%s'",
            (user or {}).get("id", "guest"),
            len(cards),
            deck_title,
        )
        return {
            "status": "success",
            "title": deck_title,
            "cards": cards,
            "count": len(cards),
        }
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        logger.exception("Flashcard generation failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not generate flashcards. Please try again.")

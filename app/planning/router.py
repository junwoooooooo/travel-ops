from datetime import date

from fastapi import APIRouter, HTTPException, status

from app.auth.service import CurrentUser
from app.core import llm
from app.core.db import DbSession
from app.integrations import http, kakao
from app.planning import graph, service
from app.planning.schemas import ParseRequest, ParseResponse, PlanResponse
from app.trips import service as trips_service
from app.trips.schemas import TripCreate

router = APIRouter(prefix="/planning", tags=["planning"])

# 키 없음·타임아웃·5xx·계약 위반을 한 코드로 묶는다. 넷 다 사용자가 할 수 있는 일이
# "잠시 후 재시도"로 같아서, 코드를 나눠도 클라이언트의 분기가 늘지 않는다 (ADR-0011).
# 어느 쪽이었는지는 LlmUnavailable.reason으로 로그에 남는다
_UNAVAILABLE = HTTPException(
    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    detail="Planning is temporarily unavailable. Please try again.",
)

# 세션 13이 카카오를 더했다. LLM과 같은 바구니에 담는 이유도 같다 — 장소 검색이 죽었든
# 모델이 죽었든 사용자가 할 수 있는 일은 하나고, 키가 비어 있는 것은 운영자의 문제지
# 사용자가 구별할 수 있는 일이 아니다 (CLAUDE.md: 업스트림 장애는 503)
_UPSTREAM_FAILURES = (
    llm.LlmNotConfigured,
    llm.LlmUnavailable,
    kakao.KakaoNotConfigured,
    http.UpstreamUnavailable,
)


@router.post("/parse", response_model=ParseResponse)
async def parse(payload: ParseRequest, current_user: CurrentUser) -> ParseResponse:
    """자연어 요청을 TripSpec으로 바꾼다. 정보가 모자라면 질문을 돌려준다.

    DB를 쓰지 않는다 — 아직 여행이 만들어지기 전 단계다. `current_user`는 저장할 게
    있어서가 아니라 **토큰을 태우는 엔드포인트라서** 받는다.

    `today`는 서버 시계에서만 온다. 클라이언트가 보내게 하면 과거 날짜 검사를
    우회할 수 있다.
    """
    try:
        return await service.parse_intent(payload.text, today=date.today())
    except (llm.LlmNotConfigured, llm.LlmUnavailable) as exc:
        raise _UNAVAILABLE from exc


@router.post("/plan", response_model=PlanResponse)
async def plan(
    payload: ParseRequest, current_user: CurrentUser, db: DbSession
) -> PlanResponse:
    """한 문장 → 여행과 일정. 정보가 모자라면 아무것도 만들지 않고 되묻는다.

    **상태코드는 둘 다 200이다** — 되묻기는 오류가 아니다 (ADR-0011). 201을 섞으면
    클라이언트가 상태코드와 `status` 필드를 둘 다 봐야 한다.

    그래프는 저장하지 않는다. 여기서 받아 `trips.service`에 넘기는 이유는 둘이다 —
    세션을 그래프에 들여보내지 않아야 Phase 5의 Celery 워커가 같은 그래프를 HTTP 없이
    돌릴 수 있고, 저장은 남의 도메인 일이라 그쪽 service 함수로만 해야 한다 (ADR-0008).
    """
    try:
        state = await graph.run_plan(payload.text, today=date.today())
    except _UPSTREAM_FAILURES as exc:
        raise _UNAVAILABLE from exc

    spec = state["spec"]
    if state["questions"]:
        return PlanResponse(status="needs_input", spec=spec, questions=state["questions"])

    trip, blocks = await trips_service.create_trip_with_blocks(
        db,
        current_user.id,
        TripCreate(
            # 제목은 코드가 만든다. TripSpec에 없는 유일한 필수 필드다
            title=service.build_title(spec),
            destination=spec.destination,
            start_date=spec.start_date,
            end_date=spec.end_date,
            budget_total=spec.budget_total,
        ),
        state["blocks"],
    )
    return PlanResponse(status="ready", spec=spec, trip=trip, blocks=blocks)

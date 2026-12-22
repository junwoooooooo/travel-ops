"""자연어 요청 → 검증된 TripSpec → 후보 수집 → 일정, 또는 되묻기.

**이 파일의 설계 한 줄: LLM에게 판단을 맡기지 않는다.**

세션 12가 세운 것: LLM은 문장에서 값을 뽑기만 하고(모르면 None), 무엇이 부족한지·무엇이
말이 안 되는지는 `missing_fields`가 판정한다. ADR-0007이 금지한 LLM 자체검증을 피하는
것이기도 하고, 실용적으로도 이 판정은 공짜이고 결정적이며 테스트에 LLM이 필요 없다.

세션 13이 더한 것: **사실도 코드가 정한다.** LLM은 후보 집합 안에서 "무엇을 어느 날
몇 번째로"만 고르고, `place_id`가 그 집합 안에 있는지·이름과 좌표가 무엇인지·몇 시에
시작하는지는 `to_blocks`가 정한다. 환각이 블록이 되는 경로를 코드로 끊는다 (ADR-0012).

노드 함수들은 `langgraph`를 import하지 않는다 — 조립은 `graph.py`의 일이다
(ROADMAP 8장 9번: 프레임워크 교체 가능성).
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import date, time

from app.core import llm
from app.integrations import kakao
from app.integrations.kakao import PlaceCandidate
from app.planning.schemas import (
    MAX_BLOCKS_PER_DAY,
    DraftPlan,
    ParseResponse,
    Question,
    TripSpec,
)
from app.trips.schemas import BlockCreate

logger = logging.getLogger(__name__)

# 일정을 만들려면 최소한 이 넷이 있어야 한다. 취향(themes)은 없어도 일정이 나온다
_QUESTIONS: dict[str, str] = {
    "destination": "어디로 가시나요? (예: 부산)",
    "start_date": "언제 출발하세요? (예: 2026-10-03, 또는 '다음 주 금요일')",
    "end_date": "언제 돌아오세요? (예: 2026-10-05)",
    "budget_total": "예산은 얼마로 잡을까요? (예: 40만원)",
}

_INSTRUCTIONS = """\
너는 한국어 여행 요청 문장에서 값을 뽑아내는 추출기다. 조언하거나 일정을 제안하지 마라.

오늘은 {today}다. "다음 주 금요일" 같은 상대 날짜는 이 날짜를 기준으로 계산한다.

규칙:
- 문장에 없는 값은 절대 지어내지 말고 null로 둔다. 추측도 하지 않는다.
- destination: 도시나 지역 이름만 (예: "부산", "제주").
- start_date / end_date: YYYY-MM-DD. "2박3일"처럼 기간만 있고 출발일이 없으면
  둘 다 null로 둔다. 출발일을 알 때만 "2박3일" = 출발일 + 2일로 계산한다.
- budget_total: 원 단위 정수. "40만원" -> 400000, "1인당"이라는 말이 없으면 총액으로 본다.
- themes: 문장에 드러난 취향 키워드 짧게 (예: ["미식"], ["휴양", "온천"]). 없으면 빈 배열.
"""


def missing_fields(spec: TripSpec, *, today: date) -> list[str]:
    """되물어야 할 필드 이름. LLM을 부르지 않는 순수 함수다.

    "비어 있다"뿐 아니라 **"말이 안 된다"도 모름으로 친다.** 뒤집힌 날짜나 음수 예산은
    사용자가 그렇게 말한 게 아니라 LLM이 잘못 읽은 것이고, 우리가 할 수 있는 최선은
    되묻는 것이다 — 조용히 고쳐서 진행하면 틀린 일정이 나온다 (R4).
    """
    missing: list[str] = []

    if not (spec.destination or "").strip():
        missing.append("destination")

    # 음수 예산은 LLM의 오독이다. 0원은 "예산 없음"이 아니라 유효한 입력으로 본다
    if spec.budget_total is None or spec.budget_total < 0:
        missing.append("budget_total")

    missing.extend(_missing_dates(spec, today=today))
    return missing


def _missing_dates(spec: TripSpec, *, today: date) -> list[str]:
    """날짜 둘은 서로 얽혀 있어 따로 판정한다."""
    if spec.start_date is None or spec.end_date is None:
        # 한쪽만 있어도 남은 한쪽을 물어야 한다. 기간을 추측해 채우지 않는다
        return [f for f in ("start_date", "end_date") if getattr(spec, f) is None]

    if spec.end_date < spec.start_date:
        # 어느 쪽이 틀렸는지 알 방법이 없다. 둘 다 모름으로 되돌린다
        return ["start_date", "end_date"]

    if spec.start_date < today:
        # 지나간 날짜로는 일정을 만들 수 없다. 연도를 빠뜨린 문장에서 잘 나온다
        return ["start_date"]

    return []


def _forget(spec: TripSpec, missing: list[str]) -> TripSpec:
    """되묻기 대상 필드를 None으로 지운다.

    ParseResponse의 불변식("None이 아닌 값은 신뢰할 수 있다")을 지키는 자리다.
    뒤집힌 날짜를 그대로 돌려주면서 "다시 알려 달라"고 하면, 클라이언트가 그 값을
    화면에 채우는 순간 거짓이 사용자에게 보인다.
    """
    cleaned = spec.model_copy(update={field: None for field in missing})
    # 공백만 든 문자열도 여기서 정리한다 — destination이 " "인 채로 통과하면
    # 나중에 카카오 검색어가 공백이 된다
    if cleaned.destination is not None:
        cleaned.destination = cleaned.destination.strip() or None
    cleaned.themes = [t.strip() for t in cleaned.themes if t.strip()]
    return cleaned


async def parse_intent(text: str, *, today: date) -> ParseResponse:
    """한 문장 → ready 또는 needs_input. LLM 장애는 예외로 올라간다.

    `today`를 인자로 받는 이유는 테스트 결정성이다. 라우터가 서버 시계를 넣는다 —
    클라이언트가 보낸 날짜를 믿으면 과거 날짜 검사를 우회할 수 있다.
    """
    spec = await llm.complete_json(
        name="planning.parse",
        instructions=_INSTRUCTIONS.format(today=today.isoformat()),
        user_input=text,
        schema=TripSpec,
    )

    missing = missing_fields(spec, today=today)

    if not missing:
        # 되물을 것이 없어도 _forget은 거친다 — 공백 정리가 거기 있다
        return ParseResponse(status="ready", spec=_forget(spec, missing))

    # 되묻기는 오류가 아니라 정상 분기다 — weather 실패가 None인 것과 같다 (ADR-0010).
    # 로그에는 "무엇이 비었는지"만 남긴다. 사용자 문장 원문은 남기지 않는다
    logger.info("planning.parse 되묻기 %s", missing)
    return ParseResponse(status="needs_input", **ask_again(spec, missing))


# ---------------------------------------------------------------- 일정 배치

# 하루의 테두리. 09:00에 시작해 22:00까지는 블록이 끝나야 한다.
# 자정을 넘기는 일정을 만들지 않기 위한 상한이지 영업시간 검증이 아니다 — 그건 Phase 2다
_DAY_START_MIN = 9 * 60
_DAY_END_MIN = 22 * 60

# 블록 사이 이동 여유. blocks.slack_min의 정의가 "이 블록 뒤의 여유"이므로
# 다음 블록은 끝 + slack에서 시작한다. 거리별로 재는 것은 Phase 2의 이동시간 검증 몫이고,
# 지금은 한 값으로 둔다 — 숫자를 모르면서 정교한 척하지 않는다
_SLACK_MIN = 30

# 모델이 부르는 머무는 시간의 허용 범위. 1000분짜리 점심도, 5분짜리 관광도 틀린 값이다.
# 블록을 버리지는 않는다 — 고르기는 맞고 숫자만 틀렸기 때문이다
_MIN_DURATION_MIN = 30
_MAX_DURATION_MIN = 240


def build_title(spec: TripSpec) -> str:
    """여행 제목. `TripCreate.title`이 필수인데 `TripSpec`에는 없다.

    LLM에게 시키지 않는다 — 날짜 뺄셈으로 나오는 값이라 계산이지 언어 능력이 아니고,
    모델에게 물으면 매번 다른 제목이 나온다 (ADR-0007).
    """
    nights = (spec.end_date - spec.start_date).days
    if nights == 0:
        return f"{spec.destination} 당일치기"
    return f"{spec.destination} {nights}박{nights + 1}일"


def _minutes_to_time(minutes: int) -> time:
    return time(hour=minutes // 60, minute=minutes % 60)


def to_blocks(
    draft: DraftPlan, candidates: Sequence[PlaceCandidate], *, days: int
) -> tuple[list[BlockCreate], int]:
    """draft가 고른 것을 저장 가능한 블록으로 바꾼다. 반환: (블록, 탈락 수).

    **이 함수가 세션 13의 환각 차단 전부다.** 두 겹으로 막는다.

    ① `place_id`가 후보 집합 안에 없으면 탈락시킨다. 카카오가 준 적 없는 id는
       존재하지 않는 가게이고, `blocks.place_id`는 "실존 검증을 통과했다"는 뜻이어야 한다.
    ② 이름·카테고리·좌표를 **후보에서 복사한다.** ①만으로는 "실존하는 id에 지어낸 이름"을
       막지 못한다 — 모델이 고를 수 있는 것은 어느 후보냐뿐이고, 그 후보가 무엇인지는
       카카오만 말한다.

    시각도 여기서 정한다. 하루의 첫 블록을 09:00에 놓고 이전 블록의 끝 + slack부터
    다음을 쌓는다. 그래서 **같은 날 겹침이 산술적으로 불가능**하다 — 모델이 시각을 쓰면
    `trips`의 겹침 검사에 걸려 일정 전체가 실패하지만, 코드가 쌓으면 걸릴 수가 없다.

    순수 함수다. LLM도 DB도 네트워크도 타지 않으므로 이 계약의 테스트에 목킹이 없다.
    0칸이 되었을 때 무엇을 할지는 **호출자가 정한다** — HTTP를 아는 것은 이 층이 아니다.
    """
    by_id = {c.place_id: c for c in candidates}
    blocks: list[BlockCreate] = []
    dropped = 0

    # 날짜별 상태. cursor는 "다음 블록이 시작할 수 있는 가장 이른 시각(분)"이고,
    # placed[day]는 그 날 이미 채택된 place_id들이다 — 개수도 이것으로 센다
    cursor: dict[int, int] = {}
    placed: dict[int, set[str]] = {}

    for item in draft.blocks:
        day = item.day_index
        taken = placed.setdefault(day, set())

        if not 1 <= day <= days:
            # 2박3일인데 4일차를 주면 넣을 자리가 없다. day_index CHECK는 >= 1만 본다
            dropped += 1
            continue

        place = by_id.get(item.place_id)
        if place is None:
            # 환각. 어느 id였는지는 남기지 않는다 — 모델이 지어낸 문자열이고,
            # 세는 것으로 충분하다 (Phase 4의 /metrics가 이 숫자를 가져간다)
            logger.warning("draft가 후보 밖의 place_id를 골랐다 — 탈락시킨다")
            dropped += 1
            continue

        if item.place_id in taken:
            dropped += 1
            continue

        if len(taken) >= MAX_BLOCKS_PER_DAY:
            dropped += 1
            continue

        duration = min(max(item.duration_min, _MIN_DURATION_MIN), _MAX_DURATION_MIN)
        start = cursor.get(day, _DAY_START_MIN)
        if start + duration > _DAY_END_MIN:
            # 하루가 찼다. 뒤 블록을 자정 너머로 밀지 않는다
            dropped += 1
            continue

        blocks.append(
            BlockCreate(
                day_index=day,
                start_time=_minutes_to_time(start),
                duration_min=duration,
                slack_min=_SLACK_MIN,
                # 아래 넷이 환각 차단 ② — 전부 후보에서 온다
                place_id=place.place_id,
                place_name=place.place_name,
                place_category=place.place_category,
                latitude=place.latitude,
                longitude=place.longitude,
                priority=item.priority,
                # 음수 비용은 모델의 오독이다. 세션 12가 음수 예산을 "모름"으로 친 것과 같다
                cost=item.cost if item.cost is not None and item.cost >= 0 else None,
                # alternates는 Phase 2(Plan B 사전 계산), verified_at은 Phase 5(영업정보 확인)
            )
        )
        cursor[day] = start + duration + _SLACK_MIN
        taken.add(item.place_id)

    if dropped:
        logger.info("draft 블록 %d칸 채택, %d칸 탈락", len(blocks), dropped)
    return blocks, dropped


# ---------------------------------------------------------------- 후보 수집

# 어느 여행에나 필요한 질의. themes가 비어도 일정이 나오게 하는 바닥이다
_BASE_KEYWORDS = ("맛집", "관광명소", "카페")

# 취향 질의 상한. themes는 LLM이 채우는 배열이라 길이가 보장되지 않는다 —
# 열 개가 오면 카카오를 열세 번 부르게 된다
_MAX_THEME_QUERIES = 3

# 질의당 후보 수. 카카오 상한은 15이고, 넉넉히 받아 두면 draft가 고를 여지가 는다
_PER_QUERY_SIZE = 10

# 프롬프트에 실리는 후보 수 상한. 이 숫자가 곧 draft의 입력 토큰이다
_MAX_CANDIDATES = 40


def _research_queries(spec: TripSpec) -> list[str]:
    """검색어는 코드가 만든다. 모델에게 물을 이유가 없는 문자열 조립이다."""
    keywords = [*_BASE_KEYWORDS, *spec.themes[:_MAX_THEME_QUERIES]]
    # 같은 말이 두 번 오면 카카오를 두 번 부른다. 캐시가 받아주긴 하지만
    # 애초에 보내지 않는 것이 낫다 (themes에 "맛집"이 들어오는 일이 실제로 있다)
    unique = list(dict.fromkeys(keywords))
    return [f"{spec.destination} {kw}" for kw in unique]


async def research(spec: TripSpec) -> list[PlaceCandidate]:
    """장소 후보를 모은다. 카카오 장애는 예외로 그대로 올라간다 (ADR-0010).

    질의를 **병렬로** 보낸다. 순차로 보내면 질의 수만큼 지연이 곱해지는데, 질의끼리는
    서로의 결과를 쓰지 않으므로 기다릴 이유가 없다 (Phase 1 지표: 툴 순차 vs 병렬).

    중복 제거는 `place_id`로 한다 — "부산 맛집"과 "부산 미식"은 같은 가게를 준다.
    먼저 온 것을 남긴다(`setdefault`): 기본 질의가 앞에 있으므로 취향 질의가 기본을
    밀어내지 않는다.
    """
    queries = _research_queries(spec)
    batches = await asyncio.gather(
        *(kakao.search_places(query, size=_PER_QUERY_SIZE) for query in queries)
    )

    by_id: dict[str, PlaceCandidate] = {}
    for batch in batches:
        for place in batch:
            by_id.setdefault(place.place_id, place)

    candidates = list(by_id.values())[:_MAX_CANDIDATES]
    logger.info(
        "planning.research 질의 %d건 → 후보 %d건", len(queries), len(candidates)
    )
    return candidates


def ask_again(spec: TripSpec, fields: list[str]) -> dict:
    """되묻기 상태 조각. 해당 필드를 spec에서 지우고 질문을 만든다.

    `parse_intent`가 쓰던 두 줄을 꺼낸 것이다 — 세션 13에서 되묻는 자리가 둘이 되었다
    (파싱 단계, 그리고 후보 0건). `_forget`을 거치는 것이 중요하다: 되물을 값을 응답에
    남기면 "None이 아닌 값은 믿을 수 있다"는 불변식이 깨진다 (ADR-0011).
    """
    return {
        "spec": _forget(spec, fields),
        "questions": [Question(field=f, question=_QUESTIONS[f]) for f in fields],
    }


def no_candidates(spec: TripSpec) -> dict:
    """후보가 한 건도 없다 = **destination을 믿을 수 없다**.

    503이 아니다 — 카카오는 멀쩡히 200을 줬고 결과가 빈 것뿐이다. 업스트림이 아프지
    않은데 503을 주면 거짓말이고, 사용자가 할 수 있는 일("잠시 후 재시도")도 틀린
    안내가 된다. 실존하지 않는 지명을 모델이 뽑은 것이므로 되묻기로 되돌린다 —
    뒤집힌 날짜를 되묻는 것과 같은 판단이다 (ADR-0012 결정 6).
    """
    logger.info("planning.research 후보 0건 — destination을 되묻는다")
    return ask_again(spec, ["destination"])


# ---------------------------------------------------------------- 초안 작성

_DRAFT_INSTRUCTIONS = """\
너는 주어진 후보 목록 안에서 여행 일정을 고르는 선택기다.

절대 규칙:
- place_id는 **반드시 후보 목록에 있는 값 그대로** 써라. 목록에 없는 id를 지어내면
  그 칸은 버려진다.
- 장소 이름·주소·좌표는 쓰지 마라. 우리가 후보에서 가져온다.
- 시작 시각은 정하지 마라. 우리가 배치한다. 너는 어느 날 몇 번째인지만 정하면 된다.

규칙:
- day_index는 1부터 {days}까지. 1이 첫날이다. 모든 날을 비우지 말고 고르게 채워라.
- 한 날에 최대 {max_per_day}칸. 같은 장소를 같은 날 두 번 넣지 마라.
- blocks 배열의 순서가 곧 방문 순서다. 같은 날 안에서는 동선이 자연스럽게 이어지도록
  가까운 곳끼리 붙여라.
- duration_min은 {min_duration}~{max_duration} 사이의 분. 식사 60~90, 관광지 90~150,
  카페 45~60이 보통이다.
- priority: 그날 꼭 지킬 중심 장소는 anchor(하루 1~2개), 사정이 생기면 빼도 되는 곳은
  filler.
- cost: 1인 기준 예상 지출을 원 단위 정수로. 모르면 null. 무료면 0.
"""


def _candidate_lines(candidates: Sequence[PlaceCandidate]) -> str:
    """후보를 프롬프트에 실을 모양으로. 좌표·주소는 싣지 않는다.

    모델이 쓸 일이 없는 값이라 토큰만 먹고, 무엇보다 **그 값들은 모델이 건드릴 수 없어야
    한다** — 우리가 후보에서 복사할 것이기 때문이다 (환각 차단 ②).
    """
    return "\n".join(
        f"- {c.place_id} | {c.place_name} | {c.place_category or '분류 미상'}"
        for c in candidates
    )


async def draft_blocks(
    spec: TripSpec, candidates: Sequence[PlaceCandidate]
) -> list[BlockCreate]:
    """후보 집합 → 저장 가능한 블록. 쓸 수 있는 칸이 하나도 없으면 LlmUnavailable.

    **사용자의 원문 문장이 여기까지 오지 않는다.** draft가 보는 것은 파싱된 `spec`과
    카카오가 준 후보뿐이다 — 개인정보가 섞인 문장이 두 번째 LLM 호출까지 따라가지 않는
    것은 의도한 설계다 (CLAUDE.md 절대 규칙).

    0칸을 503으로 올리는 이유: 블록 없는 여행은 "일정"이 아니다. 빈 일정을 200으로
    저장하면 사용자는 "검사받은 일정"이라는 표시와 함께 아무것도 못 받는다 —
    `core/llm.py`가 잘린 응답을 거부한 것과 같은 판단이다.
    """
    days = (spec.end_date - spec.start_date).days + 1

    plan = await llm.complete_json(
        name="planning.draft",
        instructions=_DRAFT_INSTRUCTIONS.format(
            days=days,
            max_per_day=MAX_BLOCKS_PER_DAY,
            min_duration=_MIN_DURATION_MIN,
            max_duration=_MAX_DURATION_MIN,
        ),
        user_input=(
            f"여행지: {spec.destination}\n"
            f"기간: {spec.start_date} ~ {spec.end_date} ({days}일)\n"
            f"총예산: {spec.budget_total}원\n"
            f"취향: {', '.join(spec.themes) or '특별히 없음'}\n\n"
            f"후보 목록:\n{_candidate_lines(candidates)}"
        ),
        schema=DraftPlan,
    )

    blocks, _dropped = to_blocks(plan, candidates, days=days)
    if not blocks:
        # 고른 것이 전부 후보 밖이었거나 전부 넣을 자리가 없었다. 계약 위반이므로
        # 게이트웨이의 다른 실패들과 같은 예외로 올린다 — 라우터가 503으로 번역한다
        logger.error("planning.draft 쓸 수 있는 블록이 하나도 없다")
        raise llm.LlmUnavailable("no_usable_blocks")
    return blocks

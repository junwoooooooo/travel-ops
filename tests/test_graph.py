"""세션 13의 graph 층. 붙잡는 계약은 넷이다.

1. **환각 차단은 두 겹이다** — LLM이 고른 `place_id`가 후보 집합 안에 있어야 하고(①),
   이름·좌표 같은 **사실은 LLM이 아니라 후보에서 복사한다**(②). ②가 없으면 ①만으로는
   "실존하는 id에 지어낸 이름"을 막지 못한다.
2. **시각은 코드가 배치한다** — LLM은 "무엇을 어느 날 몇 번째로"만 정한다. 그래서 같은 날
   겹침이 산술적으로 불가능하다 (ADR-0012 결정 2).
3. **되묻기면 돈을 쓰지 않는다** — 정보가 모자라면 kakao도 draft도 부르지 않는다.
4. **업스트림 장애는 503, 그러나 후보 0건은 되묻기다** — 카카오가 멀쩡한데 503을 주는 것은
   거짓말이다.

`to_blocks`와 시각 배치는 순수 함수라 이 파일 절반이 LLM도 kakao도 없이 돈다 (ADR-0011의 정신).
"""

import asyncio
from datetime import date, time, timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service as auth_service
from app.auth.schemas import UserCreate
from app.config import settings
from app.core import llm
from app.integrations import http
from app.integrations.kakao import PlaceCandidate
from app.planning import graph, service
from app.planning.schemas import MAX_BLOCKS_PER_DAY, DraftBlock, DraftPlan, TripSpec
from app.trips import service as trips_service
from app.trips.schemas import BlockCreate, TripCreate

from tests.test_planning import BUSAN_SPEC, PASSWORD, TODAY, auth_headers, stub_llm

# ---------------------------------------------------------------- 공용 도구


def candidate(
    suffix: str, *, name: str | None = None, category: str = "음식점"
) -> PlaceCandidate:
    """후보 한 건. place_id가 곧 식별자이므로 그것만 다르게 준다."""
    return PlaceCandidate(
        place_id=f"kakao-{suffix}",
        place_name=name or f"장소 {suffix}",
        place_category=category,
        latitude=35.1 + len(suffix) / 1000,
        longitude=129.0 + len(suffix) / 1000,
    )


CANDIDATES = [candidate(str(i)) for i in range(1, 7)]


def drafted(*place_ids: str, day_index: int = 1, duration_min: int = 90) -> DraftPlan:
    return DraftPlan(
        blocks=[
            DraftBlock(
                day_index=day_index,
                place_id=pid,
                duration_min=duration_min,
                priority="anchor",
            )
            for pid in place_ids
        ]
    )


def install_kakao(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:
    """외부 통로를 MockTransport로 갈아끼우고 오간 요청을 기록한다.

    리스트의 길이가 곧 "카카오를 몇 번 불렀는가"다 — 되묻기 분기에서 이 숫자가 0이어야 한다.
    """
    calls: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    monkeypatch.setattr(
        http, "_client", httpx.AsyncClient(transport=httpx.MockTransport(recording))
    )
    monkeypatch.setattr(settings, "kakao_rest_api_key", "test-key-not-a-real-one")
    return calls


def kakao_responds(*candidates: PlaceCandidate):
    """카카오 검색 응답 한 건. x가 경도·y가 위도이고 문자열인 것까지 실물과 같게 둔다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "documents": [
                    {
                        "id": c.place_id,
                        "place_name": c.place_name,
                        "category_group_name": c.place_category or "",
                        "x": str(c.longitude),
                        "y": str(c.latitude),
                        "road_address_name": "부산 어딘가",
                        "phone": "",
                        "place_url": "",
                    }
                    for c in candidates
                ],
                "meta": {"total_count": len(candidates)},
            },
        )

    return handler


# 라우터는 서버 시계(date.today())를 쓴다 — 고정 날짜 spec을 주면 "지나간 출발일"로
# 걸려 되묻기가 된다. 그래서 라우터 테스트는 오늘로부터 미래인 날짜를 쓴다
_FUTURE_START = date.today() + timedelta(days=30)
FUTURE_SPEC = BUSAN_SPEC.model_copy(
    update={"start_date": _FUTURE_START, "end_date": _FUTURE_START + timedelta(days=2)}
)


def stub_graph_llm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    spec: TripSpec | None = None,
    draft: DraftPlan | None = None,
    captured: dict | None = None,
) -> None:
    """그래프는 LLM을 두 번 부른다 — parse와 draft. 이름으로 갈라 답을 준다.

    `test_planning.stub_llm`은 한 호출만 가정하므로 그래프 전 구간 테스트에는 이것을 쓴다.
    """
    parsed = spec if spec is not None else BUSAN_SPEC
    plan = draft if draft is not None else drafted("kakao-1", "kakao-2")

    async def dispatch(*, name, instructions, user_input, schema):
        if captured is not None and name == "planning.draft":
            captured["instructions"] = instructions
            captured["user_input"] = user_input
        return parsed if name == "planning.parse" else plan

    monkeypatch.setattr(llm, "complete_json", dispatch)


# ============================================ 환각 차단 (순수 함수, LLM·kakao 없음)


def test_place_id_outside_the_candidate_set_is_dropped() -> None:
    """이 프로젝트의 환각 차단 계약 ①. 후보에 없는 id는 존재하지 않는 가게다."""
    draft = drafted("kakao-1", "존재하지-않는-id", "kakao-2")

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=3)

    assert [b.place_id for b in blocks] == ["kakao-1", "kakao-2"]
    assert dropped == 1


def test_facts_are_copied_from_the_candidate_not_the_model() -> None:
    """환각 차단 ②. id가 진짜여도 이름·좌표를 모델이 지어내면 사용자는 엉뚱한 곳에 선다."""
    source = candidate("1", name="할매국밥", category="음식점")
    draft = drafted("kakao-1")

    blocks, _ = service.to_blocks(draft, [source], days=1)

    assert blocks[0].place_name == "할매국밥"
    assert blocks[0].place_category == "음식점"
    assert blocks[0].latitude == source.latitude
    assert blocks[0].longitude == source.longitude


def test_everything_hallucinated_yields_no_blocks() -> None:
    """0칸을 정상처럼 저장하면 빈 일정이 "검사받은 일정"으로 보인다. 판정은 호출자가 한다."""
    draft = drafted("가짜-1", "가짜-2")

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=2)

    assert blocks == []
    assert dropped == 2


# ==================================================== 시각은 코드가 배치한다


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def test_blocks_never_overlap_within_a_day() -> None:
    """결정 2의 전부. 코드가 이전 끝에서부터 쌓으므로 겹침이 산술적으로 불가능하다."""
    draft = drafted("kakao-1", "kakao-2", "kakao-3", "kakao-4", "kakao-5")

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert dropped == 0
    assert len(blocks) == MAX_BLOCKS_PER_DAY
    for earlier, later in zip(blocks, blocks[1:]):
        assert _minutes(earlier.start_time) + earlier.duration_min <= _minutes(
            later.start_time
        )


def test_the_day_starts_at_nine() -> None:
    blocks, _ = service.to_blocks(drafted("kakao-1"), CANDIDATES, days=1)

    assert blocks[0].start_time == time(9, 0)


def test_array_order_becomes_visit_order() -> None:
    """DraftPlan에 order 필드를 두지 않은 이유 — 배열이 이미 순서다."""
    draft = drafted("kakao-3", "kakao-1", "kakao-2")

    blocks, _ = service.to_blocks(draft, CANDIDATES, days=1)

    assert [b.place_id for b in blocks] == ["kakao-3", "kakao-1", "kakao-2"]
    assert blocks[0].start_time < blocks[1].start_time < blocks[2].start_time


def test_each_day_restarts_the_clock() -> None:
    draft = DraftPlan(
        blocks=[
            DraftBlock(
                day_index=1, place_id="kakao-1", duration_min=90, priority="anchor"
            ),
            DraftBlock(
                day_index=2, place_id="kakao-2", duration_min=90, priority="anchor"
            ),
        ]
    )

    blocks, _ = service.to_blocks(draft, CANDIDATES, days=2)

    assert [(b.day_index, b.start_time) for b in blocks] == [
        (1, time(9, 0)),
        (2, time(9, 0)),
    ]


def test_absurd_duration_is_clamped_not_rejected() -> None:
    """모델이 1000분을 불러도 블록을 버리지는 않는다 — 고르기는 맞고 숫자만 틀렸다."""
    draft = drafted("kakao-1", duration_min=1000)

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert dropped == 0
    assert blocks[0].duration_min == service._MAX_DURATION_MIN


def test_too_short_duration_is_raised_to_the_floor() -> None:
    draft = drafted("kakao-1", duration_min=5)

    blocks, _ = service.to_blocks(draft, CANDIDATES, days=1)

    assert blocks[0].duration_min == service._MIN_DURATION_MIN


def test_blocks_leave_slack_for_travel() -> None:
    """slack_min은 "이 블록 뒤의 여유"다. 다음 블록은 끝 + slack에서 시작한다."""
    draft = drafted("kakao-1", "kakao-2", duration_min=60)

    blocks, _ = service.to_blocks(draft, CANDIDATES, days=1)

    assert blocks[0].slack_min > 0
    assert _minutes(blocks[1].start_time) == (
        _minutes(blocks[0].start_time) + blocks[0].duration_min + blocks[0].slack_min
    )


# ======================================================== 그 밖의 탈락 사유


def test_day_index_beyond_the_trip_is_dropped() -> None:
    """2박3일인데 4일차를 주면 저장할 자리가 없다."""
    draft = DraftPlan(
        blocks=[
            DraftBlock(
                day_index=1, place_id="kakao-1", duration_min=90, priority="anchor"
            ),
            DraftBlock(
                day_index=4, place_id="kakao-2", duration_min=90, priority="anchor"
            ),
        ]
    )

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=3)

    assert [b.day_index for b in blocks] == [1]
    assert dropped == 1


def test_day_index_zero_is_dropped() -> None:
    """blocks.day_index는 1-based이고 CHECK가 >= 1이다."""
    draft = drafted("kakao-1", day_index=0)

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert blocks == []
    assert dropped == 1


def test_the_same_place_twice_in_one_day_is_dropped() -> None:
    draft = drafted("kakao-1", "kakao-1", "kakao-2")

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert [b.place_id for b in blocks] == ["kakao-1", "kakao-2"]
    assert dropped == 1


def test_a_day_cannot_hold_more_than_the_cap() -> None:
    draft = drafted(*[f"kakao-{i}" for i in range(1, 7)])

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert len(blocks) == MAX_BLOCKS_PER_DAY
    assert dropped == 1


def test_blocks_do_not_run_past_the_evening() -> None:
    """하루에 240분짜리 다섯 칸은 들어가지 않는다. 자정을 넘긴 일정을 만들지 않는다."""
    draft = drafted(*[f"kakao-{i}" for i in range(1, 6)], duration_min=240)

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert dropped > 0
    last = blocks[-1]
    assert _minutes(last.start_time) + last.duration_min <= service._DAY_END_MIN


def test_the_worst_case_day_never_wraps_past_midnight() -> None:
    """최악의 하루를 통째로 고정한다 — 240분(상한)짜리 다섯 칸.

    위 테스트가 "DAY_END를 넘지 않는다"는 성질을 보는 것과 달리, 여기서는 **배치 결과
    전체**를 박아 둔다. 자정 넘김이 실제로 일어나지 않는다는 것을 숫자로 보여주는 자리다.

    09:00 + (240+30)*n 으로 쌓이다가 네 번째 칸이 22:30 시작이 되면서 탈락한다.
    그래서 가장 늦게 끝나는 블록이 22:00이고, 24:00을 넘는 start_time은 만들어지지 않는다
    (`_minutes_to_time`이 24시를 받으면 ValueError로 죽는데, 가드가 그 앞에 있다).
    """
    draft = drafted(*[f"kakao-{i}" for i in range(1, 6)], duration_min=240)

    blocks, dropped = service.to_blocks(draft, CANDIDATES, days=1)

    assert [
        (b.start_time, _minutes(b.start_time) + b.duration_min) for b in blocks
    ] == [
        (time(9, 0), 13 * 60),   # 09:00 ~ 13:00
        (time(13, 30), 17 * 60 + 30),  # 13:30 ~ 17:30
        (time(18, 0), 22 * 60),  # 18:00 ~ 22:00
    ]
    assert dropped == 2
    # 자정을 넘는 블록은 하나도 없다
    assert all(_minutes(b.start_time) + b.duration_min <= 24 * 60 for b in blocks)


# ============================================================ 제목은 코드가 만든다


def test_title_is_built_by_code_not_the_model() -> None:
    """TripCreate.title이 필수인데 TripSpec에는 없다. LLM에게 시킬 일이 아니다."""
    assert service.build_title(BUSAN_SPEC) == "부산 2박3일"


def test_day_trip_title_says_so() -> None:
    spec = BUSAN_SPEC.model_copy(update={"end_date": BUSAN_SPEC.start_date})

    assert service.build_title(spec) == "부산 당일치기"


# ========================================== 후보 수집 (kakao는 목킹, LLM 없음)


async def test_queries_are_sent_in_parallel(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """순차였다면 이 테스트는 데드락으로 죽는다.

    핸들러가 **모든 질의가 도착할 때까지 응답하지 않는다.** 한 번에 하나씩 보냈다면
    첫 요청이 영원히 기다리고 timeout으로 터진다. 호출 수만 세면 "여러 번 불렀다"까지만
    알 수 있지 "동시에 불렀다"는 증명되지 않는다 (Phase 1 지표: 툴 순차 vs 병렬).
    """
    spec = BUSAN_SPEC
    expected = len(service._research_queries(spec))
    arrived: list[httpx.Request] = []
    all_arrived = asyncio.Event()

    async def gated(request: httpx.Request) -> httpx.Response:
        arrived.append(request)
        if len(arrived) == expected:
            all_arrived.set()
        await asyncio.wait_for(all_arrived.wait(), timeout=5)
        return kakao_responds(*CANDIDATES)(request)

    install_kakao(monkeypatch, gated)

    candidates = await service.research(spec)

    assert len(arrived) == expected
    assert candidates


async def test_duplicate_places_across_queries_are_collapsed(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """"부산 맛집"과 "부산 미식"은 같은 가게를 준다. place_id가 같으면 한 칸이다."""
    install_kakao(monkeypatch, kakao_responds(candidate("1"), candidate("2")))

    candidates = await service.research(BUSAN_SPEC)

    assert [c.place_id for c in candidates] == ["kakao-1", "kakao-2"]


async def test_themes_become_their_own_queries() -> None:
    """취향은 검색어가 된다. 문자열 조립이라 LLM에게 물을 이유가 없다."""
    queries = service._research_queries(BUSAN_SPEC)

    assert "부산 미식" in queries
    assert "부산 맛집" in queries


async def test_a_flood_of_themes_does_not_multiply_kakao_calls() -> None:
    """themes는 LLM이 채우는 배열이라 길이가 보장되지 않는다."""
    spec = BUSAN_SPEC.model_copy(update={"themes": [f"취향{i}" for i in range(20)]})

    queries = service._research_queries(spec)

    assert len(queries) == len(service._BASE_KEYWORDS) + service._MAX_THEME_QUERIES


async def test_a_theme_repeating_a_base_keyword_is_not_searched_twice() -> None:
    spec = BUSAN_SPEC.model_copy(update={"themes": ["맛집"]})

    queries = service._research_queries(spec)

    assert len(queries) == len(set(queries)) == len(service._BASE_KEYWORDS)


async def test_kakao_outage_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """place_id 없이는 블록이 존재할 수 없다 — 날씨와 정반대다 (ADR-0010)."""
    monkeypatch.setattr(http, "_BACKOFF_SECONDS", (0, 0))
    monkeypatch.setattr(http, "_JITTER_SECONDS", 0)
    install_kakao(monkeypatch, lambda request: httpx.Response(503))

    with pytest.raises(http.UpstreamUnavailable):
        await service.research(BUSAN_SPEC)


def test_no_candidates_asks_for_the_destination_again() -> None:
    """카카오가 멀쩡히 빈 결과를 준 것은 장애가 아니다. 503은 거짓말이 된다."""
    fragment = service.no_candidates(BUSAN_SPEC)

    assert [q.field for q in fragment["questions"]] == ["destination"]
    # 믿을 수 없게 된 값은 응답에서 지운다 (ParseResponse 불변식)
    assert fragment["spec"].destination is None
    # 멀쩡한 값까지 지우지는 않는다
    assert fragment["spec"].budget_total == BUSAN_SPEC.budget_total


# ============================================ 초안 작성 (LLM은 목킹, kakao 없음)


async def test_hallucinated_choices_are_dropped_and_the_rest_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """12칸 중 1칸이 환각이라고 전부 버리지 않는다 (ADR-0012 결정 3)."""
    stub_llm(monkeypatch, spec=drafted("kakao-1", "지어낸-id", "kakao-2"))

    blocks = await service.draft_blocks(BUSAN_SPEC, CANDIDATES)

    assert [b.place_id for b in blocks] == ["kakao-1", "kakao-2"]


async def test_nothing_usable_becomes_an_upstream_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """블록 없는 여행은 일정이 아니다 — 빈 일정을 200으로 저장하지 않는다."""
    stub_llm(monkeypatch, spec=drafted("지어낸-1", "지어낸-2"))

    with pytest.raises(llm.LlmUnavailable) as exc:
        await service.draft_blocks(BUSAN_SPEC, CANDIDATES)

    assert exc.value.reason == "no_usable_blocks"


async def test_the_prompt_carries_candidate_ids_so_the_model_can_only_pick_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}
    stub_llm(monkeypatch, spec=drafted("kakao-1"), captured=captured)

    await service.draft_blocks(BUSAN_SPEC, CANDIDATES)

    for candidate_ in CANDIDATES:
        assert candidate_.place_id in captured["user_input"]
    assert "후보 목록에 있는 값 그대로" in captured["instructions"]


async def test_the_prompt_withholds_coordinates_from_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """환각 차단 ②의 선제 조건 — 모델이 좌표를 보지 못하면 좌표를 지어낼 수도 없다."""
    captured: dict = {}
    stub_llm(monkeypatch, spec=drafted("kakao-1"), captured=captured)

    await service.draft_blocks(BUSAN_SPEC, CANDIDATES)

    assert str(CANDIDATES[0].latitude) not in captured["user_input"]
    assert str(CANDIDATES[0].longitude) not in captured["user_input"]


async def test_the_trip_length_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2박3일이면 3일이다. 모델이 일수를 모르면 4일차를 만들어낸다."""
    captured: dict = {}
    stub_llm(monkeypatch, spec=drafted("kakao-1"), captured=captured)

    await service.draft_blocks(BUSAN_SPEC, CANDIDATES)

    assert "3일" in captured["user_input"]
    assert "1부터 3까지" in captured["instructions"]


# ============================================================= 그래프 조립


async def test_needs_input_spends_nothing_downstream(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """되묻기면 kakao도 draft도 부르지 않는다 — 이 엣지가 되묻기를 0원으로 만든다.

    호출 기록이 비어 있다는 것은 "카카오 쿼터도 LLM 토큰도 쓰지 않았다"는 뜻이다.
    """
    calls = install_kakao(monkeypatch, kakao_responds(*CANDIDATES))
    llm_calls: list[str] = []

    async def counting(*, name, instructions, user_input, schema):
        llm_calls.append(name)
        return TripSpec(destination="부산")  # 예산·날짜가 없다 → 되묻기

    monkeypatch.setattr(llm, "complete_json", counting)

    state = await graph.run_plan("부산 가고 싶어", today=TODAY)

    assert {q.field for q in state["questions"]} == {
        "budget_total",
        "start_date",
        "end_date",
    }
    assert calls == []
    assert llm_calls == ["planning.parse"]
    assert "blocks" not in state


async def test_the_happy_path_produces_blocks(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    install_kakao(monkeypatch, kakao_responds(*CANDIDATES))
    stub_graph_llm(monkeypatch)

    state = await graph.run_plan("부산 2박3일 미식, 40만원", today=TODAY)

    assert state["questions"] == []
    assert [b.place_id for b in state["blocks"]] == ["kakao-1", "kakao-2"]
    assert state["spec"].destination == "부산"


async def test_an_unknown_destination_asks_again_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """카카오가 빈 결과를 준 것은 장애가 아니다 (ADR-0012 결정 6)."""
    install_kakao(monkeypatch, kakao_responds())
    stub_graph_llm(monkeypatch)

    state = await graph.run_plan("ㅁㄴㅇㄹ 2박3일 40만원", today=TODAY)

    assert [q.field for q in state["questions"]] == ["destination"]
    assert state["spec"].destination is None
    assert "blocks" not in state


async def test_draft_only_sees_places_kakao_actually_returned(
    monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """research와 draft 사이의 계약. 후보 집합이 곧 모델의 선택지 전부다."""
    only_one = candidate("1")
    install_kakao(monkeypatch, kakao_responds(only_one))
    captured: dict = {}
    stub_graph_llm(monkeypatch, captured=captured)

    await graph.run_plan("부산 2박3일 미식, 40만원", today=TODAY)

    assert only_one.place_id in captured["user_input"]
    assert "kakao-2" not in captured["user_input"]


# ========================================================== 트랜잭션 경계


def _block(place_id: str, *, start: time, duration_min: int = 60) -> BlockCreate:
    return BlockCreate(
        day_index=1,
        start_time=start,
        duration_min=duration_min,
        place_id=place_id,
        place_name=f"장소 {place_id}",
        priority="anchor",
    )


async def _a_user(db: AsyncSession, email: str):
    return await auth_service.create_user(db, UserCreate(email=email, password=PASSWORD))


TRIP_PAYLOAD = TripCreate(
    title="부산 2박3일",
    destination="부산",
    start_date=BUSAN_SPEC.start_date,
    end_date=BUSAN_SPEC.end_date,
    budget_total=400_000,
)


async def test_a_failed_plan_leaves_no_empty_trip(db_session: AsyncSession) -> None:
    """create_trip + replace_blocks를 따로 부르면 안 되는 이유 전부.

    앞의 커밋이 끝난 뒤 블록 쓰기가 실패하면 사용자는 만든 적 없는 빈 여행을 목록에서
    보게 된다. 겹치는 블록으로 실패를 주입해 그 경로를 고정한다.
    """
    user = await _a_user(db_session, "rollback@example.com")
    # 롤백은 세션의 객체를 전부 expire시킨다 — 그 뒤에 user.id를 읽으면 지연 로드가 걸린다.
    # 라우터도 호출 "전에" current_user.id를 넘기므로 같은 순서다
    owner_id = user.id
    overlapping = [
        _block("kakao-1", start=time(9, 0), duration_min=120),
        _block("kakao-2", start=time(10, 0)),
    ]

    with pytest.raises(trips_service.InvalidBlockPlan):
        await trips_service.create_trip_with_blocks(
            db_session, owner_id, TRIP_PAYLOAD, overlapping
        )

    assert await trips_service.list_trips(db_session, owner_id) == []


async def test_a_successful_plan_stores_trip_and_blocks_together(
    db_session: AsyncSession,
) -> None:
    user = await _a_user(db_session, "committed@example.com")
    payload = [
        _block("kakao-1", start=time(9, 0)),
        _block("kakao-2", start=time(11, 0)),
    ]

    trip, blocks = await trips_service.create_trip_with_blocks(
        db_session, user.id, TRIP_PAYLOAD, payload
    )

    assert trip.id is not None
    assert trip.created_at is not None  # 서버 기본값이 실려 온다
    assert [b.place_id for b in blocks] == ["kakao-1", "kakao-2"]
    assert len(await trips_service.list_trips(db_session, user.id)) == 1


# ================================================================= 라우터


async def test_plan_without_token_returns_401(client: AsyncClient) -> None:
    response = await client.post("/planning/plan", json={"text": "부산 2박3일"})

    assert response.status_code == 401


async def test_plan_stores_the_trip_and_its_schedule(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """세션 13의 DoD — 한 문장이 place_id 달린 일정이 된다."""
    headers = await auth_headers(client, "planner13@example.com")
    install_kakao(monkeypatch, kakao_responds(*CANDIDATES))
    stub_graph_llm(monkeypatch, spec=FUTURE_SPEC)

    response = await client.post(
        "/planning/plan", json={"text": "부산 2박3일 미식, 40만원"}, headers=headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["questions"] == []
    assert body["trip"]["destination"] == "부산"
    assert body["trip"]["title"] == "부산 2박3일"
    assert [b["place_id"] for b in body["blocks"]] == ["kakao-1", "kakao-2"]

    # 응답이 아니라 DB를 다시 본다 — 저장이 실제로 끝났는지가 계약이다
    stored = await client.get(
        f"/trips/{body['trip']['id']}/blocks", headers=headers
    )
    assert [b["place_id"] for b in stored.json()] == ["kakao-1", "kakao-2"]


async def test_plan_asking_again_creates_no_trip(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """되묻기 때는 아무것도 만들지 않는다 — 일정 없는 빈 여행을 남겨 두지 않는다."""
    headers = await auth_headers(client, "asker13@example.com")
    calls = install_kakao(monkeypatch, kakao_responds(*CANDIDATES))
    stub_llm(monkeypatch, spec=TripSpec(destination="부산"))

    response = await client.post(
        "/planning/plan", json={"text": "부산 가고 싶어"}, headers=headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "needs_input"
    assert body["trip"] is None
    assert body["blocks"] == []
    assert calls == []
    assert (await client.get("/trips", headers=headers)).json() == []


async def test_kakao_outage_becomes_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    headers = await auth_headers(client, "outage13@example.com")
    monkeypatch.setattr(http, "_BACKOFF_SECONDS", (0, 0))
    monkeypatch.setattr(http, "_JITTER_SECONDS", 0)
    install_kakao(monkeypatch, lambda request: httpx.Response(503))
    stub_graph_llm(monkeypatch, spec=FUTURE_SPEC)

    response = await client.post(
        "/planning/plan", json={"text": "부산 2박3일 미식, 40만원"}, headers=headers
    )

    assert response.status_code == 503


async def test_a_missing_kakao_key_returns_503_but_the_app_is_up(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """키가 없다고 로그인·여행 조회까지 멈출 이유가 없다 (ADR-0010)."""
    headers = await auth_headers(client, "nokakao@example.com")
    monkeypatch.setattr(settings, "kakao_rest_api_key", "")
    stub_graph_llm(monkeypatch, spec=FUTURE_SPEC)

    response = await client.post(
        "/planning/plan", json={"text": "부산 2박3일 미식, 40만원"}, headers=headers
    )

    assert response.status_code == 503
    assert (await client.get("/auth/me", headers=headers)).status_code == 200
    assert (await client.get("/health")).status_code == 200


async def test_an_entirely_hallucinated_draft_returns_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, redis_cache: None
) -> None:
    """쓸 수 있는 칸이 0이면 저장하지 않는다. 빈 일정은 일정이 아니다."""
    headers = await auth_headers(client, "hallucination@example.com")
    install_kakao(monkeypatch, kakao_responds(*CANDIDATES))
    stub_graph_llm(
        monkeypatch, spec=FUTURE_SPEC, draft=drafted("지어낸-1", "지어낸-2")
    )

    response = await client.post(
        "/planning/plan", json={"text": "부산 2박3일 미식, 40만원"}, headers=headers
    )

    assert response.status_code == 503
    assert (await client.get("/trips", headers=headers)).json() == []


async def test_overlong_text_is_rejected_before_burning_anything(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers(client, "long13@example.com")
    calls = install_kakao(monkeypatch, kakao_responds(*CANDIDATES))

    response = await client.post(
        "/planning/plan", json={"text": "부" * 5000}, headers=headers
    )

    assert response.status_code == 422
    assert calls == []

"""planning 그래프의 조립도. **업무 규칙은 한 줄도 여기 없다.**

노드는 전부 `service.py`의 함수를 부르는 얇은 어댑터이고, 이 파일이 하는 일은
"어느 노드 다음에 어느 노드냐"를 그리는 것뿐이다. 노드 본체가 langgraph를 모르기 때문에
프레임워크를 들어내도 `service.py`는 그대로 남는다 (ROADMAP 8장 9번, ADR-6).

**왜 3단계에 프레임워크인가** — 이 흐름만 보면 함수 세 개를 순서대로 부르는 것으로 충분하다.
세 가지를 사기 위해 들였다 (ADR-0012 결정 1):
- 세션 14의 SSE가 `astream`에 붙는다. "날씨 확인 중…"을 중계할 지점이 노드 경계다
- 실패한 지점이 노드 이름으로 드러난다 (R1: 비결정적 부품을 다루는 비용)
- Phase 2의 refine 루프가 엣지 하나로 붙는다 — draft→validate→draft 순환은
  if문으로 짜면 금방 읽기 어려워진다

조건부 엣지가 둘이고, 둘 다 **"끝내고 되묻는다"로 빠지는 길**이다. 되묻기는 오류가 아니라
정상 종료다 (ADR-0011).
"""

from datetime import date
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.integrations.kakao import PlaceCandidate
from app.planning import service
from app.planning.schemas import Question, TripSpec
from app.trips.schemas import BlockCreate


class PlanState(TypedDict, total=False):
    """그래프가 들고 다니는 상태. **프레임워크에 종속된 자료구조는 이 파일 안에만 있다.**

    `total=False`인 이유: 시작할 때 채우는 것은 `text`·`today`뿐이고 나머지는 노드가
    채운다. 값은 전부 우리 도메인 타입이거나 표준 타입이라, 다른 오케스트레이터로
    옮겨도 이 dict는 그대로 통한다.

    DB 세션이 여기 없는 것은 의도한 것이다 — 그래프는 저장하지 않는다. 라우터가
    결과를 받아 `trips.service`에 넘긴다. Phase 5의 Celery 워커가 같은 그래프를
    HTTP 없이 돌릴 수 있는 이유이기도 하다.
    """

    text: str
    today: date
    spec: TripSpec
    questions: list[Question]
    candidates: list[PlaceCandidate]
    blocks: list[BlockCreate]


async def _parse_node(state: PlanState) -> PlanState:
    """세션 12를 그대로 쓴다. `parse_intent`는 수정하지 않았다."""
    result = await service.parse_intent(state["text"], today=state["today"])
    return {"spec": result.spec, "questions": result.questions}


async def _research_node(state: PlanState) -> PlanState:
    return {"candidates": await service.research(state["spec"])}


async def _draft_node(state: PlanState) -> PlanState:
    return {"blocks": await service.draft_blocks(state["spec"], state["candidates"])}


async def _ask_destination_node(state: PlanState) -> PlanState:
    """후보가 0건일 때. 무엇을 왜 되묻는지는 `service.no_candidates`가 안다."""
    return service.no_candidates(state["spec"])


def _after_parse(state: PlanState) -> str:
    """되물을 것이 있으면 **여기서 끝낸다** — kakao도 draft도 부르지 않는다.

    이 엣지 하나가 되묻기의 비용을 0원으로 만든다. 정보가 모자란 요청에 장소를 검색하고
    일정을 그려 봐야 버릴 것이고, 그 사이 카카오 쿼터와 LLM 토큰은 이미 나간다.
    """
    return END if state["questions"] else "research"


def _after_research(state: PlanState) -> str:
    return "ask_destination" if not state["candidates"] else "draft"


def _build() -> object:
    graph = StateGraph(PlanState)

    graph.add_node("parse", _parse_node)
    graph.add_node("research", _research_node)
    graph.add_node("draft", _draft_node)
    graph.add_node("ask_destination", _ask_destination_node)

    graph.add_edge(START, "parse")
    graph.add_conditional_edges("parse", _after_parse, {"research": "research", END: END})
    graph.add_conditional_edges(
        "research",
        _after_research,
        {"draft": "draft", "ask_destination": "ask_destination"},
    )
    graph.add_edge("draft", END)
    graph.add_edge("ask_destination", END)

    return graph.compile()


# 조립은 import 시점에 한 번. 네트워크도 DB도 타지 않는 순수한 조립이라
# core/llm.py의 지연 싱글턴과 달리 미룰 이유가 없다
_GRAPH = _build()


async def run_plan(text: str, *, today: date) -> PlanState:
    """한 문장 → 최종 상태. 저장하지 않는다.

    `blocks`가 차 있으면 일정이 나온 것이고, `questions`가 차 있으면 되물을 것이 있다.
    둘 다 비는 경우는 없다 — draft가 0칸이면 예외로 올라가기 때문이다.
    """
    return await _GRAPH.ainvoke({"text": text, "today": today})

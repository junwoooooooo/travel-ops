"""planning의 계약. 두 종류가 섞여 있어 구분해 둔다.

- `TripSpec`은 **LLM에게 주는 스키마**다. 제약(ge·min_length)을 걸지 않는다 — OpenAI
  구조화 출력의 엄격 모드가 받아 주는 키워드가 한정적이고, 무엇보다 값의 **내용**을
  판정하는 일은 코드 몫이기 때문이다 (ADR-0007, ADR-0011).
- 나머지는 **우리 HTTP 계약**이다. 여기엔 평소대로 제약을 건다.

`trips`의 **schemas는 import하되 models는 하지 않는다.** 금지된 것은 남의 테이블에 직접
손대는 것이고(CLAUDE.md 절대 규칙), 스키마는 테이블이 아니라 그 도메인이 공개한 계약이다.
저장은 전부 `trips.service`의 함수를 통해서만 한다 (ADR-0008).
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from app.trips.schemas import BlockRead, TripRead

# 한 문장 요청이다. 상한이 없으면 공짜로 토큰을 태울 수 있다
MAX_TEXT_LENGTH = 2000


class ParseRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)


class TripSpec(BaseModel):
    """LLM이 자연어에서 뽑아낸 여행 요청. **모르는 값은 None이다.**

    None과 "빈 값"을 구별하는 것이 이 스키마의 전부다. LLM이 모르는 걸 지어내는 대신
    None을 주게 만들어야, 무엇을 되물을지 코드가 판정할 수 있다.

    필드 이름을 `trips.TripCreate`에 맞춰 두었다 — 세션 13에서 여행을 만들 때
    이름 대응표를 따로 들고 다니지 않게 된다 (`kakao.PlaceCandidate`와 같은 요령).
    """

    destination: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    # 원 단위 정수. "40만원" → 400000
    budget_total: int | None = None
    themes: list[str] = []


class Question(BaseModel):
    """되묻기 한 건. `field`가 붙어 있어 클라이언트가 어느 칸을 채울지 안다."""

    field: str
    question: str


class ParseResponse(BaseModel):
    """`status`가 ready면 `questions`는 비어 있고, needs_input이면 하나 이상 있다.

    **불변식: `spec`에서 None이 아닌 값은 전부 신뢰할 수 있다.** 되묻기 대상이 된 필드는
    None으로 지워서 내보낸다 — 예컨대 LLM이 뒤집힌 날짜를 주면 그 두 값을 남긴 채
    "다시 알려 달라"고 하지 않고, 아예 모르는 값으로 되돌린다. 그래야 클라이언트가
    받은 spec을 그대로 화면에 채워도 거짓이 섞이지 않는다.
    """

    status: Literal["ready", "needs_input"]
    spec: TripSpec
    questions: list[Question] = []


# draft가 하루에 넣을 수 있는 블록 수. LLM에게도 알려주고 코드도 이 수로 자른다
MAX_BLOCKS_PER_DAY = 5


class DraftBlock(BaseModel):
    """draft가 고른 일정 한 칸. **LLM에게 주는 스키마**라 제약을 걸지 않는다.

    여기 **없는** 것이 이 스키마의 핵심이다.

    - `start_time`이 없다 — 시각은 코드가 배치한다. 시간 산술은 계산이지 언어 능력이
      아니고(ADR-0007), 코드가 이전 블록 끝에서부터 쌓으면 같은 날 겹침이 산술적으로
      불가능해진다. LLM이 시각을 쓰면 `_reject_overlaps`에 걸려 일정 전체가 실패한다.
    - `place_name`·좌표·카테고리가 없다 — 그 사실들은 카카오가 준 후보에서 복사한다.
      모델에게 적게 할 말을 주는 것이 환각을 막는 가장 싼 방법이다.

    `place_id`는 반드시 후보 집합 안의 값이어야 한다. 그 판정은 `service.to_blocks`가 한다 —
    스키마는 모양만 보장할 뿐 내용은 여전히 비결정적이다 (ADR-0011).
    """

    # 1-based. "2일차"가 곧 2다 (blocks.day_index와 같은 규약)
    day_index: int
    place_id: str
    duration_min: int
    # 지연 시 지킬 것(anchor) vs 버릴 것(filler). 기본값을 주지 않는다 —
    # 계획을 세운 쪽이 반드시 정해야 하는 판단이다 (Block 모델과 같은 기준)
    priority: Literal["anchor", "filler"]
    # 원 단위 정수. 모르면 None이지 0원이 아니다
    cost: int | None = None


class DraftPlan(BaseModel):
    """draft 한 번의 출력. `blocks`의 **배열 순서가 곧 방문 순서**다.

    순서 필드를 따로 두지 않는 이유: 배열이 이미 순서다. `order` 같은 정수를 LLM에게
    맡기면 중복·누락된 번호를 코드가 또 정리해야 한다.
    """

    blocks: list[DraftBlock]


class PlanResponse(BaseModel):
    """`POST /planning/plan`의 응답. `ParseResponse`를 확장한 모양이다.

    **상태코드는 ready든 needs_input이든 200이다** — 세션 12가 세운 규약을 그대로 쓴다.
    분기는 `status` 필드 하나로만 한다. 201을 섞으면 클라이언트가 상태코드와 필드를
    둘 다 봐야 한다.

    `trip`과 `blocks`는 ready일 때만 찬다. 되묻기 때는 저장된 것이 없기 때문이다 —
    여행을 먼저 만들어 두고 일정만 비워 두지 않는다.
    """

    status: Literal["ready", "needs_input"]
    spec: TripSpec
    questions: list[Question] = []
    trip: TripRead | None = None
    blocks: list[BlockRead] = []

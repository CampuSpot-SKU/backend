"""신고 대화 에이전트 정책 유닛테스트 — DB·Gemini 없이 (CI용)."""
from types import SimpleNamespace

from app.models.enums import ChatIntent, ChatRole
from app.services import report_agent as ra
from app.services.ai_client import AgentState, AgentTurn
from app.services.slot_filling import BuildingRef

NAMES = ["북악관", "청운관", "혜인관"]


def _msg(role: ChatRole, content: str, payload: dict[str, object] | None = None, intent: ChatIntent | None = ChatIntent.REPORT):
    return SimpleNamespace(role=role, content=content, debug_payload=payload, intent=intent)


def _agent(**kw: object):
    def run(conv, state, prev, left, buildings, candidates, hints):  # type: ignore[no-untyped-def]
        run.calls.append({"left": left, "prev": prev, "candidates": candidates, "hints": hints})  # type: ignore[attr-defined]
        base: dict[str, object] = {"action": "ask", "message": "어떤 문제인가요?", "choices": [],
                                   "state": AgentState(problem="불이 안 켜져요", problem_clear=True)}
        base.update(kw)
        return AgentTurn.model_validate(base)

    run.calls = []  # type: ignore[attr-defined]
    return run


def _tail(asked: int = 0, prev: str | None = None, turns: int = 1) -> ra.Tail:
    return ra.Tail(conversation=[], state=None, prev_action=prev, asked=asked, student_turns=turns, user_texts=["x"] * turns)


def test_tail_rebuilds_state_and_counts_questions() -> None:
    state = AgentState(problem="불이 안 켜져요", building="북악관").model_dump()
    history = [
        _msg(ChatRole.USER, "장문수 교수실 불이 안 켜져"),
        _msg(ChatRole.ASSISTANT, "몇 층인가요?", {"kind": "agent", "action": "ask", "state": state}),
        _msg(ChatRole.USER, "모르겠어요"),
        _msg(ChatRole.ASSISTANT, "이대로 접수할까요?", {"kind": "agent", "action": "confirm", "state": state}),
    ]
    assert ra.is_agent_flow(history)
    tail = ra.report_tail(history)
    assert tail.asked == 1 and tail.prev_action == "confirm" and tail.student_turns == 2
    assert tail.state is not None and tail.state.building == "북악관"
    assert [h.role for h in tail.conversation] == ["user", "assistant", "user", "assistant"]


def test_tail_ignores_messages_before_flow_ended() -> None:
    history = [
        _msg(ChatRole.USER, "예전 신고"),
        _msg(ChatRole.ASSISTANT, "접수됐어요", None, intent=None),
        _msg(ChatRole.USER, "새 신고"),
    ]
    assert ra.report_tail(history).user_texts == ["새 신고"]
    assert not ra.is_agent_flow(history)


def test_grounding_uses_school_data() -> None:
    _, candidates, hints = ra.grounding(["장문수 교수실 불이 안 켜져", "엘베도 이상해요"], NAMES)
    assert any(c["building"] == "북악관" and c["floor"] == "6" for c in candidates)
    assert any("엘베" in h and "엘리베이터" in h for h in hints)


def test_question_budget_is_enforced() -> None:
    out = ra.decide(_tail(asked=2), "그냥요", NAMES, _agent(action="ask"))
    assert out.action == "confirm" and "접수" in out.message and out.choices == ra.CONFIRM_CHOICES


def test_budget_exhausted_and_problem_unclear_ends_politely() -> None:
    state = AgentState(problem="", problem_clear=False)
    out = ra.decide(_tail(asked=2), "이상해요", NAMES, _agent(action="ask", state=state))
    assert out.action == "decline" and out.message == ra.GIVE_UP


def test_submit_requires_prior_confirm() -> None:
    out = ra.decide(_tail(prev="ask"), "네", NAMES, _agent(action="submit", message=""))
    assert out.action == "confirm"
    out = ra.decide(_tail(prev="confirm"), "네", NAMES, _agent(action="submit", message=""))
    assert out.action == "submit"


def test_confirm_needs_clear_problem() -> None:
    state = AgentState(problem="", problem_clear=False)
    out = ra.decide(_tail(), "3층이요", NAMES, _agent(action="confirm", message="접수할까요?", state=state))
    assert out.action == "ask"


def test_student_turn_cap() -> None:
    out = ra.decide(_tail(turns=ra.MAX_STUDENT_TURNS - 1), "음", NAMES, _agent(action="ask"))
    assert out.action == "confirm"


def test_slots_from_state_maps_location() -> None:
    from uuid import uuid4

    bid = uuid4()
    state = AgentState(
        problem="불이 안 켜져요", problem_clear=True, building="북악관", floor="6", room_no="606",
        room_name="장문수 교수연구실", location_certainty="confirmed",
    )
    slots = ra.slots_from_state(state, [BuildingRef(id=bid, name="북악관", aliases=())])
    assert slots.building_id == bid and slots.floor == "6" and slots.has_problem
    assert slots.detail_specific and "606호" in (slots.detail or "")
    assert "북악관" in (slots.location_text or "") and "6층" in (slots.location_text or "")


def test_slots_for_unknown_place_keep_student_words() -> None:
    state = AgentState(problem="의자가 부서졌어요", problem_clear=True, location_note="미래관", place="의자")
    slots = ra.slots_from_state(state, [])
    assert slots.building_id is None and "미래관" in (slots.location_text or "")


def test_slots_for_outdoor_near_buildings() -> None:
    state = AgentState(
        problem="가로등이 꺼졌어요", problem_clear=True, area="outdoor_open",
        near=["혜인관", "청운관"], near_relation="between", place="가로등",
    )
    slots = ra.slots_from_state(state, [])
    assert "혜인관·청운관 사이" in (slots.location_text or "")


def test_description_carries_staff_notes() -> None:
    state = AgentState(problem="정수기에서 커피가 나와요", problem_clear=True, plausible=False, staff_check=["내용 확인"])
    desc = ra.description_for(["정수기에서 커피가 나와요"], state)
    assert "[챗봇 메모]" in desc and "내용 확인" in desc and "현실과 달라" in desc


def test_other_building_without_correction_asks_instead_of_overwriting() -> None:
    old = AgentState(problem="", building="청운관")
    tail = ra.Tail(conversation=[], state=old, prev_action="ask", asked=1, student_turns=1, user_texts=["청운관이 이상해"])
    new = AgentState(problem="", building="북악관")
    out = ra.decide(tail, "북악관이 이상해", NAMES, _agent(action="ask", state=new))
    assert out.clarify and out.state.building == "청운관" and "청운관" in out.message and "북악관" in out.message
    # 고치는 말이 있으면 정정으로 받음
    out = ra.decide(tail, "아니 북악관이요", NAMES, _agent(action="ask", state=new))
    assert not out.clarify and out.state.building == "북악관"
    # 이미 확인했으면 다시 묻지 않음
    tail.prev_clarify = True
    assert not ra.decide(tail, "북악관이 이상해", NAMES, _agent(action="ask", state=new)).clarify


def test_landmark_near_buildings_are_filled_from_school_data() -> None:
    state = AgentState(problem="가로등이 꺼졌어요", problem_clear=True, place="가로등")
    out = ra.decide(_tail(), "혜청사 앞 가로등이 꺼졌어요", NAMES, _agent(action="confirm", message="접수할까요?", state=state))
    assert out.state.near == ["혜인관", "청운관"] and out.state.near_relation == "between"
    assert out.state.area == "outdoor_near"


def test_unknown_professor_name_gets_hint_with_similar_names() -> None:
    from app.services import campus_places as cp

    hints = cp.missing_name_hints("박차원 교수실에 불이 났어요")
    assert hints and "'박차원' 교수 연구실은 학교 데이터 어디에도 없음" in hints[0]
    assert cp.missing_name_hints("장문수 교수실 불이 안 켜져") == []
    assert "김지상" in cp.missing_name_hints("김지산 교수실")[0]
    assert cp.missing_name_hints("담당 교수님 방 불이 안 켜져요") == []


def test_photo_conflict_question_is_not_counted_and_photo_mark_is_kept_out_of_texts() -> None:
    """1-26: 사진·글 중 어느 쪽인지 묻는 질문은 질문 횟수에서 빼고, 사진 표지는 신고 내용(user_texts)에 넣지 않는다."""
    conflict = AgentState(problem="정수기가 고장났어요", photo_note="벽이 크게 부서져 있어요", photo_conflict=True).model_dump()
    wall = AgentState(problem="벽이 크게 부서져 있어요", problem_clear=True, photo_note="벽이 크게 부서져 있어요").model_dump()
    history = [
        _msg(ChatRole.USER, "정수기가 고장났어 (사진 첨부)"),
        _msg(ChatRole.ASSISTANT, "어느 쪽을 신고하실 건가요?", {"kind": "agent", "action": "ask", "state": conflict}),
        _msg(ChatRole.USER, "사진 속 문제예요"),
        _msg(ChatRole.ASSISTANT, "어느 건물 몇 층인가요?", {"kind": "agent", "action": "ask", "state": wall}),
    ]
    tail = ra.report_tail(history)
    assert tail.asked == 1  # 위치 질문만 셈 → "아까 사진 봤어?"에 답할 여유가 남음
    assert tail.user_texts == ["정수기가 고장났어", "사진 속 문제예요"]
    assert tail.conversation[0].content == "정수기가 고장났어 (사진 첨부)"  # 에이전트는 표지를 봄
    assert tail.state is not None and tail.state.photo_note == "벽이 크게 부서져 있어요"
    assert ra.without_photo_mark("물이 새요 (사진 첨부)") == "물이 새요" and ra.with_photo_mark("물이 새요") == "물이 새요 (사진 첨부)"
    assert ra.with_photo_mark(ra.PHOTO_ONLY_TEXT) == ra.PHOTO_ONLY_TEXT


def test_clean_pending_issues_drops_photo_echo_and_internal_keys() -> None:
    from app.services.report_agent import clean_pending_issues

    problem = "계단에 물이 흥건해요"
    texts = ["계단에 물이 흥건해요", "수인관 1층 계단이에요"]
    note = "계단 바닥에 물이 흥건하게 고여 있는 모습이에요."
    bad = [
        "],",
        'photo_note":"계단 바닥에 물이 고여 있어요","photo_conflict":false}',
        "p0_0_1234567890abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_temp_interna",
        "복도 창문이 깨져 있어요 (사진 첨부)입니다.",
        "계단에 물이 흥건해요",
        "쓰레기통에 쓰레기가 가득 차서 주변 바닥까지 넘쳐 있어요 사진에 보입니다",
        "",
    ]
    assert clean_pending_issues(bad, problem, texts, note) == []


def test_clean_pending_issues_keeps_a_real_separate_issue() -> None:
    from app.services.report_agent import clean_pending_issues

    out = clean_pending_issues(
        ["화장실 변기가 막혔어요", "정수기 고장", "정수기 고장"], "정수기가 고장났어요 2층", ["정수기가 고장났어요"], ""
    )
    assert out == ["화장실 변기가 막혔어요"]


def test_clean_pending_issues_keeps_issue_mentioned_in_same_message() -> None:
    """별건은 학생이 같은 메시지에서 말한 것이므로, 학생 말과 겹친다는 이유로 버리면 안 된다 (11/1 회귀)."""
    from app.services.report_agent import clean_pending_issues

    out = clean_pending_issues(
        ["북악관 엘리베이터", "청운관 3층 정수기"],
        "정수기가 고장났어요",
        ["청운관 3층 정수기 고장, 그리고 북악관 엘리베이터도 이상해요"],
        "",
        "청운관 3층 정수기",
    )
    assert out == ["북악관 엘리베이터"]

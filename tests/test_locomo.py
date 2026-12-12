from zanii_memory.locomo import f1_score, normalize_answer, parse_conversation, summarize

SAMPLE = {
    "conversation": {
        "speaker_a": "Ann",
        "speaker_b": "Bo",
        "session_2_date_time": "9:00 am on 2 June, 2023",
        "session_2": [{"speaker": "Bo", "dia_id": "D2:1", "text": "Back again."}],
        "session_1_date_time": "1:56 pm on 8 May, 2023",
        "session_1": [
            {"speaker": "Ann", "dia_id": "D1:1", "text": "Hi Bo!"},
            {"speaker": "Bo", "dia_id": "D1:2", "text": "Hey Ann.", "blip_caption": "a dog"},
        ],
    },
    "qa": [
        {"question": "When?", "answer": 2023, "category": 2, "evidence": ["D1:1"]},
        {"question": "Trick?", "category": 5, "evidence": [], "adversarial_answer": "x"},
    ],
}


def test_normalize_and_f1():
    assert normalize_answer("The Cat, and a Dog!") == "cat dog"
    assert f1_score("the cat", "Cat") == 1.0
    assert f1_score("dog", "cat") == 0.0
    assert f1_score("", "cat") == 0.0
    assert round(f1_score("red cat", "cat"), 3) == 0.667


def test_parse_conversation_orders_sessions_and_maps_roles():
    messages, questions = parse_conversation(SAMPLE)
    assert [m["role"] for m in messages] == ["user", "assistant", "assistant"]
    assert messages[0]["content"] == "[Session 1, 1:56 pm on 8 May, 2023] Ann: Hi Bo!"
    assert "Session" not in messages[1]["content"] and "a dog" in messages[1]["content"]
    assert messages[2]["content"].startswith("[Session 2, 9:00 am on 2 June, 2023] Bo:")
    assert len(questions) == 1 and questions[0]["answer"] == "2023"


def test_summarize_by_category():
    rows = [
        {"category": 2, "f1": 1.0, "judge": True, "baseline_f1": 0.0, "baseline_judge": False},
        {"category": 1, "f1": 0.5, "judge": False, "baseline_f1": 0.5, "baseline_judge": True},
    ]
    report = summarize(rows, 1, "m", "m", True)
    assert report["memory"] == {"f1": 0.75, "judge": 0.5}
    assert report["baseline"] == {"f1": 0.25, "judge": 0.5}
    assert report["by_category"]["temporal"]["n"] == 1

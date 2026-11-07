"""시나리오의 작품·질문만 포함합니다. 기대 답변은 생성 입력에 포함하지 않습니다."""

INTRO_QUESTION_TEMPLATE = "{title}에 대해 짧게 소개해 주세요."
SCENARIOS = [
    {
        "id": "760_27001",
        "title": "뿔잔",
        "scenario_id": "S01",
        "questions": [
            {
                "kind": "supported",
                "text": "왜 가야에서 만들었다고 보나요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 정확히 어디서 나온 건가요?"
            }
        ]
    },
    {
        "id": "760_27002",
        "title": "뚜껑 있는 굽다리 접시",
        "scenario_id": "S02",
        "questions": [
            {
                "kind": "supported",
                "text": "이런 접시는 어떤 용도로 썼나요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 접시에는 어떤 음식을 담았나요?"
            }
        ]
    },
    {
        "id": "760_27003",
        "title": "사슴장식 구멍 단지",
        "scenario_id": "S03",
        "questions": [
            {
                "kind": "supported",
                "text": "녹색 부분은 유약을 바른 건가요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 단지는 몇 도에서 구웠나요?"
            }
        ]
    },
    {
        "id": "759_29428",
        "title": "번개무늬가 있는 청자 배모양 그릇",
        "scenario_id": "S04",
        "questions": [
            {
                "kind": "supported",
                "text": "매화틀은 어떻게 쓰던 건가요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 그릇은 어느 왕이 썼나요?"
            }
        ]
    },
    {
        "id": "759_29677",
        "title": "청자 투각 칠보무늬 향로",
        "scenario_id": "S05",
        "questions": [
            {
                "kind": "supported",
                "text": "칠보무늬는 어떤 뜻인가요?"
            },
            {
                "kind": "insufficient",
                "text": "그 무늬를 만든 장인 이름도 알 수 있나요?"
            }
        ]
    },
    {
        "id": "759_27635",
        "title": "청자 기린모양 향로",
        "scenario_id": "S06",
        "questions": [
            {
                "kind": "supported",
                "text": "기린은 어떤 의미의 동물이었나요?"
            },
            {
                "kind": "insufficient",
                "text": "여기에는 어떤 향을 피웠나요?"
            }
        ]
    },
    {
        "id": "759_17011",
        "title": "청녕사년명 동종",
        "scenario_id": "S07",
        "questions": [
            {
                "kind": "supported",
                "text": "청녕 4년은 무슨 뜻이에요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 종은 원래 어느 절에 있었나요?"
            }
        ]
    },
    {
        "id": "759_29429",
        "title": "앉아있는 모습의 보살상",
        "scenario_id": "S08",
        "questions": [
            {
                "kind": "supported",
                "text": "금빛은 어떻게 낸 건가요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 금박에는 금이 얼마나 쓰였나요?"
            }
        ]
    },
    {
        "id": "759_29229",
        "title": "새로운 선풍禪風을 일으킨 선각왕사禪覺王師 혜근惠勤",
        "scenario_id": "S09",
        "questions": [
            {
                "kind": "supported",
                "text": "무학대사와는 어떤 관계인가요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 두 사람은 어디서 처음 만났나요?"
            }
        ]
    },
    {
        "id": "756_27555",
        "title": "아테나/미네르바",
        "scenario_id": "S10",
        "questions": [
            {
                "kind": "supported",
                "text": "가슴에 있는 장식은 뭔가요?"
            },
            {
                "kind": "insufficient",
                "text": "그 아이기스는 누가 덧붙였나요?"
            }
        ]
    },
    {
        "id": "756_27554",
        "title": "베누스상",
        "scenario_id": "S11",
        "questions": [
            {
                "kind": "supported",
                "text": "왜 옷을 거의 안 입고 있나요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 조각도 프락시텔레스가 만든 건가요?"
            }
        ]
    },
    {
        "id": "760_50000",
        "title": "흑색 도기 크라테르",
        "scenario_id": "S12",
        "questions": [
            {
                "kind": "supported",
                "text": "표면에는 어떤 장식이 그려져 있나요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 그릇은 어느 신을 위한 제의에 쓰였나요?"
            }
        ]
    },
    {
        "id": "760_50001",
        "title": "청자 새모양 주자",
        "scenario_id": "S13",
        "questions": [
            {
                "kind": "supported",
                "text": "몸통의 반점 무늬는 어떻게 만들었나요?"
            },
            {
                "kind": "insufficient",
                "text": "그럼 이 주자는 어느 가마에서 만들었나요?"
            }
        ]
    }
]
BY_ID = {item["id"]: item for item in SCENARIOS}

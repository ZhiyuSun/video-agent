"""从仓库根目录运行：python -m tests.storyboard_self_check。"""

from copy import deepcopy
from json import dumps

from pydantic import ValidationError

from schemas import Storyboard


TARGET_SECONDS = 20
BICYCLE = {
    "title": "为什么自行车骑起来不会倒？",
    "style": "蓝灰色线描，柔和侧光，主体居中。",
    "cast": [],
    "shots": [
        {
            "shot": 1,
            "narration": "自行车停下容易倒，骑起来为何不倒？",
            "visual": "同一辆自行车，左边停住后倾斜，右边向前行驶。",
            "seconds": 6,
            "source": "image",
            "characters": [],
        },
        {
            "shot": 2,
            "narration": "车身左倾，车把左转，车轮回到身体下方。",
            "visual": "正面慢镜头标出车身左倾和前轮左转的方向。",
            "seconds": 7,
            "source": "diagram",
            "characters": [],
        },
        {
            "shot": 3,
            "narration": "一次次微小转向，让车和人回到平衡。",
            "visual": "俯视车轮轨迹，放大画出几次小幅转向。",
            "seconds": 7,
            "source": "image",
            "characters": [],
        },
    ],
    "total_seconds": 20,
}


def assert_invalid(name, payload, expected_loc):
    try:
        Storyboard.model_validate(payload, context={"target_seconds": TARGET_SECONDS})
    except ValidationError as error:
        locations = [detail["loc"] for detail in error.errors()]
        assert locations == [expected_loc], (
            f"{name}：预期 {[expected_loc]}，实际 {locations}"
        )
        print(f"通过：{name} → {locations[0]}")
    else:
        raise AssertionError(f"{name}：预期出现 {expected_loc}，实际通过校验")


def assert_missing_context():
    for validate, payload in (
        (Storyboard.model_validate, BICYCLE),
        (Storyboard.model_validate_json, dumps(BICYCLE, ensure_ascii=False)),
    ):
        try:
            validate(payload)
        except TypeError as error:
            assert "context['target_seconds']" in str(error), str(error)
            print(f"通过：{validate.__name__} 缺少 context → TypeError")
        else:
            raise AssertionError(f"{validate.__name__} 缺少 context 时应抛 TypeError")


def main():
    Storyboard.model_validate(BICYCLE, context={"target_seconds": TARGET_SECONDS})
    print("通过：合法的三镜、20 秒分镜")

    blank_narration = deepcopy(BICYCLE)
    blank_narration["shots"][0]["narration"] = ""
    assert_invalid("旁白为空", blank_narration, ("shots", 0, "narration"))

    wrong_duration = deepcopy(BICYCLE)
    wrong_duration["shots"][2]["seconds"] = 8
    wrong_duration["total_seconds"] = 21
    assert_invalid("分镜自洽，但实际为 21 秒", wrong_duration, ("total_seconds",))

    fast_narration = deepcopy(BICYCLE)
    fast_narration["shots"][0]["narration"] = "自行车停下来就容易倒，为什么只要继续往前骑，就能保持平衡？"
    assert_invalid("第一镜旁白超速", fast_narration, ("shots", 0, "narration"))

    skipped_number = deepcopy(BICYCLE)
    skipped_number["shots"][1]["shot"] = 4
    assert_invalid("第二镜编号跳号", skipped_number, ("shots", 1, "shot"))

    assert_missing_context()

    assert_invalid("镜头列表为空", dict(BICYCLE, shots=[]), ("shots",))
    assert_invalid("分镜有额外字段", dict(BICYCLE, extra_field=True), ("extra_field",))

    extra_shot_field = deepcopy(BICYCLE)
    extra_shot_field["shots"][0]["extra_field"] = True
    assert_invalid("镜头有额外字段", extra_shot_field, ("shots", 0, "extra_field"))


if __name__ == "__main__":
    main()

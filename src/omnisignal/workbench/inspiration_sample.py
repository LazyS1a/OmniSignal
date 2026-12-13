"""Read-only packaging pilot over annotated images from two public design works."""
import json
from pathlib import Path

SAMPLE = Path(__file__).with_name("samples") / "flavour-packaging.json"
# A bounded vocabulary for this question. The observations contain visible
# variants and their carriers; they do not prescribe a decision for an image.
ANCHORS = {"central-script": "正中深蓝色字标", "stacked-wordmark": "上方两行品牌字标"}
CARRIERS = {"stripes": "斜纹", "background": "罐面底色", "ingredient-above-name": "口味名上方的水果图像"}
RULES = {
    "colour": {
        "id": "flavour-colour", "method": "固定品牌字标的位置，把颜色变化留给口味。",
        "applicability": "系列包装共用字标，且能给每款口味分配可区分的色彩。",
        "limitation": "缩小、灰度或色彩接近时，仍需清晰的口味名。",
    },
    "illustration": {
        "id": "flavour-ingredient", "method": "固定品牌字标，在同一位置替换与口味名对应的原料图。",
        "applicability": "口味有容易辨认的原料形象，正面有容纳图像和文字的空间。",
        "limitation": "抽象口味或复合风味仍需文字解释，图片无法证明实际配方。",
    },
}


def contrasts(variants, cue):
    pairs = {(v["name"], v[cue]) for v in variants if v.get(cue)}
    return (len(pairs) >= 2 and len({name for name, _ in pairs}) == len(pairs)
            and len({value for _, value in pairs}) == len(pairs))


def supporting_images(image, cue, peers):
    if contrasts(image["variants"], cue):
        return [image]
    # An image of one flavour can borrow a single matching view of the same
    # work. A drawing without any observed flavour contributes no evidence.
    if not any(v.get(cue) for v in image["variants"]):
        return []
    for peer in peers:
        if (peer["sha256"] != image["sha256"] and peer["work"] == image["work"]
                and peer["anchor"] == image["anchor"] and peer["carriers"].get(cue) == image["carriers"][cue]
                and contrasts(image["variants"] + peer["variants"], cue)):
            return [image, peer]
    return []


def distill(images):
    """Compare each supported mechanism with methods found earlier in this run."""
    methods = {}
    decisions = []
    for image in images:
        changes = []
        for cue, carrier in image["carriers"].items():
            proof = supporting_images(image, cue, images) if image["anchor"] else []
            if not proof:
                continue
            rule = RULES[cue]
            placement, element = ANCHORS[image["anchor"]], CARRIERS[carrier]
            method = methods.get(rule["id"])
            if method is None:
                method = {**rule, "cue": cue, "evidence": []}
                methods[rule["id"]] = method
                action, reason = "new", f"可比较的口味共用{placement}，通过{element}区分。"
            else:
                previous = method["evidence"]
                if any(e["sha256"] == image["sha256"] for e in previous):
                    action, reason = "archive", "这张图已作为该方法的依据。"
                elif any((e["work"], e["carrier_id"], e["anchor_id"]) == (image["work"], carrier, image["anchor"])
                         for e in previous):
                    action, reason = "archive", f"同一作品已展示过{element}，这张图重复了已有做法。"
                else:
                    action, reason = "strengthen", f"补入{element}的应用证据，品牌识别由{placement}承担。"
            if action != "archive":
                for frame in proof:
                    method["evidence"].append({"image_id": frame["id"], "work": frame["work"],
                                               "sha256": frame["sha256"], "anchor_id": frame["anchor"],
                                               "carrier_id": carrier, "anchor": placement, "carrier": element})
            changes.append({"action": action, "method_id": rule["id"], "reason": reason,
                            "evidence_ids": [frame["id"] for frame in proof]})
        if not changes:
            changes.append({"action": "archive", "method_id": None, "reason": "所选图片缺少可用于该设计问题的口味对照。",
                            "evidence_ids": [image["id"]]})
        decisions.append({"image_id": image["id"], "changes": changes})
    return list(methods.values()), decisions


class UnknownSampleImage(ValueError):
    pass


def preview(selection=None):
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    images = sample["images"]
    if selection is None:
        selected = images
    else:
        ids = set(selection.split(",")) if selection else set()
        if ids.difference(image["id"] for image in images):
            raise UnknownSampleImage("素材不在本次小样中")
        selected = [image for image in images if image["id"] in ids]
    methods, decisions = distill(selected)
    return {
        "mode": "annotated_packaging_sample", "question": sample["question"], "works": sample["works"],
        "images": [{k: v for k, v in image.items() if k not in {"carriers", "anchor"}} for image in images],
        "selected": [image["id"] for image in selected], "methods": methods, "decisions": decisions,
    }

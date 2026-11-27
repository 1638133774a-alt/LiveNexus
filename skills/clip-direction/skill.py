"""切片技能：复用 ClipPlanner 的可复现打分，不引入额外模型依赖。"""


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    transcript = args.get("transcript") or args.get("text") or ""
    max_clips = int(args.get("maxClips") or args.get("max_clips") or 5)
    if not transcript:
        return {"ok": False, "error": "缺少逐字稿 transcript", "clips": []}

    result = runtime.clipPlanner.plan(transcript, max_clips=max_clips)
    clips = result.get("clips") or []
    srt = runtime.clipPlanner.to_srt(clips) if hasattr(runtime.clipPlanner, "to_srt") else ""
    rails = getattr(runtime, "rails", None)
    checked = []
    for clip in clips:
        title = clip.get("title") or ""
        if rails is not None:
            rail = rails.check_output(title, {"source": "clip"})
            clip["compliance"] = rail.to_dict()
            if rail.action == "block":
                clip["title"] = rail.text
                clip["complianceRewritten"] = True
        checked.append(clip)

    return {
        "ok": True,
        "platform": args.get("platform") or "douyin",
        "count": len(checked),
        "clips": checked,
        "srt": srt,
        "complianceNote": "切片仍需人工复核价格、功效与隐私，不得断章取义",
    }

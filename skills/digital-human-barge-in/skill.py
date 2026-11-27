"""数字人打断技能：复用 SpeechDirector 的优先级与回放缓冲。"""


FALLBACKS = {
    "inventory": "稍等，我先确认一下库存，避免给您报错。",
    "price": "价格我以商品卡为准，先不急着报，确认后再告诉您。",
    "default": "稍等，我先核实一下再继续，避免说错。",
}


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    action = str(args.get("action") or "status")
    text = str(args.get("text") or "")
    priority = int(args.get("priority") or 5)
    interruptible = bool(args.get("interruptible", True))
    reason = str(args.get("reason") or "manual")
    realtime = runtime.realtime

    if action == "speak":
        state = realtime.speak(text, priority=priority, interruptible=interruptible)
    elif action == "interrupt":
        state = realtime.interrupt(reason)
    elif action == "finish":
        state = realtime.finish_current()
    elif action == "replay":
        state = {"replayed": realtime.replay_last(), "state": realtime.snapshot()}
    else:
        state = realtime.snapshot()

    fallback_key = "inventory" if "库存" in reason + text else ("price" if "价格" in reason + text else "default")
    fallback = FALLBACKS[fallback_key]
    rails = getattr(runtime, "rails", None)
    if rails is not None:
        rail = rails.check_output(fallback, {"source": "digital-human"})
        if rail.action == "block":
            fallback = rail.text

    directive = {
        "emotion": "calm",
        "gesture": "抬手示意稍等",
        "speed": 0.9,
        "subtitle": fallback,
        "aiDisclosed": True,
    }
    return {
        "ok": True,
        "action": action,
        "speechState": state,
        "directive": directive,
        "fallbackText": fallback,
        "events": state.get("events") if isinstance(state, dict) else [],
        "note": "数字人需按平台要求标识 AI 身份；打断不重新执行任何业务动作",
    }

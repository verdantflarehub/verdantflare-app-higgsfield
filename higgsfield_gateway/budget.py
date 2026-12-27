"""Model-scoped quotes without account probes, uploads or admission checks."""
from decimal import Decimal, localcontext

from .metadata import capabilities
from .models import MODELS, Generation
from .jobs import GatewayError
from .cli import ProviderError


def catalog():
    rows = {}
    for cap in capabilities()["capabilities"]:
        model = cap["model_id"]
        if (cap["execution_state"] != "enabled" or model not in MODELS
                or cap.get("operation") != "video.generate"):
            continue
        definition = MODELS[model]
        fields = cap["parameter_schema"]["properties"]
        duration = fields["duration_seconds"]
        low = max(definition["minimum_duration"], duration["minimum"])
        high = min(definition["maximum_duration"], duration["maximum"])
        modes = list(fields["mode"]["enum"])
        row = dict(model_id=model, operation="video.generate", unit="credits",
                   mode=modes, duration_seconds=list(range(low, high + 1)),
                   resolution=list(fields["resolution"]["enum"]),
                   aspect_ratio=[r for r in fields["aspect_ratio"]["enum"] if r in definition["ratios"]],
                   first_frame=[False, True] if definition["first_frame"] else [False],
                   last_frame=[False, True] if definition.get("last_frame") else [False])
        if "reference_to_video" in modes:
            limits = {"happy_wan": (50, 10, 10), "minimax_h3": (9, 3, 0)}.get(model, (4, 1, 0))
            for key, limit in zip(("image_count", "video_count", "audio_count"), limits):
                row[key] = list(range(limit + 1))
        if all(row.values()):
            rows[model] = row
    return rows


def inquiry(gateway, data):
    def error(code, field=None):
        return {"error": dict(code=code, **({"field": field} if field else {}))}, 422

    if not isinstance(data, dict) or data.get("action") not in ("list", "quote"):
        return error("invalid_argument", "action")
    listing = data["action"] == "list"
    fields = ["action", "operation"]
    if not listing:
        fields.extend(["model_id", "count", "spec"])
    if set(data).difference(fields):
        return error("unsupported_parameter", "request")
    for field in fields:
        if field not in data:
            return error("invalid_argument", field)
    if data["operation"] != "video.generate":
        return error("capability_not_supported")
    try:
        rows = catalog()
    except (KeyError, TypeError, ValueError, OSError):
        return {"error": {"code": "capability_not_supported"}}, 503
    if listing:
        return dict(source="higgsfield", models=list(rows.values())), 200
    model, count, spec = data["model_id"], data["count"], data["spec"]
    if not isinstance(model, str) or model not in rows:
        return error("capability_not_supported")
    if type(count) is not int or count < 1:
        return error("invalid_argument", "count")
    if not isinstance(spec, dict):
        return error("invalid_argument", "spec")
    row = rows[model]
    keys = ["mode", "resolution", "aspect_ratio", "duration_seconds", "first_frame", "last_frame"]
    if spec.get("mode") == "reference_to_video":
        keys.extend(["image_count", "video_count", "audio_count"])
    if set(spec).difference(keys):
        return error("unsupported_parameter", "spec")
    for key in keys:
        options = row.get(key)
        if not options or type(spec.get(key)) is not type(options[0]) or spec[key] not in options:
            return error("invalid_argument", "spec." + key)
    mode = spec["mode"]
    if (spec["first_frame"] != (mode in ("image_to_video", "first_last_frame_to_video"))
            or spec["last_frame"] != (mode == "first_last_frame_to_video")
            or (mode == "reference_to_video" and not any(spec[k] for k in keys[-3:]))):
        return error("invalid_argument", "spec.mode")
    result = dict(source="higgsfield", model_id=model, operation="video.generate", count=count,
                  unit="credits", status="unknown", amount=None, reason="rate_unknown")
    # The provider requires actual files or uploaded IDs for media. Never substitute a text price.
    if mode != "text_to_video":
        return result, 200
    try:
        generation = Generation(model=model, prompt="budget", **{k: spec[k] for k in keys[:4]})
        price = gateway.quote(generation)
    except (GatewayError, ProviderError, OSError, ValueError):
        return result, 200
    if price is not None:
        with localcontext() as ctx:
            ctx.prec = len(str(count)) + 32
            result.update(status="estimated", amount=format(Decimal(str(price)) * count, "f"), reason=None)
    return result, 200

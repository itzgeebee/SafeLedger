"""Conservative compatibility gate against the published API surfaces."""

import hashlib
import json
from pathlib import Path

# Keys in these maps are user-defined names, even when named 'description'.
MAPS = {
    "paths",
    "schemas",
    "properties",
    "securitySchemes",
    "responses",
    "headers",
    "content",
}
METADATA = {"description", "summary", "tags", "example", "examples", "title", "info"}
STRICT = {
    "required",
    "security",
    "enum",
    "type",
    "format",
    "pattern",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "additionalProperties",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "default",
    "nullable",
    "minItems",
    "maxItems",
    "oneOf",
    "anyOf",
    "allOf",
}


def breaks(old, new):
    """Return differences for review, including new required inputs."""
    problems = set()

    def compare(before, after, path, named=False):
        if not (isinstance(before, dict) and isinstance(after, dict)):
            if before != after:
                problems.add(path)
            return
        if not named:
            for key in STRICT:
                if (key in before) != (key in after) or before.get(key) != after.get(
                    key
                ):
                    if (
                        key in ("required", "enum")
                        and isinstance(before.get(key), list)
                        and isinstance(after.get(key), list)
                    ):
                        if sorted(before[key], key=repr) == sorted(
                            after[key], key=repr
                        ):
                            continue
                    problems.add(f"{path}/{key}")
            if "requestBody" not in before and after.get("requestBody", {}).get(
                "required"
            ):
                problems.add(f"{path}/requestBody")
            if isinstance(before.get("parameters", []), list) and isinstance(
                after.get("parameters", []), list
            ):

                def index(params):
                    return {
                        (p.get("in"), p.get("name", p.get("$ref"))): p for p in params
                    }

                left, right = index(before.get("parameters", [])), index(
                    after.get("parameters", [])
                )
                for key, param in left.items():
                    compare(param, right.get(key), f"{path}/parameters/{key}")
                if any(
                    right[k].get("required") or "$ref" in right[k]
                    for k in right.keys() - left.keys()
                ):
                    problems.add(f"{path}/parameters")
        for name, value in before.items():
            if not named and (
                name in METADATA
                or name in STRICT
                or (
                    name == "parameters"
                    and isinstance(value, list)
                    and isinstance(after.get(name, []), list)
                )
            ):
                continue
            child = f"{path}/{name}"
            if name not in after:
                problems.add(child)
            else:
                compare(value, after[name], child, not named and name in MAPS)

    compare(old, new, "")
    return sorted(problems)


BASELINES = ("v0.2.1", "v0.4.0")


def published_breaks(schema):
    changes = {}
    for tag in BASELINES:
        raw = (
            Path(__file__).resolve().parents[1] / "contracts" / f"{tag}.json"
        ).read_bytes()
        if (
            tag == "v0.4.0"
            and hashlib.sha256(raw).hexdigest()
            != "7042d4271294ee46aa878edaf8a051ee6044538a32d168cc94a0def5f92dbc2c"
        ):
            raise ValueError("Expected the published v0.4.0 openapi.json")
        diff = breaks(json.loads(raw), schema)
        if diff:
            changes[tag] = diff
    return changes


if __name__ == "__main__":
    from app.main import app
    from ci.versions import verify_versions

    if app.version != verify_versions(Path(".")):
        raise SystemExit("Application and distribution versions disagree")
    changed = published_breaks(app.openapi())
    if changed:
        raise SystemExit(
            "Review incompatible changes before release\n"
            + json.dumps(changed, indent=2)
        )
    for tag in BASELINES:
        print(f"Published {tag} surface preserved")

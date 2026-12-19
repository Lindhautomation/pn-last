"""Facit file for Profinet-analys (same shape as tester/riggdata/*.facit.json).

Each step with `expect` or `expect_not` becomes a check at the end of the step
(check_before_end_s before it ends), using the tool computer's local clock."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

SEVERITY = {"info": 0, "varning": 1, "warning": 1, "warnung": 1, "fel": 2, "error": 2, "kritisk": 2,
            "critical": 2, "kritisch": 2}

# expect keys in the scenario -> facit keys used by t35.js
KEYMAP = {"rule": "rule", "severity": "sev", "sev": "sev", "active": "aktiv", "aktiv": "aktiv",
          "link": "lank", "lank": "lank", "devices": "enheter", "enheter": "enheter",
          "title": "titel", "titel": "titel", "device": "enhet", "enhet": "enhet"}


def _expect(e: dict) -> dict:
    out = {}
    for k, v in e.items():
        key = KEYMAP.get(k)
        if key is None:
            raise ValueError(f"expect: unknown key {k!r} (use {', '.join(sorted(set(KEYMAP)))})")
        if key == "sev" and isinstance(v, str):
            v = SEVERITY[v.lower()]
        out[key] = v
    out.setdefault("aktiv", True)
    return out


def build(records: list[dict], scenario_name: str, log_name: str = "<felsokningslogg>.jsonl") -> dict:
    starts = {r["step"]: r for r in records if r["event"] == "step_start"}
    ends = {r["step"]: r for r in records if r["event"] == "step_end"}
    checks = []
    for idx, st in sorted(starts.items()):
        end = ends.get(idx)
        if not end or end.get("stopped"):
            continue
        exp, not_ = st.get("expect") or [], st.get("expect_not") or []
        if not exp and not not_:
            continue
        t_end = datetime.fromisoformat(end["t_local"])
        t_check = max(datetime.fromisoformat(st["t_local"]),
                      t_end - timedelta(seconds=float(st.get("check_before_end_s", 10))))
        what = [st["disturb_text"]] if st.get("disturb_text") else []
        what += [m["module"] + " " + str(round(m["pct"], 2)) + " %" for m in st["streams"]]
        k = {"vid": t_check.strftime("%H:%M:%S"),
             "text": f"PN-Last steg {idx} ({st['name']}): " + (", ".join(what) or "paus")}
        if exp:
            k["ska"] = [_expect(e) for e in exp]
        if not_:
            k["inte"] = [{"rule": list(not_)}]
        checks.append(k)
    return {"logg": log_name,
            "beskrivning": f"PN-Last-scenario '{scenario_name}', facit skapat av PN-Last ur steglogg. "
                           "Tiderna är PN-Last-datorns lokala klocka.",
            "kontroller": checks}


def write(path: str, records: list[dict], scenario_name: str) -> dict:
    data = build(records, scenario_name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return data

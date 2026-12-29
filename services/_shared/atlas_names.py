"""Atlas name limits shared by the service and the read-only Doctor check."""

# Goal charter writes have a matching check in the memory publisher's
# check_goal_title function, which ships separately.
LIMITS = {"lane": 20, "project": 20, "goal": 32}
PROJECT_MIN_OPEN_LANES = 2


async def long_names(read):
    """Check open lanes, their unfinished goals and visible project headings."""
    found = []

    def check(kind, row):
        title = row["title"]
        if len(title) > LIMITS[kind]:
            found.append([kind, title, LIMITS[kind]])

    async def page(verb, **fields):
        result = await read({"type": verb, **fields})
        if result.get("type") != verb + ".ok":
            raise ValueError("Atlas read unavailable")
        return result

    cursor = {}
    while True:
        data = await page("work_lanes.list", include_done=False, **cursor)
        for lane in data["lanes"]:
            goals = lane["goals"]
            if len(goals) < lane["goals_total"]:
                detail = await page("work_lanes.show", lane_id=lane["lane_id"], members=True)
                if detail["projection"].get("state") == "done":
                    continue
                goals = detail["projection"]["goals"]
            check("lane", lane)
            for goal in goals:
                if goal["state"] != "done":
                    check("goal", goal)
        if not data.get("next_before_lane_id"):
            break
        cursor = dict(before_lane_id=data["next_before_lane_id"], before_updated_at=data["next_before_updated_at"])

    cursor = {}
    while True:
        data = await page("work_projects.list", include_removed=False, **cursor)
        for project in data["projects"]:
            if project["open_lanes"] >= PROJECT_MIN_OPEN_LANES:
                check("project", project)
        if not data.get("next_after_project_id"):
            return found
        cursor = dict(after_project_id=data["next_after_project_id"], after_created_at=data["next_after_created_at"])


if __name__ == "__main__":
    import asyncio
    import json
    from agent_orch.config import load_config
    from agent_orch.wsclient import assistant_once

    config = load_config()
    print(json.dumps(asyncio.run(long_names(lambda request: assistant_once(config, request, timeout=4)))))

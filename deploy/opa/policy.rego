package nexus.authz

# ABAC P1-P5 (planning/spec.md 3.2, task T50).
#
# Input:
#   {
#     "user":    {"id", "actor", "org_id", "roles", "project_groups"},
#     "project": {"org_id", "group_id", "confidentiality", "reviewer_ids",
#                 "analyst_ids", "created_by"},
#     "action":  "read" | "write" | "review" | "export_approve" |
#                "manage_members" | "manage_project"
#   }
#
# Output: {"allow": bool, "reason": "<prefix>:<code>"}
#
# The reason prefix is part of the gateway contract:
#   ok:          allow
#   not_found:   project is invisible to this principal -> 404 PROJECT_NOT_FOUND (no existence leak)
#   forbidden:   project visible, but role/action missing  -> 403 FORBIDDEN
#   self_review: four-eyes violation                      -> SELF_REVIEW_FORBIDDEN
#
# `project.group_id` carries the project-group *code* because `nexus_common.auth.Principal` exposes
# group codes (from the JWT `groups` claim), not database ids. `user.project_groups` is the same list.
# `user.id`/`user.actor` are optional extras used only for the four-eyes check; `analyst_ids` already
# includes the creator in the gateway's input builder, so older clients remain correct.

actions := {name |
	some name in object.get(object.get(object.get(data, "nexus", {}), "authz", {}), "actions", [])
}

user := object.get(input, "user", {})
project := object.get(input, "project", {})
action := object.get(input, "action", "")

roles := object.get(user, "roles", [])
project_groups := object.get(user, "project_groups", [])
reviewer_ids := object.get(project, "reviewer_ids", [])
analyst_ids := object.get(project, "analyst_ids", [])
confidentiality := object.get(project, "confidentiality", "normal")
created_by := object.get(project, "created_by", "")
user_id := object.get(user, "id", "")
actor := object.get(user, "actor", "")

# ---------------------------------------------------------------- primitives

is_org_match if {
	user.org_id == project.org_id
}

restricted if {
	confidentiality == "restricted"
}

in_group if {
	some group in project_groups
	group == project.group_id
}

has_role(role) if {
	some candidate in roles
	candidate == role
}

in_list(list, value) if {
	some item in list
	item == value
}

is_listed_reviewer if {
	in_list(reviewer_ids, user_id)
}

is_listed_analyst if {
	in_list(analyst_ids, user_id)
}

is_creator if {
	user_id != ""
	created_by == concat("", ["user:", user_id])
}

is_creator if {
	actor != ""
	created_by == actor
}

# P2/P3/P5 decide whether the project is visible at all. Never reveal a project that is not.
# A normal project in the caller's project group is visible (the role check below may still 403).
visible if {
	is_org_match
	not restricted
	in_group
}

# P2: analysts are group-scoped, including for restricted projects.
visible if {
	is_org_match
	has_role("analyst")
	in_group
}

# P3: reviewers may cross project groups for normal projects.
visible if {
	is_org_match
	has_role("reviewer")
	not restricted
}

# P3: restricted projects additionally require the explicit reviewer list.
visible if {
	is_org_match
	has_role("reviewer")
	restricted
	is_listed_reviewer
}

# P5: org_admin sees normal projects of the org, restricted ones only when listed.
visible if {
	is_org_match
	has_role("org_admin")
	not restricted
}

visible if {
	is_org_match
	has_role("org_admin")
	restricted
	is_listed_reviewer
}

can_read if {
	has_role("analyst")
	in_group
}

can_read if {
	has_role("reviewer")
	not restricted
}

can_read if {
	has_role("reviewer")
	restricted
	is_listed_reviewer
}

can_read if {
	has_role("org_admin")
	not restricted
}

can_read if {
	has_role("org_admin")
	restricted
	is_listed_reviewer
}

can_write if {
	has_role("analyst")
	in_group
}

# Contract (openapi.yaml): confirm/dismiss/acknowledge/complete review require a listed reviewer.
can_review if {
	has_role("reviewer")
	is_listed_reviewer
}

# P4: four eyes - listed reviewer who is neither an analyst member nor the creator.
is_self_reviewer if {
	has_role("reviewer")
	is_listed_reviewer
	is_listed_analyst
}

is_self_reviewer if {
	has_role("reviewer")
	is_listed_reviewer
	is_creator
}

export_eligible if {
	has_role("reviewer")
	is_listed_reviewer
	not is_self_reviewer
}

read_reason := "ok:p2_analyst_group" if {
	has_role("analyst")
	in_group
} else := "ok:p3_reviewer_listed" if {
	has_role("reviewer")
	restricted
	is_listed_reviewer
} else := "ok:p3_reviewer_org" if {
	has_role("reviewer")
} else := "ok:p5_org_admin_listed" if {
	has_role("org_admin")
	restricted
	is_listed_reviewer
} else := "ok:p5_org_admin"

visibility_deny_reason := "not_found:restricted_not_listed" if {
	restricted
	not is_listed_reviewer
	has_role("reviewer")
} else := "not_found:restricted_not_listed" if {
	restricted
	not is_listed_reviewer
	has_role("org_admin")
} else := "not_found:not_visible"

# ---------------------------------------------------------------- decision

decision := {"allow": false, "reason": "not_found:p1_org_mismatch"} if {
	not is_org_match
} else := {"allow": false, "reason": "forbidden:action_not_allowed"} if {
	not actions[action]
} else := {"allow": true, "reason": "ok:p5_org_admin_manage"} if {
	action == "manage_members"
	has_role("org_admin")
} else := {"allow": true, "reason": "ok:creator"} if {
	action == "manage_members"
	is_creator
} else := {"allow": true, "reason": "ok:p5_org_admin_manage"} if {
	action == "manage_project"
	has_role("org_admin")
} else := {"allow": true, "reason": "ok:creator"} if {
	action == "manage_project"
	is_creator
} else := {"allow": false, "reason": visibility_deny_reason} if {
	not visible
} else := {"allow": false, "reason": "forbidden:missing_role"} if {
	action == "read"
	not can_read
} else := {"allow": true, "reason": read_reason} if {
	action == "read"
} else := {"allow": false, "reason": "forbidden:missing_role"} if {
	action == "write"
	not can_write
} else := {"allow": true, "reason": "ok:p2_analyst_group"} if {
	action == "write"
} else := {"allow": false, "reason": "forbidden:missing_role"} if {
	action == "review"
	not can_review
} else := {"allow": true, "reason": "ok:p3_reviewer_listed"} if {
	action == "review"
} else := {"allow": false, "reason": "self_review:four_eyes"} if {
	action == "export_approve"
	is_self_reviewer
} else := {"allow": false, "reason": "forbidden:missing_role"} if {
	action == "export_approve"
	not export_eligible
} else := {"allow": true, "reason": "ok:p4_export_reviewer"} if {
	action == "export_approve"
} else := {"allow": false, "reason": "forbidden:missing_role"} if {
	true
}

allow := decision.allow
reason := decision.reason

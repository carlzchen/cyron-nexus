package nexus.authz

# Mirrors the P1-P5 matrix in policy.rego. Each pair is a positive/negative case so that
# `opa test deploy/opa` alone proves the ten core semantics required by T50 AC1.

mk(org, user_org, roles, groups, project_group, confidentiality, reviewers, analysts, created_by, action) := {
	"user": {
		"id": "u-1",
		"actor": "user:u-1",
		"org_id": user_org,
		"roles": roles,
		"project_groups": groups,
	},
	"project": {
		"org_id": org,
		"group_id": project_group,
		"confidentiality": confidentiality,
		"reviewer_ids": reviewers,
		"analyst_ids": analysts,
		"created_by": created_by,
	},
	"action": action,
}

# ------------------------------------------------------------------ P1

test_p1_same_org_allows_analyst if {
	result := decision with input as mk("org-a", "org-a", ["analyst"], ["g1"], "g1", "normal", [], ["u-1"], "user:u-1", "read")
	result.allow == true
	result.reason == "ok:p2_analyst_group"
}

test_p1_cross_org_denies_platform_admin if {
	result := decision with input as mk("org-a", "org-b", ["platform_admin"], [], "g1", "normal", [], [], "user:creator", "read")
	result.allow == false
	result.reason == "not_found:p1_org_mismatch"
}

# ------------------------------------------------------------------ P2

test_p2_analyst_in_group_allows if {
	result := decision with input as mk("org-a", "org-a", ["analyst"], ["g1"], "g1", "normal", [], ["u-1"], "user:u-1", "read")
	result.allow == true
}

test_p2_analyst_other_group_denies if {
	result := decision with input as mk("org-a", "org-a", ["analyst"], ["g2"], "g1", "normal", [], ["u-1"], "user:u-1", "read")
	result.allow == false
	result.reason == "not_found:not_visible"
}

# ------------------------------------------------------------------ P3

test_p3_reviewer_cross_group_normal_allows if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g2"], "g1", "normal", [], [], "user:creator", "read")
	result.allow == true
	result.reason == "ok:p3_reviewer_org"
}

test_p3_reviewer_restricted_not_listed_denies if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g2"], "g1", "restricted", [], [], "user:creator", "read")
	result.allow == false
	result.reason == "not_found:restricted_not_listed"
}

test_p3_reviewer_restricted_listed_allows if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g2"], "g1", "restricted", ["u-1"], [], "user:creator", "read")
	result.allow == true
	result.reason == "ok:p3_reviewer_listed"
}

test_p3_reviewer_in_group_restricted_not_listed_denies if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g1"], "g1", "restricted", [], [], "user:creator", "read")
	result.allow == false
	result.reason == "not_found:restricted_not_listed"
}

# ------------------------------------------------------------------ P4

test_p4_listed_reviewer_approves_export if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g2"], "g1", "restricted", ["u-1"], ["u-9"], "user:creator", "export_approve")
	result.allow == true
	result.reason == "ok:p4_export_reviewer"
}

test_p4_analyst_reviewer_denies_four_eyes if {
	result := decision with input as mk("org-a", "org-a", ["analyst", "reviewer"], ["g1"], "g1", "normal", ["u-1"], ["u-1"], "user:u-1", "export_approve")
	result.allow == false
	result.reason == "self_review:four_eyes"
}

test_reviewer_org_admin_self_review_still_blocked if {
	result := decision with input as mk("org-a", "org-a", ["reviewer", "org_admin"], ["g1"], "g1", "normal", ["u-1"], ["u-1"], "user:creator", "export_approve")
	result.allow == false
	result.reason == "self_review:four_eyes"
}

# ------------------------------------------------------------------ P5

test_p5_org_admin_manages_members if {
	result := decision with input as mk("org-a", "org-a", ["org_admin"], [], "g1", "restricted", [], [], "user:creator", "manage_members")
	result.allow == true
	result.reason == "ok:p5_org_admin_manage"
}

test_p5_org_admin_restricted_read_requires_list if {
	result := decision with input as mk("org-a", "org-a", ["org_admin"], [], "g1", "restricted", [], [], "user:creator", "read")
	result.allow == false
	result.reason == "not_found:restricted_not_listed"
}

test_p5_org_admin_restricted_read_listed_allows if {
	result := decision with input as mk("org-a", "org-a", ["org_admin"], [], "g1", "restricted", ["u-1"], [], "user:creator", "read")
	result.allow == true
	result.reason == "ok:p5_org_admin_listed"
}

# ------------------------------------------------------------------ edge cases

test_platform_admin_same_org_without_group_is_invisible if {
	result := decision with input as mk("org-a", "org-a", ["platform_admin"], [], "g1", "normal", [], [], "user:creator", "read")
	result.allow == false
	result.reason == "not_found:not_visible"
}

test_reviewer_not_listed_cannot_review if {
	result := decision with input as mk("org-a", "org-a", ["reviewer"], ["g1"], "g1", "normal", [], [], "user:creator", "review")
	result.allow == false
	result.reason == "forbidden:missing_role"
}

test_unknown_action_is_forbidden if {
	result := decision with input as mk("org-a", "org-a", ["analyst"], ["g1"], "g1", "normal", [], ["u-1"], "user:u-1", "delete")
	result.allow == false
	result.reason == "forbidden:action_not_allowed"
}

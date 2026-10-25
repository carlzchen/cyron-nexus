# 三个入口由 Claude 在“阶段 3：架构和契约”里改成真实命令。
# 在那之前它们会失败，防止 CI 在没有测试的情况下假装通过。

.PHONY: test lint ci

test:
	@echo "::error::make test 尚未配置——请在阶段 3 由规划者填写真实测试命令" && exit 1

lint:
	@echo "::error::make lint 尚未配置——请在阶段 3 由规划者填写真实 lint 命令" && exit 1

ci: lint test

import nexus_parse_worker.tasks  # noqa: F401
from nexus_common.celery_app import app
from nexus_contracts.constants import TASK_NAMES


def test_tasks_registered_with_contract_names() -> None:
    for name in ["parse.parse_document"]:
        assert name in app.tasks
        assert name in TASK_NAMES

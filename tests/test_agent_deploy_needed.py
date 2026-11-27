import importlib.util
from pathlib import Path
import unittest


MODULE_PATH = Path(__file__).parents[1] / '.github/scripts/agent_deploy_needed.py'
spec = importlib.util.spec_from_file_location('agent_deploy_needed', MODULE_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class AgentDeployNeededTest(unittest.TestCase):
    def test_backup_and_docs_files_do_not_restart_agent(self):
        self.assertFalse(module.needs_deploy([
            '.github/workflows/ci-deploy.yml',
            '.github/scripts/agent_deploy_needed.py',
            'deploy/backup/postgres.Dockerfile',
            'deploy/retention/conversations.py',
            'deploy/chatwoot.env.example',
            'docs/architecture.md',
            'tests/test_agent_deploy_needed.py',
        ]))

    def test_agent_or_compose_changes_deploy(self):
        self.assertTrue(module.needs_deploy(['agent/service.py']))
        self.assertTrue(module.needs_deploy(['deploy/Dockerfile']))
        self.assertTrue(module.needs_deploy(['deploy/docker-compose.yml']))

    def test_unknown_path_fails_closed(self):
        self.assertTrue(module.needs_deploy(['some-new-runtime-config.json']))
        self.assertTrue(module.needs_deploy(['docs/note.md', 'agent/turn.py']))

    def test_empty_push_does_not_deploy(self):
        self.assertFalse(module.needs_deploy([]))


if __name__ == '__main__':
    unittest.main()

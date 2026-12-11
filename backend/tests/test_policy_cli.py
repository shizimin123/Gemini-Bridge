import hashlib
import json
import time
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory

from gemini_bridge.cli import apply_policy
from gemini_bridge.control_store import Store
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.owner_auth import OwnerAuth
from gemini_bridge.settings import write_json

ORIGIN = "https://gb.example.test"


def _arguments(**overrides):
    arguments = Namespace(
        command="allow-all", project="demo", connection=None, yes=True,
        read=None, write=None, delete=None, push=None, power=None,
        command_mode=None, command_prefixes=None, tasks_mode=None,
    )
    for key, value in overrides.items():
        setattr(arguments, key, value)
    return arguments


class PolicyCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        save_ui_lang_pref(self.state, "zh-CN")
        write_json(self.state / "runtime.json", {"origin": ORIGIN, "port": 47645, "nonce": "n"})
        write_json(self.state / "projects.json", {
            "default": "demo",
            "projects": {"demo": {
                "root": str(self.state / "demo"),
                "instructions": [],
                "tasks": {"test": {"argv": ["true"], "timeout": 10, "artifacts": "outputs/{tag}"}},
            }},
        })
        auth = OwnerAuth(self.state / "owner.sqlite3", ORIGIN, "registered project permissions")
        key = hashlib.sha256(b"seed-refresh-token").hexdigest()
        record = json.dumps({
            "token": key,
            "client_id": "client",
            "scopes": ["mcp"],
            "expires_at": time.time() + 86400 * 89,
            "resource": ORIGIN + "/mcp",
            "subject": "test",
        })
        with auth.tx() as db:
            auth.put(db, "refresh", key, "client", 86400 * 89, record)
        self.cid = next(iter(auth.connections()))
        self.assertTrue(self.cid.startswith("link-"))

    def tearDown(self):
        self._tmp.cleanup()

    def _policy(self):
        store = Store(self.state / "control.sqlite3")
        with store.tx() as db:
            return store.policy(db, self.cid, "demo")

    def test_allow_all_grants_every_category_but_power(self):
        apply_policy(self.state, _arguments(command="allow-all"))
        revision, policy = self._policy()
        self.assertEqual(revision, 1)
        self.assertEqual(policy, {
            "connectionId": self.cid,
            "read": "allow", "write": "allow", "delete": "allow", "push": "allow",
            "power": "deny", "command": "allow", "commandAllowPrefixes": [],
            "tasks": {"test": "allow"}, "plugins": {},
        })

    def test_policy_uses_previous_values_as_defaults(self):
        apply_policy(self.state, _arguments(command="allow-all"))
        apply_policy(self.state, _arguments(command="policy", write="deny"))
        revision, policy = self._policy()
        self.assertEqual(revision, 2)
        self.assertEqual(policy["write"], "deny")
        # Unspecified categories keep the previously granted values.
        self.assertEqual(policy["read"], "allow")
        self.assertEqual(policy["command"], "allow")
        self.assertEqual(policy["tasks"], {"test": "allow"})
        self.assertEqual(policy["power"], "deny")

    def test_policy_command_mode_sets_prefixes(self):
        apply_policy(self.state, _arguments(command="policy", command_mode="ask", command_prefixes="npm, git"))
        _, policy = self._policy()
        self.assertEqual(policy["command"], "ask")
        self.assertEqual(policy["commandAllowPrefixes"], ["npm", "git"])

    def test_unknown_project_and_connection_are_rejected(self):
        with self.assertRaises(ValueError):
            apply_policy(self.state, _arguments(project="missing"))
        with self.assertRaises(ValueError):
            apply_policy(self.state, _arguments(connection="link-nonexistent"))


if __name__ == "__main__":
    unittest.main()

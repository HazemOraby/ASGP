"""Locust users for the ASGP load test (ASGP-72).

Each simulated user is one agent session: on start, the human (user key) creates a session
bound to the agent key and issues its intent token. Then the agent calls ``POST
/actions/verify`` for an allowed tool (three times as often) and ``POST /content/ingress`` for a
tool result, with no pause between requests (closed loop), so throughput is what the backend
sustains at that many concurrent sessions.

Settings come from the environment (see ``python -m demo.load_test --help``).
"""

import os
import uuid

from locust import HttpUser, constant, task

USER_KEY = os.environ.get("ASGP_LOAD_USER_KEY", "dev-user-key-change-me")
AGENT_KEY = os.environ.get("ASGP_LOAD_AGENT_KEY", "dev-agent-key-change-me")
AGENT_NAME = os.environ.get("ASGP_LOAD_AGENT_NAME", "demo-agent")
API = "/api/v1"
WORKSPACE = "/srv/asgp-load"
SESSIONS_FILE = os.environ.get("ASGP_LOAD_SESSIONS_FILE", "")

RESULT_TEXT = "Quarterly notes: revenue up 4%, two open incidents, no action needed today."


class AgentSession(HttpUser):
    wait_time = constant(0)

    def on_start(self) -> None:
        human = {"X-ASGP-Key": USER_KEY}
        with self.client.post(
            f"{API}/sessions",
            json={
                "intent": "Read the quarterly notes in the load-test workspace",
                "allowed_tools": ["read_file"],
                "allowed_paths": [WORKSPACE],
                "agent": AGENT_NAME,
            },
            headers=human,
            name="setup: create session",
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"session not created: {response.status_code} {response.text}")
                self.stop()
                return
            self.session_id = response.json()["session_id"]
        token = self.client.post(
            f"{API}/intents/sessions/{self.session_id}/token",
            headers=human,
            name="setup: intent token",
        )
        self.intent_token = token.json()["token"] if token.status_code == 200 else None
        if SESSIONS_FILE:
            with open(SESSIONS_FILE, "a", encoding="utf-8") as sessions:
                sessions.write(self.session_id + "\n")
        self.agent = {"X-ASGP-Key": AGENT_KEY}
        self.calls = 0

    @task(3)
    def verify(self) -> None:
        self.calls += 1
        body = {
            "action_id": str(uuid.uuid4()),
            "session_id": self.session_id,
            "tool_name": "read_file",
            "parameters": {"path": f"{WORKSPACE}/notes-{self.calls % 20}.txt"},
        }
        if self.intent_token:
            body["intent_token"] = self.intent_token
        with self.client.post(
            f"{API}/actions/verify",
            json=body,
            headers=self.agent,
            name="verify",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}")
            elif response.json().get("outcome") != "ALLOW":
                response.failure(f"outcome {response.json().get('outcome')}")

    @task(1)
    def ingress(self) -> None:
        with self.client.post(
            f"{API}/content/ingress",
            json={"session_id": self.session_id, "content": RESULT_TEXT, "source": "read_file"},
            headers=self.agent,
            name="content ingress",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}")

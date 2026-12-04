"""Wrap one Python callable, sharing its run state with other tools."""

from asgp_sdk import protect_tool
from quickstart import demo_guard


def main() -> None:
    with demo_guard() as guard:

        @protect_tool(session_id=guard.session_id, verifier=guard.verifier, guard=guard)
        def read_email(limit: int = 1) -> str:
            return f"Read {limit} demo email(s)."

        result = read_email(limit=2)
        assert result == "Read 2 demo email(s)."
        print(result)


if __name__ == "__main__":
    main()

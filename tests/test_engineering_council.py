"""Include the portable council's behavioral tests in the repository gate."""

from pathlib import Path

from engineering_council.test_council import CouncilTests

__all__ = ["CouncilTests"]


def test_migrated_skills_load_installed_read_only_agents() -> None:
    root = Path(__file__).resolve().parents[1]
    definitions = root / ".github" / "agents"
    routes = {
        "code-review-sweep": "hamilton.agent.md",
        "docs-drift-audit": "hamilton.agent.md",
        "persona-gap-audit": "delivery.agent.md",
        "release-gate-audit": "hamilton.agent.md",
        "roadmap-slice": "architect.agent.md",
    }

    for skill_name, agent_name in routes.items():
        skill = root / ".github" / "skills" / skill_name / "SKILL.md"
        agent = definitions / agent_name
        skill_text = skill.read_text()
        assert agent.is_file(), f"Missing canonical agent: {agent}"
        agent_text = agent.read_text()
        assert f".github/agents/{agent_name}" in skill_text, f"Skill does not load {agent}: {skill}"
        assert "Use read/search operations only." in skill_text, f"Skill is not read-only: {skill}"
        assert "disable-model-invocation: true" in skill_text, f"Skill must be explicitly invoked: {skill}"
        assert "tools: [read, search]" in agent_text, f"Agent tools are not read-only: {agent}"
        assert "Do not edit, run commands or invoke other agents." in agent_text, f"Agent constraints changed: {agent}"


def test_installed_agents_match_portable_canonical_definitions() -> None:
    root = Path(__file__).resolve().parents[1]
    definitions = root / ".github" / "agents"
    canonical = root / "engineering_council" / ".github" / "agents"
    for source in canonical.glob("*.agent.md"):
        installed = definitions / source.name
        assert installed.read_text() == source.read_text(), f"Installed agent drift: {installed}"

"""Decision bundles prepare scenario 2+ with the first scenario's time scale and agents.

Bug (found 2026-12-31): ``tasks/bundle_tasks.py`` calls ``prepare_simulation(...,
time_scale_override=..., profile_source_sim_id=...)``, but 9849885 replaced
``simulation_manager.py`` with a tree whose ``prepare_simulation`` took neither keyword, so every
bundle ("Run Full Decision Analysis") failed at prepare with a TypeError.

Graph, persona and config LLM calls are faked; the files are written by the real writers.
"""

from __future__ import annotations

import ast
import inspect
import json
import pathlib
from collections import Counter
from types import SimpleNamespace

import pytest

from app.services import simulation_manager as sm
from app.services.oasis_profile_generator import OasisAgentProfile, OasisProfileGenerator
from app.services.simulation_config_generator import SimulationConfigGenerator
from app.services.simulation_manager import SimulationManager, SimulationStatus
from app.services.zep_entity_reader import EntityNode, FilteredEntities

_APP = pathlib.Path(__file__).parent.parent / "app"
AGENT_ENTITIES_FILE = "agent_entities.json"  # sm.AGENT_ENTITIES_FILE; a literal, so this file imports without it

AGENTS = [("Vodafone Ireland", "Company"), ("ComReg", "GovernmentBody"), ("Jane Murphy", "Person")]
ROLE = "A senior telecoms executive"  # what persona generation calls the real person
SIX_MONTHS = {
    "total_simulation_hours": 4320,
    "minutes_per_round": 60,
    "agents_per_hour_min": 1,
    "agents_per_hour_max": 2,
    "reasoning": "six months",
}


def test_every_keyword_passed_to_prepare_simulation_is_a_parameter():
    params = inspect.signature(SimulationManager.prepare_simulation).parameters
    calls = []
    for path in _APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "prepare_simulation":
                calls.append((path.relative_to(_APP).as_posix(), [k.arg for k in node.keywords]))

    assert len(calls) >= 3, calls  # bundle_tasks, simulation_tasks, api/simulation
    bundle = [kw for path, kw in calls if path == "tasks/bundle_tasks.py"]
    assert bundle and {"time_scale_override", "profile_source_sim_id"} <= set(bundle[0])
    unknown = [(path, k) for path, kws in calls for k in kws if k not in params]
    assert not unknown, f"prepare_simulation has no such parameter: {unknown}"


def _config_generator(calls: Counter) -> SimulationConfigGenerator:
    gen = SimulationConfigGenerator(api_key="test-key", base_url="http://localhost", model_name="m")

    def time_config(context, num_entities):
        calls["time_config"] += 1
        return dict(SIX_MONTHS)

    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in tests")  # agent configs fall back to the rules

    gen._generate_time_config = time_config  # type: ignore[method-assign]
    gen._generate_event_config = lambda *a, **k: {  # type: ignore[method-assign]
        "initial_posts": [{"content": "ComReg opens a consultation", "poster_type": "GovernmentBody"}]
    }
    gen._call_llm_with_retry = no_llm  # type: ignore[method-assign]
    return gen


def test_time_scale_override_is_used_instead_of_a_new_time_config(monkeypatch):
    monkeypatch.setattr("app.services.simulation_config_generator.Config.OASIS_DEFAULT_MAX_ROUNDS", 10)
    calls: Counter = Counter()
    gen = _config_generator(calls)
    entities = [EntityNode(uuid=n, name=n, labels=["Entity", t], summary="", attributes={}) for n, t in AGENTS]

    def generate(**kwargs):
        params = gen.generate_config(
            simulation_id="s", project_id="p", graph_id="g", simulation_requirement="r", document_text="", **kwargs
        )
        return json.loads(params.to_json())

    first = generate(entities=entities)["time_config"]
    assert (first["total_simulation_hours"], first["scenario_horizon_hours"]) == (10, 4320)  # compressed
    second = generate(entities=entities, time_scale_override=first)

    assert calls["time_config"] == 1  # the second run asked nobody for a time config
    assert second["time_config"] == first
    assert "run as 10 rounds, each standing for about 18 days" in second["generation_reasoning"]

    # A later scenario with fewer agents still gets agents_per_hour within its agent count.
    fewer = generate(entities=entities[:2], time_scale_override={**first, "agents_per_hour_max": 50})["time_config"]
    assert fewer["agents_per_hour_max"] <= 2
    assert (fewer["total_simulation_hours"], fewer["hours_represented_per_round"]) == (10, 432.0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    calls: Counter = Counter()

    class FakeReader:
        def filter_defined_entities(self, graph_id, defined_entity_types=None, enrich_with_edges=True):
            calls["graph_read"] += 1
            nodes = [
                EntityNode(uuid=f"u{i}", name=n, labels=["Entity", t], summary=f"{n} summary", attributes={})
                for i, (n, t) in enumerate(AGENTS)
            ]
            return FilteredEntities(
                entities=nodes, entity_types={t for _, t in AGENTS}, total_count=len(nodes), filtered_count=len(nodes)
            )

    class FakeProfileGenerator:
        def __init__(self, graph_id=None):
            pass

        def generate_profiles_from_entities(self, entities, **kwargs):
            calls["personas"] += 1
            profiles = []
            for i, e in enumerate(entities):
                if e.get_entity_type() == "Person":  # as _carry_roles_to_entities does
                    e.summary = e.summary.replace(e.name, ROLE)
                    e.name = ROLE
                profiles.append(
                    OasisAgentProfile(
                        user_id=i, user_name=f"agent_{i}", name=e.name, bio=e.name, persona=f"{e.name} persona"
                    )
                )
            return profiles

        def save_profiles(self, profiles, file_path, platform="reddit"):
            object.__new__(OasisProfileGenerator).save_profiles(profiles, file_path, platform=platform)

    monkeypatch.setattr(SimulationManager, "SIMULATION_DATA_DIR", str(tmp_path / "simulations"))
    monkeypatch.setattr(sm, "ZepEntityReader", FakeReader)
    monkeypatch.setattr(sm, "OasisProfileGenerator", FakeProfileGenerator)
    monkeypatch.setattr(sm, "SimulationConfigGenerator", lambda: _config_generator(calls))
    monkeypatch.setattr(sm, "drop_irrelevant_agents", lambda filtered, requirement: None)
    monkeypatch.setattr(sm.Config, "PRO_SIMULATION_AGENTS", 10)
    monkeypatch.setattr("app.services.simulation_config_generator.Config.OASIS_DEFAULT_MAX_ROUNDS", 10)
    manager = SimulationManager()
    sims = tmp_path / "simulations"

    def prepare(project_id="proj", graph_id="graph", **kwargs):
        sim_id = manager.create_simulation(project_id=project_id, graph_id=graph_id).simulation_id
        state = manager.prepare_simulation(simulation_id=sim_id, simulation_requirement="scenario", **kwargs)
        assert state.status == SimulationStatus.READY
        return sim_id

    def read(sim_id, name):
        return json.loads((sims / sim_id / name).read_text(encoding="utf-8"))

    return SimpleNamespace(prepare=prepare, read=read, calls=calls, manager=manager, sims=sims)


def test_later_scenario_reuses_the_first_scenarios_agents_and_time_scale(env):
    first = env.prepare()
    time_config = env.read(first, "simulation_config.json")["time_config"]
    assert ROLE in json.dumps(env.read(first, AGENT_ENTITIES_FILE))
    assert "Jane Murphy" not in json.dumps(env.read(first, AGENT_ENTITIES_FILE))  # saved after anonymising

    second = env.prepare(time_scale_override=time_config, profile_source_sim_id=first)

    assert env.calls == Counter(graph_read=1, personas=1, time_config=1)  # all three only for the first
    profiles = env.read(second, "reddit_profiles.json")
    assert profiles == env.read(first, "reddit_profiles.json")
    assert [p["user_id"] for p in profiles] == [0, 1, 2]
    config = env.read(second, "simulation_config.json")
    assert config["time_config"] == time_config
    agents = config["agent_configs"]
    assert [(a["agent_id"], a["entity_name"]) for a in agents] == [(i, p["name"]) for i, p in enumerate(profiles)]
    assert [p["poster_agent_id"] for p in config["event_config"]["initial_posts"]] == [1]  # ComReg
    state = env.manager.get_simulation(second)
    assert (state.entities_count, state.profiles_count) == (3, 3)
    assert state.entity_types == ["Company", "GovernmentBody", "Person"]


def _edit(path, change):
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(change(data)), encoding="utf-8")


@pytest.mark.parametrize("case", ["path", "missing", "other_project", "profiles_changed", "names_differ", "ids_differ"])
def test_unusable_profile_source_generates_new_agents(env, case):
    first = env.prepare()
    source = first
    if case == "path":
        source = f"../simulations/{first}"
    elif case == "missing":
        source = "sim_000000000000"
    elif case == "other_project":
        first = env.prepare(project_id="someone-elses")
        source = first
    elif case == "profiles_changed":  # e.g. an agent removed after its list was saved
        _edit(env.sims / first / "reddit_profiles.json", lambda profiles: profiles[:2])
    elif case == "names_differ":
        _edit(env.sims / first / AGENT_ENTITIES_FILE, lambda agents: [{**agents[0], "name": "Eir"}, *agents[1:]])
    elif case == "ids_differ":
        _edit(
            env.sims / first / "reddit_profiles.json", lambda profiles: [{**profiles[0], "user_id": 7}, *profiles[1:]]
        )

    second = env.prepare(profile_source_sim_id=source)

    runs = 3 if case == "other_project" else 2
    assert env.calls["graph_read"] == env.calls["personas"] == runs  # new agents were generated
    assert len(env.read(second, "reddit_profiles.json")) == 3
    assert not (env.sims / "sim_000000000000").exists()  # a missing source is not created
